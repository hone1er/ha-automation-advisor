"""The decision tree the model walks when something happens in a room. Pure Python, no I/O.

For each device in the room the tree is, for a light that is off:

    switch it on? ── no ──► done
        └─ yes ─► how bright? ─► how long after the last motion does it go off (or does it stay on)?

`build` turns the tree into typed questions. Questions in one request cannot see each other's
answers, so the follow-ups are phrased "if it is switched on now, ..." and asked in the same
request; `walk` then follows the answers and ignores the branches that were not taken. That keeps
a motion event to a single round trip.

The lamps of a room go off together: "after how long?" is asked once for all of them, not per lamp.
A plug shown as a light keeps its own question (nobody knows what is plugged in), and so does a lamp
the people here wrote something about.

A model at home needs seconds where one in the cloud needs a fraction of one, and every question adds
to that. The brief tree is for those: lamps that are alike are one question, and "after how long?"
waits until the room is empty, when nobody is standing in the dark.

"Off by itself?" and "after how long?" are one question whose last answer is "stay on". "Switch it
on?" is deliberately not merged with "how bright?": measured on made-up rooms, one question with
"off" as a brightness made the model (Gemini Decision 2) switch on more readily than when asked plainly (a second kitchen
light at 3 am went from 28% to 67% yes), for the same response time.

Nothing here decides anything about the home: the option ladders only define the range an answer
can fall in, and an answer between two steps is interpolated.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, field
import math
from typing import Any

from ..security import sanitize_prompt_text
from .contract import ResolvedAction, Step, System1Answer, System1Question

# Ladders for `score` questions (ordered, low to high; the answer is a position between steps). Ten
# levels at most, "stay on" included: llama.cpp refuses a question with more.
PERCENT_STEPS = (10, 20, 30, 40, 50, 60, 70, 80, 90, 100)
OFF_AFTER_MIN = (0.5, 1, 2, 4, 8, 15, 30, 60, 120)  # about x2 per step
SETPOINTS_C = (16, 18, 19, 20, 21, 22, 23, 24, 25, 26)

ON_CRITERIA = {
    "true": "It would be useful now and the people here would want it on.",
    "false": "It is not needed or not wanted now: there is enough light, people are asleep, it is "
             "not that kind of device, or people here tend to leave it off or undo this.",
}
ROOM_OFF = "room_off_after"
OFF_AFTER_TEXT = "How long after the last motion does it go off?"
STAY_ON = "Not at all: it should stay on while the room is empty, until someone switches it off"

# Home Assistant's supported_features bits
_FAN_SPEED, _COVER_POSITION, _MEDIA_PAUSE, _MEDIA_OFF = 1, 4, 1, 256
HVAC_TEXT = {"heat": "Switch it on to heat.", "cool": "Switch it on to cool.",
             "heat_cool": "Switch it on to keep a comfortable range by itself.",
             "auto": "Switch it on in its automatic mode."}


@dataclass(frozen=True, slots=True)
class Device:
    entity_id: str
    name: str
    domain: str
    state: str
    attributes: dict[str, Any] = field(default_factory=dict)

    @property
    def is_on(self) -> bool:
        return self.state not in ("off", "closed", "idle", "standby", "paused")


@dataclass(slots=True)
class DevicePlan:
    """What the tree decided for one device."""

    entity_id: str
    action: ResolvedAction | None = None
    auto_off: bool | None = None  # None: not asked
    off_after_s: float | None = None
    trace: list[Step] = field(default_factory=list)
    answers: dict[str, Any] = field(default_factory=dict)  # compact, for the history
    note: str = ""  # where this comes from, when it is not simply what the decision model answered
    stand_in: bool = False  # decided without the decision model


@dataclass(slots=True)
class Tree:
    questions: list[System1Question]
    nodes: dict[str, dict[str, str]]  # entity id -> question role -> id of the question
    room: str
    vacant: bool
    has_presence: bool


def dimmable(attrs: dict[str, Any]) -> bool:
    modes = attrs.get("supported_color_modes")
    return not modes or any(m != "onoff" for m in modes)


def adjustable(dev: Device) -> bool:
    """Whether it has a brightness or speed, not just on and off."""
    if dev.domain == "light":
        return dimmable(dev.attributes)
    return dev.domain == "fan" and supports(dev.attributes, _FAN_SPEED)


def supports(attrs: dict[str, Any], bit: int) -> bool:
    """Whether the device has a feature; unknown counts as yes."""
    features = attrs.get("supported_features")
    return not isinstance(features, int) or bool(features & bit)


def goes_off_with_room(dev: Device) -> bool:
    """Lamps share one switch-off time per room; a plug shown as a light does not."""
    return dev.domain == "light" and dimmable(dev.attributes)


def off_action(dev: Device) -> ResolvedAction | None:
    """How to switch a device off, or None when it cannot be."""
    if dev.domain == "media_player" and not supports(dev.attributes, _MEDIA_OFF):
        return (ResolvedAction("media_player.media_pause", dev.entity_id, {})
                if supports(dev.attributes, _MEDIA_PAUSE) else None)
    return ResolvedAction(f"{dev.domain}.turn_off", dev.entity_id, {})


def took_effect(action: ResolvedAction, state: str | None, attrs: dict[str, Any]) -> bool:
    """Whether the device is (or is on its way to) where the action wanted it."""
    verb, data = action.service.split(".", 1)[1], action.data
    if state in (None, "unknown", "unavailable"):
        return verb in ("turn_off", "media_pause")  # many TVs drop off the network when switched off
    if verb == "turn_on":
        return state == "on"
    if verb == "turn_off":
        return not Device(action.entity_id, "", "", state).is_on
    if verb == "media_pause":
        return state != "playing"
    if verb == "open_cover":
        return state in ("open", "opening")
    if verb == "close_cover":
        return state in ("closed", "closing")
    if verb == "set_cover_position":
        pos = attrs.get("current_position")
        return state in ("opening", "closing") or pos is None or abs(pos - data["position"]) <= 10
    if verb == "set_hvac_mode":
        return state == data["hvac_mode"]
    if verb == "set_temperature":
        temp = attrs.get("temperature")
        return temp is None or abs(temp - data["temperature"]) <= 1
    return True


def _pct(attrs: dict[str, Any]) -> int | None:
    bri = attrs.get("brightness")
    return round(bri / 2.55) if isinstance(bri, (int, float)) else None


def interpolate(answer: System1Answer | None, ladder: tuple[float, ...], *, geometric: bool = False
                ) -> float | None:
    """The value of a `score` answer, or None without a usable one: the step the model clearly means
    (more likely than all others together), else its position between the steps. Averaging always
    would make 91% of "100%", because there is nothing above it to balance the rest."""
    if answer is None:
        return None
    pos = answer.score
    if answer.probs:
        top = max(answer.probs, key=answer.probs.__getitem__)
        if top.isdigit() and 2 * answer.probs[top] > sum(answer.probs.values()):
            pos = float(top)
    if pos is None and answer.probs:
        total = sum(answer.probs.values())
        pos = sum(int(k) * p for k, p in answer.probs.items() if k.isdigit()) / total if total else None
    if pos is None or not math.isfinite(pos):
        return None
    pos = min(max(pos, 0.0), len(ladder) - 1.0)
    lo = int(pos)
    a, b = ladder[lo], ladder[min(lo + 1, len(ladder) - 1)]
    if geometric:
        return a * (b / a) ** (pos - lo)
    return a + (b - a) * (pos - lo)


def _minutes(m: float) -> str:
    if m < 1:
        return f"{m * 60:.0f} seconds"
    return f"{m:g} minute{'' if m == 1 else 's'}"


def roles_for(dev: Device, *, vacant_event: bool, occupied_event: bool, has_presence: bool) -> list[str]:
    """Which nodes of the tree make sense for this device right now ([] = nothing to decide)."""
    if dev.domain in ("light", "fan", "switch"):
        if vacant_event:
            return ["off_after"] if dev.is_on else []
        if dev.is_on:
            # someone walking in must not change what is already on
            return [] if occupied_event else ["change", "level"]
        return ["on", "level", *(["off_after"] if has_presence else [])]
    if dev.domain == "media_player":
        return ["off_after"] if vacant_event and dev.is_on and off_action(dev) else []
    if occupied_event:
        return []
    if dev.domain == "cover":
        return ["cover"]
    if dev.domain == "climate":
        if dev.state != "off":
            return ["climate", *(["setpoint"] if dev.attributes.get("temperature") is not None else [])]
        return ["climate"] if _hvac_modes(dev) else []
    return []


def _hvac_modes(dev: Device) -> list[str]:
    return [m for m in dev.attributes.get("hvac_modes") or () if m in HVAC_TEXT]


def build(devices: list[Device], room: str, *, vacant_event: bool = False, occupied_event: bool = False,
          has_presence: bool = True, temp_unit: str = "°C", own_delay: Collection[str] = (),
          brief: bool = False) -> Tree:
    """``own_delay``: lamps that are asked about separately when it comes to switching off (in a
    ``brief`` tree: about everything)."""
    room = sanitize_prompt_text(room, 80) or "the room"
    if brief:
        return _build_brief(devices, room, vacant_event, occupied_event, has_presence, temp_unit, own_delay)
    questions: list[System1Question] = []
    nodes: dict[str, dict[str, str]] = {}
    together: list[Device] = []
    for dev in devices:
        roles = roles_for(dev, vacant_event=vacant_event, occupied_event=occupied_event,
                          has_presence=has_presence)
        if "level" in roles and not adjustable(dev):
            roles.remove("level")
        if not roles:
            continue
        i = len(nodes)
        nodes[dev.entity_id] = {role: f"d{i}_{role}" for role in roles}
        if "off_after" in roles and goes_off_with_room(dev) and dev.entity_id not in own_delay:
            together.append(dev)
        name = f'"{sanitize_prompt_text(dev.name, 80)}" ({dev.domain.replace("_", " ")}) in {room}'
        given = "" if dev.is_on else f"Suppose {name} is switched on now. "
        for role in roles:
            questions.append(_question(f"d{i}_{role}", role, name, room, given, dev, temp_unit))
    if len(together) > 1:
        single = {nodes[dev.entity_id]["off_after"] for dev in together}
        questions = [q for q in questions if q.id not in single]
        for dev in together:
            nodes[dev.entity_id]["off_after"] = ROOM_OFF
        names = ", ".join(f'"{sanitize_prompt_text(dev.name, 80)}"' for dev in together)
        given = f"The lights in {room} ({names}) are on." if vacant_event else (
            f"Suppose the lights in {room} ({names}) are switched on now.")
        questions.append(System1Question(ROOM_OFF, "score", f"{given} How long after the last motion in {room} "
                                         "should they be switched off by themselves?", _off_steps()))
    return Tree(questions, nodes, room, vacant_event, has_presence)


def _build_brief(devices: list[Device], room: str, vacant: bool, occupied: bool, has_presence: bool,
                 unit: str, apart: Collection[str]) -> Tree:
    groups: dict[Any, list[Device]] = {}
    for dev in devices:
        alike = dev.domain == "light" and dev.entity_id not in apart
        groups.setdefault((dimmable(dev.attributes), dev.is_on) if alike else dev.entity_id, []).append(dev)
    questions: list[System1Question] = []
    nodes: dict[str, dict[str, str]] = {}
    for i, group in enumerate(groups.values()):
        dev = group[0]
        roles = roles_for(dev, vacant_event=vacant, occupied_event=occupied, has_presence=has_presence)
        if not vacant and "off_after" in roles:
            roles.remove("off_after")
        if "level" in roles and not adjustable(dev):
            roles.remove("level")
        if not roles:
            continue
        many = len(group) > 1
        names = [f'"{sanitize_prompt_text(d.name, 80)}"' for d in group]
        name = (f"the lights {', '.join(names[:-1])} and {names[-1]} in {room}" if many else
                f"{names[0]} ({dev.domain.replace('_', ' ')}) in {room}")
        given = "" if dev.is_on else f"Suppose {name} {'are' if many else 'is'} switched on now. "
        questions += [_question(f"d{i}_{role}", role, name, room, given, dev, unit, many) for role in roles]
        nodes.update({d.entity_id: {role: f"d{i}_{role}" for role in roles} for d in group})
    return Tree(questions, nodes, room, vacant, has_presence)


def _off_steps() -> list[str]:
    return [*(_minutes(m) for m in OFF_AFTER_MIN), STAY_ON]


def _question(qid: str, role: str, name: str, room: str, given: str, dev: Device, unit: str,
              many: bool = False) -> System1Question:
    are, it, them, itself = ("are", "they", "them", "themselves") if many else ("is", "it", "it", "itself")
    if role == "on":
        return System1Question(qid, "noul", f"Considering what just happened and everything known "
                               f"about the home, should {name} be switched on now?", dict(ON_CRITERIA))
    if role == "level":
        what = "bright" if dev.domain == "light" else "fast"
        lead = given or f"Suppose {name} {are} adjusted now. "
        return System1Question(qid, "score", f"{lead}How {what} should {it} be for the people here at "
                               "this moment? If the people who live here asked for a level that applies now, "
                               "answer with that level.", [f"{p}%" for p in PERCENT_STEPS])
    if role == "off_after":
        return System1Question(qid, "score", f"{given or f'{_first_up(name)} {are} on. '}How long after the last "
                               f"motion in {room} should {it} be switched off by {itself}?", _off_steps())
    if role == "change":
        return System1Question(qid, "choice", f"{_first_up(name)} {are} on. Considering what just happened, what "
                               f"should happen to {them} now?", {
                                   "keep": f"Leave {them} exactly as {it} {are}.",
                                   "adjust": f"Keep {them} on at a different level.",
                                   "turn_off": f"Switch {them} off now.",
                               } if adjustable(dev) else {
                                   "keep": f"Leave {them} on.", "turn_off": f"Switch {them} off now."})
    if role == "cover":
        return System1Question(qid, "choice", f"{name} is {dev.state}. Considering what just happened, "
                               "what should happen to it now?", {
                                   "keep": "Leave it as it is.", "open": "Open it fully.",
                                   **({"half": "Set it half open."}
                                      if supports(dev.attributes, _COVER_POSITION) else {}),
                                   "close": "Close it fully."})
    if role == "climate" and dev.state == "off":
        return System1Question(qid, "choice", f"{name} is off. Considering what just happened, what should "
                               "happen to it now?", {"keep": "Leave it off.",
                                                     **{m: HVAC_TEXT[m] for m in _hvac_modes(dev)}})
    if role == "climate":
        return System1Question(qid, "choice", f"{name} is set to {dev.attributes.get('temperature')}{unit}. "
                               "Considering what just happened, what should happen to it now?", {
                                   "keep": "Leave the target temperature as it is.",
                                   **({"change": "Set a different target temperature."}
                                      if dev.attributes.get("temperature") is not None else {}),
                                   **({"off": "Switch it off."}
                                      if "off" in (dev.attributes.get("hvac_modes") or ()) else {})})
    return System1Question(qid, "score", f"Suppose the target temperature of {name} is changed now. What "
                           "should it be?", [f"{_from_c(t, unit):g}{unit}" for t in SETPOINTS_C])


def _first_up(text: str) -> str:
    return text[:1].upper() + text[1:]


def _from_c(t: float, unit: str) -> float:
    return round(t * 9 / 5 + 32, 1) if "F" in unit.upper() else t


def walk(tree: Tree, devices: dict[str, Device], answers: dict[str, System1Answer], *,
         min_confidence: float, temp_unit: str = "°C") -> dict[str, DevicePlan]:
    """Follow the answers from the root of each device's tree to the leaf that was reached."""
    plans: dict[str, DevicePlan] = {}
    for eid, roles in tree.nodes.items():
        plans[eid] = _walk_device(devices[eid], {r: answers.get(q) for r, q in roles.items()},
                                  min_confidence, temp_unit)
    return plans


def _yes(plan: DevicePlan, text: str, key: str, ans: System1Answer | None, depth: int, bar: float) -> bool:
    if ans is None:
        plan.trace.append(Step(text, depth, "no answer"))
        return False
    p = ans.probs.get("true", 0.0)
    yes = p >= bar
    label = "yes" if yes else "no" if p < 0.5 else "not sure enough"
    plan.trace.append(Step(text, depth, label, max(p, 1 - p), {"yes": round(p, 3), "no": round(1 - p, 3)}))
    plan.answers[key] = round(p, 3)
    return yes


def _pick(plan: DevicePlan, text: str, ans: System1Answer | None, bar: float) -> str:
    if ans is None or not ans.choice:
        plan.trace.append(Step(text, 0, "no answer"))
        return "keep"
    # the probability itself: what servers call "confidence" is scaled differently by each of them
    conf = ans.probs.get(ans.choice) or ans.confidence or 0.0
    choice = ans.choice if ans.choice == "keep" or conf >= bar else "keep"
    out = choice if choice == ans.choice else f"keep (not sure enough about {ans.choice})"
    plan.trace.append(Step(text, 0, out, conf, {k: round(v, 3) for k, v in ans.probs.items()}))
    plan.answers["choice"] = {ans.choice: round(conf, 3)}
    return choice


def _walk_device(dev: Device, a: dict[str, System1Answer | None], bar: float, unit: str) -> DevicePlan:
    plan = DevicePlan(dev.entity_id)
    eid, domain = dev.entity_id, dev.domain

    if "on" in a or "change" in a:
        if "on" in a:
            if not _yes(plan, f"Switch on {dev.name}?", "on", a["on"], 0, bar):
                return plan
        else:
            choice = _pick(plan, f"Change {dev.name}?", a["change"], bar)
            if choice == "turn_off":
                plan.action = ResolvedAction(f"{domain}.turn_off", eid, {})
            if choice != "adjust":
                return plan
        data: dict[str, Any] = {}
        level = interpolate(a.get("level"), PERCENT_STEPS)
        if level is not None:
            pct = int(round(level))
            data["brightness_pct" if domain == "light" else "percentage"] = pct
            plan.trace.append(Step("How bright?" if domain == "light" else "How fast?", 1, f"{pct}%",
                                   a["level"].confidence))
            plan.answers["level_pct"] = pct
        elif "change" in a:
            return plan  # "adjust" without knowing to what
        plan.action = ResolvedAction(f"{domain}.turn_on", eid, data)
    elif "cover" in a:
        choice = _pick(plan, f"Move {dev.name}?", a["cover"], bar)
        if choice == "half":
            plan.action = ResolvedAction("cover.set_cover_position", eid, {"position": 50})
        elif choice != "keep":
            plan.action = ResolvedAction(f"cover.{choice}_cover", eid, {})
        return plan
    elif "climate" in a:
        choice = _pick(plan, f"Change {dev.name}?", a["climate"], bar)
        if choice == "off" or choice in HVAC_TEXT:
            plan.action = ResolvedAction("climate.set_hvac_mode", eid, {"hvac_mode": choice})
        elif choice == "change":
            temp = interpolate(a.get("setpoint"), SETPOINTS_C)
            if temp is not None:
                temp = float(round(_from_c(temp, unit)))
                plan.trace.append(Step("To what temperature?", 1, f"{temp:g}{unit}", a["setpoint"].confidence))
                plan.answers["temperature"] = temp
                plan.action = ResolvedAction("climate.set_temperature", eid, {"temperature": temp})
        return plan

    if "off_after" in a:
        depth = 1 if plan.action else 0
        stay, minutes = _off_after(a["off_after"])
        if minutes is None and not stay:
            plan.trace.append(Step(OFF_AFTER_TEXT, depth, "no answer"))
            return plan
        plan.auto_off = not stay
        conf = a["off_after"].confidence
        if stay:
            plan.trace.append(Step(OFF_AFTER_TEXT, depth, "it stays on", conf))
        else:
            plan.off_after_s = float(round(minutes * 60))
            plan.trace.append(Step(OFF_AFTER_TEXT, depth, fmt_duration(plan.off_after_s), conf))
        plan.answers["off_after_s"] = plan.off_after_s
    return plan


def _off_after(ans: System1Answer | None) -> tuple[bool, float | None]:
    """(stays on, else minutes until off). "Stay on" is the ladder's last step, not a very long
    time, so it is taken out before the delay is read from the others."""
    if ans is None:
        return False, None
    n = len(OFF_AFTER_MIN)
    probs = {int(k): p for k, p in ans.probs.items() if k.isdigit()}
    total = sum(probs.values())
    if total:
        if probs.get(n, 0.0) / total >= 0.5:
            return True, None
        delays = {str(k): p for k, p in probs.items() if k < n}
        return False, interpolate(System1Answer(ans.id, "score", probs=delays), OFF_AFTER_MIN, geometric=True)
    if ans.score is not None and ans.score >= n - 0.5:
        return True, None
    return False, interpolate(ans, OFF_AFTER_MIN, geometric=True)


def fmt_duration(seconds: float) -> str:
    if seconds < 90:
        return f"{seconds:.0f} s"
    return f"{seconds / 60:.0f} min" if seconds >= 600 else f"{seconds / 60:.1f} min".replace(".0 ", " ")


def describe_action(action: ResolvedAction | None) -> str:
    if action is None:
        return "left as it was"
    verb = action.service.split(".", 1)[1]
    d = action.data
    if verb == "turn_on":
        level = d.get("brightness_pct", d.get("percentage"))
        return "switched on" + (f" at {level}%" if level is not None else "")
    if verb == "set_temperature":
        return f"set to {d.get('temperature'):g}°"
    if verb == "set_hvac_mode":
        return "switched off" if d.get("hvac_mode") == "off" else f"switched on ({d.get('hvac_mode')})"
    if verb == "set_cover_position":
        return f"set to {d.get('position')}% open"
    return {"turn_off": "switched off", "open_cover": "opened", "close_cover": "closed",
            "media_pause": "paused"}.get(verb, verb)


# --------------------------------------------------------------------- the second decision

AUTOMATE_QUESTION = System1Question(
    "automate", "noul",
    "Should the decision that was just made now become a permanent Home Assistant automation, so that "
    "it no longer has to be decided each time?",
    {"true": "The same thing has been decided for the same event repeatedly and on several days, the "
             "people here kept it, and the times, light levels, brightness and switch-off delay are "
             "regular enough to write down as fixed rules.",
     "false": "There are too few examples so far, the results differ in ways fixed rules would get "
              "wrong, people keep undoing it, or an existing automation already does this."})

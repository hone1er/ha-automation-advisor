"""Live control by a decision model: something happens in a room -> the model decides -> the engine acts.

    sensor change ─► event ─► one request for the room (tree.py: on? how bright? off
    later? how long after the last motion?) ─► Engine.run_external (safety, holds, shadow,
    anti-flap) ─► history ─► second decision: "should this be an automation?" (handoff.py)

No rule here says when a light goes on, how bright, or for how long: those are the model's answers.
What is fixed is which sensor changes are worth asking about, and the engine's safety guards.

What the model decided and what people did about it is kept per room (archive.live_decisions) and
sent along with the next question, which is how it adapts to the people who live here.
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
import json
import logging
import re
import time
from typing import TYPE_CHECKING, Any
import uuid

from homeassistant.components import persistent_notification
from homeassistant.core import callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later

from .. import safety
from ..const import DOMAIN, SIGNAL_REALTIME
from ..security import escape_markdown, sanitize_prompt_text
from . import tree as T
from .context import HUMIDITY_CLASS, ILLUMINANCE_CLASS, PRESENCE_CLASSES, TEMPERATURE_CLASS, lamp_groups
from .contract import (
    HOME_MODE_ENTITY,
    HOME_MODES,
    DecisionOutcome,
    DecisionRecord,
    Observation,
    ResolvedAction,
    Step,
)
from .engine import external_root
from .handoff import Handoff
from .deciders import DecisionClient, DecisionsError

if TYPE_CHECKING:
    from .controller import RealtimeController

_LOGGER = logging.getLogger(__name__)

DOMAINS = ("light", "fan", "cover", "climate", "media_player", "switch")
AUTO_OFF_DOMAINS = ("light", "fan", "media_player", "switch")
OPENING_CLASSES = frozenset({"door", "window", "opening", "garage_door"})
UNKNOWN = (None, "unknown", "unavailable")
DEFAULT_MIN_CONFIDENCE = 0.6  # how sure the model must be before something is changed
REUSE_S = 1800.0  # what was answered about a device holds this long while the situation is the same
SENSOR_AGAIN_S = 600.0  # one brightness, temperature or humidity sensor is an event at most this often
WALK_IN_AGAIN_S = 1.0
WALK_IN_RETRY_S = 15.0  # someone is standing in the dark: a missed answer is asked for again this long
KEEP_RECHECK_S = 3600.0  # "leave it on" in an empty room is asked again after this
DELAY_REUSE_S = 3600.0  # the switch-off delay chosen when it went on is not asked again within this
CHECK_S = 8.0  # a device that has not done what it was told by then is told once more
UNRESPONSIVE_OFF_S = 300.0  # and a switch-off that still failed is tried again after this
RETRY_S = (60.0, 120.0, 300.0, 900.0)
OWN_LIGHT_LUX_S = 120.0  # light-level changes this soon after a lamp changed are the lamp's
HISTORY_LINES = 15
HISTORY_DAYS = 14
OUTAGE_NOTIFY_S = 300.0
NOTIFICATION_ID = "automation_advisor_decider_offline"

REACTIONS = {
    "kept": "people kept it",
    "undone": "a person undid it right away",
    "back_on": "a person switched it back on soon after",
    "came_back": "someone came back before it was fully off",
    "no_response": "but the device did not respond",
    "wrong": "marked as WRONG by the people who live here",
}
_OUTCOME_REACTION = {"confirmed": "kept", "overridden": "undone", "reon": "back_on"}


@dataclass(frozen=True, slots=True)
class Event:
    kind: str  # presence | vacant | opening | light_level | climate | media | house
    text: str
    ts: float
    sensor: str | None = None


@dataclass(slots=True)
class PendingOff:
    area: str
    due: float
    after_s: float
    row: dict[str, Any] | None = None
    trace: list[Step] = field(default_factory=list)


class Brain:
    def __init__(self, rt: RealtimeController, client: DecisionClient, cfg: dict[str, Any]) -> None:
        self.rt = rt
        self.hass = rt.hass
        self.client = client
        self._after: dict[str, tuple[float, float]] = {}  # device -> (switch-off delay, when decided)
        self.notes: str | None = None
        self.configure(cfg)
        self.handoff = Handoff(self)
        self._by_area: dict[str, list[str]] = {}
        self.automated: dict[str, str] = {}  # device -> area: an enabled automation controls it
        self.paused: dict[str, str] = {}  # device -> area: somebody said to leave it alone
        self._area_names: dict[str, str] = {}
        self._seen_from: dict[str, str] = {}  # room -> other room whose lamps its sensors are for
        self._running: dict[str, tuple[asyncio.Task, Event]] = {}
        self._queued: dict[str, Event] = {}
        self._version: dict[str, int] = {}  # area -> bumped when people disagree: forget the memo
        self._checks: dict[str, Any] = {}  # device -> cancel the "did it respond?" timer
        self._due: dict[str, PendingOff] = {}
        self._settled: dict[str, float] = {}  # device -> don't ask about switching it off until
        self._retry: dict[str, tuple[int, float]] = {}  # area -> (attempts, next try)
        self._refs: dict[str, float] = {}  # slow sensor -> value at the last event
        self._ref_ts: dict[str, float] = {}  # and when that was
        self._told_on: dict[str, float] = {}  # device -> when it was told to go on
        self._reused = 0  # events that needed no question
        self._lamp_ts: dict[str, float] = {}  # area -> when a lamp last changed
        self._rows: dict[str, deque[dict]] = {}  # area -> recent history
        self._last_row: dict[str, dict] = {}  # device -> latest decision that did something
        self._dirty: dict[str, dict] = {}
        self._timer = None
        self._again_timers: dict[str, Any] = {}
        self._told: dict[str, str] = {}  # area -> the outage that is already in the log
        self._down_since: float | None = None
        self._notified = False
        self._stopped = False

    def configure(self, cfg: dict[str, Any]) -> None:
        self.min_confidence = float(cfg.get("min_confidence") or DEFAULT_MIN_CONFIDENCE)
        self.fallback_local = bool(cfg.get("fallback_local"))
        if self.notes == (notes := str(cfg.get("notes") or "")):
            return  # the answers so far still hold
        self.notes = notes
        # situation of one device -> (when answered, light level, answer per question)
        self._memo: dict[str, tuple[float, int | None, dict[str, Any]]] = {}
        self._stale_delays()

    # ------------------------------------------------------------------- lifecycle

    @property
    def _fallback_reason(self) -> str:
        return f"{self.client.name} is unreachable: the local model decided"

    @property
    def active(self) -> bool:
        engine = self.rt.engine
        return not self._stopped and engine is not None and engine.settings.enabled

    async def async_start(self) -> None:
        self.refresh()
        rows = await self.hass.async_add_executor_job(
            self.rt.manager.archive.live_decisions, time.time() - HISTORY_DAYS * 86400)
        for row in rows:
            self._remember(row)

    async def async_stop(self) -> None:
        self._stopped = True
        self.pause()
        self.handoff.cancel()
        persistent_notification.async_dismiss(self.hass, NOTIFICATION_ID)
        await self.async_flush()

    def plans(self) -> tuple[dict[str, PendingOff], dict[str, tuple[float, float]]]:
        """The switch-offs still to come, for the model that takes over."""
        return dict(self._due), dict(self._after)

    @callback
    def adopt(self, plans: tuple[dict[str, PendingOff], dict[str, tuple[float, float]]]) -> None:
        targets = self.rt.engine.external_targets
        self._due.update({e: p for e, p in plans[0].items() if e in targets})
        self._after.update(plans[1])
        self._arm()

    @callback
    def pause(self) -> None:
        """Control was switched off: drop everything that is still going to happen."""
        for task, _ in list(self._running.values()):
            task.cancel()
        self._running.clear()
        self._queued.clear()
        self._due.clear()
        self._settled.clear()
        self._retry.clear()
        for cancel in self._again_timers.values():
            cancel()
        self._again_timers.clear()
        for cancel in self._checks.values():
            cancel()
        self._checks.clear()
        self._arm()

    @callback
    def refresh(self) -> None:
        """Which devices the model decides about: everything controllable that has a room, except what
        is excluded, unsafe, left to an automation, or only a group of devices that are there themselves."""
        s = self.rt.engine.settings
        repeats, self._seen_from = lamp_groups(self.rt.catalog.get("entities") or {})
        by_area: dict[str, list[str]] = {}
        self.automated, self.paused = {}, {}
        for eid, info in sorted((self.rt.catalog.get("entities") or {}).items()):
            area, domain = info.get("area_id"), eid.split(".", 1)[0]
            if (not area or domain not in DOMAINS or eid in s.excluded or eid in repeats
                    or info.get("shown_as")  # decided about as what it is shown as; that may be a lock
                    or safety.is_gated(eid, info.get("device_class"), info.get("name"))
                    or domain == "switch" and (info.get("category")  # a device's settings, not a plug
                                               or info.get("platform") == DOMAIN  # our own switches
                                               or safety.is_protected(eid, info.get("name")))):
                continue
            if eid in s.blocked:
                self.automated[eid] = area
            elif s.device_modes.get(eid) == "paused":
                self.paused[eid] = area
            else:
                by_area.setdefault(area, []).append(eid)
        self._by_area = by_area
        self._area_names = {a["id"]: a.get("name") or a["id"] for a in self.rt.catalog.get("areas") or []}
        self.rt.engine.external_targets = frozenset(e for ids in by_area.values() for e in ids)
        for eid in [e for e in self._due if e not in self.rt.engine.external_targets]:
            del self._due[eid]
        self._arm()

    def area_name(self, area: str) -> str:
        return self._area_names.get(area, area)

    def sensor_rooms(self, area: str) -> set[str]:
        """The rooms whose motion and presence sensors count for this one."""
        return {area, *(a for a, target in self._seen_from.items() if target == area)}

    def devices(self) -> dict[str, str]:
        """Device -> area, including the ones that are left alone."""
        return {**{e: a for a, ids in self._by_area.items() for e in ids}, **self.automated, **self.paused}

    # ------------------------------------------------------------------- events

    @callback
    def on_state(self, obs: Observation) -> None:
        """Called after the engine and the live context have seen the same state change."""
        if not self.active or obs.old_state == obs.state and not obs.entity_id.startswith("sensor."):
            return
        eid, now = obs.entity_id, obs.ts
        domain = eid.split(".", 1)[0]
        info = (self.rt.catalog.get("entities") or {}).get(eid) or {}
        area = info.get("area_id")
        dc = info.get("device_class") or obs.attributes.get("device_class")
        name = sanitize_prompt_text(self._name(eid), 80)
        known = obs.state not in UNKNOWN and obs.old_state not in UNKNOWN

        if eid == "sun.sun" and known:
            self._house("The sun just rose." if obs.state == "above_horizon" else "The sun just set.", now)
        elif eid == HOME_MODE_ENTITY and known:
            self._house(f"The home mode was just changed from {obs.old_state} to {obs.state}.", now)
        elif domain == "person" and known and "home" in (obs.state, obs.old_state):
            count = self._feature("home.people_home")
            if obs.state == "home" and count == 1:
                self._house("The first person just came home; nobody was home before.", now)
            elif obs.state != "home" and count == 0:
                self._house("The last person just left; nobody is home now.", now)
        elif domain == "binary_sensor" and dc in PRESENCE_CLASSES:
            for room in (area, self._seen_from.get(area)):
                if room in self._by_area:
                    self._presence(room, eid, name, obs, known)
        elif area is None or area not in self._by_area:
            return
        elif domain == "binary_sensor" and dc in OPENING_CLASSES:
            if known and obs.state == "on":
                self.submit(area, Event("opening", f'"{name}" was just opened.', now, eid))
        elif domain == "sensor":
            self._slow_sensor(area, eid, name, dc, obs)
        elif domain in DOMAINS:
            if domain == "light":
                self._lamp_ts[area] = now
            self._due.pop(eid, None)
            self._settled.pop(eid, None)
            self._told_on.pop(eid, None)  # it reported back
            if obs.state == "off":
                self._after.pop(eid, None)
            self._arm()
            if domain == "media_player" and known and "playing" in (obs.state, obs.old_state):
                what = "started" if obs.state == "playing" else "stopped"
                self.submit(area, Event("media", f'"{name}" just {what} playing.', now, eid))

    @callback
    def _presence(self, area: str, eid: str, name: str, obs: Observation, known: bool) -> None:
        if obs.state == "on":
            for dev in self._by_area[area]:
                self._due.pop(dev, None)
                self._settled.pop(dev, None)
            self._retry.pop(area, None)
            self._arm()
            if known:
                if (again := self._again_timers.pop(area, None)) is not None:
                    again()  # this event asks anew
                self.submit(area, Event("presence", f'"{name}" just detected someone.', obs.ts, eid))
        elif obs.old_state == "on" and self._feature(f"area_occupied:{area}") == 0.0:
            self.submit(area, Event("vacant", "The last motion or presence just ended; the room is empty "
                                    "now.", obs.ts, eid))

    @callback
    def _slow_sensor(self, area: str, eid: str, name: str, dc: str | None, obs: Observation) -> None:
        try:
            value = float(obs.state or "")
        except ValueError:
            return
        ref = self._refs.setdefault(eid, value)
        rested = obs.ts - self._ref_ts.get(eid, 0.0) >= SENSOR_AGAIN_S
        if dc == ILLUMINANCE_CLASS:
            if value > ref:
                self._refs[eid] = value
            elif value < ref / 2 and ref - value >= 5 and rested:
                self._refs[eid] = value
                if (obs.ts - self._lamp_ts.get(area, 0.0) > OWN_LIGHT_LUX_S
                        and self._feature(f"area_occupied:{area}") == 1.0):
                    self._ref_ts[eid] = obs.ts
                    self.submit(area, Event("light_level", f"It got darker: {ref:.0f} to {value:.0f} lx.",
                                            obs.ts, eid))
        elif dc in (TEMPERATURE_CLASS, HUMIDITY_CLASS):
            step = 5.0 if dc == HUMIDITY_CLASS else 1.0
            if abs(value - ref) >= step and rested and any(e.startswith(("fan.", "climate.", "cover."))
                                                for e in self._by_area[area]):
                self._refs[eid], self._ref_ts[eid] = value, obs.ts
                unit = sanitize_prompt_text(str(obs.attributes.get("unit_of_measurement") or ""), 8)
                self.submit(area, Event("climate", f'"{name}" changed from {ref:g} to {value:g} {unit}.',
                                        obs.ts, eid))

    @callback
    def _house(self, text: str, ts: float) -> None:
        self._stale_delays()
        for area in self._by_area:
            self.submit(area, Event("house", text, ts))

    @callback
    def on_intents_changed(self) -> None:
        self._house("The active intents were just changed by a person.", time.time())

    @callback
    def submit(self, area: str, event: Event) -> None:
        """One decision at a time per room; someone walking in goes ahead of anything slower."""
        if not self.active or area not in self._by_area:
            return
        running = self._running.get(area)
        if running is not None and not running[0].done():
            if event.kind != "presence" or running[1].kind == "presence":
                self._queued[area] = event  # only the latest one still matters
                return
            running[0].cancel()
        task = self.hass.async_create_background_task(
            self._run(area, event), f"automation_advisor decide {area}", eager_start=False)
        self._running[area] = (task, event)

    async def _run(self, area: str, event: Event) -> None:
        try:
            await self._decide(area, event)
        except Exception:
            _LOGGER.exception("Deciding about %s failed", area)
        finally:
            current = self._running.get(area)
            if current is not None and current[1] is event:
                del self._running[area]
                if (queued := self._queued.pop(area, None)) is not None:
                    self.submit(area, queued)

    # ------------------------------------------------------------------- deciding

    async def _decide(self, area: str, event: Event) -> None:
        engine, ctx = self.rt.engine, self.rt.context
        now = time.time()
        if engine.settings.room_modes.get(area) == "paused" or self._intent(f"pause:{area}"):
            return
        vacant, walked_in = event.kind == "vacant", event.kind == "presence"
        devices: dict[str, T.Device] = {}
        for eid in self._by_area.get(area, ()):
            state = ctx.state(eid)
            if state in UNKNOWN or (not vacant and engine.held_until(eid)):
                continue  # not reachable, or a person just set it
            if vacant and (eid in self._due or self._intent(f"keep_on:{area}")):
                continue
            if walked_in and now - self._told_on.get(eid, 0.0) < CHECK_S:
                continue  # the next sensor on the way in: it is being switched on already
            devices[eid] = T.Device(eid, self._name(eid), eid.split(".", 1)[0], state, ctx.attributes(eid))
        if vacant:
            known = {eid: T.DevicePlan(eid, auto_off=True, off_after_s=after[0], trace=[Step(
                        "How long after the last motion does it go off?", 0, T.fmt_duration(after[0]))])
                     for eid in devices if (after := self._delay(area, eid)) and now - after[1] < DELAY_REUSE_S
                     and devices[eid].is_on}
            if known:
                _, facts = self._describe(area, event, devices, now)
                self._plan_offs(area, event, known, facts, " (decided when it went on)")
                self._arm()
                self.rt.async_brain_acted()
                devices = {eid: d for eid, d in devices.items() if eid not in known}
        occupied = self._feature(f"area_occupied:{area}")
        tree = T.build(list(devices.values()), self.area_name(area), vacant_event=vacant,
                       occupied_event=walked_in, has_presence=occupied is not None,
                       temp_unit=engine.settings.temp_unit, own_delay=[e for e in devices if self._in_notes(e)])
        if not tree.nodes:
            return
        state, facts = self._describe(area, event, devices, now)
        # Only what is not known yet is asked. Which sensor saw someone makes no difference, so walking
        # past three of them is one question, not three.
        lux = None if self._lit(area) else facts.get("lux")  # a lamp's own light says nothing
        keys = {eid: self._memo_key(area, event, facts, devices[eid], roles) for eid, roles in tree.nodes.items()}
        answers: dict[str, Any] = {}
        reused: set[str] = set()
        for eid, roles in tree.nodes.items():
            hit = self._memo.get(keys[eid])
            if hit is not None and now - hit[0] < REUSE_S and (self._lit(area) or _same_light(hit[1], lux)):
                reused.add(eid)
                answers.update({q: hit[2][r] for r, q in roles.items()})
        if len(reused) == len(tree.nodes):
            self._reused += 1
        else:
            asked = {eid: roles for eid, roles in tree.nodes.items() if eid not in reused}
            ids = {q for roles in asked.values() for q in roles.values()}
            try:
                new = await self.client.ask(state, [q for q in tree.questions if q.id in ids])
            except DecisionsError as err:
                self._failed(area, event, list(asked), err)
                return
            self._recovered()
            answers.update(new)
            self._memo = {k: v for k, v in self._memo.items() if now - v[0] < REUSE_S}
            for eid, roles in asked.items():
                got = {r: new[q] for r, q in roles.items() if q in new}
                if len(got) == len(roles):
                    self._memo[keys[eid]] = (now, lux, got)
        if not self.active:
            return
        occupied = self._feature(f"area_occupied:{area}")
        if (walked_in and occupied == 0.0) or (vacant and occupied == 1.0):
            return  # the moment has passed; the opposite event has its own decision
        self._retry.pop(area, None)
        plans = T.walk(tree, devices, answers, min_confidence=self.min_confidence,
                       temp_unit=engine.settings.temp_unit)
        if vacant:
            self._plan_offs(area, event, plans, facts)
        else:
            self._act(area, event, plans, devices, facts, reused)
        self._arm()
        self.rt.async_brain_acted()

    def _act(self, area: str, event: Event, plans: dict[str, T.DevicePlan], devices: dict[str, T.Device],
             facts: dict, reused: set[str]) -> None:
        engine = self.rt.engine
        idle: list[Step] = []
        recs: list[DecisionRecord | None] = []
        done: list[tuple[dict, DecisionRecord]] = []
        for eid, plan in plans.items():
            rec = None
            if plan.action is not None:
                adjust = devices[eid].is_on and plan.action.service.endswith(".turn_on")
                rec = engine.run_external(plan.action, obs_ts=event.ts, trigger=event.sensor or event.kind,
                                          trace=plan.trace, adjust=adjust,
                                          reason="same situation as minutes ago: answer reused" if eid in reused else "")
                recs.append(rec)
                if rec is not None and rec.status == "acted" and plan.action.service.endswith(".turn_on"):
                    self._told_on[eid] = time.time()
                if rec is not None and rec.status in ("acted", "shadow"):
                    self._after.pop(eid, None)
                    if plan.off_after_s is not None:
                        self._after[eid] = (plan.off_after_s, time.time())
                    elif plan.auto_off is False:  # stays on, and so do the lamps that go with it
                        for other in self._goes_off_with(area, eid):
                            self._after.pop(other, None)
            elif eid in reused:
                continue  # already in the history
            else:
                idle += plan.trace
            row = self._add_row(area, eid, "decision", event.kind, facts, {
                "action": plan.action.service if plan.action else None,
                "data": plan.action.data if plan.action else {}, "off_after_s": plan.off_after_s,
                "stay_on": plan.auto_off is False, "answers": plan.answers,
                "status": rec.status if rec else "none"})
            if rec is not None and rec.status == "acted":
                self._last_row[eid] = row
                done.append((row, rec))
                self._check_later(area, rec.actions[0], row)
        if any(r is not None and r.status == "skipped:rate" for r in recs):
            # waved at the sensor right after it went off: do it as soon as the engine allows
            self._again(area, event, engine.settings.min_interval_s + 0.5)
        if idle and not done:
            engine.note(DecisionRecord(ts=time.time(), root=external_root(area), target=None, status="abstained",
                                       trace=idle, trigger=event.sensor or event.kind,
                                       reason="nothing to change"))
        if done:
            self.handoff.consider(area, event, [r for r, _ in done], [rec for _, rec in done])

    @callback
    def _again(self, area: str, event: Event, delay_s: float) -> None:
        if (old := self._again_timers.pop(area, None)) is not None:
            old()

        @callback
        def retry(_now: Any) -> None:
            self._again_timers.pop(area, None)
            self.submit(area, event)

        self._again_timers[area] = async_call_later(self.hass, delay_s, retry)

    def _plan_offs(self, area: str, event: Event, plans: dict[str, T.DevicePlan], facts: dict,
                   why: str = "") -> None:
        told: dict[str, list[str]] = {}  # the same thing about several devices is one line in the panel
        for eid, plan in plans.items():
            if plan.auto_off is None:
                self._off_without_answer(area, eid)
                continue
            row = self._add_row(area, eid, "decision", "vacant", facts, {
                "action": None, "off_after_s": plan.off_after_s, "stay_on": plan.auto_off is False,
                "answers": plan.answers, "status": "planned"})
            if not plan.auto_off:
                self._settled[eid] = time.time() + KEEP_RECHECK_S
                reason = "stays on while the room is empty"
            else:
                if not why:  # a fresh answer: holds for the next times the room empties, too
                    self._after[eid] = (plan.off_after_s or 0.0, time.time())
                self._schedule_off(area, eid, plan.off_after_s or 0.0, row, plan.trace)
                left = max(0.0, self._due[eid].due - time.time())
                reason = f"off in {T.fmt_duration(left)} if nobody comes back{why}"
            told.setdefault(reason, []).append(eid)
        for reason, eids in told.items():
            one = eids[0] if len(eids) == 1 else None
            self.rt.engine.note(DecisionRecord(
                ts=time.time(), root=external_root(one or area), target=one, status="planned",
                trace=plans[eids[0]].trace, trigger=event.sensor or "vacant",
                reason=reason if one else f"{', '.join(self._name(e) for e in eids)}: {reason}"))

    def wishes(self, area: str) -> str | None:
        """What people wrote that matters for this room: every line, except those that are only about
        other rooms. Told "the basement is always dark, 100% at any time", the model lit a hallway at
        3 am as well."""
        rooms = {*self._by_area, *self._seen_from}
        own = self.sensor_rooms(area)

        def about(line: str) -> set[str]:
            return set() if _EVERY_ROOM.search(line) else {a for a in rooms if _mentions(line, self.area_name(a))}

        lines = [line for line in (self.notes or "").splitlines()
                 if line.strip() and (not (named := about(line)) or named & own)]
        return "\n".join(lines) or None

    def _in_notes(self, eid: str) -> bool:
        """The people here wrote something about this very device."""
        return _mentions(self.notes or "", self._name(eid))

    def _goes_off_with(self, area: str, eid: str) -> list[str]:
        """The devices that share one switch-off time with this one, itself included."""
        ctx = self.rt.context
        lamps = [e for e in self._by_area.get(area, ()) if not self._in_notes(e) and T.goes_off_with_room(
            T.Device(e, "", e.split(".", 1)[0], ctx.state(e) or "off", ctx.attributes(e)))]
        return lamps if eid in lamps else [eid]

    def _delay(self, area: str, eid: str) -> tuple[float, float] | None:
        """(switch-off delay, when it was decided): the latest one for any of the lamps that go off
        together."""
        return max((self._after[e] for e in self._goes_off_with(area, eid) if e in self._after),
                   key=lambda a: a[1], default=None)

    def _schedule_off(self, area: str, eid: str, after_s: float, row: dict | None = None,
                      trace: list[Step] | None = None) -> None:
        """Count from the last motion, or from when it was switched on if that was later."""
        now = time.time()
        vacant_s = self._feature(f"area_vacant_s:{area}") or 0.0
        on_s = self._feature(f"since_on:{eid}")
        since = min(vacant_s, on_s) if on_s is not None else vacant_s
        self._due[eid] = PendingOff(area, max(now, now - since + after_s), after_s, row, list(trace or []))

    def _off_without_answer(self, area: str, eid: str) -> bool:
        """No answer for an empty room: use the delay the model gave when it switched the device on."""
        after = self._delay(area, eid)
        if after is None:
            attempts = self._retry.get(area, (0, 0.0))[0]
            self._retry[area] = (attempts + 1, time.time() + RETRY_S[min(attempts, len(RETRY_S) - 1)])
            return False
        self._schedule_off(area, eid, after[0])
        return True

    @callback
    def _fire_due(self, now: float) -> None:
        engine, ctx = self.rt.engine, self.rt.context
        for eid, off in [(e, o) for e, o in self._due.items() if o.due <= now]:
            del self._due[eid]
            dev = T.Device(eid, "", eid.split(".", 1)[0], ctx.state(eid) or "off", ctx.attributes(eid))
            if (self._feature(f"area_occupied:{off.area}") == 1.0 or self._intent(f"keep_on:{off.area}")
                    or not dev.is_on or (action := T.off_action(dev)) is None):
                continue
            rec = engine.run_external(action, obs_ts=now, trigger="vacant", trace=off.trace, soft_area=off.area,
                                      reason=f"nobody back {T.fmt_duration(off.after_s)} after the last motion")
            status = rec.status if rec else "none"
            wait = {"skipped:hold": (engine.held_until(eid) or now) - now + 1.0, "skipped:rate": 6.0,
                    "skipped:error": 30.0}.get(status)
            if wait is not None:
                self._due[eid] = PendingOff(off.area, now + wait, off.after_s, off.row, off.trace)
                continue
            self._settled[eid] = now + KEEP_RECHECK_S
            if status == "acted":
                self._check_later(off.area, rec.actions[0], off.row)
            if off.row is not None and status in ("acted", "shadow"):
                off.row.update(action=action.service, status=status)
                self._dirty[off.row["uid"]] = off.row
                if status == "acted":
                    self._last_row[eid] = off.row

    @callback
    def tick(self, now: float) -> None:
        """Every 30 s: overdue switch-offs, and things that are on in an empty room without a plan
        (switched on by hand or from afar, or Home Assistant restarted)."""
        if not self.active:
            return
        self._fire_due(now)
        self._arm()
        for area, ids in self._by_area.items():
            if area in self._running or self._feature(f"area_occupied:{area}") != 0.0:
                continue
            if self.fallback_local and not self.client.available:
                self.rt.engine.evaluate_local(ids, "tick", self._fallback_reason)
                continue
            if self._retry.get(area, (0, 0.0))[1] > now:
                continue
            open_ids = [e for e in ids if e.split(".", 1)[0] in AUTO_OFF_DOMAINS and e not in self._due
                        and self._settled.get(e, 0.0) <= now
                        and (st := self.rt.context.state(e)) not in UNKNOWN and T.Device(e, "", "", st).is_on]
            if open_ids:
                minutes = (self._feature(f"area_vacant_s:{area}") or 0.0) / 60
                self.submit(area, Event("vacant", f"The room has been empty for {minutes:.0f} minutes and "
                                        "something is still on.", now))
        if self._dirty:
            self.hass.async_create_background_task(self.async_flush(), "automation_advisor decision history")

    @callback
    def _arm(self) -> None:
        if self._timer is not None:
            self._timer()
            self._timer = None
        if self._due and not self._stopped:
            due = min(o.due for o in self._due.values())
            self._timer = async_call_later(self.hass, max(0.0, due - time.time()) + 0.05, self._on_timer)

    @callback
    def _on_timer(self, *_: Any) -> None:
        self._timer = None
        if self.active:
            self._fire_due(time.time())
            self._arm()
            self.rt.async_brain_acted()

    # ------------------------------------------------------------------- did it really happen?

    @callback
    def _check_later(self, area: str, action: ResolvedAction, row: dict | None, again: bool = False) -> None:
        """Home Assistant sends a command without knowing whether the device obeyed, so look."""
        eid = action.entity_id
        if (old := self._checks.pop(eid, None)) is not None:
            old()

        @callback
        def check(_now: Any) -> None:
            self._checks.pop(eid, None)
            self._check(area, action, row, again)

        self._checks[eid] = async_call_later(self.hass, CHECK_S, check)

    @callback
    def _check(self, area: str, action: ResolvedAction, row: dict | None, again: bool) -> None:
        engine, ctx, eid = self.rt.engine, self.rt.context, action.entity_id
        if (not self.active or T.took_effect(action, ctx.state(eid), ctx.attributes(eid))
                or engine.held_until(eid)):  # done, or a person set it since
            return
        if not again and ctx.state(eid) not in UNKNOWN:
            rec = engine.run_external(action, obs_ts=time.time(), trigger="check", adjust=True,
                                      reason="the device did not respond: sent once more")
            if rec is not None and rec.status == "acted":
                self._check_later(area, action, row, again=True)
                return
        engine.note(DecisionRecord(
            ts=time.time(), root=external_root(eid), target=eid, status="skipped:error", actions=[action],
            trigger="check", reason=f"the device did not respond (it is {ctx.state(eid) or 'unknown'})"))
        if row is not None:
            row["reaction"] = "no_response"
            self._dirty[row["uid"]] = row
        if action.service.endswith(("turn_off", "media_pause")):
            self._due[eid] = PendingOff(area, time.time() + UNRESPONSIVE_OFF_S, 0.0, row)
            self._arm()
        self.rt.async_brain_acted()

    # ------------------------------------------------------------------- what the model gets to see

    def _describe(self, area: str, event: Event, devices: dict[str, T.Device], now: float
                  ) -> tuple[dict, dict]:
        """(the input for the model, the plain facts kept in the history). Names only, no entity ids,
        and never who is home, only how many."""
        local = datetime.fromtimestamp(now, self.rt.manager.source.tz)
        f = self.rt.context.features([
            "sun.elevation", "sun.is_up", "weather.cloud", "weather.temp", "home.people_home",
            f"area_occupied:{area}", f"area_vacant_s:{area}", f"area_temp:{area}", f"area_humidity:{area}",
            f"area_media:{area}", *(f"mode.{m}" for m in HOME_MODES)], now)
        lux = self._lux(area)
        weather = self.rt.context.weather_condition()
        mode = next((m for m in HOME_MODES if f.get(f"mode.{m}") == 1.0), "auto")
        occupied = f.get(f"area_occupied:{area}")
        vacant_s = f.get(f"area_vacant_s:{area}")
        sun_up = f.get("sun.is_up")
        facts = _known({
            "time": local.strftime("%H:%M"), "weekday": local.strftime("%A"),
            "sun_up": None if sun_up is None else sun_up == 1.0,
            "sun_elevation": _round(f.get("sun.elevation")), "lux": _round(lux), "weather": weather,
            "mode": mode, "people_home": _round(f.get("home.people_home")),
            "occupied": None if occupied is None else occupied == 1.0, "sensor": event.sensor})
        unit = self.rt.engine.settings.temp_unit
        room = _known({
            "name": sanitize_prompt_text(self.area_name(area), 80),
            "someone_in_it": facts.get("occupied", "unknown (no presence sensor)"),
            "minutes_since_last_motion": _round((vacant_s or 0) / 60) if occupied == 0.0 else None,
            "light_level_lux": facts.get("lux"),
            "temperature": _with(f.get(f"area_temp:{area}"), unit),
            "humidity_percent": _round(f.get(f"area_humidity:{area}")),
            "media_playing": None if (m := f.get(f"area_media:{area}")) is None else m == 1.0,
            "devices": [_known({"name": sanitize_prompt_text(d.name, 80), "kind": d.domain, "state": d.state,
                                "brightness_percent": T._pct(d.attributes) if d.is_on else None,
                                "on_for_minutes": _round((self._feature(f"since_on:{d.entity_id}") or 0) / 60)
                                if d.is_on else None}) for d in devices.values()]})
        others = {}
        for other in self._by_area:
            if other != area and (occ := self._feature(f"area_occupied:{other}")) is not None:
                others[sanitize_prompt_text(self.area_name(other), 80)] = "someone there" if occ else "empty"
        state = _known({
            "what_just_happened": event.text,
            "now": {"local_time": facts["time"], "weekday": facts["weekday"], "date": local.strftime("%d %B")},
            "sun": _known({"up": facts.get("sun_up"), "elevation_degrees": facts.get("sun_elevation")}),
            "weather": _known({"condition": weather, "cloud_percent": _round(f.get("weather.cloud")),
                               "outside_temperature": _with(f.get("weather.temp"), unit)}),
            "home": _known({"mode": mode, "people_home": facts.get("people_home"),
                            "intents": sorted(self.rt.context.intents(now)) or None}),
            "room": room, "other_rooms": others or None,
            "wishes_of_the_people_who_live_here": self.wishes(area),
            "recently_in_this_room": self.history_lines(area) or None})
        return state, facts

    def _memo_key(self, area: str, event: Event, facts: dict, dev: T.Device, roles: dict[str, str]) -> str:
        """Everything about one device that should lead to a new question. The light level is compared
        separately, and the time counts through REUSE_S."""
        return json.dumps([
            dev.entity_id, dev.state, list(roles), event.kind,
            event.text if event.kind not in ("presence", "vacant") else None,
            facts.get("sun_up"), facts.get("weather") if facts.get("lux") is None else None, facts["mode"],
            facts.get("people_home"), sorted(self.rt.context.intents(time.time())), self._version.get(area, 0)])

    def _lit(self, area: str) -> bool:
        return any(e.startswith("light.") and self.rt.context.state(e) == "on" for e in self._by_area.get(area, ()))

    def _lux(self, area: str) -> float | None:
        values = [v for eid, info in (self.rt.catalog.get("entities") or {}).items()
                  if info.get("area_id") == area and info.get("device_class") == ILLUMINANCE_CLASS
                  and (v := self._feature(f"num:{eid}")) is not None]
        return min(values) if values else None

    def _feature(self, name: str) -> float | None:
        return self.rt.context.features([name], time.time()).get(name)

    def _intent(self, key: str) -> bool:
        return key in self.rt.context.intents(time.time())

    def _name(self, eid: str) -> str:
        info = (self.rt.catalog.get("entities") or {}).get(eid) or {}
        # never the entity id: this may leave the home
        return str(info.get("name") or f"unnamed {info.get('device_class') or eid.split('.', 1)[0]}")

    # ------------------------------------------------------------------- history and feedback

    def _add_row(self, area: str, eid: str, kind: str, event: str, facts: dict, body: dict) -> dict:
        row = {"uid": uuid.uuid4().hex, "ts": time.time(), "area_id": area, "target": eid, "kind": kind,
               "event": event, "facts": facts, "reaction": None, **body}
        self._remember(row)
        self._dirty[row["uid"]] = row
        return row

    def _remember(self, row: dict) -> None:
        if row["kind"] == "person" or row.get("status") in ("acted", "shadow", "planned"):
            self._rows.setdefault(row["area_id"], deque(maxlen=40)).append(row)

    def history_lines(self, area: str, limit: int = HISTORY_LINES) -> list[str]:
        rows = [r for r in self._rows.get(area, ()) if r.get("status") != "planned"]
        return [self.describe_row(r) for r in rows[-limit:]]

    def describe_row(self, row: dict) -> str:
        facts = row.get("facts") or {}
        when = datetime.fromtimestamp(row["ts"], self.rt.manager.source.tz).strftime("%a %d %b %H:%M")
        bits = [when]
        if facts.get("sun_up") is not None:
            bits.append("sun up" if facts["sun_up"] else "sun down")
        if facts.get("lux") is not None:
            bits.append(f"{facts['lux']} lx")
        name = sanitize_prompt_text(self._name(row["target"]), 80)
        if row["kind"] == "person":
            what = f"a person set {name} to {sanitize_prompt_text(str(row.get('state')), 30)} by hand"
            return f"{', '.join(bits)}: {what}"
        action = ResolvedAction(row["action"], row["target"], row.get("data") or {}) if row.get("action") else None
        what = f"after {row['event'].replace('_', ' ')}, {name} was {T.describe_action(action)}"
        if row.get("off_after_s") is not None:
            verb = "to go off" if action is None or not action.service.endswith("turn_off") else "that was"
            what += f" ({verb} {T.fmt_duration(row['off_after_s'])} after the last motion)"
        if row.get("status") == "shadow":
            what += "; only simulated, not carried out"
        if row.get("reaction"):
            what += f"; {REACTIONS.get(row['reaction'], row['reaction'])}"
        return f"{', '.join(bits)}: {what}"

    @callback
    def on_outcome(self, outcome: DecisionOutcome) -> None:
        """How people reacted, as the engine saw it."""
        eid = outcome.target
        if outcome.outcome == "missed":
            area = ((self.rt.catalog.get("entities") or {}).get(eid) or {}).get("area_id")
            if area in self._by_area:
                now = time.time()
                _, facts = self._describe(area, Event("person", "", now), {}, now)
                self._add_row(area, eid, "person", "person", facts, {"state": outcome.person_state})
                self._disagreed(area)
        elif reaction := _OUTCOME_REACTION.get(outcome.outcome):
            self.react(eid, reaction)

    @callback
    def on_records(self, records: list[DecisionRecord]) -> None:
        for rec in records:
            if rec.trigger != "soft_off" or not rec.actions:
                continue
            if rec.actions[0].service.endswith("turn_on"):
                self.react(rec.target, "came_back")
            elif rec.status == "acted" and (area := self.devices().get(rec.target or "")):
                self._check_later(area, rec.actions[0], self._last_row.get(rec.target))

    @callback
    def react(self, eid: str | None, reaction: str) -> None:
        row = self._last_row.get(eid or "")
        if row is None or row.get("reaction") == "wrong":
            return
        row["reaction"] = reaction
        self._dirty[row["uid"]] = row
        if reaction != "kept":
            self._disagreed(row["area_id"])

    def _stale_delays(self) -> None:
        """Ask again next time; still good enough for when the model cannot be reached."""
        self._after = {e: (after_s, 0.0) for e, (after_s, _) in self._after.items()}

    def _disagreed(self, area: str) -> None:
        self._stale_delays()
        self._version[area] = self._version.get(area, 0) + 1

    async def async_flush(self) -> None:
        if self._dirty:
            rows, self._dirty = [dict(r) for r in self._dirty.values()], {}
            await self.hass.async_add_executor_job(self.rt.manager.archive.put_live_decisions, rows)

    # ------------------------------------------------------------------- outages

    @callback
    def _failed(self, area: str, event: Event, targets: list[str], err: DecisionsError) -> None:
        now = time.time()
        engine = self.rt.engine
        self._down_since = self._down_since or now
        reason = f"{self.client.name} did not decide: {err}"
        if self._told.get(area) != reason:  # once, not for every sensor while it lasts
            self._told[area] = reason
            engine.note(DecisionRecord(ts=now, root=external_root(area), target=None, status="skipped:error",
                                       trigger=event.sensor or event.kind, reason=reason))
        if event.kind == "vacant":
            for eid in targets:
                self._off_without_answer(area, eid)
            self._arm()
        elif self.fallback_local:
            engine.evaluate_local(targets, event.sensor or event.kind,
                                  self._fallback_reason)
        elif (event.kind == "presence" and err.status not in (401, 403) and self.client.available
              and now - event.ts < WALK_IN_RETRY_S):  # not while it gets a break: nobody is asked then
            self._again(area, event, WALK_IN_AGAIN_S)
        if not self._notified and (err.status in (401, 403) or now - self._down_since >= OUTAGE_NOTIFY_S):
            self._notified = True
            then = ("The local model decides until it is back." if self.fallback_local else
                    "Until it is back nothing is switched on; switch-offs that were already planned "
                    "still happen.")
            persistent_notification.async_create(
                self.hass, "Live control gets no decisions from "
                f"{escape_markdown(self.client.name)}: {escape_markdown(err)}. {then}",
                title="Jarvis: the decision model is not answering", notification_id=NOTIFICATION_ID)
        async_dispatcher_send(self.hass, SIGNAL_REALTIME)

    @callback
    def _recovered(self) -> None:
        self._down_since = None
        self._told.clear()
        if self._notified:
            self._notified = False
            persistent_notification.async_dismiss(self.hass, NOTIFICATION_ID)

    # ------------------------------------------------------------------- status

    def status(self) -> dict[str, Any]:
        return {**self.client.status(), "answers_reused": self._reused, "min_confidence": self.min_confidence, "notes": self.notes,
                "fallback_local": self.fallback_local, "down_since": self._down_since,
                "pending_off": {e: {"due": o.due, "after_s": o.after_s} for e, o in self._due.items()},
                "handoffs": self.handoff.status()}


_EVERY_ROOM = re.compile(r"\b(all|every|each|other|any)( the)?( other)? rooms?\b|\beverywhere\b|\bwhole (house|home)\b",
                         re.IGNORECASE)


def _mentions(text: str, name: str) -> bool:
    return re.search(rf"\b{re.escape(name)}\b", text, re.IGNORECASE) is not None


def _same_light(then: int | None, now: int | None) -> bool:
    """Whether two light levels are close enough for the same answer: 5 and 8 lx are, 5 and 40 are not."""
    if then is None or now is None:
        return then is now
    return abs(then - now) < 5 or max(then, now) < 2 * min(then, now)


def _known(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v is not None and v != {}}


def _round(v: float | None) -> int | None:
    return None if v is None else int(round(v))


def _with(v: float | None, unit: str) -> str | None:
    return None if v is None else f"{v:.0f}{unit}"

"""Live control by a decision model, end to end inside a test Home Assistant; only the HTTP call is faked."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import json
import time
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import area_registry as ar, entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.automation_advisor.connections import BACKUP, DECISION, DECISION_BACKUP, LLM, LOCAL
from custom_components.automation_advisor.realtime.deciders import DecisionsError
from custom_components.automation_advisor.realtime.deciders.gemini import GeminiDecisions

from .test_rt_integration import LIGHT, LUX, MOTION, _setup

KEY = "AIzaTestKey1234567890"


ON = {"action": "light.turn_on", "target": {"entity_id": LIGHT}, "data": {"brightness_pct": 50}}
OFF = {"action": "light.turn_off", "target": {"entity_id": LIGHT}}
GOOD = {"alias": "Kitchen light", "mode": "restart", "conditions": [],
        "triggers": [{"trigger": "state", "entity_id": MOTION, "to": "on", "id": "on"},
                     {"trigger": "state", "entity_id": MOTION, "to": "off", "for": {"minutes": 7}, "id": "off"}],
        "actions": [{"choose": [
            {"conditions": [{"condition": "trigger", "id": "on"},
                            {"condition": "numeric_state", "entity_id": LUX, "below": 10}], "sequence": [ON]},
            {"conditions": [{"condition": "trigger", "id": "off"}], "sequence": [OFF]}]}]}
# what a 14B model at home really wrote: valid for Home Assistant, and useless
USELESS = {"alias": "Kitchen Light Control", "mode": "restart",
           "triggers": [{"trigger": "state", "entity_id": MOTION, "to": "on"},
                        {"trigger": "state", "entity_id": MOTION, "to": "off", "for": {"minutes": 7.5}},
                        {"trigger": "time", "at": "09:21:00"}],
           "conditions": [{"condition": "state", "entity_id": LUX, "state": "below 10"}],
           "actions": [ON, OFF]}


class FakeGemini:
    """Answers by the role in the question key; records every request."""

    def __init__(self) -> None:
        self.answers = {"on": 0.9, "level": 4, "off_after": 4, "change": "keep", "automate": 0.1,
                        "cover": "keep", "climate": "keep", "setpoint": 4}
        self.requests: list[dict] = []
        self.error: Exception | None = None
        self.gate: asyncio.Event | None = None

    async def post(self, _self, url, payload, headers):
        self.requests.append(payload)
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error
        out = {}
        for key, q in payload["questions"].items():
            v = self.answers[key if key == "automate" else key.split("_", 1)[1]]
            out[key] = ({"type": "noul", "noul": v, "confidence": max(v, 1 - v)} if q["type"] == "noul" else
                        {"type": "score", "score": v, "confidence": 0.8} if q["type"] == "score" else
                        {"type": "choice", "choice": v, "probabilities": {v: 0.9}, "confidence": 0.9})
        return {"answers": out, "usage": {"total_input_tokens": 900}}

    @property
    def rooms(self) -> list[dict]:
        return [json.loads(p["input"]) for p in self.requests if "automate" not in p["questions"]]


@pytest.fixture
def gemini():
    fake = FakeGemini()

    async def post(self, *a):
        return await fake.post(self, *a)

    with patch.object(GeminiDecisions, "_post", post):
        yield fake


async def _done(hass: HomeAssistant) -> None:
    await hass.async_block_till_done(wait_background_tasks=True)


async def _start(hass: HomeAssistant, shadow: bool = False):
    entry, on, off = await _setup(hass)
    rt = entry.runtime_data.realtime
    await entry.runtime_data.connections.async_add(
        {"type": "gemini_decisions", "name": "Gemini", "api_key": KEY}, (DECISION,))
    await rt.async_set(enabled=True, shadow=shadow)
    rt.data["soft_off_s"] = 0
    await rt._apply_settings()
    await _done(hass)
    return entry, rt, on, off


def _later(rt) -> None:
    """Longer than the minimum time between two actions on one device, and than a device needs to respond."""
    rt.engine._last_action.clear()
    rt.brain._told_on.clear()


async def _motion(hass: HomeAssistant, state: str) -> None:
    hass.states.async_set(MOTION, state, {"device_class": "motion"})
    await _done(hass)


def _light(hass: HomeAssistant, state: str, call=None) -> None:
    hass.states.async_set(LIGHT, state, {"friendly_name": "Kitchen light"},
                          context=call.context if call else Context())


async def test_motion_asks_gemini_once_and_does_what_it_says(hass: HomeAssistant, config_dir, gemini) -> None:
    entry, rt, on, off = await _start(hass)
    await _motion(hass, "on")
    assert len(on) == 1 and on[0].data == {"entity_id": LIGHT, "brightness_pct": 50}
    assert len(gemini.rooms) == 1
    room = gemini.rooms[0]
    assert "detected someone" in room["what_just_happened"]
    assert room["room"]["light_level_lux"] == 5 and room["room"]["someone_in_it"] is True
    assert LIGHT not in json.dumps(room)  # names only, no entity ids
    rec = next(r for r in rt.status()["records"] if r["status"] == "acted")
    assert [s["output"] for s in rec["trace"]] == ["yes", "50%", "8 min", "no"]
    assert rec["trace"][-1]["decision_id"] == "Should this be an automation?"
    assert off == []


async def test_no_means_no_even_in_a_dark_occupied_room(hass: HomeAssistant, config_dir, gemini) -> None:
    """The local rules would switch it on here: they must not take part."""
    gemini.answers["on"] = 0.2
    _, rt, on, _ = await _start(hass)
    await _motion(hass, "on")
    rt._tick()
    await _done(hass)
    assert on == [] and rt.status()["records"][0]["reason"].endswith("nothing to change")


async def test_room_empties_then_off_after_the_delay_gemini_chose(hass: HomeAssistant, config_dir, gemini) -> None:
    _, rt, on, off = await _start(hass)
    await _motion(hass, "on")
    _light(hass, "on", on[0])
    n = len(gemini.rooms)
    await _motion(hass, "off")
    pending = rt.brain._due[LIGHT]
    assert pending.after_s == 480 and 470 < pending.due - time.time() <= 481
    assert len(gemini.rooms) == n  # decided when it went on: no second request
    assert off == []

    await _motion(hass, "on")  # someone comes back
    assert rt.brain._due == {}
    await _motion(hass, "off")
    _later(rt)
    rt.brain._due[LIGHT].due = time.time() - 1
    rt._tick()
    await _done(hass)
    assert len(off) == 1 and off[0].data["entity_id"] == LIGHT


async def test_the_delay_is_asked_again_when_things_changed(hass: HomeAssistant, config_dir, gemini) -> None:
    _, rt, on, _ = await _start(hass)
    await _motion(hass, "on")
    _light(hass, "on", on[0])
    gemini.answers["off_after"] = 2
    await rt.async_configure_decider(notes="The kitchen lights stay on too long")
    n = len(gemini.rooms)
    await _motion(hass, "off")
    assert len(gemini.rooms) == n + 1 and rt.brain._due[LIGHT].after_s == 120


async def test_waving_right_after_it_went_off_is_not_lost(hass: HomeAssistant, config_dir, gemini) -> None:
    _, rt, on, off = await _start(hass)
    await _motion(hass, "on")
    _light(hass, "on", on[0])
    await _motion(hass, "off")
    _later(rt)
    rt.brain._due[LIGHT].due = time.time() - 1
    rt._tick()
    await _done(hass)
    _light(hass, "off", off[0])
    await _motion(hass, "on")
    assert len(on) == 1 and "kitchen" in rt.brain._again_timers  # too soon for the engine: tried again
    _later(rt)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=6))
    await _done(hass)
    assert len(on) == 2 and rt.brain._again_timers == {}


async def test_keep_on_when_gemini_says_so(hass: HomeAssistant, config_dir, gemini) -> None:
    _, rt, on, off = await _start(hass)
    gemini.answers["off_after"] = 10  # the last step: stays on
    await _motion(hass, "on")
    _light(hass, "on", on[0])
    await _motion(hass, "off")
    n = len(gemini.requests)
    for _ in range(3):
        rt._tick()
        await _done(hass)
    assert rt.brain._due == {} and off == [] and len(gemini.requests) == n  # not asked every tick


async def test_light_left_on_in_an_empty_room_is_found(hass: HomeAssistant, config_dir, gemini) -> None:
    _, rt, _, _ = await _start(hass)
    _light(hass, "on")  # someone switches it on from their phone; nobody is in the room
    await _done(hass)
    rt._tick()
    await _done(hass)
    assert "empty for" in gemini.rooms[-1]["what_just_happened"]
    assert rt.brain._due[LIGHT].due - time.time() > 400  # counts from when it went on, not the last motion


async def test_outage_does_nothing_new_but_keeps_the_planned_switch_off(
        hass: HomeAssistant, config_dir, gemini) -> None:
    entry, rt, on, off = await _start(hass)
    await _motion(hass, "on")
    _light(hass, "on", on[0])
    gemini.error = DecisionsError("HTTP 503", 503)
    await _motion(hass, "off")
    assert rt.brain._due[LIGHT].after_s == 480  # the delay decided when it was switched on

    _light(hass, "off")
    await _done(hass)
    rt.clear_hold(LIGHT)
    await _motion(hass, "on")
    assert len(on) == 1  # the local rules stay out of it
    assert any("Gemini did not decide" in r["reason"] for r in rt.status()["records"])

    await entry.runtime_data.connections.async_use(DECISION_BACKUP, LOCAL)
    _later(rt)
    await _motion(hass, "off")
    await _motion(hass, "on")
    assert len(on) == 1 and "as Gemini decided" in rt.engine.records[-1].reason  # somebody switched it off then
    rt.brain._walk_ins.clear()
    await _motion(hass, "off")
    await _motion(hass, "on")
    assert len(on) == 2  # opted in: the local model decides what is new, and says so
    assert "local model decided" in rt.engine.records[-1].reason


async def test_one_missed_answer_does_not_leave_someone_in_the_dark(
        hass: HomeAssistant, config_dir, gemini) -> None:
    _, rt, on, _ = await _start(hass)
    gemini.error = DecisionsError("no answer within 4 s")
    await _motion(hass, "on")
    assert on == [] and "kitchen" in rt.brain._again_timers
    gemini.error = None
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=6))
    await _done(hass)
    assert len(on) == 1 and rt.brain._again_timers == {}


async def test_a_model_that_is_too_slow_is_not_asked_every_second(
        hass: HomeAssistant, config_dir, gemini) -> None:
    _, rt, on, _ = await _start(hass)
    gemini.error = DecisionsError("no answer within 8 s", slow=True)
    await _motion(hass, "on")
    for i in range(1, 15):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=2 * i))
        await _done(hass)
    assert on == [] and len(gemini.requests) == 3  # then it gets a break
    assert rt.brain._again_timers == {}
    assert len([r for r in rt.status()["records"] if "did not decide" in r["reason"]]) == 1


async def test_a_refused_key_is_not_tried_again(hass: HomeAssistant, config_dir, gemini) -> None:
    _, rt, on, _ = await _start(hass)
    gemini.error = DecisionsError("HTTP 403", 403)
    await _motion(hass, "on")
    assert on == [] and rt.brain._again_timers == {}


async def test_answer_that_comes_too_late_is_dropped(hass: HomeAssistant, config_dir, gemini) -> None:
    _, rt, on, _ = await _start(hass)
    gemini.gate = asyncio.Event()
    hass.states.async_set(MOTION, "on", {"device_class": "motion"})
    await hass.async_block_till_done()
    hass.states.async_set(MOTION, "off", {"device_class": "motion"})
    await hass.async_block_till_done()
    gemini.gate.set()
    await _done(hass)
    assert on == []


async def test_undoing_it_is_remembered_and_told_to_gemini(hass: HomeAssistant, config_dir, gemini) -> None:
    entry, rt, on, _ = await _start(hass)
    await _motion(hass, "on")
    _light(hass, "on", on[0])
    await _done(hass)
    _light(hass, "off")  # at the wall switch, seconds later
    await _done(hass)
    assert LIGHT in rt.engine.holds()
    await rt.brain.async_flush()
    row = entry.runtime_data.archive.live_decisions(0)[-1]
    assert row["reaction"] == "undone" and row["data"] == {"brightness_pct": 50}

    n = len(gemini.rooms)
    rt.clear_hold(LIGHT)
    await _motion(hass, "off")
    await _motion(hass, "on")
    assert len(gemini.rooms) == n + 1  # the earlier answer is not reused after people disagreed
    assert "undid it" in gemini.rooms[-1]["recently_in_this_room"][-1]
    # Gemini's decisions never train the local model
    await entry.runtime_data.collector.async_flush()
    assert entry.runtime_data.archive.outcomes_since(0) == []


async def test_same_situation_is_not_asked_twice(hass: HomeAssistant, config_dir, gemini) -> None:
    gemini.answers["on"] = 0.2
    _, rt, _, _ = await _start(hass)
    for state in ("on", "off", "on", "off", "on"):
        await _motion(hass, state)
    assert len(gemini.requests) == 1
    assert rt.status()["decider"]["answers_reused"] == 2


GARAGE = ("binary_sensor.garage_door_side", "binary_sensor.garage_bench", "binary_sensor.garage_back")


async def _garage(hass: HomeAssistant, rt) -> None:
    reg = er.async_get(hass)
    for eid in GARAGE:
        name = eid.split(".")[1]
        reg.async_get_or_create("binary_sensor", "test", name, suggested_object_id=name)
        reg.async_update_entity(eid, area_id="kitchen")
        hass.states.async_set(eid, "off", {"device_class": "motion"})
    await hass.async_block_till_done()
    if rt._registry_timer:
        rt._registry_timer()
    await _registry(rt)
    await _done(hass)


async def _walk(hass: HomeAssistant, times: int) -> None:
    """Back and forth past the three sensors; each one clears before the next one sees you."""
    for _ in range(times):
        for eid in (*GARAGE, *reversed(GARAGE)):
            for state in ("on", "off"):
                hass.states.async_set(eid, state, {"device_class": "motion"})
                await _done(hass)


@pytest.mark.parametrize(("shadow", "yes"), [(False, 0.9), (False, 0.1), (True, 0.9)])
async def test_walking_back_and_forth_is_one_question(hass: HomeAssistant, config_dir, gemini, shadow, yes) -> None:
    """Light went on, light stays off because the answer was no, or nothing is switched in shadow mode."""
    gemini.answers["on"] = yes
    _, rt, on, off = await _start(hass, shadow=shadow)
    await _garage(hass, rt)
    hass.states.async_set(GARAGE[0], "on", {"device_class": "motion"})
    await _done(hass)
    if on:
        _light(hass, "on", on[0])
    n = len(gemini.requests)
    await _walk(hass, 5)
    assert len(gemini.requests) == n and len(gemini.rooms) == 1
    assert len(on) == (1 if yes > 0.5 and not shadow else 0) and off == []


async def test_the_next_sensor_does_not_ask_while_the_light_is_going_on(
        hass: HomeAssistant, config_dir, gemini) -> None:
    _, rt, on, _ = await _start(hass)
    await _garage(hass, rt)
    for eid in GARAGE:  # the light has not reported back yet
        hass.states.async_set(eid, "on", {"device_class": "motion"})
        await _done(hass)
    assert len(gemini.rooms) == 1 and len(on) == 1 and rt.brain._again_timers == {}


async def test_coming_back_later_lights_up_without_a_new_question(hass: HomeAssistant, config_dir, gemini) -> None:
    _, rt, on, _ = await _start(hass)
    await _garage(hass, rt)
    await _motion(hass, "on")
    await _motion(hass, "off")
    _later(rt)  # the light went off meanwhile
    hass.states.async_set(GARAGE[2], "on", {"device_class": "motion"})
    await _done(hass)
    assert len(on) == 2 and len(gemini.rooms) == 1


@pytest.mark.parametrize("change", ["darker", "mode", "notes", "undone", "time"])
async def test_a_new_situation_is_asked_about(hass: HomeAssistant, config_dir, gemini, change) -> None:
    gemini.answers["on"] = 0.1
    _, rt, _, _ = await _start(hass)
    hass.states.async_set(LUX, "300", {"device_class": "illuminance", "unit_of_measurement": "lx"})
    await _motion(hass, "on")
    await _motion(hass, "off")
    n = len(gemini.rooms)
    if change == "darker":
        hass.states.async_set(LUX, "20", {"device_class": "illuminance", "unit_of_measurement": "lx"})
    elif change == "mode":
        await rt.async_set_home_mode("movie")
        await _done(hass)
        n = len(gemini.rooms)  # the new mode is an event of its own
        await _motion(hass, "on")
        assert len(gemini.rooms) == n + 1
        return
    elif change == "notes":
        await rt.async_configure_decider(notes="Always light")
    elif change == "undone":
        rt.brain._disagreed("kitchen")
    else:
        for known in rt.brain._memo.values():
            known.ts -= 1801
    await _motion(hass, "on")
    assert len(gemini.rooms) == n + 1


async def test_only_the_device_nothing_is_known_about_is_asked(hass: HomeAssistant, config_dir, gemini) -> None:
    gemini.answers["on"] = 0.1
    _, rt, _, _ = await _start(hass)
    await _motion(hass, "on")
    await _motion(hass, "off")
    await _more_devices(hass, rt)
    await _motion(hass, "on")
    before, after = gemini.requests[0]["questions"], gemini.requests[-1]["questions"]
    assert len(gemini.rooms) == 2 and not set(json.dumps(q) for q in before.values()) & set(
        json.dumps(q) for q in after.values())


async def test_a_jittery_light_sensor_is_not_an_event_every_minute(hass: HomeAssistant, config_dir, gemini) -> None:
    gemini.answers["on"] = 0.1
    _, rt, _, _ = await _start(hass)
    await _motion(hass, "on")
    n = len(gemini.rooms)
    for value in ("400", "20") * 6:
        hass.states.async_set(LUX, value, {"device_class": "illuminance", "unit_of_measurement": "lx"})
        await _done(hass)
    assert len(gemini.rooms) == n + 1


async def test_a_no_to_an_automation_holds_for_a_day(hass: HomeAssistant, config_dir, gemini) -> None:
    _, rt, on, _ = await _start(hass)

    async def again() -> int:
        await _motion(hass, "off")
        _later(rt)
        await _motion(hass, "on")
        return sum("automate" in r["questions"] for r in gemini.requests)

    await _motion(hass, "on")
    assert await again() == 1 and len(on) == 2
    for h in rt.data["handoffs"].values():
        h["ts"] -= 21 * 3600
    assert await again() == 2


async def test_shadow_mode_paused_room_and_local_brain(hass: HomeAssistant, config_dir, gemini) -> None:
    _, rt, on, _ = await _start(hass, shadow=True)
    await _motion(hass, "on")
    assert on == [] and any(r["status"] == "shadow" for r in rt.status()["records"])
    assert all("automate" not in p["questions"] for p in gemini.requests)  # nothing was really done

    await rt.async_set(shadow=False)
    await rt.async_set_room_mode("kitchen", "paused")
    n = len(gemini.requests)
    await _motion(hass, "off")
    await _motion(hass, "on")
    assert len(gemini.requests) == n and on == []

    await rt.async_set_room_mode("kitchen", "auto")
    await rt.manager.connections.async_use(DECISION, "local")
    await _motion(hass, "off")
    await _motion(hass, "on")
    assert len(on) == 1 and len(gemini.requests) == n and rt.status()["decider"]["id"] == "local"


async def test_disabling_cancels_what_was_planned(hass: HomeAssistant, config_dir, gemini) -> None:
    _, rt, on, off = await _start(hass)
    await _motion(hass, "on")
    _light(hass, "on", on[0])
    await _motion(hass, "off")
    assert rt.brain._due
    await rt.async_set(enabled=False)
    assert rt.brain._due == {} and rt.brain._timer is None


async def test_yes_to_an_automation_hands_the_evidence_to_the_llm(hass: HomeAssistant, config_dir, gemini) -> None:
    entry, rt, on, _ = await _start(hass)
    manager = entry.runtime_data
    gemini.answers["automate"] = 0.9
    config = GOOD
    ask = AsyncMock(return_value={"items": [{"title": "Kitchen light on motion", "does": "x", "why": "y",
                                             "automation": config}], "notes": ""})
    with patch("custom_components.automation_advisor.llm._ask_json", ask), \
            patch.object(type(manager), "_is_ai_configured", return_value=True):
        await _motion(hass, "on")
        prompt = ask.call_args.kwargs["instructions"]
        assert f"| {LIGHT} | light.turn_on" in prompt and '"brightness_pct": 50' in prompt and MOTION in prompt
        assert "| 8.0 |" in prompt  # the switch-off delay in minutes

        (handoff,) = rt.status()["decider"]["handoffs"]
        assert handoff["status"] == "suggested" and handoff["suggestion_status"] == "pending"
        (rec,) = manager.pending()
        assert rec["suggestion"]["automation"]["triggers"] == config["triggers"]
        assert rec["suggestion"]["evidence"]["from_live"] and rec["suggestion"]["evidence"]["asked"] is None
        assert hass.states.async_entity_ids("automation") == []  # it waits for a person

        rt.brain._memo.clear()
        _later(rt)
        await _motion(hass, "off")
        await _motion(hass, "on")
        assert len(on) == 2 and ask.call_count == 1  # one card is enough


def test_an_automation_must_do_what_was_decided() -> None:
    from custom_components.automation_advisor.llm import check_from_decisions

    def problem(**change) -> str | None:
        return check_from_decisions({**GOOD, **change}, sensors={MOTION}, presence=True, goes_off=True)

    assert problem() is None
    assert "compared as text" in problem(conditions=USELESS["conditions"])
    assert "on and off again" in problem(actions=[ON, OFF])
    assert problem(actions=[ON, {"wait_for_trigger": [GOOD["triggers"][1]]}, OFF]) is None
    assert "on and off again" in problem(actions=[{"if": [], "then": [ON]}, OFF])
    assert "clock time" in problem(triggers=USELESS["triggers"])
    assert "nothing starts it" in problem(triggers=[{"trigger": "state", "entity_id": LUX}])
    assert "never does" in problem(actions=[ON])
    assert "must be a number" in problem(actions=[{**ON, "data": {"brightness_pct": "choose"}}])
    assert "steps" in problem(actions=[{**ON, "data": {"brightness_step_pct": -10}}] * 20)
    assert "also block switching off" in problem(
        conditions=[{"condition": "numeric_state", "entity_id": LUX, "below": 10}])


async def test_an_oddly_shaped_automation_is_sent_back_for_repair(hass: HomeAssistant, config_dir, gemini) -> None:
    entry, _, _, _ = await _start(hass)
    manager = entry.runtime_data
    odd = {**GOOD, "actions": [{"action": "light.turn_on", "target": LIGHT}]}
    answers = [{"items": [{"title": "Kitchen", "automation": a}], "notes": ""} for a in (odd, GOOD)]
    ask = AsyncMock(side_effect=answers)
    with patch("custom_components.automation_advisor.llm._ask_json", ask), \
            patch("custom_components.automation_advisor.manager.autos.validate", AsyncMock()), \
            patch.object(type(manager), "_is_ai_configured", return_value=True):
        result = await manager.async_build("light on motion", evidence="x")
    assert ask.call_count == 2 and len(result["suggestions"]) == 1


@pytest.mark.parametrize("useless", [False, True])
async def test_the_backup_writes_it_when_the_first_ai_fails(hass: HomeAssistant, config_dir, gemini, useless) -> None:
    entry, rt, _, _ = await _start(hass)
    manager = entry.runtime_data
    gemini.answers["automate"] = 0.9
    config = GOOD
    asked = []

    async def ask(*_a, provider_config=None, **_k):
        asked.append((provider_config.provider_type, provider_config.model, provider_config.api_key))
        if provider_config.provider_type != "google":
            if not useless:
                raise RuntimeError("Ollama is not reachable")
            return {"items": [{"title": "Kitchen", "does": "x", "why": "y", "automation": USELESS}], "notes": ""}
        return {"items": [{"title": "Kitchen light on motion", "does": "x", "why": "y", "automation": config}],
                "notes": ""}

    await manager.connections.async_add(
        {"type": "ollama", "model": "qwen3:14b", "url": "http://192.168.1.5:11434"}, (LLM,))
    await manager.connections.async_add({"type": "google", "model": "gemini-helium", "api_key": KEY}, (BACKUP,))
    with patch("custom_components.automation_advisor.llm._ask_json", ask):
        await _motion(hass, "on")
    # a useless one gets one chance to be repaired first
    assert asked == [("ollama", "qwen3:14b", None)] * (2 if useless else 1) + [("google", "gemini-helium", KEY)]
    (handoff,) = rt.status()["decider"]["handoffs"]
    assert handoff["status"] == "suggested" and handoff["written_by"] == "gemini-helium"


async def test_handoff_without_an_llm_says_so(hass: HomeAssistant, config_dir, gemini) -> None:
    gemini.answers["automate"] = 0.9
    _, rt, _, _ = await _start(hass)
    await _motion(hass, "on")
    (handoff,) = rt.status()["decider"]["handoffs"]
    assert handoff["status"] == "failed" and "no AI is set up" in handoff["error"]


async def test_devices_an_automation_controls_are_left_alone(hass: HomeAssistant, config_dir, gemini) -> None:
    _, rt, on, _ = await _start(hass)
    from dataclasses import replace

    rt.engine.set_settings(replace(rt.engine.settings, blocked=frozenset({LIGHT})))
    rt.brain.refresh()
    await _motion(hass, "on")
    assert gemini.requests == [] and on == []
    assert [r["blocked"] for r in rt.status()["roots"]] == [True]


async def test_getting_dark_in_an_occupied_room_is_an_event_but_our_own_lamp_is_not(
        hass: HomeAssistant, config_dir, gemini) -> None:
    gemini.answers["on"] = 0.2
    _, rt, _, _ = await _start(hass)

    async def lux(value: str) -> None:
        hass.states.async_set(LUX, value, {"device_class": "illuminance"})
        await _done(hass)

    await lux("300")
    await _motion(hass, "on")
    n = len(gemini.rooms)
    await lux("280")
    assert len(gemini.rooms) == n
    await lux("60")
    assert len(gemini.rooms) == n + 1 and "darker" in gemini.rooms[-1]["what_just_happened"]
    rt.brain._lamp_ts["kitchen"] = time.time()
    await lux("300")
    await lux("20")
    assert len(gemini.rooms) == n + 1


async def test_key_stays_out_of_status_and_errors(hass: HomeAssistant, config_dir, gemini, hass_ws_client) -> None:
    _, rt, _, _ = await _start(hass)
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "automation_advisor/realtime/control", "action": "configure_decider",
                        "notes": "Keep the kitchen dim after 11 pm", "min_confidence": 0.7})
    msg = await ws.receive_json()
    assert msg["success"] and msg["result"]["status"]["decider"]["notes"].startswith("Keep")
    assert KEY not in json.dumps(msg) and rt.brain.min_confidence == 0.7
    await _motion(hass, "on")
    assert "dim after 11" in gemini.rooms[-1]["wishes_of_the_people_who_live_here"]


# ------------------------------------------------------------------- acting on every kind of device

DEVICES = {
    "cover.blind": ("open", {"supported_features": 15}),
    "climate.heating": ("off", {"hvac_modes": ["off", "heat"], "temperature": 20}),
    "fan.ceiling": ("off", {"supported_features": 1}),
    "switch.lamp_plug": ("off", {}),
    "switch.fridge": ("off", {}),
    "media_player.tv": ("playing", {"supported_features": 256}),
}


async def _more_devices(hass: HomeAssistant, rt) -> None:
    reg = er.async_get(hass)
    for eid, (state, attrs) in DEVICES.items():
        domain, name = eid.split(".")
        reg.async_get_or_create(domain, "test", name, suggested_object_id=name)
        reg.async_update_entity(eid, area_id="kitchen")
        hass.states.async_set(eid, state, {"friendly_name": name.replace("_", " ").title(), **attrs})
    await _done(hass)
    reg.async_update_entity("switch.automation_advisor_ai_control", area_id="kitchen")
    if rt._registry_timer:
        rt._registry_timer()
    await _registry(rt)
    await rt._apply_settings()


def _services(hass: HomeAssistant) -> list:
    from pytest_homeassistant_custom_component.common import async_mock_service

    calls: list = []
    for service in ("cover.close_cover", "climate.set_hvac_mode", "fan.turn_on", "switch.turn_on",
                    "media_player.turn_off", "fan.turn_off", "switch.turn_off"):
        got = async_mock_service(hass, *service.split("."))
        calls.append((service, got))
    return calls


def _called(calls: list) -> dict:
    return {service: dict(got[-1].data) for service, got in calls if got}


async def test_decisions_are_carried_out_on_every_kind_of_device(hass: HomeAssistant, config_dir, gemini) -> None:
    entry, rt, on, _ = await _start(hass)
    calls = _services(hass)
    await _more_devices(hass, rt)
    assert "switch.fridge" not in rt.brain.devices()  # must never lose power
    assert "switch.automation_advisor_ai_control" not in rt.brain.devices()
    assert rt.status()["live_domains"] == ["light", "cover", "fan", "climate", "media_player"]

    await _motion(hass, "on")
    assert len(on) == 1 and _called(calls) == {"fan.turn_on": {"entity_id": "fan.ceiling", "percentage": 50}}
    plug = next(r for r in rt.engine.records if r.target == "switch.lamp_plug")
    assert plug.status == "shadow"  # what is plugged in is unknown: logged only, until it is switched on

    await rt.async_set_live_domains([*rt.status()["live_domains"], "switch"])
    _later(rt)
    rt.engine._last_shadow.clear()
    gemini.answers.update(cover="close", climate="heat")
    hass.states.async_set("sun.sun", "above_horizon", {"elevation": 1})
    hass.states.async_set("sun.sun", "below_horizon", {"elevation": -1})
    await _done(hass)
    did = _called(calls)
    assert did["cover.close_cover"] == {"entity_id": "cover.blind"}
    assert did["climate.set_hvac_mode"] == {"entity_id": "climate.heating", "hvac_mode": "heat"}
    assert did["switch.turn_on"] == {"entity_id": "switch.lamp_plug"}

    await _motion(hass, "off")
    assert "media_player.tv" in rt.brain._due
    rt.brain._due["media_player.tv"].due = time.time() - 1
    rt._tick()
    await _done(hass)
    assert _called(calls)["media_player.turn_off"] == {"entity_id": "media_player.tv"}

    await entry.runtime_data.connections.async_use(DECISION, "local")  # the local model keeps its own, more careful, set
    assert rt.status()["live_domains"] == ["light"] and "switch" not in rt.status()["controlled_domains"]


async def test_a_device_that_does_not_respond_is_told_again_then_reported(
        hass: HomeAssistant, config_dir, gemini) -> None:
    entry, rt, on, off = await _start(hass)
    await _motion(hass, "on")
    assert len(on) == 1
    _later(rt)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=9))  # still off
    await _done(hass)
    assert len(on) == 2 and "sent once more" in rt.engine.records[-1].reason
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=20))
    await _done(hass)
    assert len(on) == 2 and "did not respond" in rt.engine.records[-1].reason
    assert rt.engine.records[-1].status == "skipped:error"
    await rt.brain.async_flush()
    assert entry.runtime_data.archive.live_decisions(0)[-1]["reaction"] == "no_response"


async def test_a_device_that_responds_is_left_alone(hass: HomeAssistant, config_dir, gemini) -> None:
    _, rt, on, _ = await _start(hass)
    await _motion(hass, "on")
    _light(hass, "on", on[0])
    _later(rt)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=9))
    await _done(hass)
    assert len(on) == 1 and rt.brain._checks == {}
    _light(hass, "off")  # a person right after: never fought over
    await _done(hass)
    assert len(on) == 1


async def test_a_light_that_did_not_go_off_is_tried_again_later(hass: HomeAssistant, config_dir, gemini) -> None:
    _, rt, on, off = await _start(hass)
    await _motion(hass, "on")
    _light(hass, "on", on[0])
    await _motion(hass, "off")
    _later(rt)
    rt.brain._due[LIGHT].due = time.time() - 1
    rt._tick()
    await _done(hass)
    for seconds in (9, 20):
        _later(rt)
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
        await _done(hass)
    assert len(off) == 2 and LIGHT in rt.brain._due


async def test_one_plug_may_act_before_all_of_them_do(hass: HomeAssistant, config_dir, gemini, hass_ws_client) -> None:
    """What the panel's setting next to a device does. In 0.8.0 the page offered stages there, which
    only the local model knew: "Unknown decision gemini:switch...."."""
    entry, rt, on, _ = await _start(hass)
    calls = _services(hass)
    await _more_devices(hass, rt)
    client = await hass_ws_client(hass)

    async def device_mode(entity_id: str, mode: str) -> dict:
        await client.send_json_auto_id({"type": "automation_advisor/realtime/control", "action": "set_device_mode",
                                        "entity_id": entity_id, "mode": mode})
        return await client.receive_json()

    def modes() -> dict:
        return {r["target"]: r["mode"] for r in rt.status()["roots"]}

    assert modes()["switch.lamp_plug"] == "shadow" and modes()[LIGHT] == "live"
    assert (await device_mode("switch.lamp_plug", "live"))["success"]
    assert (await device_mode(LIGHT, "paused"))["success"]
    assert (await device_mode("fan.ceiling", "shadow"))["success"]
    assert (modes()["switch.lamp_plug"], modes()[LIGHT], modes()["fan.ceiling"]) == ("live", "paused", "shadow")
    for entity_id, mode in (("switch.nope", "live"), ("lock.front", "live"), (LIGHT, "everything")):
        assert not (await device_mode(entity_id, mode))["success"]

    await _motion(hass, "on")
    assert _called(calls) == {"switch.turn_on": {"entity_id": "switch.lamp_plug"}} and on == []

    # back to what its kind does: nothing is stored, so it follows the kind again
    await rt.async_set_device_mode(LIGHT, "live")
    await rt.async_set_device_mode("switch.lamp_plug", "shadow")
    assert rt.data["device_modes"] == {"fan.ceiling": "shadow"}

    await rt.async_set_room_mode("kitchen", "paused")  # the room still has the last word
    calls_before = len(on)
    _later(rt)
    await _motion(hass, "off")
    await _motion(hass, "on")
    assert len(on) == calls_before


async def test_pausing_a_device_cancels_its_planned_switch_off(hass: HomeAssistant, config_dir, gemini) -> None:
    _, rt, on, off = await _start(hass)
    await _motion(hass, "on")
    _light(hass, "on", on[0])
    await _motion(hass, "off")
    assert LIGHT in rt.brain._due
    await rt.async_set_device_mode(LIGHT, "paused")
    assert LIGHT not in rt.brain._due and off == []
    assert LIGHT in rt.brain.devices()  # still listed, so it can be un-paused


async def test_a_plug_shown_as_something_else_is_not_decided_about_twice(hass: HomeAssistant, config_dir,
                                                                         gemini) -> None:
    """"Show as light" gives one plug two entities. Shown as a lock, the plug must not be a way in."""
    _, rt, _, _ = await _start(hass)
    await _more_devices(hass, rt)
    reg = er.async_get(hass)
    plug = "switch.lamp_plug"
    assert plug in rt.brain.devices()

    async def show_as(domain: str, name: str) -> None:
        helper = MockConfigEntry(domain="switch_as_x", entry_id=f"helper_{domain}_{name}",
                                 options={"entity_id": reg.async_get(plug).id, "target_domain": domain})
        helper.add_to_hass(hass)
        reg.async_get_or_create(domain, "switch_as_x", helper.entry_id, suggested_object_id=name, config_entry=helper)
        reg.async_update_entity(f"{domain}.{name}", area_id="kitchen")
        hass.states.async_set(f"{domain}.{name}", "off")
        await rt._refresh_catalog()
        rt.brain.refresh()

    await show_as("light", "lamp_plug")
    await show_as("light", "lamp_plug_2")  # the same helper made twice by accident
    assert {e for e in rt.brain.devices() if "lamp_plug" in e} == {"light.lamp_plug"}
    await show_as("lock", "lamp_plug")
    assert not any("lamp_plug" in e for e in rt.brain.devices()) and LIGHT in rt.brain.devices()
    with pytest.raises(ValueError):
        await rt.async_set_device_mode(plug, "live")


GROUP, STRIP, HALL_MOTION = "light.hall", "light.strip", "binary_sensor.hall_motion"


async def _registry(rt) -> None:
    if rt._registry_timer:
        rt._registry_timer()
    await rt._registry_changed()


async def _grouped(hass: HomeAssistant, rt) -> None:
    """Two lamps in the kitchen, and a group of just those two in the hall, next to its own sensor.
    That is what a Hue bridge makes when its rooms are not the ones in Home Assistant."""
    reg = er.async_get(hass)
    hall = ar.async_get(hass).async_create("Hall")
    for eid, area in ((STRIP, "kitchen"), (GROUP, hall.id), (HALL_MOTION, hall.id)):
        domain, name = eid.split(".")
        reg.async_get_or_create(domain, "test", name, suggested_object_id=name)
        reg.async_update_entity(eid, area_id=area)
    hass.states.async_set(HALL_MOTION, "off", {"device_class": "motion"})
    hass.states.async_set(STRIP, "off", {"friendly_name": "Strip"})
    hass.states.async_set(GROUP, "off", {"friendly_name": "Hall", "entity_id": [LIGHT, STRIP]})
    await _registry(rt)
    await _done(hass)


async def _see(hass: HomeAssistant, sensor: str, state: str) -> None:
    hass.states.async_set(sensor, state, {"device_class": "motion"})
    await _done(hass)


async def test_a_lamp_is_decided_about_once_not_also_as_a_group(hass: HomeAssistant, config_dir, gemini) -> None:
    _, rt, on, off = await _start(hass)
    await _grouped(hass, rt)
    assert set(rt.brain.devices()) == {LIGHT, STRIP}
    assert [a["id"] for a in rt.status()["areas"]] == ["kitchen"]

    # the sensor next to the group still switches its lamps, with one request for both
    await _see(hass, HALL_MOTION, "on")
    assert sorted(c.data["entity_id"] for c in on) == [LIGHT, STRIP] and len(gemini.rooms) == 1
    assert [q.split("_", 1)[1] for q in gemini.requests[0]["questions"]] == [
        "on", "level", "on", "level", "off_after"]
    for lamp, call in zip((LIGHT, STRIP), on, strict=True):
        hass.states.async_set(lamp, "on", {"brightness": 128}, context=call.context)
    hass.states.async_set(GROUP, "on", {"entity_id": [LIGHT, STRIP]})
    await _done(hass)
    assert rt.status()["holds"] == {}

    # it counts as empty when both sensors see nobody, and that is one line for the room
    await _motion(hass, "on")
    await _see(hass, HALL_MOTION, "off")
    assert rt.brain._due == {}
    await _motion(hass, "off")
    assert set(rt.brain._due) == {LIGHT, STRIP} and len({o.after_s for o in rt.brain._due.values()}) == 1
    planned = [r for r in rt.status()["records"] if r["status"] == "planned"]
    assert len(planned) == 1 and planned[0]["root"] == "model:kitchen" and "Strip" in planned[0]["reason"]
    assert len(gemini.rooms) == 1

    _later(rt)
    for o in rt.brain._due.values():
        o.due = 0
    rt.brain._arm()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=1))
    await _done(hass)
    assert sorted(c.data["entity_id"] for c in off) == [LIGHT, STRIP] and len(gemini.rooms) == 1


async def test_a_lamp_switched_on_by_hand_goes_off_with_the_others(hass: HomeAssistant, config_dir, gemini) -> None:
    _, rt, on, _ = await _start(hass)
    await _grouped(hass, rt)
    gemini.answers["on"] = 0.9
    await _motion(hass, "on")
    _light(hass, "on", on[0])
    rt.brain._after.pop(STRIP)
    hass.states.async_set(STRIP, "on", {"friendly_name": "Strip"}, context=Context())
    await _done(hass)
    n = len(gemini.rooms)
    await _motion(hass, "off")
    assert {e: o.after_s for e, o in rt.brain._due.items()} == {LIGHT: 480, STRIP: 480} and len(gemini.rooms) == n


async def test_a_group_of_devices_without_a_room_is_decided_about(hass: HomeAssistant, config_dir, gemini) -> None:
    _, rt, _, _ = await _start(hass)
    await _grouped(hass, rt)
    for eid in (LIGHT, STRIP):
        er.async_get(hass).async_update_entity(eid, area_id=None)
    await _registry(rt)
    assert set(rt.brain.devices()) == {GROUP}


async def test_an_automation_for_a_group_controls_its_lamps(hass: HomeAssistant, config_dir, gemini) -> None:
    _, rt, _, _ = await _start(hass)
    await _grouped(hass, rt)
    assert rt._members({GROUP}) == {GROUP, LIGHT, STRIP}
    assert rt._roots_by_target()[GROUP] == ["model:light.kitchen", "model:light.strip"]


async def test_a_note_about_one_lamp_keeps_its_own_switch_off_time(hass: HomeAssistant, config_dir, gemini) -> None:
    _, rt, _, _ = await _start(hass)
    await _grouped(hass, rt)
    await rt.async_configure_decider(notes="Leave the strip on all evening.")
    await _motion(hass, "on")
    assert "room_off_after" not in gemini.requests[-1]["questions"]


async def test_saving_the_same_notes_does_not_ask_again(hass: HomeAssistant, config_dir, gemini) -> None:
    gemini.answers["on"] = 0.1
    _, rt, _, _ = await _start(hass)
    await _motion(hass, "on")
    await rt.async_configure_decider(min_confidence=0.7)
    await _motion(hass, "off")
    await _motion(hass, "on")
    assert len(gemini.rooms) == 1
    await rt.async_configure_decider(notes="Always light please")
    await _motion(hass, "off")
    await _motion(hass, "on")
    assert len(gemini.rooms) == 2


async def test_a_wish_about_one_room_is_only_sent_for_that_room(hass: HomeAssistant, config_dir, gemini) -> None:
    _, rt, _, _ = await _start(hass)
    await _grouped(hass, rt)
    er.async_get(hass).async_update_entity(LUX, area_id=ar.async_get(hass).async_create("Basement").id)
    er.async_get(hass).async_update_entity(STRIP, area_id="basement")  # the group spans two rooms now
    await _registry(rt)
    await rt.async_configure_decider(notes="The basement is always dark: 100% there.\nKeep it dim after 11 pm.\n\n"
                                     "No light in the Kitchen while the basement is in use.\nThe attic is haunted.\n"
                                     "The basement and all other rooms: off quickly.")
    everywhere = ["Keep it dim after 11 pm.", "The attic is haunted.", "The basement and all other rooms: off quickly."]
    both = "No light in the Kitchen while the basement is in use."
    assert rt.brain.wishes("kitchen").splitlines() == [everywhere[0], both, *everywhere[1:]]
    assert rt.brain.wishes("basement").splitlines() == [
        "The basement is always dark: 100% there.", everywhere[0], both, *everywhere[1:]]
    await _motion(hass, "on")
    assert gemini.rooms[-1]["wishes_of_the_people_who_live_here"] == rt.brain.wishes("kitchen")
    await rt.async_configure_decider(notes="Basement: always light")
    assert rt.brain.wishes("kitchen") is None


async def test_a_wish_that_names_the_groups_room_reaches_its_lamps(hass: HomeAssistant, config_dir, gemini) -> None:
    _, rt, _, _ = await _start(hass)
    await _grouped(hass, rt)
    await rt.async_configure_decider(notes="Hall: always bright")
    assert rt.brain.wishes("kitchen") == "Hall: always bright"

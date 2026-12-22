"""Real-time AI control end to end, inside a test Home Assistant instance."""

from __future__ import annotations

import time
from unittest.mock import patch

from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service

from homeassistant.components.automation import DOMAIN as AUTOMATION_DOMAIN
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import area_registry as ar, entity_registry as er
from homeassistant.setup import async_setup_component

from custom_components.automation_advisor import analysis as A
from custom_components.automation_advisor.const import DOMAIN

MOTION, LUX, LIGHT = "binary_sensor.kitchen_motion", "sensor.kitchen_lux", "light.kitchen"


async def _setup(hass: HomeAssistant, lux: str = "5"):
    assert await async_setup_component(hass, AUTOMATION_DOMAIN, {})
    area = ar.async_get(hass).async_create("Kitchen")
    reg = er.async_get(hass)
    for domain, uid, eid in (("binary_sensor", "m", MOTION), ("sensor", "l", LUX), ("light", "k", LIGHT)):
        ent = reg.async_get_or_create(domain, "test", uid, suggested_object_id=eid.split(".")[1])
        reg.async_update_entity(ent.entity_id, area_id=area.id)
    hass.states.async_set(MOTION, "off", {"device_class": "motion"})
    hass.states.async_set(LUX, lux, {"device_class": "illuminance", "unit_of_measurement": "lx"})
    hass.states.async_set(LIGHT, "off", {"friendly_name": "Kitchen light"})
    calls = async_mock_service(hass, "light", "turn_on")
    off_calls = async_mock_service(hass, "light", "turn_off")
    entry = MockConfigEntry(domain=DOMAIN, title="Automation Advisor", options={"interval_hours": 0})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry, calls, off_calls


def _no_llm(*_a, **_k):
    raise AssertionError("the LLM must never be on the real-time path")


async def test_motion_in_dark_room_turns_light_on_fast(hass: HomeAssistant, config_dir) -> None:
    entry, calls, _ = await _setup(hass)
    rt = entry.runtime_data.realtime
    assert [r["target"] for r in rt.status()["roots"]] == [LIGHT]
    await hass.services.async_call("switch", "turn_on",
                                   {"entity_id": "switch.automation_advisor_ai_control"}, blocking=True)
    assert rt.data["enabled"]

    with patch("custom_components.automation_advisor.llm._ask_json", _no_llm):
        hass.states.async_set(MOTION, "on", {"device_class": "motion"})
        await hass.async_block_till_done()

    assert len(calls) == 1
    assert calls[0].data["entity_id"] == LIGHT and 1 <= calls[0].data["brightness_pct"] <= 100
    rec = rt.engine.records[-1]
    assert rec.status == "acted" and rec.trigger == MOTION
    assert rec.latency_ms is not None and rec.latency_ms < 50  # in-process, motion -> call scheduled


async def test_disabled_or_bright_does_nothing(hass: HomeAssistant, config_dir) -> None:
    entry, calls, _ = await _setup(hass)
    hass.states.async_set(MOTION, "on", {"device_class": "motion"})  # control is off by default
    await hass.async_block_till_done()
    assert calls == []

    entry2_rt = entry.runtime_data.realtime
    await entry2_rt.async_set(enabled=True)
    hass.states.async_set(MOTION, "off", {"device_class": "motion"})
    hass.states.async_set(LUX, "800", {"device_class": "illuminance"})
    hass.states.async_set(MOTION, "on", {"device_class": "motion"})
    await hass.async_block_till_done()
    assert calls == []  # bright room: no light


async def test_shadow_mode_decides_without_acting(hass: HomeAssistant, config_dir) -> None:
    entry, calls, _ = await _setup(hass)
    rt = entry.runtime_data.realtime
    await rt.async_set(enabled=True, shadow=True)
    hass.states.async_set(MOTION, "on", {"device_class": "motion"})
    await hass.async_block_till_done()
    assert calls == []
    assert rt.engine.records[-1].status == "shadow"


async def test_own_effect_is_not_a_habit_and_reversal_backs_off(hass: HomeAssistant, config_dir) -> None:
    entry, calls, _ = await _setup(hass)
    manager = entry.runtime_data
    rt = manager.realtime
    await rt.async_set(enabled=True)
    hass.states.async_set(MOTION, "on", {"device_class": "motion"})
    await hass.async_block_till_done()
    assert len(calls) == 1

    # The light reports on, carrying the engine's context: no re-evaluation, logged as "other".
    hass.states.async_set(LIGHT, "on", context=calls[0].context)
    await hass.async_block_till_done()
    await manager.collector.async_flush()
    evs = [e for e in manager.archive.since(time.time() - 60) if e.entity_id == LIGHT]
    assert evs and evs[-1].cause == A.CAUSE_OTHER

    # Someone switches it off at the wall right away: back off, don't fight them.
    hass.states.async_set(LIGHT, "off", context=Context())
    hass.states.async_set(MOTION, "off", {"device_class": "motion"})
    hass.states.async_set(MOTION, "on", {"device_class": "motion"})
    await hass.async_block_till_done()
    assert len(calls) == 1
    assert LIGHT in rt.engine.holds()


async def test_websocket_status_and_control(hass: HomeAssistant, config_dir, hass_ws_client) -> None:
    entry, _, _ = await _setup(hass)
    client = await hass_ws_client(hass)
    await client.send_json({"id": 1, "type": f"{DOMAIN}/realtime/control", "action": "enable"})
    res = await client.receive_json()
    assert res["success"] and res["result"]["status"]["enabled"]
    await client.send_json({"id": 2, "type": f"{DOMAIN}/realtime/status"})
    res = await client.receive_json()
    status = res["result"]
    assert status["supported"] and status["graph_source"] == "bootstrap"
    assert status["roots"][0]["target"] == LIGHT and "p95_ms" in status["stats"]
    assert hass.states.get("switch.automation_advisor_ai_control").state == "on"

    await client.send_json({"id": 3, "type": f"{DOMAIN}/realtime/control", "action": "propose"})
    res = await client.receive_json()
    assert not res["success"] and "AI provider" in res["error"]["message"]


async def test_enabled_state_survives_restart(hass: HomeAssistant, config_dir) -> None:
    entry, _, _ = await _setup(hass)
    await entry.runtime_data.realtime.async_set(enabled=True)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.realtime.data["enabled"]
    assert entry.runtime_data.realtime.engine.settings.enabled


async def test_train_runs_on_empty_history(hass: HomeAssistant, config_dir) -> None:
    entry, _, _ = await _setup(hass)
    rt = entry.runtime_data.realtime
    report = await rt.async_train()
    assert report["promoted"] == [] and rt.engine.graph.source == "bootstrap"
    assert rt.status()["train_report"] is report


def _rule_graph(target: str, service: str) -> dict:
    """One root: turn `target` on when the kitchen is occupied (prior model, no training)."""
    return {"roots": ["custom"], "max_depth": 4, "version": 1, "source": "user", "decisions": {
        "custom": {"id": "custom", "kind": "classifier", "target": target, "min_confidence": 0.7,
                   "model": {"type": "prior", "kind": "classifier", "labels": ["go", "noop"],
                             "default": "noop", "base": 1.0,
                             "rules": [{"when": [{"feature": "area_occupied:kitchen", "op": "==", "value": 1}],
                                        "label": "go", "weight": 4}]},
                   "choices": [{"id": "go", "action": {"service": service, "entity_id": target}},
                               {"id": "noop"}]}}}


async def test_start_waits_for_home_assistant_to_start(hass: HomeAssistant, config_dir) -> None:
    """During boot the other integrations' entities don't exist yet: build once HA has started."""
    from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
    from homeassistant.core import CoreState

    hass.set_state(CoreState.starting)
    assert await async_setup_component(hass, AUTOMATION_DOMAIN, {})
    entry = MockConfigEntry(domain=DOMAIN, title="Automation Advisor", options={"interval_hours": 0})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    rt = entry.runtime_data.realtime
    assert rt.engine is None and rt.status()["supported"]

    area = ar.async_get(hass).async_create("Kitchen")
    reg = er.async_get(hass)
    for domain, uid, eid in (("binary_sensor", "m", MOTION), ("sensor", "l", LUX), ("light", "k", LIGHT)):
        ent = reg.async_get_or_create(domain, "test", uid, suggested_object_id=eid.split(".")[1])
        reg.async_update_entity(ent.entity_id, area_id=area.id)
    hass.states.async_set(MOTION, "off", {"device_class": "motion"})
    hass.states.async_set(LUX, "5", {"device_class": "illuminance"})
    hass.states.async_set(LIGHT, "off")
    hass.set_state(CoreState.running)
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()
    assert [r["target"] for r in rt.status()["roots"]] == [LIGHT]


async def test_eager_service_effect_is_attributed_to_the_engine(hass: HomeAssistant, config_dir) -> None:
    """A real input_boolean changes state inside the service call: still recorded as ours."""
    from custom_components.automation_advisor.realtime.rdm import graph_from_dict

    assert await async_setup_component(hass, "input_boolean", {"input_boolean": {"ai_flag": {}}})
    entry, _, _ = await _setup(hass)
    manager = entry.runtime_data
    rt = manager.realtime
    await rt._save_graph(graph_from_dict(_rule_graph("input_boolean.ai_flag", "input_boolean.turn_on")))
    await rt.async_set(enabled=True)
    hass.states.async_set(MOTION, "on", {"device_class": "motion"})
    await hass.async_block_till_done()
    assert hass.states.get("input_boolean.ai_flag").state == "on"
    await manager.collector.async_flush()
    evs = [e for e in manager.archive.since(time.time() - 60) if e.entity_id == "input_boolean.ai_flag"]
    assert evs and evs[-1].cause == A.CAUSE_OTHER
    assert "input_boolean.ai_flag" not in rt.engine.holds()


async def test_proposal_applies_onto_the_live_graph(hass: HomeAssistant, config_dir) -> None:
    """An AI proposal made before a training run must not undo that run when applied."""
    from custom_components.automation_advisor.realtime.rdm import graph_from_dict, merge_graphs

    entry, _, _ = await _setup(hass)
    hass.states.async_set("switch.fan", "off")
    rt = entry.runtime_data.realtime
    await rt.manager.connections.async_add({"type": "ha_ai_task", "ai_task_entity": "ai_task.test"}, ("llm",))
    await rt._refresh_catalog()
    fan = _rule_graph("switch.fan", "switch.turn_on")["decisions"]["custom"]
    fan["id"] = "fan:switch.fan"

    async def answer(*_a, **_k):
        return {"decisions": {"fan:switch.fan": fan}, "roots": ["fan:switch.fan"], "notes": "fan when busy"}

    with patch("custom_components.automation_advisor.llm._ask_json", answer):
        res = await rt.async_propose("run the fan when someone is in the kitchen")
    assert res["ok"] and res["changed"] == ["fan:switch.fan"]

    # Meanwhile a training run promotes a new kitchen decision.
    trained = graph_from_dict(_rule_graph(LIGHT, "light.turn_on"))
    await rt._save_graph(merge_graphs(rt.engine.graph, trained, source="trained"))
    await rt.async_apply_proposal()
    graph = rt.engine.graph
    assert {"custom", "fan:switch.fan", f"light:{LIGHT}"} <= set(graph.decisions)
    assert rt.data["proposal"] is None


async def test_lights_run_by_automations_are_flagged_blocked(hass: HomeAssistant, config_dir) -> None:
    entry, calls, _ = await _setup(hass)
    rt = entry.runtime_data.realtime
    from dataclasses import replace

    rt.engine.set_settings(replace(rt.engine.settings, enabled=True, blocked=frozenset({LIGHT})))
    assert rt.status()["roots"][0]["blocked"] is True
    hass.states.async_set(MOTION, "on", {"device_class": "motion"})
    await hass.async_block_till_done()
    assert calls == []

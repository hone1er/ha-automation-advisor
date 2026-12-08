"""Controller v2 inside a test Home Assistant: posterior graph from day 1, outcomes persisted,
home mode select, intents, room modes, rollback, takeover, soft pre-off, state persistence,
services, status fields, and the System-1 cache wiring."""

from __future__ import annotations

import time

from pytest_homeassistant_custom_component.common import async_mock_service

from homeassistant.core import Context, HomeAssistant

from custom_components.automation_advisor.const import DOMAIN

from .test_rt_integration import LIGHT, MOTION, _setup


async def _enabled(hass: HomeAssistant, **kw):
    entry, calls, off_calls = await _setup(hass, **kw)
    rt = entry.runtime_data.realtime
    await rt.async_set(enabled=True)
    return entry, rt, calls, off_calls


async def test_graph_is_posterior_from_day_one_and_status_fields(hass: HomeAssistant, config_dir) -> None:
    entry, rt, _, _ = await _enabled(hass)
    root = rt.engine.graph.decisions[f"light:{LIGHT}"]
    assert root.model["type"] == "posterior"
    st = rt.status()
    for key in ("home_mode", "home_modes", "room_modes", "areas", "intents", "history", "kev",
                "takeovers", "breakers", "vacancy_scale", "soft_off_s", "archive"):
        assert key in st, key
    r = st["roots"][0]
    assert r["area_name"] == "Kitchen" and r["domain"] == "light" and r["stage"] == 1
    assert r["model_type"] == "posterior"
    assert st["areas"][0]["name"] == "Kitchen" and st["kev"] is None


async def test_outcomes_are_persisted_and_folded_into_the_posterior(hass: HomeAssistant, config_dir) -> None:
    entry, rt, calls, _ = await _enabled(hass)
    manager = entry.runtime_data
    hass.states.async_set(MOTION, "on", {"device_class": "motion"})
    await hass.async_block_till_done()
    assert len(calls) == 1
    hass.states.async_set(LIGHT, "off", context=Context())  # reversed at the wall
    await hass.async_block_till_done()
    await manager.collector.async_flush()
    kinds = [o.outcome for o in manager.archive.outcomes_since(0)]
    assert kinds == ["acted", "overridden"]
    rep = await rt.async_update_posterior()
    assert rep["outcomes"] == 2 and rt.data["posterior_ts"] is not None
    assert (await rt.async_update_posterior())["outcomes"] == 0


async def test_home_mode_select_blocks_lights_in_sleep(hass: HomeAssistant, config_dir) -> None:
    entry, rt, calls, _ = await _enabled(hass)
    assert hass.states.get("select.automation_advisor_home_mode").state == "auto"
    await hass.services.async_call("select", "select_option", {
        "entity_id": "select.automation_advisor_home_mode", "option": "sleep"}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get("select.automation_advisor_home_mode").state == "sleep"
    assert rt.status()["home_mode"] == "sleep"
    hass.states.async_set(MOTION, "on", {"device_class": "motion"})
    await hass.async_block_till_done()
    assert calls == []


async def test_intent_service_pauses_room_until_cleared(hass: HomeAssistant, config_dir) -> None:
    entry, rt, calls, _ = await _enabled(hass)
    await hass.services.async_call(DOMAIN, "set_intent", {"key": "pause:kitchen", "minutes": 30},
                                   blocking=True)
    assert "pause:kitchen" in rt.status()["intents"]
    hass.states.async_set(MOTION, "on", {"device_class": "motion"})
    await hass.async_block_till_done()
    assert calls == []
    await hass.services.async_call(DOMAIN, "clear_intent", {"key": "pause:kitchen"}, blocking=True)
    await hass.async_block_till_done()
    assert len(calls) == 1  # the intent change re-evaluated the room at once


async def test_room_mode_service_shadow_and_paused(hass: HomeAssistant, config_dir) -> None:
    entry, rt, calls, _ = await _enabled(hass)
    await hass.services.async_call(DOMAIN, "set_room_mode", {"area_id": "kitchen", "mode": "shadow"},
                                   blocking=True)
    hass.states.async_set(MOTION, "on", {"device_class": "motion"})
    await hass.async_block_till_done()
    assert calls == [] and rt.engine.records[-1].status == "shadow"
    assert rt.status()["room_modes"] == {"kitchen": "shadow"}
    await rt.async_set_room_mode("kitchen", "auto")
    assert rt.status()["room_modes"] == {}


async def test_rollback_restores_previous_graph(hass: HomeAssistant, config_dir) -> None:
    entry, rt, _, _ = await _enabled(hass)
    before = rt.engine.graph
    await rt.async_reset()  # a new graph: the previous one becomes a snapshot
    assert rt.status()["history"]
    await rt.async_rollback()
    assert set(rt.engine.graph.roots) == set(before.roots)


async def test_takeover_unblocks_targets_and_revert_restores(hass: HomeAssistant, config_dir) -> None:
    from unittest.mock import AsyncMock

    from custom_components.automation_advisor.analysis import ExistingAutomation

    entry, calls, _ = await _setup(hass)
    rt = entry.runtime_data.realtime
    enabled = {"automation.kitchen_motion_light": True, "automation.other": True}

    def autos():
        return [ExistingAutomation("automation.kitchen_motion_light", "Kitchen motion light",
                                   enabled=enabled["automation.kitchen_motion_light"],
                                   action_entities=frozenset({LIGHT})),
                ExistingAutomation("automation.other", "Other", enabled=enabled["automation.other"],
                                   action_entities=frozenset({LIGHT}))]

    entry.runtime_data.source.async_automations = AsyncMock(side_effect=lambda: autos())

    async def _off(call):
        enabled[call.data["entity_id"]] = False

    async def _on(call):
        enabled[call.data["entity_id"]] = True

    hass.services.async_register("automation", "turn_off", _off)
    hass.services.async_register("automation", "turn_on", _on)
    await rt._apply_settings()
    assert LIGHT in rt.engine.settings.blocked
    res = await rt.async_takeover_automation("automation.kitchen_motion_light")
    assert res["targets"] == [LIGHT] and not enabled["automation.kitchen_motion_light"]
    # another enabled automation still drives the light: it stays blocked
    assert LIGHT in rt.engine.settings.blocked
    enabled["automation.other"] = False
    await rt._apply_settings()
    assert LIGHT not in rt.engine.settings.blocked
    assert rt.status()["takeovers"][0]["alias"] == "Kitchen motion light"
    await rt.async_revert_takeover("automation.kitchen_motion_light")
    assert enabled["automation.kitchen_motion_light"]
    assert LIGHT in rt.engine.settings.blocked and rt.status()["takeovers"] == []


async def test_soft_off_timer_finishes_the_turn_off(hass: HomeAssistant, config_dir, freezer) -> None:
    entry, rt, calls, off_calls = await _enabled(hass)
    assert rt.engine.settings.soft_off_s == 20.0
    hass.states.async_set(LIGHT, "on", {"brightness": 255})
    hass.states.async_set(MOTION, "on", {"device_class": "motion"})
    hass.states.async_set(MOTION, "off", {"device_class": "motion"})
    await hass.async_block_till_done()
    # 11 minutes later the vacancy rule fires on a tick: dim first
    freezer.tick(660)
    rt._tick()
    await hass.async_block_till_done()
    dims = [c for c in calls if c.data.get("brightness_pct") == 30]
    assert dims and off_calls == [] and rt.engine.next_due() is not None
    freezer.tick(21)
    rt._soft_tick()
    await hass.async_block_till_done()
    assert len(off_calls) == 1


async def test_engine_state_survives_restart(hass: HomeAssistant, config_dir) -> None:
    entry, rt, _, _ = await _enabled(hass)
    rt.engine.hold(LIGHT, 3600)
    rt.engine._grow_vacancy("kitchen", 2.0)
    await rt.async_stop()
    assert rt.data["engine_state"]["vacancy_scale"] == {"kitchen": 2.0}
    assert LIGHT in rt.data["engine_state"]["holds"]


async def test_configure_kev_refuses_remote_and_wires_cache(hass: HomeAssistant, config_dir) -> None:
    from unittest.mock import AsyncMock, patch

    import pytest

    patcher = patch("custom_components.automation_advisor.realtime.providers.kev.KevProvider.ask",
                    AsyncMock(return_value={}))
    patcher.start()
    entry, rt, _, _ = await _enabled(hass)

    with pytest.raises(ValueError):
        await rt.async_configure_kev("https://kev.example.com")
    st = await rt.async_configure_kev("http://192.168.1.20:8009")
    assert st["configured"] and rt.engine.cache is rt.cache and rt.cache is not None
    await rt.async_set_stage(f"light:{LIGHT}", 3)
    assert rt.cache.stage_for(f"light:{LIGHT}") == 3 and rt.status()["roots"][0]["stage"] == 3
    await rt.async_configure_kev(None)
    await hass.async_block_till_done()
    assert rt.engine.cache is None and rt.status()["kev"] is None
    patcher.stop()


async def test_feedback_wrong_records_and_holds(hass: HomeAssistant, config_dir) -> None:
    entry, rt, calls, _ = await _enabled(hass)
    hass.states.async_set(MOTION, "on", {"device_class": "motion"})
    await hass.async_block_till_done()
    rec = rt.engine.records[-1]
    res = await rt.async_feedback_wrong(rec.root, LIGHT, rec.ts)
    assert res["recorded"] and LIGHT in rt.engine.holds()
    await entry.runtime_data.collector.async_flush()
    wrong = [o for o in entry.runtime_data.archive.outcomes_since(0) if o.metadata.get("feedback")]
    assert wrong and wrong[0].outcome == "overridden" and wrong[0].weight == 2.0


async def test_export_root_yaml(hass: HomeAssistant, config_dir) -> None:
    entry, rt, _, _ = await _enabled(hass)
    out = rt.export_root_yaml(f"light:{LIGHT}")
    assert isinstance(out["config"], dict)


async def test_switching_an_automation_off_in_the_ui_unblocks_its_light(hass: HomeAssistant, config_dir,
                                                                        freezer) -> None:
    from unittest.mock import AsyncMock

    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    from custom_components.automation_advisor.analysis import ExistingAutomation

    entry, calls, _ = await _setup(hass)
    rt = entry.runtime_data.realtime
    enabled = {"on": True}
    entry.runtime_data.source.async_automations = AsyncMock(side_effect=lambda: [ExistingAutomation(
        "automation.kitchen", "Kitchen", enabled=enabled["on"], action_entities=frozenset({LIGHT}))])
    hass.states.async_set("automation.kitchen", "on")
    await rt._apply_settings()
    assert LIGHT in rt.engine.settings.blocked
    enabled["on"] = False
    hass.states.async_set("automation.kitchen", "off")  # turned off in the UI: no reload event
    await hass.async_block_till_done()
    freezer.tick(3)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert LIGHT not in rt.engine.settings.blocked


async def test_export_catalog_writes_storage_file(hass: HomeAssistant, config_dir) -> None:
    import json
    import os

    entry, rt, _, _ = await _enabled(hass)
    out = await rt.async_export_catalog()
    assert LIGHT in out["catalog"]["entities"] and out["path"].endswith("automation_advisor_catalog.json")
    with open(out["path"], encoding="utf-8") as fh:
        assert LIGHT in json.load(fh)["entities"]
    assert oct(os.stat(out["path"]).st_mode & 0o777) == "0o600"


async def test_takeover_candidates_and_preview(hass: HomeAssistant, config_dir) -> None:
    from unittest.mock import AsyncMock

    from custom_components.automation_advisor.analysis import ExistingAutomation

    entry, rt, _, _ = await _enabled(hass)
    autos = [ExistingAutomation("automation.kitchen", "Kitchen motion", action_entities=frozenset({LIGHT, "switch.x"})),
             ExistingAutomation("automation.porch", "Porch", action_entities=frozenset({"light.porch"}))]
    entry.runtime_data.source.async_automations = AsyncMock(return_value=autos)
    cands = (await rt.async_takeover_candidates())["candidates"]
    assert [c["automation"] for c in cands] == ["automation.kitchen"]
    assert cands[0]["roots"] == [f"light:{LIGHT}"] and cands[0]["uncontrolled"] == ["switch.x"]
    assert cands[0]["areas"] == ["kitchen"] and not cands[0]["taken_over"]
    # some history: motion and a manual light switch-on
    hass.states.async_set(MOTION, "on", {"device_class": "motion"})
    hass.states.async_set(LIGHT, "on", context=Context())
    await hass.async_block_till_done()
    prev = await rt.async_takeover_preview("automation.kitchen")
    assert prev["alias"] == "Kitchen motion" and prev["roots"] == [f"light:{LIGHT}"]
    for key in ("days", "automation_actions", "person_actions", "ai_actions", "agreed_person",
                "helpful_off", "false_actions", "saved_min", "per_target"):
        assert key in prev
    import pytest

    with pytest.raises(ValueError):
        await rt.async_takeover_preview("automation.porch")


async def test_kev_offline_notification_and_binary_sensor(hass: HomeAssistant, config_dir, freezer) -> None:
    from unittest.mock import AsyncMock, patch

    up = {"ok": False}

    async def ask(*_a, **_k):
        if not up["ok"]:
            raise ConnectionError("down")
        return {}

    with patch("custom_components.automation_advisor.realtime.providers.kev.KevProvider.ask",
               AsyncMock(side_effect=ask)):
        entry, rt, _, _ = await _enabled(hass)
        assert hass.states.get("binary_sensor.automation_advisor_kev_online").state == "unavailable"
        await rt.async_configure_kev("http://192.168.1.20:8009")
        await hass.async_block_till_done()
        await rt.async_set_stage(f"light:{LIGHT}", 2)
        rt._kev_seen(False)
        await hass.async_block_till_done()
        assert hass.states.get("binary_sensor.automation_advisor_kev_online").state == "off"
        assert rt.status()["kev"]["online"] is False and rt.status()["kev"]["offline_since"]
        freezer.tick(301)
        rt._kev_seen(False)
        await hass.async_block_till_done()
        assert rt._kev_notified
        up["ok"] = True  # the server answers again
        rt.kev.reset_breaker()
        rt._kev_seen(True)
        await hass.async_block_till_done()
        assert rt.kev_online and not rt._kev_notified
        assert hass.states.get("binary_sensor.automation_advisor_kev_online").state == "on"
        await rt.async_configure_kev(None)
        await hass.async_block_till_done()


async def test_scoreboard_in_status(hass: HomeAssistant, config_dir) -> None:
    entry, rt, _, _ = await _enabled(hass)
    board = await rt.async_scoreboard()
    assert isinstance(board, dict) and rt.status()["scoreboard"] == (board or rt._scoreboard)


async def test_unload_while_starting_leaves_no_listeners(hass: HomeAssistant, config_dir) -> None:
    """Stopping while start-up is still awaiting must not leave timers or listeners behind."""
    entry, rt, _, _ = await _enabled(hass)
    await rt.async_stop()
    rt._stopped = False
    setup_kev = rt._setup_kev

    async def stop_meanwhile() -> None:
        await setup_kev()
        await rt.async_stop()

    rt._setup_kev = stop_meanwhile
    await rt._async_started()
    assert rt._unsubs == []

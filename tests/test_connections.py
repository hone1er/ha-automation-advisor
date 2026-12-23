"""Saved AI connections: adding, switching and deleting them, taking over the old settings, and that a
key never goes anywhere it was not entered for."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.automation_advisor.connections import BACKUP, DECISION, LLM, clean
from custom_components.automation_advisor.const import DOMAIN
from custom_components.automation_advisor.realtime.contract import System1Answer
from custom_components.automation_advisor.realtime.deciders import DecisionsError
from custom_components.automation_advisor.realtime.deciders.gemini import GeminiDecisions
from custom_components.automation_advisor.realtime.deciders.server import ServerDecisions

from .test_rt_brain import _light, _motion, gemini  # noqa: F401 - a fixture
from .test_rt_integration import LIGHT, _setup

KEY = "AIzaTestKey1234567890"
OLLAMA = {"type": "ollama", "url": "http://192.168.1.5:11434", "model": "qwen3:14b"}
SERVER = {"type": "decision_server", "url": "http://192.168.1.20:8000"}


@pytest.mark.parametrize("raw", [
    {"type": "nonsense"}, {}, {"type": "openai", "model": "x"}, {"type": "gemini_decisions"},
    {"type": "decision_server"}, {**OLLAMA, "url": "http://169.254.169.254"}, {**OLLAMA, "url": "file:///etc/passwd"},
    {**OLLAMA, "model": "../../secret"}, {**OLLAMA, "model": "a\nb"}, {**OLLAMA, "api_key": "a b"},
    {"type": "openai", "model": "x", "api_key": "k", "url": "http://api.example.com/v1"},
    {"type": "decision_server", "url": "http://decisions.example.com"},
    {"type": "ha_ai_task", "ai_task_entity": "light.kitchen"},
])
def test_a_wrong_connection_is_refused(raw) -> None:
    with pytest.raises(ValueError):
        clean(raw)


def test_a_key_stays_with_the_address_it_was_entered_for() -> None:
    old = clean({"type": "openai_compatible", "url": "http://192.168.1.9:1234/v1", "model": "m", "api_key": "k1"})
    assert clean({"model": "other"}, old)["api_key"] == "k1"
    assert clean({"url": "http://192.168.1.9:1234/v2"}, old)["api_key"] == "k1"
    for change in ({"url": "http://192.168.1.66:1234/v1"}, {"url": "https://192.168.1.9:1234/v1"},
                   {"type": "openai"}):
        with pytest.raises(ValueError, match="key"):
            clean(change, old)
    assert clean({"url": "https://ai.example.com/v1", "api_key": "k2"}, old)["api_key"] == "k2"


async def _ws(client, command: str, **extra):
    await client.send_json_auto_id({"type": f"{DOMAIN}/connections/{command}", **extra})
    return await client.receive_json()


async def test_panel_adds_switches_and_deletes(hass: HomeAssistant, config_dir, hass_ws_client, gemini) -> None:
    entry, on, _ = await _setup(hass)
    manager = entry.runtime_data
    client = await hass_ws_client(hass)
    before = json.dumps(dict(entry.options))

    msg = await _ws(client, "save", connection=OLLAMA, use=["llm"])
    home = msg["result"]["id"]
    msg = await _ws(client, "save", connection={"type": "gemini_decisions", "api_key": KEY}, use=["decision"])
    cloud = msg["result"]["id"]
    assert msg["result"]["active"] == {"llm": home, "decision": cloud, "backup": None, "decision_backup": None}
    by_id = {c["id"]: c for c in msg["result"]["connections"]}
    assert by_id[home]["is_local"] and not by_id[cloud]["is_local"] and by_id[cloud]["has_key"]
    assert KEY not in json.dumps(msg) and "api_key" not in by_id[cloud]
    assert manager._provider_config().model == "qwen3:14b"
    assert manager.realtime.status(0)["decider"]["id"] == cloud and KEY not in json.dumps(manager.realtime.status())

    # any LLM can also decide; a decision model cannot write
    assert (await _ws(client, "use", job="decision", connection_id=home))["result"]["active"]["decision"] == home
    assert manager.realtime.brain.client.name == "Ollama" or manager.realtime.brain.client.model == "qwen3:14b"
    assert not (await _ws(client, "use", job="llm", connection_id=cloud))["success"]
    # the model that runs the home cannot vanish; the others can
    msg = await _ws(client, "delete", connection_id=home)
    assert not msg["success"] and "pick another" in msg["error"]["message"]
    await _ws(client, "use", job="decision", connection_id="local")
    assert manager.realtime.brain is None
    msg = await _ws(client, "delete", connection_id=home)
    assert msg["result"]["active"]["llm"] is None and not manager._is_ai_configured(manager._provider_config())
    assert json.dumps(dict(entry.options)) == before  # nothing was reloaded or written to the entry


async def test_commands_are_for_admins_and_limited(hass: HomeAssistant, config_dir, hass_ws_client,
                                                   hass_read_only_access_token) -> None:
    await _setup(hass)
    guest = await hass_ws_client(hass, hass_read_only_access_token)
    for command, extra in (("list", {}), ("save", {"connection": OLLAMA}), ("test", {"connection": OLLAMA}),
                           ("use", {"job": "llm", "connection_id": None}), ("models", {"connection": OLLAMA}),
                           ("delete", {"connection_id": "x"})):
        assert (await _ws(guest, command, **extra))["error"]["code"] == "unauthorized", command
    admin = await hass_ws_client(hass)
    assert not (await _ws(admin, "save", connection={**OLLAMA, "url": "h" * 600}))["success"]
    assert not (await _ws(admin, "save", connection={**OLLAMA, "extra": 1}))["success"]


async def test_testing_a_connection(hass: HomeAssistant, config_dir, hass_ws_client, aioclient_mock) -> None:
    await _setup(hass)
    client = await hass_ws_client(hass)
    aioclient_mock.get("http://192.168.1.5:11434/api/tags", json={"models": [{"name": "qwen3:14b"}]})
    msg = await _ws(client, "test", connection=OLLAMA)
    assert msg["result"]["ok"] and msg["result"]["is_local"]
    assert (await _ws(client, "models", connection=OLLAMA))["result"] == ["qwen3:14b"]
    msg = await _ws(client, "test", connection={**OLLAMA, "model": "gone"})
    assert not msg["result"]["ok"] and "no chat model called gone" in msg["result"]["error"]

    ask = AsyncMock(side_effect=DecisionsError(f"refused {KEY}", 403))
    with patch.object(GeminiDecisions, "_answer", ask):
        msg = await _ws(client, "test", connection={"type": "gemini_decisions", "api_key": KEY})
    assert not msg["result"]["ok"] and KEY not in json.dumps(msg)


async def test_ollama_with_a_decision_model(hass: HomeAssistant, config_dir, hass_ws_client, aioclient_mock) -> None:
    """It answers the same questions as any decision server, once a model is named."""
    await _setup(hass)
    client = await hass_ws_client(hass)
    aioclient_mock.get("http://192.168.1.5:11434/api/tags", json={"models": [
        {"name": "decider:latest", "capabilities": ["decision"]}, {"name": "embed", "capabilities": ["embedding"]},
        {"name": "qwen3:14b", "capabilities": ["completion", "tools"]}]})
    aioclient_mock.post("http://192.168.1.5:11434/v1/systemone", status=400, json={"error": "model is required"})
    server = {"type": "decision_server", "url": "http://192.168.1.5:11434"}
    for url in (server["url"], server["url"] + "/v1", server["url"] + "/v1/systemone"):
        assert (await _ws(client, "models", connection={**server, "url": url}))["result"] == ["decider:latest"]
    assert (await _ws(client, "models", connection=OLLAMA))["result"] == ["qwen3:14b"]
    result = (await _ws(client, "test", connection=server))["result"]
    assert not result["ok"] and result["suggested"] == "decider:latest" and result["error"] == "Pick a model"
    result = (await _ws(client, "test", connection={**server, "model": "qwen3:14b"}))["result"]
    assert not result["ok"] and "suggested" not in result


async def test_a_decision_server_without_a_list(hass: HomeAssistant, config_dir, hass_ws_client, aioclient_mock
                                                ) -> None:
    await _setup(hass)
    client = await hass_ws_client(hass)
    aioclient_mock.get("http://192.168.1.5:8000/api/tags", status=404, text="no such page")
    server = {"type": "decision_server", "url": "http://192.168.1.5:8000"}
    assert (await _ws(client, "models", connection=server))["result"] == []


async def test_loading_the_model_is_not_held_against_it(hass: HomeAssistant, config_dir, hass_ws_client) -> None:
    await _setup(hass)
    client = await hass_ws_client(hass)
    waits = [0.25, 0, 0.25, 0.25]

    async def answer(self, state, questions):
        await asyncio.sleep(waits.pop(0))
        return {"d0_on": System1Answer("d0_on", "noul", probs={"true": 0.9, "false": 0.1})}, 0

    with patch.object(ServerDecisions, "_answer", answer), patch(
            "custom_components.automation_advisor.connections.SLOW_DECISION_S", 0.2):
        for note in (False, True):  # slow the first time only, and slow every time
            result = (await _ws(client, "test", connection={"type": "decision_server",
                                                            "url": "http://192.168.1.5:8000"}))["result"]
            assert result["ok"] and ("note" in result) is note
    assert not waits


async def test_a_decision_model_is_tested_with_a_real_room(
        hass: HomeAssistant, config_dir, hass_ws_client, gemini) -> None:  # noqa: F811
    await _setup(hass)
    client = await hass_ws_client(hass)
    conn = {"type": "gemini_decisions", "api_key": KEY}
    result = (await _ws(client, "test", connection=conn))["result"]
    assert result["ok"] and "note" not in result
    assert len(gemini.requests[-1]["questions"]) >= 6 and len(gemini.rooms[-1]["room"]["devices"]) == 3

    with patch("custom_components.automation_advisor.connections.SLOW_DECISION_S", -1):
        result = (await _ws(client, "test", connection=conn))["result"]
    assert result["ok"] and "slow for a light switch" in result["note"]

    gemini.error = DecisionsError("no answer within 4 s", slow=True)
    result = (await _ws(client, "test", connection=conn))["result"]
    assert not result["ok"] and "too slow for live control" in result["error"]


async def test_what_was_planned_survives_a_switch(hass: HomeAssistant, config_dir, gemini) -> None:
    from .test_rt_brain import _start

    entry, rt, on, _ = await _start(hass)
    await _motion(hass, "on")
    _light(hass, "on", on[0])
    await _motion(hass, "off")
    planned = rt.brain._due[LIGHT].due
    old = rt.brain
    await entry.runtime_data.connections.async_add(
        {"type": "gemini_decisions", "name": "Other", "api_key": KEY + "2"}, (DECISION,))
    assert rt.brain is not old and rt.brain._due[LIGHT].due == planned and old._timer is None


OLD_OPTIONS = {"interval_hours": 0, "ai_provider": "ollama", "ai_url": "http://192.168.1.5:11434",
               "ai_model": "qwen3:14b", "ai_api_key": "", "ai_task_entity": None, "ai_num_ctx": 16384,
               "ai_think": False, "excluded_entities": ["light.printer"]}
OLD_REALTIME = {"enabled": True, "shadow": True, "brain": "gemini", "graph": None, "stages": {"light:light.kitchen": 2},
                "gemini": {"api_key": KEY, "notes": "Dim after 11", "min_confidence": 0.7, "fallback_local": True},
                "gemini_live_domains": ["light", "fan"], "live_domains": ["light"],
                "kev": {"url": "http://192.168.1.20:8009", "model": "kev-latest", "allow_remote": False},
                "handoffs": {"presence|light.kitchen|light.turn_on": {"status": "dismissed", "ts": 1.0}}}


async def _old_install(hass: HomeAssistant, hass_storage, data) -> MockConfigEntry:
    from homeassistant.components.automation import DOMAIN as AUTOMATION_DOMAIN
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(hass, AUTOMATION_DOMAIN, {})
    hass_storage[f"{DOMAIN}.realtime"] = {"version": 1, "minor_version": 1, "key": f"{DOMAIN}.realtime",
                                          "data": json.loads(json.dumps(data))}
    entry = MockConfigEntry(domain=DOMAIN, title="Jarvis", options=dict(OLD_OPTIONS))
    entry.add_to_hass(hass)
    er.async_get(hass).async_get_or_create("binary_sensor", DOMAIN, f"{entry.entry_id}_realtime_kev_online",
                                           config_entry=entry)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_the_old_settings_are_taken_over_once(hass: HomeAssistant, config_dir, hass_storage, gemini) -> None:
    entry = await _old_install(hass, hass_storage, OLD_REALTIME)
    manager = entry.runtime_data

    def check(manager) -> None:
        c, rt = manager.connections, manager.realtime
        assert (c.active(DECISION)["type"], c.active(DECISION)["model"], c.active(DECISION)["api_key"]) == (
            "gemini_decisions", "gemini-decision-2", KEY)
        assert c.llm_config().provider_type == "ollama" and c.llm_config().model == "qwen3:14b"
        assert c.llm_config(BACKUP).model == "gemini-helium" and c.llm_config(BACKUP).api_key == KEY
        assert sorted(x["type"] for x in c.public()["connections"]) == [
            "decision_server", "gemini_decisions", "google", "ollama"]
        assert rt.data["enabled"] and rt.data["shadow"] and rt.brain is not None
        assert (rt.brain.notes, rt.brain.min_confidence, rt.brain.fallback_local) == ("Dim after 11", 0.7, True)
        assert set(rt.status()["live_domains"]) == {"light", "fan"}
        assert rt.data["handoffs"] and not {"brain", "gemini", "kev", "stages", "gemini_live_domains"} & set(rt.data)

    check(manager)
    assert not [k for k in entry.options if k.startswith("ai_")]
    assert entry.options["excluded_entities"] == ["light.printer"]
    assert KEY not in json.dumps(hass_storage[f"{DOMAIN}.realtime"])
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("binary_sensor", DOMAIN, f"{entry.entry_id}_realtime_kev_online") is None
    assert hass.states.get("binary_sensor.automation_advisor_decision_model_online").state == "on"

    assert await hass.config_entries.async_reload(entry.entry_id)  # a second start changes nothing
    await hass.async_block_till_done()
    check(entry.runtime_data)


async def test_live_control_that_borrowed_the_google_key(hass: HomeAssistant, config_dir, hass_storage, gemini) -> None:
    data = {**OLD_REALTIME, "gemini": {"write_fallback": False}, "kev": None}
    with patch.dict(OLD_OPTIONS, {"ai_provider": "google", "ai_url": "", "ai_model": "gemini-helium",
                                  "ai_api_key": KEY}):
        entry = await _old_install(hass, hass_storage, data)
    c = entry.runtime_data.connections
    assert c.active(DECISION)["api_key"] == KEY and c.active(BACKUP) is None
    assert c.llm_config(LLM).model == "gemini-helium"


async def test_nothing_was_set_up_before(hass: HomeAssistant, config_dir) -> None:
    entry, _, _ = await _setup(hass)
    c = entry.runtime_data.connections
    assert c.public()["connections"] == [] and entry.runtime_data.realtime.status()["decider"]["id"] == "local"
    assert hass.states.get("binary_sensor.automation_advisor_decision_model_online").state == "unavailable"

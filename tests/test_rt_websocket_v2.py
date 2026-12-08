"""Websocket integration tests for Live Control v2 actions."""

from __future__ import annotations

from homeassistant.core import HomeAssistant

from custom_components.automation_advisor.const import DOMAIN

from .test_rt_integration import LIGHT, _setup


_NEXT_ID = [0]


async def _ws_control(client, action: str, **extra):
    _NEXT_ID[0] += 1
    await client.send_json({"id": _NEXT_ID[0], "type": f"{DOMAIN}/realtime/control", "action": action, **extra})
    return await client.receive_json()


async def test_ws_v2_modes_intents_stages_yaml_and_rollback(
    hass: HomeAssistant, config_dir, hass_ws_client
) -> None:
    entry, _, _ = await _setup(hass)
    client = await hass_ws_client(hass)

    # Home mode
    msg = await _ws_control(client, "set_home_mode", mode="sleep")
    assert msg["success"] is True
    assert msg["result"]["status"]["home_mode"] == "sleep"

    # Room mode
    msg = await _ws_control(client, "set_room_mode", area_id="kitchen", mode="shadow")
    assert msg["success"] is True
    assert msg["result"]["status"]["room_modes"]["kitchen"] == "shadow"

    # Stage 1 -> 2 -> 3
    msg = await _ws_control(client, "set_stage", root=f"light:{LIGHT}", stage=3)
    assert msg["success"] is True
    r = msg["result"]["status"]["roots"][0]
    assert r["stage"] == 3

    # Live domains toggle
    msg = await _ws_control(client, "set_live_domains", domains=["light", "fan"])
    assert msg["success"] is True
    assert set(msg["result"]["status"]["live_domains"]) == {"light", "fan"}

    # Intents
    msg = await _ws_control(client, "set_intent", key="guests", minutes=90)
    assert msg["success"] is True
    assert "guests" in msg["result"]["status"]["intents"]
    msg = await _ws_control(client, "clear_intent", key="guests")
    assert msg["success"] is True
    assert "guests" not in msg["result"]["status"]["intents"]

    # Export static HA YAML escape hatch
    msg = await _ws_control(client, "export_yaml", root=f"light:{LIGHT}")
    assert msg["success"] is True
    assert msg["result"]["result"]["config"] is not None

    # Export Kev JSONL
    msg = await _ws_control(client, "export_kev")
    assert msg["success"] is True
    assert "train" in msg["result"]["result"]

    # Feedback wrong updates posterior immediately
    msg = await _ws_control(client, "feedback_wrong", root=f"light:{LIGHT}", target=LIGHT)
    assert msg["success"] is True

    # Reset then rollback
    await _ws_control(client, "reset")
    msg = await _ws_control(client, "rollback")
    assert msg["success"] is True

    # Export real-home catalog JSON
    msg = await _ws_control(client, "export_catalog")
    assert msg["success"] is True
    assert "catalog" in msg["result"]["result"]
    assert LIGHT in msg["result"]["result"]["catalog"]["entities"]

    # Scoreboard action + status field
    msg = await _ws_control(client, "scoreboard")
    assert msg["success"] is True
    assert f"light:{LIGHT}" in msg["result"]["result"]["roots"]
    assert msg["result"]["status"]["scoreboard"] is not None

    # Takeover candidates list
    msg = await _ws_control(client, "takeover_candidates")
    assert msg["success"] is True
    assert isinstance(msg["result"]["result"]["candidates"], list)

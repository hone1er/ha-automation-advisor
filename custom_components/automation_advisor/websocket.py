"""Websocket commands used by the sidebar panel."""

from __future__ import annotations

from typing import Any

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from ._compat import vol
from .const import (
    ACTION_DISMISS,
    ACTION_RESTORE,
    APPLY_ACTIONS,
    DOMAIN,
    FEEDBACK_REASONS,
    SIGNAL_LIVE,
    SIGNAL_UPDATED,
)
from .security import redact_secrets


def _manager(hass: HomeAssistant):
    entries = hass.config_entries.async_loaded_entries(DOMAIN)
    return entries[0].runtime_data if entries else None


def _send_error(
    connection: websocket_api.ActiveConnection,
    msg_id: int,
    code: str,
    message: str,
    manager: Any = None,
) -> None:
    secrets = manager._secrets() if manager is not None and hasattr(manager, "_secrets") else ()
    connection.send_error(msg_id, code, redact_secrets(str(message), secrets))


@callback
def async_register_commands(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, ws_list)
    websocket_api.async_register_command(hass, ws_decide)
    websocket_api.async_register_command(hass, ws_run)
    websocket_api.async_register_command(hass, ws_cancel)
    websocket_api.async_register_command(hass, ws_feedback)
    websocket_api.async_register_command(hass, ws_test_provider)
    websocket_api.async_register_command(hass, ws_subscribe)
    websocket_api.async_register_command(hass, ws_clear)
    websocket_api.async_register_command(hass, ws_live)
    websocket_api.async_register_command(hass, ws_edit)
    websocket_api.async_register_command(hass, ws_automations)
    websocket_api.async_register_command(hass, ws_fix)
    websocket_api.async_register_command(hass, ws_devices)
    websocket_api.async_register_command(hass, ws_build)


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/list"})
@callback
def ws_list(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    manager = _manager(hass)
    if manager is None:
        _send_error(connection, msg["id"], "not_loaded", "Jarvis is not set up")
        return
    connection.send_result(msg["id"], manager.snapshot())


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/decide",
        vol.Required("suggestion_id"): vol.All(str, vol.Length(min=1, max=128)),
        vol.Required("action"): vol.In([*APPLY_ACTIONS, ACTION_DISMISS, ACTION_RESTORE]),
    }
)
@websocket_api.async_response
async def ws_decide(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    manager = _manager(hass)
    if manager is None:
        _send_error(connection, msg["id"], "not_loaded", "Jarvis is not set up")
        return
    try:
        rec = await manager.async_decide(msg["suggestion_id"], msg["action"])
    except HomeAssistantError as err:
        _send_error(connection, msg["id"], "failed", str(err), manager)
        return
    except Exception as err:  # noqa: BLE001 - surface redacted errors over WS
        _send_error(connection, msg["id"], "failed", f"{type(err).__name__}: {err}", manager)
        return
    connection.send_result(msg["id"], rec)


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/run"})
@websocket_api.async_response
async def ws_run(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    manager = _manager(hass)
    if manager is None:
        _send_error(connection, msg["id"], "not_loaded", "Jarvis is not set up")
        return
    try:
        stats = await manager.async_run()
    except Exception as err:  # noqa: BLE001 - surface analysis errors in the panel
        _send_error(connection, msg["id"], "failed", str(err), manager)
        return
    connection.send_result(msg["id"], {**stats, "report": manager.data.get("last_report")})


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/cancel"})
@websocket_api.async_response
async def ws_cancel(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    manager = _manager(hass)
    if manager is None:
        _send_error(connection, msg["id"], "not_loaded", "Jarvis is not set up")
        return
    cancelled = await manager.async_cancel_run()
    connection.send_result(msg["id"], {"cancelled": cancelled})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/feedback",
        vol.Required("suggestion_id"): vol.All(str, vol.Length(min=1, max=128)),
        vol.Required("rating"): vol.In(["positive", "negative"]),
        vol.Optional("reason"): vol.Any(None, vol.In(FEEDBACK_REASONS)),
        vol.Optional("note"): vol.Any(None, vol.All(str, vol.Length(max=500))),
    }
)
@websocket_api.async_response
async def ws_feedback(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    manager = _manager(hass)
    if manager is None:
        _send_error(connection, msg["id"], "not_loaded", "Jarvis is not set up")
        return
    try:
        result = await manager.async_feedback(
            msg["suggestion_id"],
            msg["rating"],
            reason=msg.get("reason"),
            note=msg.get("note"),
        )
    except HomeAssistantError as err:
        _send_error(connection, msg["id"], "failed", str(err), manager)
        return
    except Exception as err:  # noqa: BLE001 - surface redacted errors over WS
        _send_error(connection, msg["id"], "failed", f"{type(err).__name__}: {err}", manager)
        return
    connection.send_result(msg["id"], result)


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/test_provider"})
@websocket_api.async_response
async def ws_test_provider(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    manager = _manager(hass)
    if manager is None:
        _send_error(connection, msg["id"], "not_loaded", "Jarvis is not set up")
        return
    try:
        result = await manager.async_test_provider()
    except Exception as err:  # noqa: BLE001 - surface redacted errors over WS
        _send_error(connection, msg["id"], "failed", f"{type(err).__name__}: {err}", manager)
        return
    connection.send_result(msg["id"], result)


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/subscribe"})
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    @callback
    def updated() -> None:
        connection.send_message(websocket_api.event_message(msg["id"], {"updated": True}))

    connection.subscriptions[msg["id"]] = async_dispatcher_connect(hass, SIGNAL_UPDATED, updated)
    connection.send_result(msg["id"])


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/clear"})
@websocket_api.async_response
async def ws_clear(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    manager = _manager(hass)
    if manager is None:
        _send_error(connection, msg["id"], "not_loaded", "Jarvis is not set up")
        return
    if manager.running:
        _send_error(connection, msg["id"], "busy", "An analysis is running; try again when it finishes", manager)
        return
    connection.send_result(msg["id"], {"removed": await manager.async_clear()})


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/live"})
@callback
def ws_live(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Stream the running analysis: steps, and the AI's thinking and answer as they arrive."""

    @callback
    def send() -> None:
        manager = _manager(hass)
        connection.send_message(
            websocket_api.event_message(msg["id"], {"live": manager.live if manager else None})
        )

    connection.subscriptions[msg["id"]] = async_dispatcher_connect(hass, SIGNAL_LIVE, send)
    connection.send_result(msg["id"])
    send()


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/edit",
        vol.Required("suggestion_id"): vol.All(str, vol.Length(min=1, max=128)),
        vol.Exclusive("yaml", "how"): vol.All(str, vol.Length(max=65536)),
        vol.Exclusive("instruction", "how"): vol.All(str, vol.Length(max=2000)),
    }
)
@websocket_api.async_response
async def ws_edit(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Edit one suggestion: {"yaml": "..."} by hand, or {"instruction": "..."} via the AI."""
    manager = _manager(hass)
    if manager is None:
        _send_error(connection, msg["id"], "not_loaded", "Jarvis is not set up")
        return
    try:
        rec = await manager.async_edit(
            msg["suggestion_id"],
            yaml_text=msg.get("yaml"),
            instruction=msg.get("instruction"),
        )
    except HomeAssistantError as err:
        _send_error(connection, msg["id"], "failed", str(err), manager)
        return
    except Exception as err:  # noqa: BLE001 - AI or network trouble: tell the panel
        _send_error(connection, msg["id"], "failed", f"{type(err).__name__}: {err}", manager)
        return
    connection.send_result(msg["id"], rec)


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/automations"})
@websocket_api.async_response
async def ws_automations(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    manager = _manager(hass)
    if manager is None:
        _send_error(connection, msg["id"], "not_loaded", "Jarvis is not set up")
        return
    try:
        autos_list = await manager.async_automation_list()
    except HomeAssistantError as err:
        _send_error(connection, msg["id"], "failed", str(err), manager)
        return
    except Exception as err:  # noqa: BLE001 - surface redacted errors over WS
        _send_error(connection, msg["id"], "failed", f"{type(err).__name__}: {err}", manager)
        return
    connection.send_result(msg["id"], autos_list)


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/fix",
        vol.Required("automation"): vol.All(str, vol.Length(min=1, max=256)),
        vol.Required("problem"): vol.All(str, vol.Length(max=2000)),
    }
)
@websocket_api.async_response
async def ws_fix(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """'This automation does not do what I want: ...' -> a fix suggestion from the AI."""
    manager = _manager(hass)
    if manager is None:
        _send_error(connection, msg["id"], "not_loaded", "Jarvis is not set up")
        return
    try:
        rec = await manager.async_fix(msg["automation"], msg["problem"])
    except HomeAssistantError as err:
        _send_error(connection, msg["id"], "failed", str(err), manager)
        return
    except Exception as err:  # noqa: BLE001 - AI or network trouble
        _send_error(connection, msg["id"], "failed", f"{type(err).__name__}: {err}", manager)
        return
    connection.send_result(msg["id"], rec)


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/devices"})
@websocket_api.async_response
async def ws_devices(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    manager = _manager(hass)
    if manager is None:
        _send_error(connection, msg["id"], "not_loaded", "Jarvis is not set up")
        return
    try:
        devices = await manager.async_device_list()
    except HomeAssistantError as err:
        _send_error(connection, msg["id"], "failed", str(err), manager)
        return
    except Exception as err:  # noqa: BLE001 - surface redacted errors over WS
        _send_error(connection, msg["id"], "failed", f"{type(err).__name__}: {err}", manager)
        return
    connection.send_result(msg["id"], devices)


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/build",
        vol.Required("request"): vol.All(str, vol.Length(max=2000)),
        vol.Optional("device_id"): vol.Any(None, vol.All(str, vol.Length(max=256))),
    }
)
@websocket_api.async_response
async def ws_build(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """'Set this up for me' -> automation suggestion(s) from the AI."""
    manager = _manager(hass)
    if manager is None:
        _send_error(connection, msg["id"], "not_loaded", "Jarvis is not set up")
        return
    try:
        result = await manager.async_build(msg["request"], msg.get("device_id") or None)
    except HomeAssistantError as err:
        _send_error(connection, msg["id"], "failed", str(err), manager)
        return
    except Exception as err:  # noqa: BLE001 - surface redacted errors over WS
        _send_error(connection, msg["id"], "failed", f"{type(err).__name__}: {err}", manager)
        return
    connection.send_result(msg["id"], result)

"""Websocket commands used by the sidebar panel."""

from __future__ import annotations

from typing import Any

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from ._compat import vol
from .connections import JOBS, TYPES as CONNECTION_TYPES
from .const import (
    ACTION_DISMISS,
    ACTION_RESTORE,
    APPLY_ACTIONS,
    DOMAIN,
    FEEDBACK_REASONS,
    SIGNAL_LIVE,
    SIGNAL_REALTIME,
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
    for command in CONNECTION_COMMANDS:
        websocket_api.async_register_command(hass, command)
    websocket_api.async_register_command(hass, ws_subscribe)
    websocket_api.async_register_command(hass, ws_clear)
    websocket_api.async_register_command(hass, ws_live)
    websocket_api.async_register_command(hass, ws_edit)
    websocket_api.async_register_command(hass, ws_automations)
    websocket_api.async_register_command(hass, ws_fix)
    websocket_api.async_register_command(hass, ws_devices)
    websocket_api.async_register_command(hass, ws_build)
    websocket_api.async_register_command(hass, ws_rt_status)
    websocket_api.async_register_command(hass, ws_rt_subscribe)
    websocket_api.async_register_command(hass, ws_rt_control)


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


# ------------------------------------------------------------------ AI connections (AI models tab)

ID = vol.All(str, vol.Length(min=1, max=64))
CONNECTION = {
    vol.Optional("id"): ID,
    vol.Optional("type"): vol.In(tuple(CONNECTION_TYPES)),
    vol.Optional("name"): vol.All(str, vol.Length(max=60)),
    vol.Optional("url"): vol.All(str, vol.Length(max=500)),
    vol.Optional("model"): vol.All(str, vol.Length(max=160)),
    vol.Optional("api_key"): vol.All(str, vol.Length(max=512)),
    vol.Optional("ai_task_entity"): vol.All(str, vol.Length(max=255)),
    vol.Optional("num_ctx"): vol.All(int, vol.Range(2048, 131072)),
    vol.Optional("think"): bool,
}


def _connection_command(action: str, fields: dict[Any, Any] | None = None):
    """A command on the saved connections. The answer never holds an API key."""

    def wrap(func):
        @websocket_api.require_admin
        @websocket_api.websocket_command(
            {vol.Required("type"): f"{DOMAIN}/connections/{action}", **(fields or {})})
        @websocket_api.async_response
        async def command(hass: HomeAssistant, connection: websocket_api.ActiveConnection,
                          msg: dict[str, Any]) -> None:
            manager = _manager(hass)
            if manager is None:
                _send_error(connection, msg["id"], "not_loaded", "Jarvis is not set up")
                return
            try:
                result = await func(manager.connections, msg)
            except Exception as err:  # noqa: BLE001 - surface redacted errors over WS
                typed = (msg.get("connection") or {}).get("api_key")
                _send_error(connection, msg["id"], "failed",
                            redact_secrets(str(err) or type(err).__name__, (typed,) if typed else ()), manager)
                return
            connection.send_result(msg["id"], result)

        return command

    return wrap


@_connection_command("list")
async def ws_connections_list(connections, msg):
    return connections.public()


@_connection_command("save", {vol.Required("connection"): CONNECTION,
                              vol.Optional("use", default=[]): vol.All([vol.In(JOBS)], vol.Length(max=3))})
async def ws_connections_save(connections, msg):
    conn_id = await connections.async_add(msg["connection"], tuple(msg["use"]))
    return {"id": conn_id, **connections.public()}


@_connection_command("delete", {vol.Required("connection_id"): ID})
async def ws_connections_delete(connections, msg):
    await connections.async_delete(msg["connection_id"])
    return connections.public()


@_connection_command("use", {vol.Required("job"): vol.In(JOBS), vol.Required("connection_id"): vol.Any(None, ID)})
async def ws_connections_use(connections, msg):
    await connections.async_use(msg["job"], msg["connection_id"])
    return connections.public()


@_connection_command("models", {vol.Required("connection"): CONNECTION})
async def ws_connections_models(connections, msg):
    return await connections.async_models(msg["connection"])


@_connection_command("test", {vol.Required("connection"): CONNECTION, vol.Optional("job"): vol.In(JOBS)})
async def ws_connections_test(connections, msg):
    return await connections.async_test(msg["connection"], msg.get("job"))


CONNECTION_COMMANDS = (ws_connections_list, ws_connections_save, ws_connections_delete, ws_connections_use,
                       ws_connections_models, ws_connections_test)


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


# ------------------------------------------------------------------ real-time AI control


def _realtime(hass: HomeAssistant, connection, msg):
    manager = _manager(hass)
    if manager is None:
        connection.send_error(msg["id"], "not_loaded", "Automation Advisor is not set up")
        return None
    return manager.realtime


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/realtime/status",
                                  vol.Optional("records", default=50): vol.All(int, vol.Range(0, 500))})
@callback
def ws_rt_status(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    if (rt := _realtime(hass, connection, msg)) is not None:
        connection.send_result(msg["id"], rt.status(msg["records"]))


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/realtime/subscribe"})
@callback
def ws_rt_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    @callback
    def updated() -> None:
        connection.send_message(websocket_api.event_message(msg["id"], {"updated": True}))

    connection.subscriptions[msg["id"]] = async_dispatcher_connect(hass, SIGNAL_REALTIME, updated)
    connection.send_result(msg["id"])


SHORT = vol.All(str, vol.Length(max=255))
RT_ACTIONS = (
    "enable", "disable", "shadow_on", "shadow_off", "propose", "apply_proposal",
    "discard_proposal", "train", "reset", "clear_hold",
    "rollback", "set_room_mode", "set_device_mode", "set_home_mode", "set_live_domains",
    "set_intent", "clear_intent", "feedback_wrong", "export_yaml",
    "takeover_candidates", "takeover_preview",
    "takeover", "revert_takeover", "configure_decider",
)


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/realtime/control",
        vol.Required("action"): vol.In(RT_ACTIONS),
        vol.Optional("request"): vol.All(str, vol.Length(max=2000)),
        vol.Optional("entity_id"): SHORT,
        vol.Optional("use_dsl"): bool,
        vol.Optional("area_id"): SHORT,
        vol.Optional("mode"): SHORT,
        vol.Optional("root"): vol.All(str, vol.Length(max=300)),
        vol.Optional("target"): SHORT,
        vol.Optional("domains"): vol.All([SHORT], vol.Length(max=20)),
        vol.Optional("version"): vol.Any(int, None),
        vol.Optional("key"): SHORT,
        vol.Optional("minutes"): vol.All(vol.Coerce(float), vol.Range(0, 43200)),
        vol.Optional("ts"): vol.Coerce(float),
        vol.Optional("auto_heal"): bool,
        vol.Optional("automation"): SHORT,
        vol.Optional("notes"): vol.All(str, vol.Length(max=4000)),
        vol.Optional("min_confidence"): vol.All(vol.Coerce(float), vol.Range(0.5, 0.95)),
        vol.Optional("fallback_local"): bool,
    }
)
@websocket_api.async_response
async def ws_rt_control(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Control real-time AI: enable/shadow, modes, intents, the decision model's settings, rollback, takeover,
    feedback."""
    if (rt := _realtime(hass, connection, msg)) is None:
        return
    if not rt.supported:
        connection.send_error(msg["id"], "unsupported",
                              "Live control works only when Jarvis runs inside this Home Assistant")
        return
    action, result = msg["action"], None
    try:
        if action in ("enable", "disable"):
            await rt.async_set(enabled=action == "enable")
        elif action in ("shadow_on", "shadow_off"):
            await rt.async_set(shadow=action == "shadow_on")
        elif action == "propose":
            kw: dict[str, Any] = {}
            if "use_dsl" in msg:
                kw["use_dsl"] = msg["use_dsl"]
            if msg.get("area_id"):
                kw["area_id"] = msg["area_id"]
            result = await rt.async_propose(msg.get("request"), **kw)
        elif action == "apply_proposal":
            await rt.async_apply_proposal()
        elif action == "discard_proposal":
            await rt.async_discard_proposal()
        elif action == "train":
            result = await rt.async_train()
        elif action == "reset":
            await rt.async_reset()
        elif action == "clear_hold":
            rt.clear_hold(msg.get("entity_id", ""))
        elif action == "rollback":
            result = await rt.async_rollback(msg.get("version"))
        elif action == "set_room_mode":
            await rt.async_set_room_mode(msg.get("area_id", ""), msg.get("mode", "auto"))
        elif action == "set_device_mode":
            await rt.async_set_device_mode(msg.get("entity_id", ""), msg.get("mode", ""))
        elif action == "set_home_mode":
            await rt.async_set_home_mode(msg.get("mode", "auto"))
        elif action == "set_live_domains":
            await rt.async_set_live_domains(list(msg.get("domains") or []))
        elif action == "set_intent":
            await rt.async_set_intent(msg.get("key", ""), float(msg.get("minutes", 60.0)))
        elif action == "clear_intent":
            await rt.async_clear_intent(msg.get("key", ""))
        elif action == "feedback_wrong":
            result = await rt.async_feedback_wrong(
                msg.get("root", ""),
                msg.get("target", ""),
                ts=msg.get("ts"),
                auto_heal=bool(msg.get("auto_heal", False)),
            )
        elif action == "export_yaml":
            result = rt.export_root_yaml(msg.get("root", ""))
        elif action == "takeover_candidates":
            result = await rt.async_takeover_candidates()
        elif action == "takeover_preview":
            result = await rt.async_takeover_preview(msg.get("automation", ""))
        elif action == "takeover":
            result = await rt.async_takeover_automation(msg.get("automation", ""))
        elif action == "revert_takeover":
            result = await rt.async_revert_takeover(msg.get("automation", ""))
        elif action == "configure_decider":
            await rt.async_configure_decider(**{k: msg[k] for k in (
                "notes", "min_confidence", "fallback_local") if k in msg})
    except (ValueError, HomeAssistantError, AttributeError) as err:
        _send_error(connection, msg["id"], "failed", str(err), _manager(hass))
        return
    connection.send_result(msg["id"], {"result": result, "status": rt.status(0)})

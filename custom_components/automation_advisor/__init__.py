"""Jarvis (Automation Advisor): learns from your manual switching and suggests automations."""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path

from homeassistant.components import frontend, panel_custom
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_admin_service

from ._compat import vol
from .const import (
    ACTION_DISMISS,
    ACTION_RESTORE,
    APPLY_ACTIONS,
    DOMAIN,
    PANEL_COMPONENT,
    PANEL_JS_URL,
    PANEL_URL,
    TITLE,
)
from .manager import AdvisorManager
from .websocket import async_register_commands

_LOGGER = logging.getLogger(__name__)
PLATFORMS = [Platform.BINARY_SENSOR, Platform.SELECT, Platform.SENSOR, Platform.SWITCH]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type AdvisorConfigEntry = ConfigEntry[AdvisorManager]


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    async_register_commands(hass)

    async def run(call: ServiceCall) -> ServiceResponse:
        return await _manager(hass).async_run()

    async def decide(call: ServiceCall) -> ServiceResponse:
        rec = await _manager(hass).async_decide(call.data["suggestion_id"], call.data["action"])
        return {"status": rec["status"], "result": rec.get("result")}

    # Home Assistant lets every logged-in user call a plain service. These approve automations and steer
    # live control, so only administrators may (automations and scripts, which have no user, still can).
    async_register_admin_service(
        hass, DOMAIN, "run_analysis", run, schema=None, supports_response=SupportsResponse.OPTIONAL
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        "decide",
        decide,
        schema=vol.Schema(
            {
                vol.Required("suggestion_id"): cv.string,
                vol.Required("action"): vol.In([*APPLY_ACTIONS, ACTION_DISMISS, ACTION_RESTORE]),
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )

    async def _rt_call(coro) -> None:
        try:
            await coro
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err

    async def set_intent(call: ServiceCall) -> None:
        await _rt_call(_manager(hass).realtime.async_set_intent(call.data["key"], call.data["minutes"]))

    async def clear_intent(call: ServiceCall) -> None:
        await _rt_call(_manager(hass).realtime.async_clear_intent(call.data["key"]))

    async def set_room_mode(call: ServiceCall) -> None:
        await _rt_call(_manager(hass).realtime.async_set_room_mode(call.data["area_id"], call.data["mode"]))

    async_register_admin_service(hass, DOMAIN, "set_intent", set_intent, schema=vol.Schema({
        vol.Required("key"): cv.string,
        vol.Optional("minutes", default=60): vol.All(vol.Coerce(float), vol.Range(min=1, max=1440)),
    }))
    async_register_admin_service(hass, DOMAIN, "clear_intent", clear_intent,
                                 schema=vol.Schema({vol.Required("key"): cv.string}))
    async_register_admin_service(hass, DOMAIN, "set_room_mode", set_room_mode, schema=vol.Schema({
        vol.Required("area_id"): cv.string,
        vol.Required("mode"): vol.In(["auto", "shadow", "paused"]),
    }))
    return True


def _manager(hass: HomeAssistant) -> AdvisorManager:
    entries = hass.config_entries.async_loaded_entries(DOMAIN)
    if not entries:
        raise HomeAssistantError("Jarvis is not set up")
    return entries[0].runtime_data


async def async_setup_entry(hass: HomeAssistant, entry: AdvisorConfigEntry) -> bool:
    manager = AdvisorManager(hass, entry)
    await manager.async_start()
    entry.runtime_data = manager
    await _register_panel(hass)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_options_updated))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: AdvisorConfigEntry) -> bool:
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    await entry.runtime_data.async_stop()
    frontend.async_remove_panel(hass, PANEL_URL, warn_if_unknown=False)
    return ok


async def _options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def _register_panel(hass: HomeAssistant) -> None:
    key = f"{DOMAIN}_static"
    path = Path(__file__).parent / "frontend" / "automation-advisor-panel.js"
    if not hass.data.get(key):
        await hass.http.async_register_static_paths(
            [StaticPathConfig(PANEL_JS_URL, str(path), cache_headers=False)]
        )
        hass.data[key] = True
    if PANEL_URL in hass.data.get(frontend.DATA_PANELS, {}):
        return
    # A new address for every version of the file, so no browser keeps running an old panel after an update.
    build = await hass.async_add_executor_job(lambda: hashlib.sha256(path.read_bytes()).hexdigest()[:12])
    await panel_custom.async_register_panel(
        hass,
        frontend_url_path=PANEL_URL,
        webcomponent_name=PANEL_COMPONENT,
        sidebar_title=TITLE,
        sidebar_icon="mdi:lightbulb-auto-outline",
        module_url=f"{PANEL_JS_URL}?v={build}",
        require_admin=True,
    )

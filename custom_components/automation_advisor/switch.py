"""Switches for live control: the master switch and shadow mode (decide, don't act)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN, SIGNAL_REALTIME


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    if not entry.runtime_data.realtime.supported:
        return
    async_add_entities([AIControlSwitch(entry, "enabled"), AIControlSwitch(entry, "shadow")])


class AIControlSwitch(SwitchEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, entry, key: str) -> None:
        self._entry = entry
        self._key = key
        self._attr_translation_key = "ai_control" if key == "enabled" else "ai_control_shadow"
        self._attr_icon = "mdi:home-automation" if key == "enabled" else "mdi:eye-outline"
        self._attr_unique_id = f"{entry.entry_id}_realtime_{key}"
        # The ids dashboards and automations already use, whatever the name shown says.
        self.entity_id = f"switch.automation_advisor_{'ai_control' if key == 'enabled' else 'ai_control_shadow_mode'}"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "Automation Advisor",
            "entry_type": "service",
        }

    @property
    def _rt(self):
        return self._entry.runtime_data.realtime

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_REALTIME, self._update))

    @callback
    def _update(self) -> None:
        self.async_write_ha_state()

    @property
    def is_on(self) -> bool:
        return bool(self._rt.data.get(self._key))

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self._key != "enabled" or self._rt.engine is None:
            return None
        stats = self._rt.engine.stats()
        return {k: stats.get(k) for k in ("acted", "evaluations", "p95_ms", "roots") if k in stats}

    async def _admins_only(self) -> None:
        """Everybody may hold live control back; only an admin (or an automation) lets it loose."""
        user_id = self._context.user_id if self._context else None
        user = await self.hass.auth.async_get_user(user_id) if user_id else None
        if user_id and (user is None or not user.is_admin):
            raise Unauthorized(context=self._context, entity_id=self.entity_id)

    async def async_turn_on(self, **kwargs: Any) -> None:
        if self._key == "enabled":
            await self._admins_only()
        await self._rt.async_set(**{self._key: True})

    async def async_turn_off(self, **kwargs: Any) -> None:
        if self._key == "shadow":
            await self._admins_only()
        await self._rt.async_set(**{self._key: False})

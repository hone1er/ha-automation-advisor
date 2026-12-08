"""Is the System-1 model (Kev) reachable? Rooms at stage 2/3 fall back to the local learning
model while it is not, so this makes a silent fallback visible."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN, SIGNAL_REALTIME

ATTRS = ("url", "model", "configured", "offline_since", "hits", "misses", "entries", "refreshes",
         "last_error", "last_latency_ms")


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    if not entry.runtime_data.realtime.supported:
        return
    async_add_entities([KevOnlineSensor(entry)])


class KevOnlineSensor(BinarySensorEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "kev_online"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    def __init__(self, entry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_realtime_kev_online"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "Automation Advisor",
            "entry_type": "service",
        }
        self._last: tuple | None = None

    @property
    def _rt(self):
        return self._entry.runtime_data.realtime

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL_REALTIME, self._update))

    @callback
    def _update(self) -> None:
        snapshot = (self.is_on, self.available)
        if snapshot != self._last:  # SIGNAL_REALTIME fires on every decision: write only changes
            self._last = snapshot
            self.async_write_ha_state()

    @property
    def available(self) -> bool:
        return self._rt.kev is not None  # unavailable while no Kev server is configured

    @property
    def is_on(self) -> bool:
        return bool(self._rt.kev_online)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        status = self._rt._kev_status() or {}
        return {k: status.get(k) for k in ATTRS if k in status}

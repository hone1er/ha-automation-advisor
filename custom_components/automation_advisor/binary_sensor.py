"""Is the connected decision model answering? While it is not, live control does nothing new (or a
backup steps in), and this makes that visible."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN, SIGNAL_REALTIME

ATTRS = ("name", "model", "is_local", "down_since", "last_error", "median_latency_ms", "requests_today")


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    registry = er.async_get(hass)
    if old := registry.async_get_entity_id(  # before 0.9 there was one fixed decision server
            Platform.BINARY_SENSOR, DOMAIN, f"{entry.entry_id}_realtime_kev_online"):
        registry.async_remove(old)
    if entry.runtime_data.realtime.supported:
        async_add_entities([DecisionModelOnlineSensor(entry)])


class DecisionModelOnlineSensor(BinarySensorEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "decision_model_online"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    def __init__(self, entry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_decision_model_online"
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
        status = self._rt.decider_status()
        backup = status.get("backup") or {}
        snapshot = (self.is_on, self.available, status["id"], backup.get("name"), backup.get("last_error"))
        if snapshot != self._last:  # SIGNAL_REALTIME fires on every decision: write only changes
            self._last = snapshot
            self.async_write_ha_state()

    @property
    def available(self) -> bool:
        return self._rt.model_decides  # unavailable while the built-in model decides

    @property
    def is_on(self) -> bool:
        return bool(self._rt.decider_status().get("available"))

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        status = self._rt.decider_status()
        attrs = {k: status.get(k) for k in ATTRS if k in status}
        if backup := status.get("backup"):
            attrs.update(backup=backup["name"], backup_error=backup.get("last_error"))
        return attrs

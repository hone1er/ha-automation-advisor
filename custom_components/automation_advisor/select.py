"""Home mode select for real-time AI control (auto / awake / sleep / away / guest / movie /
vacation). Its state is read by the engine like any other entity (feature mode.<name>)."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN, SIGNAL_REALTIME
from .realtime.contract import HOME_MODES


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    if not entry.runtime_data.realtime.supported:
        return
    async_add_entities([HomeModeSelect(entry)])


class HomeModeSelect(SelectEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "home_mode"
    _attr_icon = "mdi:home-switch-outline"
    _attr_options = list(HOME_MODES)

    def __init__(self, entry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_realtime_home_mode"
        self._written: str | None = None
        # Fixed entity id: realtime/contract.HOME_MODE_ENTITY, which the context reads.
        self.entity_id = "select.automation_advisor_home_mode"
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
        if self.current_option != self._written:
            self.async_write_ha_state()

    @callback
    def async_write_ha_state(self) -> None:
        self._written = self.current_option
        super().async_write_ha_state()

    @property
    def current_option(self) -> str | None:
        mode = self._rt.data.get("home_mode") or "auto"
        return mode if mode in HOME_MODES else "auto"

    async def async_select_option(self, option: str) -> None:
        await self._rt.async_set_home_mode(option)
        self.async_write_ha_state()

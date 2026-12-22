"""Config, reconfigure, and options flow for Jarvis (Automation Advisor).

The AI models are not set up here but in the panel (tab "AI models", see connections.py), so there
is one place to add, test and switch them.
"""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers import selector

from ._compat import vol
from .const import (
    CONF_ALLOW_REMOTE_WRITE,
    CONF_EXCLUDED,
    CONF_IGNORE_EXISTING,
    CONF_INTERVAL_HOURS,
    CONF_LOOKBACK_DAYS,
    CONF_MIN_CONFIDENCE,
    CONF_MIN_OCCURRENCES,
    CONF_MODE,
    CONF_NOTIFY,
    CONF_OVERRIDE_WINDOW,
    CONF_PRIVACY_MODE,
    CONF_RETENTION_DAYS,
    CONF_RT_DEFER_AUTOMATIONS,
    CONF_RT_VACANCY_MIN,
    CONF_TOKEN,
    CONF_URL,
    CONF_VERIFY_SSL,
    DEFAULTS,
    DOMAIN,
    MODE_LOCAL,
    MODE_REMOTE,
    PRIVACY_ANONYMIZED,
    PRIVACY_STANDARD,
    TITLE,
)
from .security import redact_secrets, validate_endpoint_url
from .sources import RemoteAuthError, async_test_connection

URL_EXAMPLE = "http://homeassistant.local:8123"


def _number(lo: float, hi: float, step: float = 1, unit: str | None = None) -> selector.NumberSelector:
    config = selector.NumberSelectorConfig(
        min=lo, max=hi, step=step, mode=selector.NumberSelectorMode.BOX
    )
    if unit:
        config["unit_of_measurement"] = unit
    return selector.NumberSelector(config)


def _privacy_selector() -> selector.SelectSelector:
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=[
                {"value": PRIVACY_STANDARD, "label": "Standard (include entity names)"},
                {
                    "value": PRIVACY_ANONYMIZED,
                    "label": "Anonymized (pseudonymize people & trackers)",
                },
            ],
            mode=selector.SelectSelectorMode.DROPDOWN,
        )
    )


def _remote_schema(*, token_required: bool, verify_ssl: bool = True) -> vol.Schema:
    token = vol.Required(CONF_TOKEN) if token_required else vol.Optional(CONF_TOKEN)
    return vol.Schema(
        {
            vol.Required(CONF_URL): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.URL)
            ),
            token: selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
            ),
            vol.Required(CONF_VERIFY_SSL, default=verify_ssl): selector.BooleanSelector(),
        }
    )


OPTIONS_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_INTERVAL_HOURS): _number(0, 168, 1, "h"),
        vol.Required(CONF_LOOKBACK_DAYS): _number(3, 60, 1, "days"),
        vol.Required(CONF_MIN_OCCURRENCES): _number(3, 50, 1),
        vol.Required(CONF_MIN_CONFIDENCE): _number(0.5, 0.95, 0.05),
        vol.Required(CONF_OVERRIDE_WINDOW): _number(15, 900, 5, "s"),
        vol.Required(CONF_RETENTION_DAYS): _number(1, 365, 1, "days"),
        vol.Optional(CONF_PRIVACY_MODE): _privacy_selector(),
        vol.Required(CONF_EXCLUDED): selector.EntitySelector(
            selector.EntitySelectorConfig(multiple=True)
        ),
        vol.Required(CONF_NOTIFY): selector.BooleanSelector(),
        vol.Required(CONF_IGNORE_EXISTING): selector.BooleanSelector(),
        vol.Optional(CONF_RT_DEFER_AUTOMATIONS, default=DEFAULTS[CONF_RT_DEFER_AUTOMATIONS]):
            selector.BooleanSelector(),
        vol.Optional(CONF_RT_VACANCY_MIN, default=DEFAULTS[CONF_RT_VACANCY_MIN]): _number(1, 120, 1, "min"),
    }
)
REMOTE_OPTIONS = OPTIONS_SCHEMA.extend(
    {vol.Required(CONF_ALLOW_REMOTE_WRITE): selector.BooleanSelector()}
)


class AdvisorConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")
        return self.async_show_menu(step_id="user", menu_options=["local", "remote"])

    async def async_step_local(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_create_entry(
            title=TITLE, data={CONF_MODE: MODE_LOCAL}, options=dict(DEFAULTS)
        )

    async def _async_check_remote(
        self, user_input: dict[str, Any], placeholders: dict[str, str], saved: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, str]]:
        """Try the address and token: (entry data, info about that Home Assistant, form errors)."""
        verify_ssl = bool(user_input.get(CONF_VERIFY_SSL, True))
        try:
            url = validate_endpoint_url(user_input[CONF_URL], allow_private=True)
        except ValueError as err:
            placeholders["error"] = str(err)
            return {}, {}, {"base": "invalid_url"}
        token = str(user_input.get(CONF_TOKEN) or "").strip()
        if not token:
            if saved.get(CONF_URL) != url:  # never send the saved token to another address
                return {}, {}, {CONF_TOKEN: "token_again"}
            token = str(saved.get(CONF_TOKEN) or "")
        try:
            info = await async_test_connection(self.hass, url, token, verify_ssl)
        except RemoteAuthError:
            return {}, {}, {"base": "invalid_auth"}
        except Exception as err:  # noqa: BLE001 - shown to the user
            placeholders["error"] = redact_secrets(f"({type(err).__name__}: {err})", (token,))
            return {}, {}, {"base": "cannot_connect"}
        return {CONF_MODE: MODE_REMOTE, CONF_URL: url, CONF_TOKEN: token,
                CONF_VERIFY_SSL: verify_ssl}, info, {}

    async def async_step_remote(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        placeholders = {"error": "", "url_example": URL_EXAMPLE}
        if user_input is not None:
            data, info, errors = await self._async_check_remote(user_input, placeholders, {})
            if not errors:
                return self.async_create_entry(
                    title=f"{TITLE} ({info.get('location') or data[CONF_URL]}, read-only)",
                    data=data, options=dict(DEFAULTS))
        return self.async_show_form(
            step_id="remote",
            data_schema=self.add_suggested_values_to_schema(
                _remote_schema(token_required=True), user_input or {}),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        if entry.data.get(CONF_MODE) != MODE_REMOTE:
            return self.async_abort(reason="nothing_to_reconfigure")
        errors: dict[str, str] = {}
        placeholders = {"error": "", "url_example": URL_EXAMPLE}
        if user_input is not None:
            data, _, errors = await self._async_check_remote(user_input, placeholders, dict(entry.data))
            if not errors:
                return self.async_update_reload_and_abort(entry, data=data)
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                _remote_schema(token_required=False, verify_ssl=bool(entry.data.get(CONF_VERIFY_SSL, True))),
                {CONF_URL: entry.data.get(CONF_URL, ""), **(user_input or {})}),
            errors=errors,
            description_placeholders=placeholders,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return AdvisorOptionsFlow()


class AdvisorOptionsFlow(OptionsFlow):
    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        current = {**DEFAULTS, **self.config_entry.options}
        if user_input is not None:
            merged = {**current, **user_input}
            for key in (
                CONF_INTERVAL_HOURS,
                CONF_LOOKBACK_DAYS,
                CONF_MIN_OCCURRENCES,
                CONF_OVERRIDE_WINDOW,
                CONF_RETENTION_DAYS,
                CONF_RT_VACANCY_MIN,
            ):
                merged[key] = int(merged[key])
            return self.async_create_entry(data=merged)
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                REMOTE_OPTIONS
                if self.config_entry.data.get(CONF_MODE) == MODE_REMOTE
                else OPTIONS_SCHEMA,
                current,
            ),
        )

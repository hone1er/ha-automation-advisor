"""Config, reconfigure, and options flow for Jarvis (Automation Advisor)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import selector

from ._compat import vol
from .const import (
    CONF_AI_API_KEY,
    CONF_AI_MODEL,
    CONF_AI_NUM_CTX,
    CONF_AI_PROVIDER,
    CONF_AI_TASK_ENTITY,
    CONF_AI_THINK,
    CONF_AI_URL,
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
    DIRECT_PROVIDERS,
    DOMAIN,
    MODE_LOCAL,
    MODE_REMOTE,
    PRIVACY_ANONYMIZED,
    PRIVACY_STANDARD,
    PROVIDER_ANTHROPIC,
    PROVIDER_GOOGLE,
    PROVIDER_HA_AI_TASK,
    PROVIDER_LABELS,
    PROVIDER_NONE,
    PROVIDER_OLLAMA,
    PROVIDER_OPENAI,
    PROVIDER_OPENAI_COMPATIBLE,
    TITLE,
)
from .providers import (
    DEFAULT_ANTHROPIC_URL,
    DEFAULT_GOOGLE_URL,
    DEFAULT_MODELS,
    DEFAULT_OLLAMA_URL,
    DEFAULT_OPENAI_URL,
    ProviderConfig,
    ProviderError,
    build_provider,
    discover_ha_ai_entities,
)
from .security import redact_secrets, validate_endpoint_url
from .sources import RemoteAuthError, async_test_connection

CONF_CONFIGURE_AI_PROVIDER = "configure_ai_provider"

DEFAULT_PROVIDER_URLS: dict[str, str] = {
    PROVIDER_OLLAMA: DEFAULT_OLLAMA_URL,
    PROVIDER_OPENAI: DEFAULT_OPENAI_URL,
    PROVIDER_ANTHROPIC: DEFAULT_ANTHROPIC_URL,
    PROVIDER_GOOGLE: DEFAULT_GOOGLE_URL,
}


def _number(lo: float, hi: float, step: float = 1, unit: str | None = None) -> selector.NumberSelector:
    config = selector.NumberSelectorConfig(
        min=lo, max=hi, step=step, mode=selector.NumberSelectorMode.BOX
    )
    if unit:
        config["unit_of_measurement"] = unit
    return selector.NumberSelector(config)


def _provider_selector() -> selector.SelectSelector:
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=[{"value": k, "label": v} for k, v in PROVIDER_LABELS.items()],
            mode=selector.SelectSelectorMode.DROPDOWN,
        )
    )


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


def _needs_provider_step(
    provider: str,
    old_provider: str,
    opts: dict[str, Any],
    configure_flag: bool,
) -> bool:
    if provider not in DIRECT_PROVIDERS:
        return False
    if configure_flag or provider != old_provider:
        return True
    if provider == PROVIDER_OLLAMA:
        return not opts.get(CONF_AI_MODEL) or not opts.get(CONF_AI_URL)
    if provider == PROVIDER_OPENAI_COMPATIBLE:
        return not opts.get(CONF_AI_URL) or not opts.get(CONF_AI_MODEL)
    return not opts.get(CONF_AI_API_KEY)


def _first_discovered_ai_task(hass: HomeAssistant) -> str | None:
    for item in discover_ha_ai_entities(hass):
        if item.get("kind") == "ai_task":
            return str(item["entity_id"])
    return None


def _first_discovered_ollama(hass: HomeAssistant) -> tuple[str | None, str | None]:
    for item in discover_ha_ai_entities(hass):
        if item.get("kind") == "ollama_entry":
            models = item.get("models") or []
            return item.get("url"), (str(models[0]) if models else None)
    return None, None


async def _async_step_provider_common(
    flow: ConfigFlow | OptionsFlow,
    hass: HomeAssistant,
    provider: str,
    current_options: dict[str, Any],
    user_input: dict[str, Any] | None,
    on_success: Callable[[dict[str, Any]], ConfigFlowResult],
) -> ConfigFlowResult:
    errors: dict[str, str] = {}
    placeholders: dict[str, str] = {
        "provider": PROVIDER_LABELS.get(provider, provider),
        "error": "",
    }
    discovered_url, discovered_model = (
        _first_discovered_ollama(hass) if provider == PROVIDER_OLLAMA else (None, None)
    )
    default_url = current_options.get(CONF_AI_URL) or discovered_url or DEFAULT_PROVIDER_URLS.get(provider, "")
    default_model = (
        current_options.get(CONF_AI_MODEL)
        or discovered_model
        or DEFAULT_MODELS.get(provider, "")
    )
    existing_key = str(current_options.get(CONF_AI_API_KEY) or "")

    if user_input is not None:
        raw_url = str(user_input.get(CONF_AI_URL) or default_url or "").strip()
        try:
            url = validate_endpoint_url(raw_url, allow_private=True)
        except ValueError as err:
            errors["base"] = "invalid_url"
            placeholders["error"] = str(err)
            url = raw_url

        submitted_key = user_input.get(CONF_AI_API_KEY)
        api_key = str(submitted_key).strip() if submitted_key else existing_key
        if provider in (PROVIDER_OPENAI, PROVIDER_ANTHROPIC, PROVIDER_GOOGLE) and not api_key:
            errors["base"] = "invalid_auth"

        model = str(user_input.get(CONF_AI_MODEL) or default_model or "").strip()
        num_ctx = int(user_input.get(CONF_AI_NUM_CTX, current_options.get(CONF_AI_NUM_CTX, 16384)))
        think = bool(user_input.get(CONF_AI_THINK, current_options.get(CONF_AI_THINK, False)))

        if not errors:
            cfg = ProviderConfig(
                provider_type=provider,
                model=model or None,
                url=url,
                api_key=api_key or None,
                num_ctx=num_ctx,
                think=think,
            )
            try:
                test_res = await build_provider(hass, cfg).async_test()
            except ProviderError as err:
                if err.auth_error:
                    errors["base"] = "invalid_auth"
                else:
                    errors["base"] = "cannot_connect"
                    placeholders["error"] = redact_secrets(str(err), (api_key,))
            except Exception as err:  # noqa: BLE001
                errors["base"] = "cannot_connect"
                placeholders["error"] = redact_secrets(f"{type(err).__name__}: {err}", (api_key,))
            else:
                models = test_res.get("models") or []
                if model and models:
                    if model not in models and (
                        provider != PROVIDER_OLLAMA or f"{model}:latest" not in models
                    ):
                        errors["base"] = "model_not_found"
                        placeholders["error"] = ", ".join(models[:8])
                elif not model:
                    if models:
                        model = str(models[0])
                    else:
                        errors["base"] = "model_not_found"
                        placeholders["error"] = "no models returned"

        if not errors:
            final_options = {
                **current_options,
                CONF_AI_PROVIDER: provider,
                CONF_AI_URL: url,
                CONF_AI_API_KEY: api_key,
                CONF_AI_MODEL: model,
                CONF_AI_NUM_CTX: num_ctx,
                CONF_AI_THINK: think,
            }
            return on_success(final_options)

    url_field = (
        vol.Required(CONF_AI_URL)
        if provider == PROVIDER_OPENAI_COMPATIBLE
        else vol.Optional(CONF_AI_URL)
    )
    key_required = provider in (PROVIDER_OPENAI, PROVIDER_ANTHROPIC, PROVIDER_GOOGLE) and not existing_key
    key_field = vol.Required(CONF_AI_API_KEY) if key_required else vol.Optional(CONF_AI_API_KEY)

    schema = vol.Schema(
        {
            url_field: selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.URL)
            ),
            key_field: selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
            ),
            vol.Optional(CONF_AI_MODEL): selector.TextSelector(),
            vol.Optional(
                CONF_AI_NUM_CTX, default=int(current_options.get(CONF_AI_NUM_CTX, 16384))
            ): _number(2048, 131072, 1024),
            vol.Optional(
                CONF_AI_THINK, default=bool(current_options.get(CONF_AI_THINK, False))
            ): selector.BooleanSelector(),
        }
    )
    suggested: dict[str, Any] = dict(user_input or {})
    if CONF_AI_URL not in suggested and default_url:
        suggested[CONF_AI_URL] = default_url
    if CONF_AI_MODEL not in suggested and default_model:
        suggested[CONF_AI_MODEL] = default_model

    return flow.async_show_form(
        step_id="provider",
        data_schema=flow.add_suggested_values_to_schema(schema, suggested),
        errors=errors,
        description_placeholders=placeholders,
    )


OPTIONS_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_INTERVAL_HOURS): _number(0, 168, 1, "h"),
        vol.Required(CONF_LOOKBACK_DAYS): _number(3, 60, 1, "days"),
        vol.Required(CONF_MIN_OCCURRENCES): _number(3, 50, 1),
        vol.Required(CONF_MIN_CONFIDENCE): _number(0.5, 0.95, 0.05),
        vol.Required(CONF_OVERRIDE_WINDOW): _number(15, 900, 5, "s"),
        vol.Required(CONF_RETENTION_DAYS): _number(1, 365, 1, "days"),
        vol.Optional(CONF_AI_PROVIDER): _provider_selector(),
        vol.Optional(CONF_AI_TASK_ENTITY): selector.EntitySelector(
            selector.EntitySelectorConfig(domain="ai_task")
        ),
        vol.Optional(CONF_PRIVACY_MODE): _privacy_selector(),
        vol.Optional(CONF_CONFIGURE_AI_PROVIDER, default=False): selector.BooleanSelector(),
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

    def __init__(self) -> None:
        self._pending_title: str = TITLE
        self._pending_data: dict[str, Any] = {}
        self._pending_options: dict[str, Any] = dict(DEFAULTS)
        self._reconfigure_entry: ConfigEntry | None = None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")
        return self.async_show_menu(step_id="user", menu_options=["local", "remote"])

    async def async_step_local(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        first_task = _first_discovered_ai_task(self.hass)
        default_provider = PROVIDER_HA_AI_TASK if first_task else PROVIDER_NONE

        if user_input is not None:
            provider = str(user_input.get(CONF_AI_PROVIDER) or default_provider)
            ai_task = user_input.get(CONF_AI_TASK_ENTITY) or None
            if ai_task and provider == PROVIDER_NONE:
                provider = PROVIDER_HA_AI_TASK
            opts = {
                **DEFAULTS,
                CONF_AI_PROVIDER: provider,
                CONF_AI_TASK_ENTITY: ai_task,
            }
            if provider in DIRECT_PROVIDERS:
                self._pending_title = TITLE
                self._pending_data = {CONF_MODE: MODE_LOCAL}
                self._pending_options = opts
                return await self.async_step_provider()
            return self.async_create_entry(
                title=TITLE, data={CONF_MODE: MODE_LOCAL}, options=opts
            )

        schema = vol.Schema(
            {
                vol.Optional(CONF_AI_PROVIDER, default=default_provider): _provider_selector(),
                vol.Optional(CONF_AI_TASK_ENTITY): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="ai_task")
                ),
            }
        )
        suggested: dict[str, Any] = dict(user_input or {})
        if CONF_AI_TASK_ENTITY not in suggested and first_task:
            suggested[CONF_AI_TASK_ENTITY] = first_task
        return self.async_show_form(
            step_id="local",
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
        )

    async def async_step_remote(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        placeholders = {"error": "", "url_example": "http://homeassistant.local:8123"}
        first_task = _first_discovered_ai_task(self.hass)
        default_provider = PROVIDER_HA_AI_TASK if first_task else PROVIDER_NONE

        if user_input is not None:
            try:
                url = validate_endpoint_url(user_input[CONF_URL], allow_private=True)
            except ValueError as err:
                errors["base"] = "invalid_url"
                placeholders["error"] = str(err)
                url = user_input[CONF_URL].strip()
            else:
                try:
                    info = await async_test_connection(
                        self.hass,
                        url,
                        user_input[CONF_TOKEN],
                        user_input.get(CONF_VERIFY_SSL, True),
                    )
                except RemoteAuthError:
                    errors["base"] = "invalid_auth"
                except Exception as err:  # noqa: BLE001 - shown to the user
                    errors["base"] = "cannot_connect"
                    placeholders["error"] = redact_secrets(
                        f"({type(err).__name__}: {err})",
                        (str(user_input.get(CONF_TOKEN) or ""),),
                    )
                else:
                    data = {
                        CONF_MODE: MODE_REMOTE,
                        CONF_URL: url,
                        CONF_TOKEN: user_input[CONF_TOKEN],
                        CONF_VERIFY_SSL: user_input.get(CONF_VERIFY_SSL, True),
                    }
                    title = f"{TITLE} ({info.get('location') or url}, read-only)"
                    provider = str(user_input.get(CONF_AI_PROVIDER) or default_provider)
                    ai_task = user_input.get(CONF_AI_TASK_ENTITY) or None
                    if ai_task and provider == PROVIDER_NONE:
                        provider = PROVIDER_HA_AI_TASK
                    opts = {
                        **DEFAULTS,
                        CONF_AI_PROVIDER: provider,
                        CONF_AI_TASK_ENTITY: ai_task,
                    }
                    if provider in DIRECT_PROVIDERS:
                        self._pending_title = title
                        self._pending_data = data
                        self._pending_options = opts
                        return await self.async_step_provider()
                    return self.async_create_entry(title=title, data=data, options=opts)

        schema = vol.Schema(
            {
                vol.Required(CONF_URL): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.URL)
                ),
                vol.Required(CONF_TOKEN): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                ),
                vol.Required(CONF_VERIFY_SSL, default=True): selector.BooleanSelector(),
                vol.Optional(CONF_AI_PROVIDER, default=default_provider): _provider_selector(),
                vol.Optional(CONF_AI_TASK_ENTITY): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="ai_task")
                ),
            }
        )
        suggested = dict(user_input or {})
        if CONF_AI_TASK_ENTITY not in suggested and first_task:
            suggested[CONF_AI_TASK_ENTITY] = first_task
        return self.async_show_form(
            step_id="remote",
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_provider(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        provider = str(self._pending_options.get(CONF_AI_PROVIDER) or PROVIDER_OLLAMA)

        def on_success(final_opts: dict[str, Any]) -> ConfigFlowResult:
            if self._reconfigure_entry is not None:
                return self.async_update_reload_and_abort(
                    self._reconfigure_entry,
                    data=self._pending_data,
                    options=final_opts,
                )
            return self.async_create_entry(
                title=self._pending_title,
                data=self._pending_data,
                options=final_opts,
            )

        return await _async_step_provider_common(
            self,
            self.hass,
            provider,
            self._pending_options,
            user_input,
            on_success,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        is_remote = entry.data.get(CONF_MODE) == MODE_REMOTE
        current_opts = {**DEFAULTS, **entry.options}
        errors: dict[str, str] = {}
        placeholders = {"error": "", "url_example": "http://homeassistant.local:8123"}

        if user_input is not None:
            new_data = dict(entry.data)
            if is_remote:
                raw_url = str(user_input.get(CONF_URL) or entry.data.get(CONF_URL, "")).strip()
                token = str(user_input.get(CONF_TOKEN) or entry.data.get(CONF_TOKEN, "")).strip()
                verify_ssl = bool(
                    user_input.get(CONF_VERIFY_SSL, entry.data.get(CONF_VERIFY_SSL, True))
                )
                try:
                    url = validate_endpoint_url(raw_url, allow_private=True)
                except ValueError as err:
                    errors["base"] = "invalid_url"
                    placeholders["error"] = str(err)
                else:
                    try:
                        await async_test_connection(self.hass, url, token, verify_ssl)
                    except RemoteAuthError:
                        errors["base"] = "invalid_auth"
                    except Exception as err:  # noqa: BLE001
                        errors["base"] = "cannot_connect"
                        placeholders["error"] = redact_secrets(
                            f"({type(err).__name__}: {err})", (token,)
                        )
                    else:
                        new_data = {
                            CONF_MODE: MODE_REMOTE,
                            CONF_URL: url,
                            CONF_TOKEN: token,
                            CONF_VERIFY_SSL: verify_ssl,
                        }

            if not errors:
                old_provider = str(current_opts.get(CONF_AI_PROVIDER) or PROVIDER_NONE)
                provider = str(user_input.get(CONF_AI_PROVIDER) or old_provider)
                ai_task = user_input.get(CONF_AI_TASK_ENTITY)
                if CONF_AI_TASK_ENTITY not in user_input:
                    ai_task = current_opts.get(CONF_AI_TASK_ENTITY)
                if ai_task and provider == PROVIDER_NONE:
                    provider = PROVIDER_HA_AI_TASK
                privacy_mode = str(
                    user_input.get(CONF_PRIVACY_MODE)
                    or current_opts.get(CONF_PRIVACY_MODE, PRIVACY_STANDARD)
                )
                configure_flag = bool(user_input.get(CONF_CONFIGURE_AI_PROVIDER, False))
                new_opts = {
                    **current_opts,
                    CONF_AI_PROVIDER: provider,
                    CONF_AI_TASK_ENTITY: ai_task or None,
                    CONF_PRIVACY_MODE: privacy_mode,
                }
                if _needs_provider_step(provider, old_provider, new_opts, configure_flag):
                    if provider != old_provider:
                        new_opts[CONF_AI_URL] = ""
                        new_opts[CONF_AI_MODEL] = ""
                        new_opts[CONF_AI_API_KEY] = ""
                    self._reconfigure_entry = entry
                    self._pending_data = new_data
                    self._pending_options = new_opts
                    return await self.async_step_provider()
                return self.async_update_reload_and_abort(
                    entry, data=new_data, options=new_opts
                )

        fields: dict[Any, Any] = {}
        if is_remote:
            fields.update(
                {
                    vol.Required(CONF_URL): selector.TextSelector(
                        selector.TextSelectorConfig(type=selector.TextSelectorType.URL)
                    ),
                    vol.Optional(CONF_TOKEN): selector.TextSelector(
                        selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                    ),
                    vol.Required(
                        CONF_VERIFY_SSL, default=bool(entry.data.get(CONF_VERIFY_SSL, True))
                    ): selector.BooleanSelector(),
                }
            )
        fields.update(
            {
                vol.Optional(
                    CONF_AI_PROVIDER,
                    default=str(current_opts.get(CONF_AI_PROVIDER, PROVIDER_NONE)),
                ): _provider_selector(),
                vol.Optional(CONF_AI_TASK_ENTITY): selector.EntitySelector(
                    selector.EntitySelectorConfig(domain="ai_task")
                ),
                vol.Optional(
                    CONF_PRIVACY_MODE,
                    default=str(current_opts.get(CONF_PRIVACY_MODE, PRIVACY_STANDARD)),
                ): _privacy_selector(),
                vol.Optional(CONF_CONFIGURE_AI_PROVIDER, default=False): selector.BooleanSelector(),
            }
        )
        suggested: dict[str, Any] = dict(user_input or {})
        if is_remote and CONF_URL not in suggested:
            suggested[CONF_URL] = entry.data.get(CONF_URL, "")
        if CONF_AI_TASK_ENTITY not in suggested and current_opts.get(CONF_AI_TASK_ENTITY):
            suggested[CONF_AI_TASK_ENTITY] = current_opts[CONF_AI_TASK_ENTITY]
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(vol.Schema(fields), suggested),
            errors=errors,
            description_placeholders=placeholders,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return AdvisorOptionsFlow()


class AdvisorOptionsFlow(OptionsFlow):
    def __init__(self) -> None:
        self._pending_options: dict[str, Any] = {}

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        current = {**DEFAULTS, **self.config_entry.options}
        if user_input is not None:
            merged = dict(current)
            configure_flag = bool(user_input.get(CONF_CONFIGURE_AI_PROVIDER, False))
            for key, val in user_input.items():
                if key != CONF_CONFIGURE_AI_PROVIDER:
                    merged[key] = val
            merged[CONF_AI_TASK_ENTITY] = user_input.get(CONF_AI_TASK_ENTITY) or None
            for key in (
                CONF_INTERVAL_HOURS,
                CONF_LOOKBACK_DAYS,
                CONF_MIN_OCCURRENCES,
                CONF_OVERRIDE_WINDOW,
                CONF_RETENTION_DAYS,
                CONF_RT_VACANCY_MIN,
            ):
                merged[key] = int(merged[key])

            old_provider = str(current.get(CONF_AI_PROVIDER) or PROVIDER_NONE)
            new_provider = str(merged.get(CONF_AI_PROVIDER) or old_provider)
            if merged.get(CONF_AI_TASK_ENTITY) and new_provider == PROVIDER_NONE and CONF_AI_PROVIDER not in user_input:
                new_provider = PROVIDER_HA_AI_TASK
            merged[CONF_AI_PROVIDER] = new_provider

            if _needs_provider_step(new_provider, old_provider, merged, configure_flag):
                if new_provider != old_provider:
                    merged[CONF_AI_URL] = ""
                    merged[CONF_AI_MODEL] = ""
                    merged[CONF_AI_API_KEY] = ""
                self._pending_options = merged
                return await self.async_step_provider()
            return self.async_create_entry(data=merged)

        suggested = dict(current)
        if suggested.get(CONF_AI_TASK_ENTITY) is None:
            suggested.pop(CONF_AI_TASK_ENTITY, None)
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                REMOTE_OPTIONS
                if self.config_entry.data.get(CONF_MODE) == MODE_REMOTE
                else OPTIONS_SCHEMA,
                suggested,
            ),
        )

    async def async_step_provider(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        provider = str(self._pending_options.get(CONF_AI_PROVIDER) or PROVIDER_OLLAMA)
        return await _async_step_provider_common(
            self,
            self.hass,
            provider,
            self._pending_options,
            user_input,
            lambda final_opts: self.async_create_entry(data=final_opts),
        )

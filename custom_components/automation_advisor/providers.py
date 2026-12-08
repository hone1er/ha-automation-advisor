"""Unified local & cloud AI provider abstraction for Jarvis / Automation Advisor."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import CONF_AI_TASK_ENTITY
from .security import is_private_or_local_url, redact_secrets, validate_endpoint_url

_LOGGER = logging.getLogger(__name__)
STREAM_LOGGER = logging.getLogger("custom_components.automation_advisor.llm.stream")

PROVIDER_NONE = "none"
PROVIDER_HA_AI_TASK = "ha_ai_task"
PROVIDER_OLLAMA = "ollama"
PROVIDER_OPENAI = "openai"
PROVIDER_ANTHROPIC = "anthropic"
PROVIDER_GOOGLE = "google"
PROVIDER_OPENAI_COMPATIBLE = "openai_compatible"

PROVIDER_LABELS: dict[str, str] = {
    PROVIDER_NONE: "Disabled (no AI)",
    PROVIDER_HA_AI_TASK: "Home Assistant AI Task",
    PROVIDER_OLLAMA: "Ollama (local)",
    PROVIDER_OPENAI: "OpenAI",
    PROVIDER_ANTHROPIC: "Anthropic (Claude)",
    PROVIDER_GOOGLE: "Google (Gemini)",
    PROVIDER_OPENAI_COMPATIBLE: "OpenAI-compatible endpoint",
}

CONF_AI_PROVIDER = "ai_provider"
CONF_AI_MODEL = "ai_model"
CONF_AI_URL = "ai_url"
CONF_AI_API_KEY = "ai_api_key"
CONF_AI_NUM_CTX = "ai_num_ctx"
CONF_AI_THINK = "ai_think"
CONF_PRIVACY_MODE = "privacy_mode"

PRIVACY_STANDARD = "standard"
PRIVACY_ANONYMIZED = "anonymized"

DEFAULT_OLLAMA_URL = "http://localhost:11434"
DEFAULT_OPENAI_URL = "https://api.openai.com/v1"
DEFAULT_ANTHROPIC_URL = "https://api.anthropic.com"
DEFAULT_GOOGLE_URL = "https://generativelanguage.googleapis.com/v1beta"

DEFAULT_MODELS: dict[str, str] = {
    PROVIDER_OPENAI: "gpt-4o-mini",
    PROVIDER_ANTHROPIC: "claude-sonnet-4-20250514",
    PROVIDER_GOOGLE: "gemini-2.5-flash",
}

_RETRYABLE_STATUSES = frozenset({429, 502, 503, 504})
_AUTH_STATUSES = frozenset({401, 403})
_BACKOFF_DELAYS = (1.0, 3.0)
_MAX_RETRIES = 2


@dataclass(slots=True)
class ProviderConfig:
    provider_type: str
    model: str | None = None
    url: str | None = None
    api_key: str | None = None
    ai_task_entity: str | None = None
    num_ctx: int = 16384
    keep_alive: int = 600
    think: bool = False
    temperature: float | None = None
    timeout_s: int = 300

    @property
    def is_local(self) -> bool:
        if self.provider_type == PROVIDER_OLLAMA:
            return True
        if self.provider_type == PROVIDER_OPENAI_COMPATIBLE and self.url:
            return is_private_or_local_url(self.url)
        return False


@dataclass(slots=True)
class AIResponse:
    data: str
    thinking: str | None = None
    usage: dict[str, int] | None = None
    provider: str = ""
    model: str = ""
    latency_ms: int = 0
    truncated: bool = False


class ProviderError(Exception):
    """Error raised by an AI provider with secret-redacted message and retry metadata."""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        auth_error: bool = False,
        secrets: tuple[str, ...] = (),
    ) -> None:
        clean = redact_secrets(message, secrets)
        super().__init__(clean)
        self.retryable = retryable
        self.auth_error = auth_error


class _StreamEcho:
    """Line-buffered logger for streamed thinking and answer chunks."""

    def __init__(self) -> None:
        self._bufs = {"thinking": "", "answer": ""}

    def push(self, kind: str, text: str, *, flush: bool = False) -> None:
        buf = self._bufs.get(kind, "") + text
        *full, rest = buf.split("\n")
        prefix = "AI thinking ›" if kind == "thinking" else "AI ›"
        for line in full + ([rest] if flush and rest else []):
            if line.strip():
                STREAM_LOGGER.info("%s %s", prefix, line)
        self._bufs[kind] = "" if flush else rest


class AIProvider(ABC):
    """Common interface for local and cloud AI providers."""

    provider_type: str
    label: str

    def __init__(self, hass: HomeAssistant, cfg: ProviderConfig) -> None:
        self.hass = hass
        self.cfg = cfg

    @property
    def is_local(self) -> bool:
        return self.cfg.is_local

    def _secrets(self) -> tuple[str, ...]:
        return (self.cfg.api_key,) if self.cfg.api_key else ()

    def _timeout(self) -> aiohttp.ClientTimeout:
        return aiohttp.ClientTimeout(total=self.cfg.timeout_s, connect=15, sock_read=90)

    def _validated_url(self, raw_url: str, *, allow_private: bool = True) -> str:
        try:
            return validate_endpoint_url(raw_url, allow_private=allow_private)
        except ValueError as err:
            raise ProviderError(str(err), retryable=False, secrets=self._secrets()) from err

    async def _request_with_retry(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        ssl_verify: bool | None = None,
        consume: Callable[[aiohttp.ClientResponse], Any],
    ) -> Any:
        session = async_get_clientsession(self.hass)
        secrets = self._secrets()
        last_err: ProviderError | None = None

        for attempt in range(_MAX_RETRIES + 1):
            req_kwargs: dict[str, Any] = {
                "headers": headers or {},
                "allow_redirects": False,
                "timeout": self._timeout(),
            }
            if json_body is not None:
                req_kwargs["json"] = json_body
            if ssl_verify is not None:
                req_kwargs["ssl"] = ssl_verify

            try:
                async with session.request(method, url, **req_kwargs) as resp:
                    if resp.status in _AUTH_STATUSES:
                        body = await resp.text()
                        raise ProviderError(
                            f"{self.label} authentication failed (HTTP {resp.status}): {body[:200]}",
                            retryable=False,
                            auth_error=True,
                            secrets=secrets,
                        )
                    if resp.status in _RETRYABLE_STATUSES:
                        body = await resp.text()
                        last_err = ProviderError(
                            f"{self.label} temporary error (HTTP {resp.status}): {body[:200]}",
                            retryable=True,
                            secrets=secrets,
                        )
                    elif 300 <= resp.status < 400:
                        raise ProviderError(
                            f"{self.label} returned unexpected redirect HTTP {resp.status}",
                            retryable=False,
                            secrets=secrets,
                        )
                    elif resp.status >= 400:
                        body = await resp.text()
                        raise ProviderError(
                            f"{self.label} answered {resp.status}: {body[:200]}",
                            retryable=False,
                            secrets=secrets,
                        )
                    else:
                        try:
                            return await consume(resp)
                        except ProviderError:
                            raise
                        except (aiohttp.ClientConnectionError, TimeoutError) as err:
                            raise ProviderError(
                                f"{self.label} stream interrupted: {err}",
                                retryable=False,
                                secrets=secrets,
                            ) from err
                        except aiohttp.ClientError as err:
                            raise ProviderError(
                                f"{self.label} stream failed: {err}",
                                retryable=False,
                                secrets=secrets,
                            ) from err
            except ProviderError:
                raise
            except (aiohttp.ClientConnectionError, TimeoutError) as err:
                last_err = ProviderError(
                    f"{self.label} connection failed: {err}",
                    retryable=True,
                    secrets=secrets,
                )
            except aiohttp.ClientError as err:
                raise ProviderError(
                    f"{self.label} request failed: {err}",
                    retryable=False,
                    secrets=secrets,
                ) from err

            if attempt < _MAX_RETRIES:
                delay = _BACKOFF_DELAYS[attempt] * random.uniform(0.85, 1.15)
                await asyncio.sleep(delay)

        assert last_err is not None
        raise last_err

    @abstractmethod
    async def async_generate(
        self,
        prompt: str,
        *,
        task_name: str,
        system_prompt: str | None = None,
        json_mode: bool = True,
        on_delta: Callable[[str, str], None] | None = None,
    ) -> AIResponse:
        """Generate a completion (streaming deltas to on_delta when supported)."""

    @abstractmethod
    async def async_list_models(self) -> list[str]:
        """Return available model identifiers."""

    async def async_test(self) -> dict[str, Any]:
        """Verify connectivity and return provider/model status."""
        models = await self.async_list_models()
        return {
            "ok": True,
            "provider": self.provider_type,
            "model": self.cfg.model,
            "models": models,
            "is_local": self.is_local,
        }


def _ollama_config_from_entity(hass: HomeAssistant, entity_id: str | None) -> ProviderConfig | None:
    if not entity_id:
        return None
    ent = er.async_get(hass).async_get(entity_id)
    if ent is None or not ent.config_entry_id:
        return None
    entry = hass.config_entries.async_get_entry(ent.config_entry_id)
    if entry is None or entry.domain != "ollama":
        return None
    sub = entry.subentries.get(ent.config_subentry_id) if ent.config_subentry_id else None
    opts = dict(sub.data) if sub else {}
    model = opts.get("model") or entry.data.get("model")
    if not model:
        return None
    return ProviderConfig(
        provider_type=PROVIDER_OLLAMA,
        model=str(model),
        url=str(entry.data.get("url", DEFAULT_OLLAMA_URL)).rstrip("/"),
        api_key=entry.data.get("api_key"),
        ai_task_entity=entity_id,
        num_ctx=int(opts.get("num_ctx", 8192)),
        keep_alive=opts.get("keep_alive", -1),
        think=bool(opts.get("think", False)),
    )


class AITaskProvider(AIProvider):
    """Home Assistant ai_task integration provider (with direct Ollama streaming when available)."""

    provider_type = PROVIDER_HA_AI_TASK
    label = PROVIDER_LABELS[PROVIDER_HA_AI_TASK]

    @property
    def is_local(self) -> bool:
        return _ollama_config_from_entity(self.hass, self.cfg.ai_task_entity) is not None

    async def async_generate(
        self,
        prompt: str,
        *,
        task_name: str,
        system_prompt: str | None = None,
        json_mode: bool = True,
        on_delta: Callable[[str, str], None] | None = None,
    ) -> AIResponse:
        if not self.cfg.ai_task_entity:
            raise ProviderError("No AI Task entity is configured.", retryable=False)

        if on_delta is not None:
            ollama_cfg = _ollama_config_from_entity(self.hass, self.cfg.ai_task_entity)
            if ollama_cfg is not None:
                return await OllamaProvider(self.hass, ollama_cfg).async_generate(
                    prompt,
                    task_name=task_name,
                    system_prompt=system_prompt,
                    json_mode=json_mode,
                    on_delta=on_delta,
                )

        from homeassistant.components.ai_task import async_generate_data

        full_prompt = f"{system_prompt}\n\n{prompt}" if system_prompt else prompt
        t0 = time.monotonic()
        try:
            res = await async_generate_data(
                self.hass,
                task_name=task_name,
                entity_id=self.cfg.ai_task_entity,
                instructions=full_prompt,
            )
        except Exception as err:
            raise ProviderError(
                f"AI Task failed: {err}", retryable=False, secrets=self._secrets()
            ) from err
        latency_ms = int((time.monotonic() - t0) * 1000)
        return AIResponse(
            data=str(getattr(res, "data", "")),
            provider=self.provider_type,
            model=self.cfg.ai_task_entity,
            latency_ms=latency_ms,
        )

    async def async_list_models(self) -> list[str]:
        return [self.cfg.ai_task_entity] if self.cfg.ai_task_entity else []

    async def async_test(self) -> dict[str, Any]:
        if not self.cfg.ai_task_entity:
            raise ProviderError("No AI Task entity is configured.")
        state = self.hass.states.get(self.cfg.ai_task_entity)
        ent = er.async_get(self.hass).async_get(self.cfg.ai_task_entity)
        if state is None and ent is None:
            raise ProviderError(f"AI Task entity {self.cfg.ai_task_entity} was not found.")
        return {
            "ok": True,
            "provider": self.provider_type,
            "model": self.cfg.ai_task_entity,
            "models": await self.async_list_models(),
            "is_local": self.is_local,
        }


class OllamaProvider(AIProvider):
    """Direct Ollama /api/chat NDJSON streaming provider."""

    provider_type = PROVIDER_OLLAMA
    label = PROVIDER_LABELS[PROVIDER_OLLAMA]

    def _base_url(self) -> str:
        return self._validated_url(self.cfg.url or DEFAULT_OLLAMA_URL, allow_private=True)

    async def async_generate(
        self,
        prompt: str,
        *,
        task_name: str,
        system_prompt: str | None = None,
        json_mode: bool = True,
        on_delta: Callable[[str, str], None] | None = None,
    ) -> AIResponse:
        if not self.cfg.model:
            raise ProviderError("Ollama model is not configured.")
        base_url = self._base_url()
        keep = self.cfg.keep_alive
        options: dict[str, Any] = {"num_ctx": int(self.cfg.num_ctx)}
        if self.cfg.temperature is not None:
            options["temperature"] = self.cfg.temperature
        messages: list[dict[str, str]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        body: dict[str, Any] = {
            "model": self.cfg.model,
            "stream": True,
            "think": bool(self.cfg.think),
            "keep_alive": f"{int(keep)}s" if keep not in (None, -1, "-1") else -1,
            "options": options,
            "messages": messages,
        }
        if json_mode:
            body["format"] = "json"
        headers = {"Authorization": f"Bearer {self.cfg.api_key}"} if self.cfg.api_key else {}

        t0 = time.monotonic()
        echo = _StreamEcho()
        answer: list[str] = []
        thinking_parts: list[str] = []
        done = False
        usage: dict[str, int] | None = None

        async def consume(resp: aiohttp.ClientResponse) -> None:
            nonlocal done, usage
            async for raw_line in resp.content:
                if not raw_line.strip():
                    continue
                try:
                    chunk = json.loads(raw_line)
                except json.JSONDecodeError as err:
                    raise ProviderError(
                        f"Ollama returned invalid stream chunk: {err}",
                        secrets=self._secrets(),
                    ) from err
                if chunk.get("error"):
                    raise ProviderError(
                        f"Ollama: {chunk['error']}",
                        secrets=self._secrets(),
                    )
                msg = chunk.get("message") or {}
                if thinking := msg.get("thinking"):
                    thinking_parts.append(thinking)
                    if on_delta:
                        on_delta("thinking", thinking)
                    echo.push("thinking", thinking)
                if text := msg.get("content"):
                    answer.append(text)
                    if on_delta:
                        on_delta("answer", text)
                    echo.push("answer", text)
                if chunk.get("done"):
                    done = True
                    echo.push("thinking", "", flush=True)
                    echo.push("answer", "", flush=True)
                    if "prompt_eval_count" in chunk or "eval_count" in chunk:
                        usage = {
                            "input_tokens": int(chunk.get("prompt_eval_count") or 0),
                            "output_tokens": int(chunk.get("eval_count") or 0),
                        }
                    STREAM_LOGGER.info(
                        "AI done: %s tokens in %.0f s",
                        chunk.get("eval_count"),
                        (chunk.get("eval_duration") or 0) / 1e9,
                    )
                    if on_delta:
                        on_delta(
                            "done",
                            json.dumps({k: chunk.get(k) for k in ("eval_count", "eval_duration")}),
                        )

        await self._request_with_retry(
            "POST",
            f"{base_url}/api/chat",
            headers=headers,
            json_body=body,
            consume=consume,
        )
        return AIResponse(
            data="".join(answer),
            thinking="".join(thinking_parts) or None,
            usage=usage,
            provider=self.provider_type,
            model=self.cfg.model,
            latency_ms=int((time.monotonic() - t0) * 1000),
            truncated=not done,
        )

    async def async_list_models(self) -> list[str]:
        base_url = self._base_url()
        headers = {"Authorization": f"Bearer {self.cfg.api_key}"} if self.cfg.api_key else {}

        async def consume(resp: aiohttp.ClientResponse) -> list[str]:
            payload = await resp.json()
            return [
                str(m["name"])
                for m in (payload.get("models") or [])
                if isinstance(m, Mapping) and m.get("name")
            ]

        return await self._request_with_retry(
            "GET", f"{base_url}/api/tags", headers=headers, consume=consume
        )


class OpenAICompatibleProvider(AIProvider):
    """OpenAI and OpenAI-compatible (LM Studio, vLLM, llama.cpp, OpenRouter, Groq) provider."""

    def __init__(self, hass: HomeAssistant, cfg: ProviderConfig) -> None:
        super().__init__(hass, cfg)
        self.provider_type = cfg.provider_type
        self.label = PROVIDER_LABELS.get(cfg.provider_type, PROVIDER_LABELS[PROVIDER_OPENAI_COMPATIBLE])

    def _is_cloud_openai(self) -> bool:
        return self.cfg.provider_type == PROVIDER_OPENAI

    def _base_url(self) -> str:
        default = DEFAULT_OPENAI_URL if self._is_cloud_openai() else ""
        raw = self.cfg.url or default
        if not raw:
            raise ProviderError("Endpoint URL is required for OpenAI-compatible provider.")
        return self._validated_url(raw, allow_private=True)

    async def async_generate(
        self,
        prompt: str,
        *,
        task_name: str,
        system_prompt: str | None = None,
        json_mode: bool = True,
        on_delta: Callable[[str, str], None] | None = None,
    ) -> AIResponse:
        model = self.cfg.model or (DEFAULT_MODELS.get(self.provider_type) if self._is_cloud_openai() else None)
        if not model:
            raise ProviderError(f"{self.label} model is not configured.")
        base_url = self._base_url()
        messages: list[dict[str, str]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": True,
        }
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        if self.cfg.temperature is not None:
            body["temperature"] = self.cfg.temperature

        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.cfg.api_key:
            headers["Authorization"] = f"Bearer {self.cfg.api_key}"

        t0 = time.monotonic()
        echo = _StreamEcho()
        answer: list[str] = []
        thinking_parts: list[str] = []
        saw_done = False
        finish_reason: str | None = None
        usage: dict[str, int] | None = None

        async def consume(resp: aiohttp.ClientResponse) -> None:
            nonlocal saw_done, finish_reason, usage
            async for raw_line in resp.content:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    saw_done = True
                    continue
                try:
                    chunk = json.loads(data_str)
                except json.JSONDecodeError:
                    continue
                if err := chunk.get("error"):
                    msg = err.get("message") if isinstance(err, Mapping) else str(err)
                    raise ProviderError(f"{self.label}: {msg}", secrets=self._secrets())
                if isinstance(chunk.get("usage"), Mapping):
                    u = chunk["usage"]
                    usage = {
                        "input_tokens": int(u.get("prompt_tokens") or 0),
                        "output_tokens": int(u.get("completion_tokens") or 0),
                    }
                for choice in chunk.get("choices") or ():
                    if choice.get("finish_reason"):
                        finish_reason = str(choice["finish_reason"])
                    delta = choice.get("delta") or {}
                    reason_text = delta.get("reasoning_content") or delta.get("reasoning") or delta.get("thinking")
                    if reason_text:
                        thinking_parts.append(reason_text)
                        if on_delta:
                            on_delta("thinking", reason_text)
                        echo.push("thinking", reason_text)
                    if text := delta.get("content"):
                        answer.append(text)
                        if on_delta:
                            on_delta("answer", text)
                        echo.push("answer", text)

        ssl_verify = True if self._is_cloud_openai() else None
        try:
            await self._request_with_retry(
                "POST",
                f"{base_url}/chat/completions",
                headers=headers,
                json_body=body,
                ssl_verify=ssl_verify,
                consume=consume,
            )
        except ProviderError as err:
            if (
                json_mode
                and "response_format" in body
                and not err.auth_error
                and not err.retryable
                and "400" in str(err)
                and "response_format" in str(err).lower()
            ):
                fallback_body = {k: v for k, v in body.items() if k != "response_format"}
                await self._request_with_retry(
                    "POST",
                    f"{base_url}/chat/completions",
                    headers=headers,
                    json_body=fallback_body,
                    ssl_verify=ssl_verify,
                    consume=consume,
                )
            else:
                raise

        echo.push("thinking", "", flush=True)
        echo.push("answer", "", flush=True)
        if on_delta:
            on_delta("done", "{}")

        truncated = (not saw_done and finish_reason is None) or finish_reason == "length"
        return AIResponse(
            data="".join(answer),
            thinking="".join(thinking_parts) or None,
            usage=usage,
            provider=self.provider_type,
            model=model,
            latency_ms=int((time.monotonic() - t0) * 1000),
            truncated=truncated,
        )

    async def async_list_models(self) -> list[str]:
        base_url = self._base_url()
        headers = {"Authorization": f"Bearer {self.cfg.api_key}"} if self.cfg.api_key else {}
        ssl_verify = True if self._is_cloud_openai() else None

        async def consume(resp: aiohttp.ClientResponse) -> list[str]:
            payload = await resp.json()
            return [
                str(m["id"])
                for m in (payload.get("data") or [])
                if isinstance(m, Mapping) and m.get("id")
            ]

        return await self._request_with_retry(
            "GET",
            f"{base_url}/models",
            headers=headers,
            ssl_verify=ssl_verify,
            consume=consume,
        )


class AnthropicProvider(AIProvider):
    """Anthropic Messages API SSE streaming provider."""

    provider_type = PROVIDER_ANTHROPIC
    label = PROVIDER_LABELS[PROVIDER_ANTHROPIC]

    def _base_url(self) -> str:
        return self._validated_url(self.cfg.url or DEFAULT_ANTHROPIC_URL, allow_private=True)

    def _endpoint(self, suffix: str) -> str:
        base = self._base_url()
        if base.endswith("/v1"):
            return f"{base}/{suffix.lstrip('/')}"
        return f"{base}/v1/{suffix.lstrip('/')}"

    def _headers(self) -> dict[str, str]:
        return {
            "x-api-key": self.cfg.api_key or "",
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }

    async def async_generate(
        self,
        prompt: str,
        *,
        task_name: str,
        system_prompt: str | None = None,
        json_mode: bool = True,
        on_delta: Callable[[str, str], None] | None = None,
    ) -> AIResponse:
        model = self.cfg.model or DEFAULT_MODELS[PROVIDER_ANTHROPIC]
        body: dict[str, Any] = {
            "model": model,
            "max_tokens": 4096,
            "stream": True,
            "messages": [{"role": "user", "content": prompt}],
        }
        if system_prompt:
            body["system"] = system_prompt
        if self.cfg.think:
            body["thinking"] = {"type": "enabled", "budget_tokens": 2048}
        elif self.cfg.temperature is not None:
            body["temperature"] = self.cfg.temperature

        t0 = time.monotonic()
        echo = _StreamEcho()
        answer: list[str] = []
        thinking_parts: list[str] = []
        saw_stop = False
        stop_reason: str | None = None
        input_tokens = 0
        output_tokens = 0
        current_event = ""

        async def consume(resp: aiohttp.ClientResponse) -> None:
            nonlocal saw_stop, stop_reason, input_tokens, output_tokens, current_event
            async for raw_line in resp.content:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    current_event = ""
                    continue
                if line.startswith("event:"):
                    current_event = line[6:].strip()
                    continue
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                try:
                    payload = json.loads(data_str)
                except json.JSONDecodeError:
                    continue
                ev_type = payload.get("type") or current_event
                if ev_type == "error":
                    err = payload.get("error") or {}
                    msg = err.get("message") if isinstance(err, Mapping) else str(err)
                    raise ProviderError(f"Anthropic: {msg}", secrets=self._secrets())
                if ev_type == "message_start":
                    u = (payload.get("message") or {}).get("usage") or {}
                    input_tokens = int(u.get("input_tokens") or 0)
                elif ev_type == "content_block_delta":
                    delta = payload.get("delta") or {}
                    dtype = delta.get("type")
                    if dtype == "thinking_delta" and (t_txt := delta.get("thinking")):
                        thinking_parts.append(t_txt)
                        if on_delta:
                            on_delta("thinking", t_txt)
                        echo.push("thinking", t_txt)
                    elif dtype == "text_delta" and (txt := delta.get("text")):
                        answer.append(txt)
                        if on_delta:
                            on_delta("answer", txt)
                        echo.push("answer", txt)
                elif ev_type == "message_delta":
                    delta = payload.get("delta") or {}
                    if delta.get("stop_reason"):
                        stop_reason = str(delta["stop_reason"])
                    u = payload.get("usage") or {}
                    if "output_tokens" in u:
                        output_tokens = int(u.get("output_tokens") or 0)
                elif ev_type == "message_stop":
                    saw_stop = True

        await self._request_with_retry(
            "POST",
            self._endpoint("messages"),
            headers=self._headers(),
            json_body=body,
            ssl_verify=True,
            consume=consume,
        )

        echo.push("thinking", "", flush=True)
        echo.push("answer", "", flush=True)
        if on_delta:
            on_delta("done", "{}")

        usage = (
            {"input_tokens": input_tokens, "output_tokens": output_tokens}
            if (input_tokens or output_tokens)
            else None
        )
        truncated = (not saw_stop and stop_reason is None) or stop_reason == "max_tokens"
        return AIResponse(
            data="".join(answer),
            thinking="".join(thinking_parts) or None,
            usage=usage,
            provider=self.provider_type,
            model=model,
            latency_ms=int((time.monotonic() - t0) * 1000),
            truncated=truncated,
        )

    async def async_list_models(self) -> list[str]:
        async def consume(resp: aiohttp.ClientResponse) -> list[str]:
            payload = await resp.json()
            return [
                str(m["id"])
                for m in (payload.get("data") or [])
                if isinstance(m, Mapping) and m.get("id")
            ]

        return await self._request_with_retry(
            "GET",
            self._endpoint("models"),
            headers=self._headers(),
            ssl_verify=True,
            consume=consume,
        )


class GoogleProvider(AIProvider):
    """Google Gemini Generative Language API SSE streaming provider."""

    provider_type = PROVIDER_GOOGLE
    label = PROVIDER_LABELS[PROVIDER_GOOGLE]

    def _base_url(self) -> str:
        base = self._validated_url(self.cfg.url or DEFAULT_GOOGLE_URL, allow_private=True)
        if not base.endswith("/v1beta") and not base.endswith("/v1"):
            return f"{base}/v1beta"
        return base

    def _headers(self) -> dict[str, str]:
        return {
            "x-goog-api-key": self.cfg.api_key or "",
            "content-type": "application/json",
        }

    async def async_generate(
        self,
        prompt: str,
        *,
        task_name: str,
        system_prompt: str | None = None,
        json_mode: bool = True,
        on_delta: Callable[[str, str], None] | None = None,
    ) -> AIResponse:
        model = self.cfg.model or DEFAULT_MODELS[PROVIDER_GOOGLE]
        base_url = self._base_url()
        gen_cfg: dict[str, Any] = {}
        if json_mode:
            gen_cfg["responseMimeType"] = "application/json"
        if self.cfg.temperature is not None:
            gen_cfg["temperature"] = self.cfg.temperature

        body: dict[str, Any] = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        }
        if gen_cfg:
            body["generationConfig"] = gen_cfg
        if system_prompt:
            body["systemInstruction"] = {"parts": [{"text": system_prompt}]}

        t0 = time.monotonic()
        echo = _StreamEcho()
        answer: list[str] = []
        thinking_parts: list[str] = []
        finish_reason: str | None = None
        usage: dict[str, int] | None = None

        async def consume(resp: aiohttp.ClientResponse) -> None:
            nonlocal finish_reason, usage
            async for raw_line in resp.content:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    continue
                try:
                    payload = json.loads(data_str)
                except json.JSONDecodeError:
                    continue
                if err := payload.get("error"):
                    msg = err.get("message") if isinstance(err, Mapping) else str(err)
                    raise ProviderError(f"Google Gemini: {msg}", secrets=self._secrets())
                if um := payload.get("usageMetadata"):
                    usage = {
                        "input_tokens": int(um.get("promptTokenCount") or 0),
                        "output_tokens": int(um.get("candidatesTokenCount") or 0),
                    }
                for cand in payload.get("candidates") or ():
                    if cand.get("finishReason"):
                        finish_reason = str(cand["finishReason"])
                    content = cand.get("content") or {}
                    for part in content.get("parts") or ():
                        text = part.get("text")
                        if not text:
                            continue
                        if part.get("thought"):
                            thinking_parts.append(text)
                            if on_delta:
                                on_delta("thinking", text)
                            echo.push("thinking", text)
                        else:
                            answer.append(text)
                            if on_delta:
                                on_delta("answer", text)
                            echo.push("answer", text)

        url = f"{base_url}/models/{model}:streamGenerateContent?alt=sse"
        await self._request_with_retry(
            "POST",
            url,
            headers=self._headers(),
            json_body=body,
            ssl_verify=True,
            consume=consume,
        )

        echo.push("thinking", "", flush=True)
        echo.push("answer", "", flush=True)
        if on_delta:
            on_delta("done", "{}")

        truncated = finish_reason is None or finish_reason == "MAX_TOKENS"
        return AIResponse(
            data="".join(answer),
            thinking="".join(thinking_parts) or None,
            usage=usage,
            provider=self.provider_type,
            model=model,
            latency_ms=int((time.monotonic() - t0) * 1000),
            truncated=truncated,
        )

    async def async_list_models(self) -> list[str]:
        base_url = self._base_url()

        async def consume(resp: aiohttp.ClientResponse) -> list[str]:
            payload = await resp.json()
            out: list[str] = []
            for m in payload.get("models") or ():
                if not isinstance(m, Mapping):
                    continue
                methods = m.get("supportedGenerationMethods")
                if methods is not None and "generateContent" not in methods:
                    continue
                name = str(m.get("name") or "").removeprefix("models/")
                if name:
                    out.append(name)
            return out

        return await self._request_with_retry(
            "GET",
            f"{base_url}/models",
            headers=self._headers(),
            ssl_verify=True,
            consume=consume,
        )


def build_provider(hass: HomeAssistant, cfg: ProviderConfig) -> AIProvider:
    """Instantiate the concrete AIProvider matching cfg.provider_type."""
    ptype = cfg.provider_type
    if ptype == PROVIDER_HA_AI_TASK:
        return AITaskProvider(hass, cfg)
    if ptype == PROVIDER_OLLAMA:
        return OllamaProvider(hass, cfg)
    if ptype in (PROVIDER_OPENAI, PROVIDER_OPENAI_COMPATIBLE):
        return OpenAICompatibleProvider(hass, cfg)
    if ptype == PROVIDER_ANTHROPIC:
        return AnthropicProvider(hass, cfg)
    if ptype == PROVIDER_GOOGLE:
        return GoogleProvider(hass, cfg)
    raise ProviderError(f"AI provider is not configured ({ptype}).")


def resolve_provider_config(
    hass: HomeAssistant,
    options: Mapping[str, Any],
    entry_data: Mapping[str, Any] | None = None,
) -> ProviderConfig:
    """Resolve ProviderConfig from options (supporting legacy ai_task_entity-only configs)."""
    opts = options or {}
    data = entry_data or {}

    ai_task_entity = opts.get(CONF_AI_TASK_ENTITY) or data.get(CONF_AI_TASK_ENTITY)
    raw_provider = opts.get(CONF_AI_PROVIDER) or data.get(CONF_AI_PROVIDER)
    if raw_provider:
        provider_type = str(raw_provider)
    elif ai_task_entity:
        provider_type = PROVIDER_HA_AI_TASK
    else:
        provider_type = PROVIDER_NONE

    raw_num_ctx = opts.get(CONF_AI_NUM_CTX, 16384)
    try:
        num_ctx = int(raw_num_ctx) if raw_num_ctx else 16384
    except (TypeError, ValueError):
        num_ctx = 16384

    return ProviderConfig(
        provider_type=provider_type,
        model=opts.get(CONF_AI_MODEL) or DEFAULT_MODELS.get(provider_type),
        url=opts.get(CONF_AI_URL),
        api_key=opts.get(CONF_AI_API_KEY),
        ai_task_entity=ai_task_entity,
        num_ctx=num_ctx,
        think=bool(opts.get(CONF_AI_THINK, False)),
    )


def discover_ha_ai_entities(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Discover available HA ai_task.* entities and configured Ollama entries."""
    found: list[dict[str, Any]] = []
    seen_entities: set[str] = set()
    reg = er.async_get(hass)

    for state in hass.states.async_all("ai_task"):
        ent = reg.async_get(state.entity_id)
        seen_entities.add(state.entity_id)
        found.append(
            {
                "kind": "ai_task",
                "entity_id": state.entity_id,
                "name": state.name or state.entity_id,
                "platform": ent.platform if ent else None,
            }
        )

    for ent in reg.entities.values():
        if ent.domain == "ai_task" and ent.entity_id not in seen_entities:
            seen_entities.add(ent.entity_id)
            found.append(
                {
                    "kind": "ai_task",
                    "entity_id": ent.entity_id,
                    "name": ent.name or ent.original_name or ent.entity_id,
                    "platform": ent.platform,
                }
            )

    for entry in hass.config_entries.async_entries("ollama"):
        models: list[str] = []
        if m := entry.data.get("model"):
            models.append(str(m))
        for sub in getattr(entry, "subentries", {}).values():
            if (sm := (sub.data or {}).get("model")) and str(sm) not in models:
                models.append(str(sm))
        found.append(
            {
                "kind": "ollama_entry",
                "entry_id": entry.entry_id,
                "title": entry.title or "Ollama",
                "url": str(entry.data.get("url", DEFAULT_OLLAMA_URL)).rstrip("/"),
                "models": models,
            }
        )

    return found


def make_response_namespace(resp: AIResponse) -> SimpleNamespace:
    """Compatibility helper exposing .data and metadata fields like HA's ai_task result."""
    return SimpleNamespace(
        data=resp.data,
        thinking=resp.thinking,
        usage=resp.usage,
        provider=resp.provider,
        model=resp.model,
        latency_ms=resp.latency_ms,
        truncated=resp.truncated,
        conversation_id=None,
    )

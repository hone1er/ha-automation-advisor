"""Unit tests for custom_components.automation_advisor.providers."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMockResponse,
)

from custom_components.automation_advisor.const import CONF_AI_TASK_ENTITY
from custom_components.automation_advisor.providers import (
    CONF_AI_API_KEY,
    CONF_AI_MODEL,
    CONF_AI_NUM_CTX,
    CONF_AI_PROVIDER,
    CONF_AI_THINK,
    CONF_AI_URL,
    PROVIDER_ANTHROPIC,
    PROVIDER_GOOGLE,
    PROVIDER_HA_AI_TASK,
    PROVIDER_NONE,
    PROVIDER_OLLAMA,
    PROVIDER_OPENAI,
    PROVIDER_OPENAI_COMPATIBLE,
    ProviderConfig,
    ProviderError,
    build_provider,
    discover_ha_ai_entities,
    resolve_provider_config,
)


async def test_ollama_provider_streaming_and_truncation(hass: HomeAssistant, aioclient_mock) -> None:
    cfg = ProviderConfig(
        provider_type=PROVIDER_OLLAMA,
        model="llama3.2",
        url="http://192.168.1.10:11434",
        num_ctx=8192,
        think=True,
    )
    assert cfg.is_local is True
    provider = build_provider(hass, cfg)

    lines = [
        {"message": {"thinking": "step 1 "}},
        {"message": {"content": '{"ideas":'}},
        {"message": {"content": " []}"}, "done": True, "prompt_eval_count": 10, "eval_count": 4},
    ]
    aioclient_mock.post(
        "http://192.168.1.10:11434/api/chat",
        text="\n".join(json.dumps(x) for x in lines) + "\n",
    )
    deltas: list[tuple[str, str]] = []
    resp = await provider.async_generate(
        "hi", task_name="t", on_delta=lambda k, t: deltas.append((k, t))
    )
    assert resp.data == '{"ideas": []}'
    assert resp.thinking == "step 1 "
    assert resp.usage == {"input_tokens": 10, "output_tokens": 4}
    assert resp.truncated is False
    assert [k for k, _ in deltas] == ["thinking", "answer", "answer", "done"]

    # Truncated when done: true never arrives
    aioclient_mock.clear_requests()
    aioclient_mock.post(
        "http://192.168.1.10:11434/api/chat",
        text=json.dumps({"message": {"content": '{"partial":'}}) + "\n",
    )
    trunc = await provider.async_generate("hi", task_name="t")
    assert trunc.truncated is True
    assert trunc.data == '{"partial":'

    # Model listing & test
    aioclient_mock.clear_requests()
    aioclient_mock.get(
        "http://192.168.1.10:11434/api/tags",
        json={"models": [{"name": "llama3.2"}, {"name": "qwen2.5:14b"}]},
    )
    test_res = await provider.async_test()
    assert test_res["ok"] is True
    assert test_res["is_local"] is True
    assert test_res["models"] == ["llama3.2", "qwen2.5:14b"]


async def test_openai_sse_and_response_format_fallback(hass: HomeAssistant, aioclient_mock) -> None:
    cfg = ProviderConfig(
        provider_type=PROVIDER_OPENAI,
        model="gpt-4o-mini",
        api_key="sk-test-1234567890",
    )
    assert cfg.is_local is False
    provider = build_provider(hass, cfg)

    sse = (
        'data: {"choices": [{"delta": {"reasoning_content": "thinking..."}}]}\n\n'
        'data: {"choices": [{"delta": {"content": "{\\"ok\\": "}}]}\n\n'
        'data: {"choices": [{"delta": {"content": "true}"}, "finish_reason": "stop"}], '
        '"usage": {"prompt_tokens": 12, "completion_tokens": 6}}\n\n'
        "data: [DONE]\n\n"
    )
    responses = [
        AiohttpClientMockResponse(
            "POST",
            "https://api.openai.com/v1/chat/completions",
            status=400,
            text='{"error": {"message": "response_format is not supported"}}',
        ),
        AiohttpClientMockResponse(
            "POST",
            "https://api.openai.com/v1/chat/completions",
            status=200,
            text=sse,
        ),
    ]

    async def _side_effect(method, url, data):
        return responses.pop(0)

    aioclient_mock.post("https://api.openai.com/v1/chat/completions", side_effect=_side_effect)

    deltas: list[tuple[str, str]] = []
    resp = await provider.async_generate(
        "hello",
        task_name="t",
        system_prompt="sys",
        on_delta=lambda k, t: deltas.append((k, t)),
    )
    assert resp.data == '{"ok": true}'
    assert resp.thinking == "thinking..."
    assert resp.usage == {"input_tokens": 12, "output_tokens": 6}
    assert resp.truncated is False
    assert "response_format" in aioclient_mock.mock_calls[0][2]
    assert "response_format" not in aioclient_mock.mock_calls[1][2]

    # OpenAI-compatible on LAN IP reports is_local=True
    local_cfg = ProviderConfig(
        provider_type=PROVIDER_OPENAI_COMPATIBLE,
        model="qwen",
        url="http://192.168.1.50:1234/v1",
    )
    assert local_cfg.is_local is True

    # Missing [DONE] and finish_reason marks truncated=True
    aioclient_mock.clear_requests()
    aioclient_mock.post(
        "https://api.openai.com/v1/chat/completions",
        text='data: {"choices": [{"delta": {"content": "cut"}}]}\n\n',
    )
    trunc = await provider.async_generate("hello", task_name="t", json_mode=False)
    assert trunc.truncated is True

    # Models endpoint
    aioclient_mock.clear_requests()
    aioclient_mock.get(
        "https://api.openai.com/v1/models",
        json={"data": [{"id": "gpt-4o-mini"}, {"id": "gpt-4.1"}]},
    )
    assert await provider.async_list_models() == ["gpt-4o-mini", "gpt-4.1"]


async def test_anthropic_sse_and_thinking(hass: HomeAssistant, aioclient_mock) -> None:
    cfg = ProviderConfig(
        provider_type=PROVIDER_ANTHROPIC,
        model="claude-sonnet-4-20250514",
        api_key="sk-ant-secret123456",
        think=True,
    )
    provider = build_provider(hass, cfg)
    sse = (
        'event: message_start\ndata: {"type": "message_start", "message": {"usage": {"input_tokens": 20}}}\n\n'
        'event: content_block_delta\ndata: {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "Plan: "}}\n\n'
        'event: content_block_delta\ndata: {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "{\\"a\\": 1}"}}\n\n'
        'event: message_delta\ndata: {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 8}}\n\n'
        'event: message_stop\ndata: {"type": "message_stop"}\n\n'
    )
    aioclient_mock.post("https://api.anthropic.com/v1/messages", text=sse)

    deltas: list[tuple[str, str]] = []
    resp = await provider.async_generate(
        "hello", task_name="t", system_prompt="sys", on_delta=lambda k, t: deltas.append((k, t))
    )
    assert resp.data == '{"a": 1}'
    assert resp.thinking == "Plan: "
    assert resp.usage == {"input_tokens": 20, "output_tokens": 8}
    assert resp.truncated is False
    headers = aioclient_mock.mock_calls[0][3]
    assert headers["x-api-key"] == "sk-ant-secret123456"
    assert headers["anthropic-version"] == "2023-06-01"


async def test_google_gemini_sse_and_header_auth(hass: HomeAssistant, aioclient_mock) -> None:
    cfg = ProviderConfig(
        provider_type=PROVIDER_GOOGLE,
        model="gemini-2.5-flash",
        api_key="AIzaSySecretKey1234567890",
    )
    provider = build_provider(hass, cfg)
    sse = (
        'data: {"candidates": [{"content": {"parts": [{"text": "Let me think", "thought": true}, {"text": "{\\"g\\": 1}"}]}}]}\n\n'
        'data: {"candidates": [{"content": {"parts": [{"text": ""}]}, "finishReason": "STOP"}], '
        '"usageMetadata": {"promptTokenCount": 15, "candidatesTokenCount": 5}}\n\n'
    )
    aioclient_mock.post(
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:streamGenerateContent?alt=sse",
        text=sse,
    )
    resp = await provider.async_generate("hello", task_name="t", system_prompt="sys")
    assert resp.data == '{"g": 1}'
    assert resp.thinking == "Let me think"
    assert resp.usage == {"input_tokens": 15, "output_tokens": 5}
    assert resp.truncated is False
    call_url = str(aioclient_mock.mock_calls[0][1])
    headers = aioclient_mock.mock_calls[0][3]
    assert "AIzaSy" not in call_url
    assert headers["x-goog-api-key"] == "AIzaSySecretKey1234567890"

    aioclient_mock.clear_requests()
    aioclient_mock.get(
        "https://generativelanguage.googleapis.com/v1beta/models",
        json={
            "models": [
                {"name": "models/gemini-2.5-flash", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/embedding-001", "supportedGenerationMethods": ["embedContent"]},
            ]
        },
    )
    assert await provider.async_list_models() == ["gemini-2.5-flash"]


async def test_retry_on_transient_and_no_retry_on_401(hass: HomeAssistant, aioclient_mock) -> None:
    cfg = ProviderConfig(
        provider_type=PROVIDER_OPENAI,
        model="gpt-4o-mini",
        api_key="sk-secret-value-999999",
    )
    provider = build_provider(hass, cfg)

    # 429 then 503 then 200 -> retries twice and succeeds
    seq = [
        AiohttpClientMockResponse(
            "POST", "https://api.openai.com/v1/chat/completions", status=429, text="rate limit"
        ),
        AiohttpClientMockResponse(
            "POST", "https://api.openai.com/v1/chat/completions", status=503, text="unavailable"
        ),
        AiohttpClientMockResponse(
            "POST",
            "https://api.openai.com/v1/chat/completions",
            status=200,
            text='data: {"choices": [{"delta": {"content": "{}"}, "finish_reason": "stop"}]}\n\ndata: [DONE]\n\n',
        ),
    ]

    async def _side_effect(method, url, data):
        return seq.pop(0)

    aioclient_mock.post("https://api.openai.com/v1/chat/completions", side_effect=_side_effect)
    with patch("custom_components.automation_advisor.providers.asyncio.sleep", AsyncMock()) as sleep_mock:
        resp = await provider.async_generate("hi", task_name="t")
    assert resp.data == "{}"
    assert sleep_mock.await_count == 2
    assert len(aioclient_mock.mock_calls) == 3

    # 401 never retries, marks auth_error=True, and redacts secret
    aioclient_mock.clear_requests()
    aioclient_mock.post(
        "https://api.openai.com/v1/chat/completions",
        status=401,
        text="Invalid key sk-secret-value-999999",
    )
    with patch("custom_components.automation_advisor.providers.asyncio.sleep", AsyncMock()) as sleep_mock, pytest.raises(
        ProviderError
    ) as exc_info:
        await provider.async_generate("hi", task_name="t")
    assert exc_info.value.auth_error is True
    assert exc_info.value.retryable is False
    assert "sk-secret-value-999999" not in str(exc_info.value)
    assert sleep_mock.await_count == 0
    assert len(aioclient_mock.mock_calls) == 1


async def test_ssrf_url_blocked_in_provider(hass: HomeAssistant) -> None:
    cfg = ProviderConfig(
        provider_type=PROVIDER_OPENAI_COMPATIBLE,
        model="x",
        url="http://[::ffff:169.254.169.254]/v1",
    )
    provider = build_provider(hass, cfg)
    with pytest.raises(ProviderError, match="metadata|link-local"):
        await provider.async_generate("hi", task_name="t")


def test_resolve_provider_config_backward_compatibility(hass: HomeAssistant) -> None:
    none_cfg = resolve_provider_config(hass, {})
    assert none_cfg.provider_type == PROVIDER_NONE

    legacy_cfg = resolve_provider_config(hass, {CONF_AI_TASK_ENTITY: "ai_task.local_llm"})
    assert legacy_cfg.provider_type == PROVIDER_HA_AI_TASK
    assert legacy_cfg.ai_task_entity == "ai_task.local_llm"

    direct_cfg = resolve_provider_config(
        hass,
        {
            CONF_AI_PROVIDER: PROVIDER_OLLAMA,
            CONF_AI_URL: "http://192.168.1.5:11434",
            CONF_AI_MODEL: "qwen2.5:14b",
            CONF_AI_API_KEY: "secret",
            CONF_AI_NUM_CTX: 32768,
            CONF_AI_THINK: True,
        },
    )
    assert direct_cfg.provider_type == PROVIDER_OLLAMA
    assert direct_cfg.model == "qwen2.5:14b"
    assert direct_cfg.num_ctx == 32768
    assert direct_cfg.think is True
    assert direct_cfg.is_local is True


async def test_discover_ha_ai_entities(hass: HomeAssistant) -> None:
    hass.states.async_set("ai_task.openai_task", "idle", {"friendly_name": "OpenAI Task"})
    entry = MockConfigEntry(
        domain="ollama",
        title="Home Ollama",
        data={"url": "http://localhost:11434"},
        subentries_data=[
            ConfigSubentryData(
                data={"model": "gemma3:12b"},
                subentry_type="ai_task_data",
                title="Ollama AI Task",
                unique_id=None,
            )
        ],
    )
    entry.add_to_hass(hass)
    sub_id = next(iter(entry.subentries))
    er.async_get(hass).async_get_or_create(
        "ai_task",
        "ollama",
        "oll1",
        config_entry=entry,
        config_subentry_id=sub_id,
        suggested_object_id="ollama_task",
    )
    found = discover_ha_ai_entities(hass)
    kinds = {item["kind"] for item in found}
    assert "ai_task" in kinds
    assert "ollama_entry" in kinds
    eids = {item["entity_id"] for item in found if item["kind"] == "ai_task"}
    assert "ai_task.openai_task" in eids
    assert "ai_task.ollama_task" in eids
    ollama_entries = [item for item in found if item["kind"] == "ollama_entry"]
    assert ollama_entries[0]["models"] == ["gemma3:12b"]

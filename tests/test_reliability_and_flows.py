"""Tests for M3: reliability, cancellation, rollback, learning wiring, diagnostics, WS API, and flows."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml
from homeassistant.components.automation import DOMAIN as AUTOMATION_DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMockResponse,
)

from custom_components.automation_advisor import analysis as A
from custom_components.automation_advisor import automations as autos
from custom_components.automation_advisor.archive import Archive
from custom_components.automation_advisor.collector import (
    MAX_AUTO_CTX,
    MAX_BUFFER,
    Collector,
)
from custom_components.automation_advisor.const import (
    ACTION_ACCEPT,
    ACTION_DELETE,
    ACTION_DISABLE,
    ACTION_MODIFY,
    ACTION_ROLLBACK,
    CONF_AI_API_KEY,
    CONF_AI_MODEL,
    CONF_AI_NUM_CTX,
    CONF_AI_PROVIDER,
    CONF_AI_THINK,
    CONF_AI_URL,
    CONF_MODE,
    CONF_PRIVACY_MODE,
    CONF_TOKEN,
    CONF_URL,
    CONF_VERIFY_SSL,
    DOMAIN,
    MODE_LOCAL,
    MODE_REMOTE,
    PRIVACY_ANONYMIZED,
    PROVIDER_ANTHROPIC,
    PROVIDER_GOOGLE,
    PROVIDER_OLLAMA,
    PROVIDER_OPENAI,
    PROVIDER_OPENAI_COMPATIBLE,
    STATUS_ACCEPTED,
    STATUS_DISMISSED,
    STATUS_PENDING,
)
from custom_components.automation_advisor.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.automation_advisor.sources import RemoteClient, RemoteSource

from .test_analysis import kitchen_events
from .test_integration import HALL_CFG, _hall_override_events, _setup, _shift_to_now


def _ai_json(ideas: list[dict]) -> SimpleNamespace:
    return SimpleNamespace(data=json.dumps({"ideas": ideas}), conversation_id="c1")


# ---------------------------------------------------------------------------
# 1. Monotonic IDs, Collector bounds, RemoteClient / RemoteSource hardening
# ---------------------------------------------------------------------------


def test_next_config_id_monotonic_under_same_ms() -> None:
    with patch("custom_components.automation_advisor.automations.time.time", return_value=1700000000.0):
        ids = [autos._next_config_id() for _ in range(50)]
    assert len(set(ids)) == 50
    assert [int(x) for x in ids] == sorted(int(x) for x in ids)


def test_collector_buffer_cap_and_auto_ctx_pruning(hass: HomeAssistant, caplog) -> None:
    arch = Archive(":memory:")
    arch.open()
    try:
        collector = Collector(hass, arch, set())
        for i in range(MAX_BUFFER + 25):
            collector.ingest_automation("automation.a", None, float(i))
        assert len(collector._buffer) == MAX_BUFFER
        assert collector._buffer[0].ts == 25.0
        assert "dropping oldest events" in caplog.text

        # Deterministic _auto_ctx eviction when exceeding MAX_AUTO_CTX
        for i in range(MAX_AUTO_CTX + 10):
            collector.ingest_automation("automation.a", f"ctx_{i:05d}", 1000.0 + i)
        assert len(collector._auto_ctx) == MAX_AUTO_CTX
    finally:
        arch.close()


async def test_remote_client_ssrf_redirects_retries_and_ws_guard(
    hass: HomeAssistant, aioclient_mock
) -> None:
    with pytest.raises(ValueError, match="metadata"):
        RemoteClient(hass, "http://169.254.169.254", "tok")

    client = RemoteClient(hass, "http://remote.local:8123/", "secret-token-12345")
    assert client.url == "http://remote.local:8123"

    # WS guard before connecting
    with pytest.raises(ConnectionError, match="not connected"):
        await client.call({"type": "get_config"})

    # Transient retry on GET 503 -> 200 and allow_redirects=False passed
    responses = [
        AiohttpClientMockResponse("GET", "http://remote.local:8123/api/config", status=503, text="unavailable"),
        AiohttpClientMockResponse("GET", "http://remote.local:8123/api/config", status=200, json={"location_name": "Home"}),
    ]

    async def _get_cfg(method, url, data):
        return responses.pop(0)

    aioclient_mock.get("http://remote.local:8123/api/config", side_effect=_get_cfg)
    status, body = await client.rest("GET", "/api/config")
    assert status == 200
    assert body == {"location_name": "Home"}
    assert len(aioclient_mock.mock_calls) == 2

    # Verify allow_redirects=False is passed directly to session.request
    with patch.object(client.session, "request") as req_mock:
        resp_cm = MagicMock()
        resp = MagicMock()
        resp.status = 302
        resp.json = AsyncMock(side_effect=ValueError("no json"))
        resp.text = AsyncMock(return_value="redirect")
        resp_cm.__aenter__ = AsyncMock(return_value=resp)
        resp_cm.__aexit__ = AsyncMock(return_value=False)
        req_mock.return_value = resp_cm

        st, txt = await client.rest("GET", "/api/test")
        assert st == 302 and txt == "redirect"
        assert req_mock.call_args.kwargs["allow_redirects"] is False


async def test_remote_source_automations_connection_drop_and_secret_redaction(
    hass: HomeAssistant,
) -> None:
    src = RemoteSource(
        hass, "http://remote.local:8123", "Bearer-secret-token-xyz", True, set(), False, 14
    )
    src.states = {
        "automation.test": {
            "entity_id": "automation.test",
            "state": "on",
            "attributes": {"id": "123", "friendly_name": "Test"},
        }
    }
    # Not connected -> clean AdvisorError
    with pytest.raises(HomeAssistantError, match="Not connected"):
        await src.async_automations()

    # Connected ws, then connection drops mid-call -> clean AdvisorError with redacted token
    src.client.ws = MagicMock(closed=False)
    with patch.object(
        src.client,
        "call",
        AsyncMock(side_effect=ConnectionError("dropped Bearer-secret-token-xyz")),
    ), pytest.raises(HomeAssistantError) as exc_info:
        await src.async_automations()
    assert "Bearer-secret-token-xyz" not in str(exc_info.value)
    assert "***" in str(exc_info.value)


# ---------------------------------------------------------------------------
# 2. Cancellation, async_stop ordering, single retry handle
# ---------------------------------------------------------------------------


async def test_cancel_run_and_stop_ordering(hass: HomeAssistant, config_dir) -> None:
    entry = await _setup(hass, ai_task_entity="ai_task.fake", show_statistical=False)
    manager = entry.runtime_data
    started = asyncio.Event()
    gate = asyncio.Event()

    async def slow_inner(now: float) -> dict:
        started.set()
        await gate.wait()
        return {"events": 0, "found": 0, "new": []}

    with patch.object(manager, "_run_inner", side_effect=slow_inner):
        run_task = asyncio.create_task(manager.async_run())
        await started.wait()
        assert manager.running is True
        cancelled = await manager.async_cancel_run()
        assert cancelled is True
        res = await run_task

    assert res == {"cancelled": True}
    assert manager.running is False
    assert manager.live is None
    assert manager.data["last_report"]["cancelled"] is True
    assert manager.data["last_report"]["headline"] == "Analysis was cancelled."
    assert await manager.async_cancel_run() is False

    # Verify retry handle replacement cancels previous handle
    cancelled_handles: list[str] = []

    def make_unsub(tag: str):
        def _unsub():
            cancelled_handles.append(tag)

        return _unsub

    with patch(
        "custom_components.automation_advisor.manager.async_call_later",
        side_effect=[make_unsub("first"), make_unsub("second")],
    ):
        manager._schedule_retry(60)
        manager._schedule_retry(120)
    assert cancelled_handles == ["first"]

    # Verify async_stop ordering: cancel retry + cancel run -> stop source -> stop collector -> close archive
    order: list[str] = []
    with (
        patch.object(manager, "async_cancel_run", AsyncMock(side_effect=lambda: order.append("cancel_run") or False)),
        patch.object(manager.source, "async_stop", AsyncMock(side_effect=lambda: order.append("source"))),
        patch.object(manager.collector, "async_stop", AsyncMock(side_effect=lambda: order.append("collector"))),
        patch.object(manager.archive, "close", side_effect=lambda: order.append("archive")),
    ):
        await manager.async_stop()
    assert cancelled_handles == ["first", "second"]
    assert order == ["cancel_run", "source", "collector", "archive"]


# ---------------------------------------------------------------------------
# 3. Rollback across accept / modify / delete / disable / manual
# ---------------------------------------------------------------------------


async def test_rollback_accept_modify_delete_disable_and_manual(
    hass: HomeAssistant, config_dir
) -> None:
    # A) Rollback ACCEPT (deletes created automation)
    entry = await _setup(hass)
    manager = entry.runtime_data
    await hass.async_add_executor_job(manager.archive.add, _shift_to_now(kitchen_events()))
    await manager.async_run()
    ta = next(r for r in manager.pending() if r["suggestion"]["category"] == "trigger_action")
    rec = await manager.async_decide(ta["id"], ACTION_ACCEPT)
    created_eid = rec["result"]["entity_id"]
    assert hass.states.get(created_eid) is not None

    rolled = await manager.async_decide(rec["id"], ACTION_ROLLBACK)
    await hass.async_block_till_done()
    assert rolled["status"] == STATUS_DISMISSED
    assert rolled["result"]["rolled_back"] is True
    assert hass.states.get(created_eid) is None
    assert yaml.safe_load((config_dir / "automations.yaml").read_text()) == []

    # Rolling back a dismissed/non-accepted suggestion fails cleanly
    with pytest.raises(HomeAssistantError, match="Only applied suggestions"):
        await manager.async_decide(rec["id"], ACTION_ROLLBACK)

    # B) Rollback MODIFY (restores previous_config)
    (config_dir / "automations.yaml").write_text(yaml.safe_dump([HALL_CFG]))
    await hass.services.async_call(AUTOMATION_DOMAIN, "reload", blocking=True)
    await hass.async_add_executor_job(manager.archive.add, _hall_override_events(True))
    await manager.async_run()
    review = next(r for r in manager.pending() if r["suggestion"]["category"] == "overridden")
    mod_rec = await manager.async_decide(review["id"], ACTION_MODIFY)
    saved_mod = yaml.safe_load((config_dir / "automations.yaml").read_text())
    assert saved_mod[0].get("conditions")

    await manager.async_decide(mod_rec["id"], ACTION_ROLLBACK)
    saved_restored = yaml.safe_load((config_dir / "automations.yaml").read_text())
    assert not saved_restored[0].get("conditions")

    # C) Rollback DISABLE (re-enables automation)
    await manager.async_decide(mod_rec["id"], "restore")
    dis_rec = await manager.async_decide(mod_rec["id"], ACTION_DISABLE)
    assert hass.states.get("automation.hall_light_on_motion").state == "off"
    await manager.async_decide(dis_rec["id"], ACTION_ROLLBACK)
    assert hass.states.get("automation.hall_light_on_motion").state == "on"

    # D) Rollback DELETE (recreates deleted automation)
    await manager.async_decide(dis_rec["id"], "restore")
    del_rec = await manager.async_decide(dis_rec["id"], ACTION_DELETE)
    await hass.async_block_till_done()
    assert yaml.safe_load((config_dir / "automations.yaml").read_text()) == []
    rb_del = await manager.async_decide(del_rec["id"], ACTION_ROLLBACK)
    await hass.async_block_till_done()
    recreated = yaml.safe_load((config_dir / "automations.yaml").read_text())
    assert len(recreated) == 1 and recreated[0]["alias"] == "Hall light on motion"
    assert rb_del["result"]["restored_entity_id"].startswith("automation.")

    # E) Reject rollback on manual=True result
    manual_rec = {
        "id": "manual_1",
        "status": STATUS_ACCEPTED,
        "action": ACTION_ACCEPT,
        "result": {"manual": True, "yaml": "alias: x"},
        "suggestion": {"title": "Manual", "category": "ai", "kind": "create", "options": ["accept"]},
    }
    manager.data["suggestions"]["manual_1"] = manual_rec
    with pytest.raises(HomeAssistantError, match="Read-only connection"):
        await manager.async_decide("manual_1", ACTION_ROLLBACK)


# ---------------------------------------------------------------------------
# 4. Feedback, semantic suppression, outcome evaluation, sensor, diagnostics
# ---------------------------------------------------------------------------


async def test_feedback_suppression_outcomes_sensor_and_diagnostics(
    hass: HomeAssistant, config_dir
) -> None:
    entry = await _setup(
        hass,
        ai_provider=PROVIDER_OPENAI,
        ai_model="gpt-4o-mini",
        ai_api_key="sk-super-secret-value-123456",
        privacy_mode=PRIVACY_ANONYMIZED,
        show_statistical=False,
    )
    manager = entry.runtime_data
    await hass.async_add_executor_job(manager.archive.add, _shift_to_now(kitchen_events()))

    motion = [{"trigger": "state", "entity_id": "binary_sensor.kitchen_motion", "to": "on"}]
    dark = [
        {
            "condition": "or",
            "conditions": [
                {"condition": "sun", "after": "sunset", "after_offset": "-01:00:00"},
                {"condition": "sun", "before": "sunrise", "before_offset": "02:00:00"},
            ],
        }
    ]
    on = [{"action": "light.turn_on", "target": {"entity_id": "light.kitchen"}}]
    idea = {
        "kind": "create",
        "title": "Kitchen light on motion",
        "why": "Evening habit",
        "automation": {"triggers": motion, "conditions": dark, "actions": on},
    }

    with patch(
        "custom_components.automation_advisor.llm._generate",
        AsyncMock(return_value=_ai_json([idea])),
    ):
        await manager.async_run()

    assert len(manager.pending()) == 1
    sid = manager.pending()[0]["id"]

    # Negative feedback suppresses semantically identical AI proposals
    fb_res = await manager.async_feedback(sid, "negative", reason="too_aggressive", note="Too bright")
    assert fb_res["learning_summary"]["negative_count"] == 1
    assert fb_res["learning_summary"]["suppressed_count"] == 1

    idea_reworded = {**idea, "title": "Kitchen light motion v2"}
    with patch(
        "custom_components.automation_advisor.llm._generate",
        AsyncMock(return_value=_ai_json([idea_reworded])),
    ):
        await manager.async_run()
    # Original pending remains, but reworded duplicate intent was suppressed
    assert [r["suggestion"]["title"] for r in manager.pending()] == ["Kitchen light on motion"]
    assert "Kitchen light motion v2" in manager.data["last_report"]["ai"]["suppressed"]

    # Positive feedback clears suppression
    await manager.async_feedback(sid, "positive", reason="helpful")
    assert manager.snapshot()["learning_summary"]["suppressed_count"] == 0

    # Accept, record post-accept runs, verify outcome + sensor attributes
    rec = await manager.async_decide(sid, ACTION_ACCEPT)
    created_eid = rec["result"]["entity_id"]
    decided = rec["decided_at"]
    manager.data["suggestions"][sid]["decided_at"] = decided - 3600
    base = decided - 1800
    await hass.async_add_executor_job(
        manager.archive.add,
        [
            A.Event(base + i * 300, created_eid, None, "triggered", A.CAUSE_OTHER)
            for i in range(4)
        ]
        + [
            A.Event(base + i * 300 + 1, "light.kitchen", "off", "on", A.CAUSE_AUTOMATION, created_eid)
            for i in range(4)
        ],
    )
    with patch(
        "custom_components.automation_advisor.llm._generate",
        AsyncMock(return_value=_ai_json([])),
    ):
        await manager.async_run()

    snap = manager.snapshot()
    assert snap["provider"]["type"] == PROVIDER_OPENAI
    assert snap["provider"]["is_local"] is False
    assert snap["provider"]["configured"] is True
    assert "sk-super-secret" not in json.dumps(snap)
    assert snap["privacy_mode"] == PRIVACY_ANONYMIZED
    accepted_card = next(s for s in snap["suggestions"] if s["id"] == sid)
    assert accepted_card["outcome"]["health"] == "healthy"

    sensor_state = hass.states.get("sensor.automation_advisor_pending_suggestions")
    assert sensor_state.attributes["provider_type"] == PROVIDER_OPENAI
    assert sensor_state.attributes["provider_is_local"] is False
    assert sensor_state.attributes["privacy_mode"] == PRIVACY_ANONYMIZED
    assert sensor_state.attributes["learning_outcomes_healthy"] == 1
    assert sensor_state.attributes["learning_outcomes_attention"] == 0

    # Diagnostics redacts secrets in both data & options and error strings
    entry_remote = MockConfigEntry(
        domain=DOMAIN,
        title="Jarvis",
        data={CONF_MODE: MODE_REMOTE, CONF_URL: "http://remote.local:8123", CONF_TOKEN: "tok-secret-999999"},
        options={CONF_AI_PROVIDER: PROVIDER_OPENAI, CONF_AI_API_KEY: "sk-super-secret-value-123456"},
    )
    entry_remote.add_to_hass(hass)
    entry_remote.runtime_data = manager
    manager.data["last_error"] = "failed with tok-secret-999999 and sk-super-secret-value-123456"
    diag = await async_get_config_entry_diagnostics(hass, entry_remote)
    dumped_diag = json.dumps(diag)
    assert "tok-secret-999999" not in dumped_diag
    assert "sk-super-secret-value-123456" not in dumped_diag
    assert diag["entry"]["data"][CONF_TOKEN] == "**REDACTED**"
    assert diag["entry"]["options"][CONF_AI_API_KEY] == "**REDACTED**"


# ---------------------------------------------------------------------------
# 5. WebSocket commands: cancel, feedback, test_provider, bounds, redaction
# ---------------------------------------------------------------------------


async def test_websocket_new_commands_bounds_and_redaction(
    hass: HomeAssistant, config_dir, hass_ws_client, aioclient_mock
) -> None:
    entry = await _setup(
        hass,
        ai_provider=PROVIDER_OLLAMA,
        ai_url="http://ollama.local:11434",
        ai_model="llama3.2",
        ai_api_key="sk-ws-secret-123456",
        show_statistical=False,
    )
    manager = entry.runtime_data
    client = await hass_ws_client(hass)

    # test_provider success
    aioclient_mock.get(
        "http://ollama.local:11434/api/tags",
        json={"models": [{"name": "llama3.2"}]},
    )
    await client.send_json_auto_id({"type": f"{DOMAIN}/test_provider"})
    msg = await client.receive_json()
    assert msg["success"] and msg["result"]["ok"] is True
    assert msg["result"]["is_local"] is True

    # cancel when idle
    await client.send_json_auto_id({"type": f"{DOMAIN}/cancel"})
    msg = await client.receive_json()
    assert msg["success"] and msg["result"] == {"cancelled": False}

    # feedback command + secret redaction on error
    await client.send_json_auto_id(
        {"type": f"{DOMAIN}/feedback", "suggestion_id": "missing", "rating": "negative"}
    )
    msg = await client.receive_json()
    assert not msg["success"]

    # Length limit enforcement on edit / fix / build / feedback
    await client.send_json_auto_id(
        {"type": f"{DOMAIN}/edit", "suggestion_id": "x", "instruction": "a" * 2001}
    )
    assert not (await client.receive_json())["success"]

    await client.send_json_auto_id(
        {"type": f"{DOMAIN}/edit", "suggestion_id": "x", "yaml": "a" * 65537}
    )
    assert not (await client.receive_json())["success"]

    await client.send_json_auto_id(
        {"type": f"{DOMAIN}/fix", "automation": "automation.x", "problem": "p" * 2001}
    )
    assert not (await client.receive_json())["success"]

    await client.send_json_auto_id(
        {"type": f"{DOMAIN}/build", "request": "r" * 2001}
    )
    assert not (await client.receive_json())["success"]

    await client.send_json_auto_id(
        {"type": f"{DOMAIN}/feedback", "suggestion_id": "x", "rating": "positive", "note": "n" * 501}
    )
    assert not (await client.receive_json())["success"]

    # ws_automations / ws_devices catch exceptions and redact secrets
    with patch.object(
        manager,
        "async_automation_list",
        AsyncMock(side_effect=RuntimeError("boom sk-ws-secret-123456")),
    ):
        await client.send_json_auto_id({"type": f"{DOMAIN}/automations"})
        msg = await client.receive_json()
        assert not msg["success"]
        assert "sk-ws-secret-123456" not in msg["error"]["message"]
        assert "***" in msg["error"]["message"]

    with patch.object(
        manager,
        "async_device_list",
        AsyncMock(side_effect=RuntimeError("dev boom sk-ws-secret-123456")),
    ):
        await client.send_json_auto_id({"type": f"{DOMAIN}/devices"})
        msg = await client.receive_json()
        assert not msg["success"]
        assert "sk-ws-secret-123456" not in msg["error"]["message"]


# ---------------------------------------------------------------------------
# 6. Config Flow, Reconfigure Flow, and Options Flow
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("provider", "extra_input", "mock_method", "mock_url", "mock_payload"),
    [
        (
            PROVIDER_OLLAMA,
            {CONF_AI_URL: "http://ollama.local:11434", CONF_AI_MODEL: "llama3.2", CONF_AI_NUM_CTX: 8192, CONF_AI_THINK: True},
            "get",
            "http://ollama.local:11434/api/tags",
            {"models": [{"name": "llama3.2"}]},
        ),
        (
            PROVIDER_OPENAI,
            {CONF_AI_API_KEY: "sk-test-openai-123456", CONF_AI_MODEL: "gpt-4o-mini"},
            "get",
            "https://api.openai.com/v1/models",
            {"data": [{"id": "gpt-4o-mini"}]},
        ),
        (
            PROVIDER_ANTHROPIC,
            {CONF_AI_API_KEY: "sk-ant-test-123456", CONF_AI_MODEL: "claude-sonnet-4-20250514"},
            "get",
            "https://api.anthropic.com/v1/models",
            {"data": [{"id": "claude-sonnet-4-20250514"}]},
        ),
        (
            PROVIDER_GOOGLE,
            {CONF_AI_API_KEY: "AIzaTestKey1234567890", CONF_AI_MODEL: "gemini-2.5-flash"},
            "get",
            "https://generativelanguage.googleapis.com/v1beta/models",
            {"models": [{"name": "models/gemini-2.5-flash", "supportedGenerationMethods": ["generateContent"]}]},
        ),
        (
            PROVIDER_OPENAI_COMPATIBLE,
            {CONF_AI_URL: "http://192.168.1.50:1234/v1", CONF_AI_MODEL: "qwen2.5-14b"},
            "get",
            "http://192.168.1.50:1234/v1/models",
            {"data": [{"id": "qwen2.5-14b"}]},
        ),
    ],
)
async def test_config_flow_direct_providers(
    hass: HomeAssistant,
    config_dir,
    aioclient_mock,
    provider: str,
    extra_input: dict,
    mock_method: str,
    mock_url: str,
    mock_payload: dict,
) -> None:
    getattr(aioclient_mock, mock_method)(mock_url, json=mock_payload)

    res = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    res = await hass.config_entries.flow.async_configure(res["flow_id"], {"next_step_id": "local"})
    assert res["type"] == "form" and res["step_id"] == "local"

    res = await hass.config_entries.flow.async_configure(
        res["flow_id"], {CONF_AI_PROVIDER: provider}
    )
    assert res["type"] == "form" and res["step_id"] == "provider"

    res = await hass.config_entries.flow.async_configure(res["flow_id"], extra_input)
    assert res["type"] == "create_entry"
    assert res["data"] == {CONF_MODE: MODE_LOCAL}
    assert res["options"][CONF_AI_PROVIDER] == provider
    assert res["options"][CONF_AI_MODEL] == extra_input[CONF_AI_MODEL]


async def test_config_flow_validation_errors_reconfigure_and_options_redirect(
    hass: HomeAssistant, config_dir, aioclient_mock
) -> None:
    # Remote SSRF/invalid URL rejected before connection attempt
    res = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    res = await hass.config_entries.flow.async_configure(res["flow_id"], {"next_step_id": "remote"})
    res = await hass.config_entries.flow.async_configure(
        res["flow_id"],
        {CONF_URL: "http://169.254.169.254", CONF_TOKEN: "tok", CONF_VERIFY_SSL: True},
    )
    assert res["type"] == "form" and res["errors"]["base"] == "invalid_url"

    # Model not found error on Ollama provider step
    aioclient_mock.get(
        "http://ollama.local:11434/api/tags",
        json={"models": [{"name": "qwen2.5:7b"}]},
    )
    res2 = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    res2 = await hass.config_entries.flow.async_configure(res2["flow_id"], {"next_step_id": "local"})
    res2 = await hass.config_entries.flow.async_configure(
        res2["flow_id"], {CONF_AI_PROVIDER: PROVIDER_OLLAMA}
    )
    res2 = await hass.config_entries.flow.async_configure(
        res2["flow_id"], {CONF_AI_URL: "http://ollama.local:11434", CONF_AI_MODEL: "missing-model"}
    )
    assert res2["type"] == "form" and res2["errors"]["base"] == "model_not_found"

    # Complete with valid model
    res2 = await hass.config_entries.flow.async_configure(
        res2["flow_id"], {CONF_AI_URL: "http://ollama.local:11434", CONF_AI_MODEL: "qwen2.5:7b"}
    )
    assert res2["type"] == "create_entry"
    await hass.async_block_till_done()
    entry = hass.config_entries.async_entries(DOMAIN)[0]

    # OptionsFlow redirects to provider step when switching to a direct provider (OpenAI)
    aioclient_mock.clear_requests()
    aioclient_mock.get(
        "https://api.openai.com/v1/models",
        json={"data": [{"id": "gpt-4o-mini"}]},
    )
    opt = await hass.config_entries.options.async_init(entry.entry_id)
    opt = await hass.config_entries.options.async_configure(
        opt["flow_id"],
        {
            "interval_hours": 12,
            "lookback_days": 14,
            "min_occurrences": 5,
            "min_confidence": 0.6,
            "override_window_s": 90,
            "dismissed_retention_days": 30,
            CONF_AI_PROVIDER: PROVIDER_OPENAI,
            CONF_PRIVACY_MODE: PRIVACY_ANONYMIZED,
            "configure_ai_provider": True,
            "excluded_entities": [],
            "notify": True,
            "test_ignore_existing": False,
        },
    )
    assert opt["type"] == "form" and opt["step_id"] == "provider"
    opt = await hass.config_entries.options.async_configure(
        opt["flow_id"],
        {CONF_AI_API_KEY: "sk-options-1234567890", CONF_AI_MODEL: "gpt-4o-mini"},
    )
    assert opt["type"] == "create_entry"
    await hass.async_block_till_done()
    assert entry.options[CONF_AI_PROVIDER] == PROVIDER_OPENAI
    assert entry.options[CONF_PRIVACY_MODE] == PRIVACY_ANONYMIZED

    # Reconfigure flow updates privacy mode & switches back to Ollama without losing entry
    aioclient_mock.clear_requests()
    aioclient_mock.get(
        "http://ollama.local:11434/api/tags",
        json={"models": [{"name": "llama3.2"}]},
    )
    rec = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "reconfigure", "entry_id": entry.entry_id}
    )
    assert rec["type"] == "form" and rec["step_id"] == "reconfigure"
    rec = await hass.config_entries.flow.async_configure(
        rec["flow_id"],
        {CONF_AI_PROVIDER: PROVIDER_OLLAMA, CONF_PRIVACY_MODE: "standard"},
    )
    assert rec["type"] == "form" and rec["step_id"] == "provider"
    rec = await hass.config_entries.flow.async_configure(
        rec["flow_id"],
        {CONF_AI_URL: "http://ollama.local:11434", CONF_AI_MODEL: "llama3.2"},
    )
    assert rec["type"] == "abort" and rec["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert entry.options[CONF_AI_PROVIDER] == PROVIDER_OLLAMA
    assert entry.options[CONF_AI_MODEL] == "llama3.2"


async def test_ws_cancel_active_run_and_rollback_via_ws_and_service(
    hass: HomeAssistant, config_dir, hass_ws_client, aioclient_mock
) -> None:
    entry = await _setup(
        hass,
        ai_provider=PROVIDER_OPENAI,
        ai_api_key="sk-ws-rollback-secret-1234",
        ai_model="gpt-4o-mini",
    )
    manager = entry.runtime_data
    client = await hass_ws_client(hass)

    # Cancel active ws_run via ws_cancel
    started = asyncio.Event()
    gate = asyncio.Event()

    async def slow_inner(now: float) -> dict:
        started.set()
        await gate.wait()
        return {"events": 0, "found": 0, "new": []}

    with patch.object(manager, "_run_inner", side_effect=slow_inner):
        await client.send_json_auto_id({"type": f"{DOMAIN}/run"})
        await started.wait()
        # Use a second WS client or call async_cancel_run / send cancel message
        client2 = await hass_ws_client(hass)
        await client2.send_json_auto_id({"type": f"{DOMAIN}/cancel"})
        cancel_msg = await client2.receive_json()
        assert cancel_msg["success"] and cancel_msg["result"] == {"cancelled": True}
        run_msg = await client.receive_json()
        assert run_msg["success"]
        assert run_msg["result"]["cancelled"] is True
        assert run_msg["result"]["report"]["cancelled"] is True

    # test_provider error redacts API key
    aioclient_mock.get(
        "https://api.openai.com/v1/models",
        status=401,
        text="invalid key sk-ws-rollback-secret-1234",
    )
    await client.send_json_auto_id({"type": f"{DOMAIN}/test_provider"})
    tp_msg = await client.receive_json()
    assert tp_msg["success"] and tp_msg["result"]["ok"] is False
    assert "sk-ws-rollback-secret-1234" not in tp_msg["result"]["error"]

    # Rollback via WS decide and via service
    await hass.async_add_executor_job(manager.archive.add, _shift_to_now(kitchen_events()))
    with patch(
        "custom_components.automation_advisor.llm._generate",
        AsyncMock(return_value=_ai_json([])),
    ):
        await manager.async_run()
    ta = next(r for r in manager.pending() if r["suggestion"]["category"] == "trigger_action")

    await client.send_json_auto_id(
        {"type": f"{DOMAIN}/decide", "suggestion_id": ta["id"], "action": ACTION_ACCEPT}
    )
    acc_msg = await client.receive_json()
    assert acc_msg["success"] and acc_msg["result"]["status"] == STATUS_ACCEPTED

    await client.send_json_auto_id(
        {"type": f"{DOMAIN}/decide", "suggestion_id": ta["id"], "action": ACTION_ROLLBACK}
    )
    rb_msg = await client.receive_json()
    assert rb_msg["success"] and rb_msg["result"]["result"]["rolled_back"] is True

    # Feedback via WS
    await client.send_json_auto_id(
        {
            "type": f"{DOMAIN}/feedback",
            "suggestion_id": ta["id"],
            "rating": "negative",
            "reason": "too_aggressive",
            "note": "Runs too often",
        }
    )
    fb_msg = await client.receive_json()
    assert fb_msg["success"] and fb_msg["result"]["record"]["feedback"]["reason"] == "too_aggressive"

    # Re-accept via service and rollback via service
    await hass.services.async_call(
        DOMAIN, "decide", {"suggestion_id": ta["id"], "action": ACTION_ACCEPT}, blocking=True
    )
    srv_rb = await hass.services.async_call(
        DOMAIN,
        "decide",
        {"suggestion_id": ta["id"], "action": ACTION_ROLLBACK},
        blocking=True,
        return_response=True,
    )
    assert srv_rb["status"] == STATUS_DISMISSED
    assert srv_rb["result"]["rolled_back"] is True


async def test_remote_reconfigure_updates_url_preserving_entry(
    hass: HomeAssistant, config_dir
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Jarvis (Old, read-only)",
        data={
            CONF_MODE: MODE_REMOTE,
            CONF_URL: "http://old-ha.local:8123",
            CONF_TOKEN: "old-token-123456",
            CONF_VERIFY_SSL: True,
        },
        options={CONF_AI_PROVIDER: "none"},
    )
    entry.add_to_hass(hass)

    with patch(
        "custom_components.automation_advisor.config_flow.async_test_connection",
        AsyncMock(return_value={"version": "2026.1.0", "location": "New Home", "entities": 10}),
    ):
        rec = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "reconfigure", "entry_id": entry.entry_id}
        )
        assert rec["type"] == "form" and rec["step_id"] == "reconfigure"
        rec = await hass.config_entries.flow.async_configure(
            rec["flow_id"],
            {
                CONF_URL: "http://new-ha.local:8123",
                CONF_TOKEN: "new-token-654321",
                CONF_VERIFY_SSL: False,
            },
        )
    assert rec["type"] == "abort" and rec["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert entry.data[CONF_URL] == "http://new-ha.local:8123"
    assert entry.data[CONF_TOKEN] == "new-token-654321"
    assert entry.data[CONF_VERIFY_SSL] is False


async def test_merge_applied_rollback_chains_and_ollama_ai_task_is_local(
    hass: HomeAssistant, config_dir
) -> None:
    from homeassistant.config_entries import ConfigSubentryData
    from homeassistant.helpers import entity_registry as er

    # 1) Ollama-backed ha_ai_task entity reports is_local=True in snapshot() and sensor
    ollama_entry = MockConfigEntry(
        domain="ollama",
        data={"url": "http://ollama.local:11434"},
        subentries_data=[
            ConfigSubentryData(
                data={"model": "llama3.2", "num_ctx": 8192},
                subentry_type="ai_task_data",
                title="Ollama AI Task",
                unique_id=None,
            )
        ],
    )
    ollama_entry.add_to_hass(hass)
    sub_id = next(iter(ollama_entry.subentries))
    er.async_get(hass).async_get_or_create(
        "ai_task",
        "ollama",
        "oll1",
        config_entry=ollama_entry,
        config_subentry_id=sub_id,
        suggested_object_id="ollama_local_task",
    )

    entry = await _setup(
        hass,
        ai_task_entity="ai_task.ollama_local_task",
        show_statistical=False,
    )
    manager = entry.runtime_data
    snap = manager.snapshot()
    assert snap["provider"]["type"] == "ha_ai_task"
    assert snap["provider"]["is_local"] is True
    sensor_state = hass.states.get("sensor.automation_advisor_pending_suggestions")
    assert sensor_state.attributes["provider_is_local"] is True

    # 2) accept -> modify -> rollback
    await hass.async_add_executor_job(manager.archive.add, _shift_to_now(kitchen_events()))
    motion = [{"trigger": "state", "entity_id": "binary_sensor.kitchen_motion", "to": "on"}]
    dark = [
        {
            "condition": "or",
            "conditions": [
                {"condition": "sun", "after": "sunset", "after_offset": "-01:00:00"},
                {"condition": "sun", "before": "sunrise", "before_offset": "02:00:00"},
            ],
        }
    ]
    on = [{"action": "light.turn_on", "target": {"entity_id": "light.kitchen"}}]
    with patch(
        "custom_components.automation_advisor.llm._generate",
        AsyncMock(
            return_value=_ai_json(
                [
                    {
                        "kind": "create",
                        "title": "Kitchen motion v0",
                        "why": "Evening",
                        "automation": {"triggers": motion, "conditions": dark, "actions": on},
                    }
                ]
            )
        ),
    ):
        await manager.async_run()
    s0 = manager.pending()[0]
    accepted = await manager.async_decide(s0["id"], ACTION_ACCEPT)
    eid = accepted["result"]["entity_id"]

    # Modify via async_fix (creates review suggestion targeting created eid) -> merged onto accepted card
    async def fake_fix_v1(hass_, *, task_name, entity_id, instructions, **kw):
        return SimpleNamespace(
            data=json.dumps(
                {
                    "title": "Kitchen motion v1",
                    "why": "Tighten after 18:00",
                    "automation": {
                        "triggers": motion,
                        "conditions": [{"condition": "time", "after": "18:00:00"}],
                        "actions": on,
                    },
                }
            ),
            conversation_id="c1",
        )

    with patch("custom_components.automation_advisor.llm._generate", side_effect=fake_fix_v1):
        fix1 = await manager.async_fix(eid, "too early")
    merged1 = await manager.async_decide(fix1["id"], ACTION_MODIFY)
    assert merged1["id"] == accepted["id"]
    assert merged1["previous_config"]["conditions"] == dark
    assert merged1["history"][-1]["previous_config"]["conditions"] == dark

    # Second modify (v1 -> v2), then rollback restores v1
    async def fake_fix_v2(hass_, *, task_name, entity_id, instructions, **kw):
        return SimpleNamespace(
            data=json.dumps(
                {
                    "title": "Kitchen motion v2",
                    "why": "Tighten after 19:00",
                    "automation": {
                        "triggers": motion,
                        "conditions": [{"condition": "time", "after": "19:00:00"}],
                        "actions": on,
                    },
                }
            ),
            conversation_id="c1",
        )

    with patch("custom_components.automation_advisor.llm._generate", side_effect=fake_fix_v2):
        fix2 = await manager.async_fix(eid, "still too early")
    merged2 = await manager.async_decide(fix2["id"], ACTION_MODIFY)
    assert merged2["id"] == accepted["id"]
    assert merged2["previous_config"]["conditions"] == [{"condition": "time", "after": "18:00:00"}]
    assert merged2["history"][-1]["previous_config"]["conditions"] == [
        {"condition": "time", "after": "18:00:00"}
    ]

    saved_v2 = yaml.safe_load((config_dir / "automations.yaml").read_text())
    assert saved_v2[0]["conditions"] == [{"condition": "time", "after": "19:00:00"}]

    rb_mod = await manager.async_decide(merged2["id"], ACTION_ROLLBACK)
    assert rb_mod["result"]["rolled_back"] is True
    saved_v1 = yaml.safe_load((config_dir / "automations.yaml").read_text())
    assert saved_v1[0]["conditions"] == [{"condition": "time", "after": "18:00:00"}]

    # 3) accept -> delete -> rollback (synthetic review delete on existing created card)
    # Restore card as accepted on v1 and apply a merged delete suggestion targeting eid
    merged2.update(status=STATUS_ACCEPTED, dismissed_at=None, rolled_back_at=None)
    merged2["result"].pop("rolled_back", None)
    del_sg = {
        "id": "del_chain_1",
        "status": STATUS_PENDING,
        "created": time.time(),
        "last_seen": time.time(),
        "suggestion": {
            "kind": "review",
            "category": "broken",
            "fingerprint": "del_chain_1",
            "title": "Delete kitchen",
            "description": "remove",
            "confidence": 1.0,
            "evidence": {},
            "target_automation": eid,
            "options": [ACTION_DELETE],
        },
    }
    manager.data["suggestions"]["del_chain_1"] = del_sg
    merged_del = await manager.async_decide("del_chain_1", ACTION_DELETE)
    await hass.async_block_till_done()
    assert merged_del["id"] == merged2["id"]
    assert yaml.safe_load((config_dir / "automations.yaml").read_text()) == []
    assert merged_del["previous_config"]["conditions"] == [{"condition": "time", "after": "18:00:00"}]

    rb_del = await manager.async_decide(merged_del["id"], ACTION_ROLLBACK)
    await hass.async_block_till_done()
    assert rb_del["result"]["rolled_back"] is True
    recreated = yaml.safe_load((config_dir / "automations.yaml").read_text())
    assert len(recreated) == 1
    assert recreated[0]["conditions"] == [{"condition": "time", "after": "18:00:00"}]



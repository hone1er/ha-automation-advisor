"""Regression tests for empirical edge-case bugs uncovered during challenge review."""

from __future__ import annotations

import asyncio
from datetime import date, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import aiohttp
import pytest
from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.automation_advisor import analysis as A
from custom_components.automation_advisor import llm, security
from custom_components.automation_advisor.const import (
    ACTION_ACCEPT,
    ACTION_MODIFY,
    ACTION_ROLLBACK,
    CONF_AI_PROVIDER,
    CONF_AI_TASK_ENTITY,
    CONF_MODE,
    DOMAIN,
    MODE_LOCAL,
    PRIVACY_ANONYMIZED,
    PROVIDER_HA_AI_TASK,
    PROVIDER_OPENAI,
)
from custom_components.automation_advisor.manager import AdvisorManager
from custom_components.automation_advisor.providers import (
    ProviderConfig,
    ProviderError,
    build_provider,
)

TZ = ZoneInfo("America/Los_Angeles")


def _ts(h: int, m: int = 0, day: int = 20) -> float:
    return datetime(2026, 10, day, h, m, tzinfo=TZ).timestamp()


async def test_anonymized_mode_redacts_presence_in_leads_and_digest(hass: HomeAssistant) -> None:
    """Anonymized mode must not leak real person.* / device_tracker.* IDs or names in leads or digest."""
    ents = {
        "person.alice": A.EntityInfo("person.alice", "Alice", None, "Home"),
        "light.porch": A.EntityInfo("light.porch", "Porch Light", None, "Porch"),
    }
    events = []
    for day in range(15, 22):
        events.append(A.Event(_ts(18, 0, day=day), "person.alice", "not_home", "home"))
        events.append(A.Event(_ts(18, 1, day=day), "light.porch", "off", "on", A.CAUSE_MANUAL))
        events.append(A.Event(_ts(23, 0, day=day), "person.alice", "home", "not_home"))
        events.append(A.Event(_ts(23, 1, day=day), "light.porch", "on", "off", A.CAUSE_MANUAL))
    ctx = A.Context(
        events=events,
        entities=ents,
        automations=[],
        tz=TZ,
        sun={date(2026, 10, day): (_ts(7, 0, day=day), _ts(18, 0, day=day)) for day in range(15, 22)},
    )
    leads = A.analyze(ctx)
    assert leads, "Expected presence-triggered lead"

    captured_prompts: list[str] = []

    async def fake_gen(hass_arg, **kwargs):
        captured_prompts.append(kwargs["instructions"])
        return MagicMock(data='{"ideas": []}')

    with patch("custom_components.automation_advisor.llm._generate", side_effect=fake_gen):
        await llm.async_ai_suggestions(
            hass,
            None,
            leads,
            ctx,
            {"person.alice", "light.porch"},
            learning_context="- Note: alice prefers porch light manual; avoid person.removed_user",
            privacy_mode=PRIVACY_ANONYMIZED,
        )

    prompt = captured_prompts[0]
    assert "person.alice" not in prompt
    assert "Alice" not in prompt
    assert "alice" not in prompt.lower()
    assert "person.removed_user" not in prompt


async def test_merge_applied_preserves_previous_config_for_rollback(hass: HomeAssistant) -> None:
    """Applying a modify after accept on the same automation must keep rollback working."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MODE: MODE_LOCAL},
        options={CONF_AI_PROVIDER: PROVIDER_HA_AI_TASK, CONF_AI_TASK_ENTITY: "ai_task.fake"},
    )
    entry.add_to_hass(hass)
    mgr = AdvisorManager(hass, entry)
    mgr.store = MagicMock(async_load=AsyncMock(return_value=None), async_save=AsyncMock())
    await mgr._import_ai_options()

    v1_cfg = {
        "alias": "Kitchen motion",
        "mode": "single",
        "triggers": [{"trigger": "state", "entity_id": "binary_sensor.m", "to": "on"}],
        "actions": [{"action": "light.turn_on", "target": {"entity_id": "light.k"}}],
    }
    v2_cfg = {
        "alias": "Kitchen motion",
        "mode": "single",
        "triggers": [{"trigger": "state", "entity_id": "binary_sensor.m", "to": "on"}],
        "conditions": [{"condition": "state", "entity_id": "sun.sun", "state": "below_horizon"}],
        "actions": [{"action": "light.turn_on", "target": {"entity_id": "light.k"}}],
    }
    mgr.data["suggestions"] = {
        "sg_create": {
            "id": "sg_create",
            "status": "pending",
            "created": 100.0,
            "last_seen": 100.0,
            "suggestion": {
                "kind": "create",
                "category": "ai",
                "fingerprint": "sg_create",
                "title": "Kitchen motion",
                "description": "d",
                "confidence": 0.9,
                "evidence": {},
                "automation": v1_cfg,
                "options": ["accept"],
            },
        },
        "sg_modify": {
            "id": "sg_modify",
            "status": "pending",
            "created": 200.0,
            "last_seen": 200.0,
            "suggestion": {
                "kind": "review",
                "category": "ai",
                "fingerprint": "sg_modify",
                "title": "Fix Kitchen motion",
                "description": "d",
                "confidence": 0.9,
                "evidence": {},
                "automation": {"id": "cfg_1", **v2_cfg},
                "target_automation": "automation.kitchen_motion",
                "options": ["modify"],
            },
        },
    }
    fake_auto = A.ExistingAutomation(
        entity_id="automation.kitchen_motion",
        alias="Kitchen motion",
        config_id="cfg_1",
        editable=True,
        enabled=True,
        config={"id": "cfg_1", **v1_cfg},
    )
    mgr.source = MagicMock(
        can_write=True,
        label="this Home Assistant",
        async_create=AsyncMock(return_value="automation.kitchen_motion"),
        async_automations=AsyncMock(return_value=[fake_auto]),
        async_update=AsyncMock(return_value={"id": "cfg_1", **v1_cfg}),
        async_catalog=AsyncMock(return_value={"areas": [], "devices": [], "entities": {
            "binary_sensor.m": {"name": "M"}, "light.k": {"name": "K"}}}),
        status=MagicMock(return_value={"mode": "local", "label": "this HA", "can_write": True}),
    )

    await mgr.async_decide("sg_create", ACTION_ACCEPT)
    merged = await mgr.async_decide("sg_modify", ACTION_MODIFY)
    rolled = await mgr.async_decide(merged["id"], ACTION_ROLLBACK)
    assert rolled["result"]["rolled_back"] is True


async def test_snapshot_reports_local_for_ollama_backed_ai_task(hass: HomeAssistant) -> None:
    """snapshot()['provider']['is_local'] should reflect local Ollama ai_task entities."""
    ollama_entry = MockConfigEntry(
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
    ollama_entry.add_to_hass(hass)
    sub_id = next(iter(ollama_entry.subentries))
    ent = er.async_get(hass).async_get_or_create(
        "ai_task",
        "ollama",
        "oll1",
        config_entry=ollama_entry,
        config_subentry_id=sub_id,
        suggested_object_id="ollama_task",
    )
    adv_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MODE: MODE_LOCAL},
        options={CONF_AI_PROVIDER: PROVIDER_HA_AI_TASK, CONF_AI_TASK_ENTITY: ent.entity_id},
    )
    adv_entry.add_to_hass(hass)
    mgr = AdvisorManager(hass, adv_entry)
    await mgr._import_ai_options()
    assert mgr.snapshot()["provider"]["is_local"] is True


async def test_provider_blocks_3xx_redirect(
    hass: HomeAssistant, aioclient_mock
) -> None:
    """3xx redirects with allow_redirects=False must raise ProviderError rather than returning empty truncated data."""
    cfg = ProviderConfig(provider_type=PROVIDER_OPENAI, model="gpt-4o-mini", api_key="sk-1234567890")
    provider = build_provider(hass, cfg)

    aioclient_mock.post(
        "https://api.openai.com/v1/chat/completions",
        status=302,
        text="<html>Moved</html>",
    )
    with pytest.raises(ProviderError):
        await provider.async_generate("hi", task_name="t")


async def test_provider_mid_stream_drop_does_not_duplicate_output(
    hass: HomeAssistant,
) -> None:
    """Mid-stream ClientConnectionError must not retry into dirty buffers and duplicate partial chunks."""
    cfg = ProviderConfig(provider_type=PROVIDER_OPENAI, model="gpt-4o-mini", api_key="sk-1234567890")
    provider = build_provider(hass, cfg)

    class BrokenStreamContent:
        def __init__(self, chunks: list[bytes], fail_after: int | None):
            self._chunks = chunks
            self._fail_after = fail_after

        async def __aiter__(self):
            for i, c in enumerate(self._chunks):
                if i == self._fail_after:
                    raise aiohttp.ClientConnectionError("stream dropped mid-flight")
                yield c

    class FakeResp:
        def __init__(self, status: int, chunks: list[bytes], fail_after: int | None = None):
            self.status = status
            self.content = BrokenStreamContent(chunks, fail_after)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def text(self):
            return ""

    calls = 0

    def fake_request(method, url, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return FakeResp(
                200,
                [
                    b'data: {"choices": [{"delta": {"content": "{\\"a\\": "}}]}\n',
                    b'data: {"choices": [{"delta": {"content": "never"}}]}\n',
                ],
                fail_after=1,
            )
        return FakeResp(
            200,
            [
                b'data: {"choices": [{"delta": {"content": "{\\"a\\": "}}]}\n',
                b'data: {"choices": [{"delta": {"content": "1}"}, "finish_reason": "stop"}]}\n',
                b"data: [DONE]\n",
            ],
        )

    with (
        patch("custom_components.automation_advisor.providers.asyncio.sleep", AsyncMock()),
        patch.object(aiohttp.ClientSession, "request", side_effect=fake_request),
    ):
        try:
            resp = await provider.async_generate("hi", task_name="t")
        except ProviderError:
            pass
        else:
            assert resp.data == '{"a": 1}'


def test_security_blocks_automation_toggle() -> None:
    """automation.toggle must be blocked just like automation.turn_off / homeassistant.toggle."""
    cfg = {
        "triggers": [{"trigger": "state", "entity_id": "binary_sensor.m", "to": "on"}],
        "actions": [{"action": "automation.toggle", "target": {"entity_id": "automation.security"}}],
    }
    assert security.check_unsafe_automation(cfg) is not None


async def test_live_session_sets_kind_run_for_panel_cancel_button(hass: HomeAssistant) -> None:
    """panel.js gates #cancel-run on `l.kind === 'run'`; manager.live must set kind='run' during async_run."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_MODE: MODE_LOCAL},
        options={CONF_AI_PROVIDER: PROVIDER_HA_AI_TASK, CONF_AI_TASK_ENTITY: "ai_task.fake"},
    )
    entry.add_to_hass(hass)
    mgr = AdvisorManager(hass, entry)
    mgr.store = MagicMock(async_load=AsyncMock(return_value=None), async_save=AsyncMock())
    await mgr._import_ai_options()
    mgr.archive.open()
    try:
        mgr.source = MagicMock(
            label="local",
            tz=TZ,
            async_prepare=AsyncMock(),
            entity_info=MagicMock(return_value={}),
            async_automations=AsyncMock(return_value=[]),
            sun_table=MagicMock(return_value={}),
            entity_ids=MagicMock(return_value=set()),
            status=MagicMock(return_value={"mode": "local", "label": "local", "can_write": True}),
        )
        observed_live: list[dict | None] = []
        started = asyncio.Event()

        async def slow_ai(*args, **kwargs):
            observed_live.append(dict(mgr.live) if mgr.live else None)
            started.set()
            await asyncio.sleep(5)
            return [], {}

        with patch("custom_components.automation_advisor.llm.async_ai_suggestions", side_effect=slow_ai):
            task = asyncio.create_task(mgr.async_run())
            await started.wait()
            await mgr.async_cancel_run()
            await task

        assert observed_live and observed_live[0] is not None
        assert observed_live[0].get("kind") == "run"
    finally:
        mgr.archive.close()

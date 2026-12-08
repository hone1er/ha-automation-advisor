"""Tests for policy_llm v2: per-area DSL prompts, streaming, simulator replay repair, self-heal."""

from __future__ import annotations

from datetime import date, datetime, timezone
import pytest

from custom_components.automation_advisor import llm
from custom_components.automation_advisor.analysis import CAUSE_AUTOMATION, CAUSE_MANUAL, Event
from custom_components.automation_advisor.realtime import bootstrap, policy_llm
from custom_components.automation_advisor.realtime.contract import DecisionGraph, DecisionOutcome

UTC = timezone.utc

CATALOG = {
    "areas": [
        {"id": "kitchen", "name": "Kitchen"},
        {"id": "bedroom", "name": "Bedroom"},
    ],
    "devices": [],
    "entities": {
        "binary_sensor.kitchen_motion": {"name": "Kitchen Motion", "area_id": "kitchen", "device_class": "motion"},
        "light.kitchen": {"name": "Kitchen Light", "area_id": "kitchen"},
        "binary_sensor.bed_motion": {"name": "Bed Motion", "area_id": "bedroom", "device_class": "motion"},
        "light.bedroom": {"name": "Bedroom Light", "area_id": "bedroom"},
    },
}


def test_build_dsl_prompt_scopes_to_mentioned_area():
    base, _ = bootstrap.build_default_graph(CATALOG)
    prompt, allowed = policy_llm.build_dsl_prompt(
        CATALOG, base, None, "Keep the kitchen light dim after 10pm"
    )
    assert allowed == {"binary_sensor.kitchen_motion", "light.kitchen"}
    assert "light.kitchen" in prompt
    assert "light.bedroom" not in prompt
    assert "brightness_by_hour" in prompt


@pytest.mark.asyncio
async def test_async_propose_dsl_streams_and_verifies_with_simulator(monkeypatch):
    base, _ = bootstrap.build_default_graph(CATALOG)
    deltas = []
    calls = []

    async def fake_ask(hass, **kwargs):
        calls.append(kwargs)
        if cb := kwargs.get("on_delta"):
            cb("answer", '{"templates": ...}')
        return {
            "templates": [
                {"kind": "set_mode_behaviour", "target": "light.kitchen", "mode": "sleep", "behavior": "block"},
                {"kind": "off_after_vacant", "target": "light.kitchen", "minutes": 5},
            ],
            "notes": "Blocked kitchen light during sleep and shortened vacancy to 5m.",
        }

    monkeypatch.setattr(llm, "_ask_json", fake_ask)
    d = date(2026, 11, 1)
    sun = {d: (datetime(2026, 11, 1, 7, 0, tzinfo=UTC).timestamp(), datetime(2026, 11, 1, 18, 0, tzinfo=UTC).timestamp())}
    t = datetime(2026, 11, 1, 20, 0, tzinfo=UTC).timestamp()
    events = [
        Event(t, "binary_sensor.kitchen_motion", "off", "on", CAUSE_MANUAL),
        Event(t + 2, "light.kitchen", "off", "on", CAUSE_MANUAL),
        Event(t + 60, "binary_sensor.kitchen_motion", "on", "off", CAUSE_MANUAL),
        Event(t + 1800, "light.kitchen", "on", "off", CAUSE_MANUAL),
    ]
    graph, probs, notes = await policy_llm.async_propose(
        object(),
        "ai_task.x",
        CATALOG,
        base,
        request="Block kitchen light in sleep mode and turn off after 5 min",
        use_dsl=True,
        on_delta=lambda k, v: deltas.append((k, v)),
        events=events,
        tz=UTC,
        sun=sun,
    )
    assert probs == []
    assert graph is not None
    assert deltas == [("answer", '{"templates": ...}')]
    assert "[Replay:" in notes


@pytest.mark.asyncio
async def test_async_propose_self_heal_targets_overridden_entity(monkeypatch):
    base, _ = bootstrap.build_default_graph(CATALOG)
    seen_prompt = []

    async def fake_ask(hass, **kwargs):
        seen_prompt.append(kwargs["instructions"])
        return {
            "templates": [
                {"kind": "block_when", "target": "light.bedroom", "conditions": [{"feature": "time.hour", "op": ">=", "value": 22}]}
            ],
            "notes": "Blocked bedroom light after 10pm due to overrides.",
        }

    monkeypatch.setattr(llm, "_ask_json", fake_ask)
    overrides = [
        DecisionOutcome(100.0, "light:light.bedroom", "light.bedroom", "overridden", "light.turn_on", "off", {"time.hour": 23.0, "area_dark:bedroom": 1.0}, "turn_on")
        for _ in range(3)
    ]
    graph, probs, notes = await policy_llm.async_propose_self_heal(
        object(), "ai_task.x", CATALOG, base, "light.bedroom", overrides
    )
    assert probs == [] and graph is not None
    assert "light.bedroom" in seen_prompt[0]
    assert "light.kitchen |" not in seen_prompt[0]
    assert "overrides" in notes.lower()


async def test_anonymized_proposal_hides_people_and_uses_the_configured_provider(monkeypatch):
    """Privacy mode: no person id or name reaches the AI; its answer maps back to the real ids."""
    catalog = {"areas": [], "entities": {
        "light.hall": {"name": "Hall", "area_id": "hall"},
        "person.alex_doe": {"name": "Alex Doe", "area_id": "hall"},
    }}
    calls = []

    async def fake_ask(hass, **kwargs):
        calls.append(kwargs)
        return {"templates": [{"kind": "on_when", "target": "light.hall", "description": "x",
                               "conditions": [{"feature": "on:person.person_1", "op": ">=", "value": 1}]}],
                "notes": ""}

    seen = {}

    def fake_parse(answer, *args, **kwargs):
        seen["answer"] = answer
        return None, ["stop here"]

    monkeypatch.setattr("custom_components.automation_advisor.llm._ask_json", fake_ask)
    monkeypatch.setattr(policy_llm, "parse_proposal", fake_parse)
    provider = object()
    await policy_llm.async_propose(object(), None, catalog, DecisionGraph(decisions={}, roots=[]),
                                   request="light on when Alex Doe is home", use_dsl=True,
                                   provider_config=provider, anonymize=True)
    assert len(calls) == 2 and all(c["provider_config"] is provider for c in calls)
    for call in calls:
        assert "alex_doe" not in call["instructions"] and "Alex Doe" not in call["instructions"]
        assert "person.person_1" in call["instructions"]
    assert seen["answer"]["templates"][0]["conditions"][0]["feature"] == "on:person.alex_doe"

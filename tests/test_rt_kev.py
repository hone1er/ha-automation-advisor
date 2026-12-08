"""Tests for realtime/providers/kev.py: state rendering, question building, parsing, and breaker."""

from __future__ import annotations

import pytest

from custom_components.automation_advisor.realtime.bootstrap import build_default_graph
from custom_components.automation_advisor.realtime.contract import (
    ActionSpec,
    Choice,
    Decision,
    DecisionGraph,
    System1Provider,
    System1Question,
)
from custom_components.automation_advisor.realtime.providers.kev import (
    DEFAULT_BRIGHTNESS_LEVELS,
    KevProvider,
    build_house_state,
    build_speculative_questions,
    is_lan_url,
    parse_systemone_response,
    score_to_value,
)


def _catalog():
    return {
        "areas": [
            {"id": "kitchen", "name": "Kitchen"},
            {"id": "living", "name": "Living Room"},
        ],
        "devices": [],
        "entities": {
            "binary_sensor.kitchen_motion": {"name": "Kitchen Motion", "area_id": "kitchen", "device_class": "motion"},
            "light.kitchen": {"name": "Kitchen Light", "area_id": "kitchen"},
            "cover.living_blinds": {"name": "Living Blinds", "area_id": "living", "device_class": "blind"},
            "climate.living": {"name": "Living Thermostat", "area_id": "living"},
            "fan.bathroom": {"name": "Bath Fan", "area_id": "kitchen"},
        },
    }


def test_is_lan_url_privacy_check():
    assert is_lan_url("http://127.0.0.1:8009") is True
    assert is_lan_url("http://192.168.1.20:8009") is True
    assert is_lan_url("http://macbook.local:8009") is True
    assert is_lan_url("https://api.typesafe.ai") is False
    with pytest.raises(ValueError, match="non-LAN"):
        KevProvider("https://api.typesafe.ai")
    # Allowed only with explicit opt-in
    remote = KevProvider("https://api.typesafe.ai", allow_remote=True)
    assert remote.is_lan is False


def test_house_state_is_deterministic_and_quantised():
    cat = _catalog()
    f1 = {
        "time.hour": 21.1,
        "sun.is_up": 0.0,
        "sun.elevation": -11.2,
        "weather.cloud": 48.0,
        "weather.temp": 18.4,
        "mode.movie": 1.0,
        "home.people_home": 2.0,
        "home.anyone_home": 1.0,
        "area_occupied:kitchen": 0.0,
        "area_dark:kitchen": 1.0,
        "on:light.kitchen": 0.0,
    }
    f2 = {**f1, "time.hour": 21.9, "sun.elevation": -9.1, "weather.cloud": 42.0}
    s1 = build_house_state(f1, cat, active_intents=["guests"])
    s2 = build_house_state(f2, cat, active_intents=["guests"])
    # Quantisation keeps PrefixCache key identical across small drift
    assert s1 == s2
    assert s1["home_mode"] == "movie"
    assert s1["time_of_day"] == "night (21:00-24:00)"
    assert s1["active_intents"] == ["guests"]


def test_speculative_questions_cover_multidomain_and_put_hypotheticals_in_questions():
    cat = _catalog()
    graph, _ = build_default_graph(cat)
    # Add a cover root to verify multi-domain question generation
    graph.decisions["cover:cover.living_blinds"] = Decision(
        id="cover:cover.living_blinds",
        kind="classifier",
        target="cover.living_blinds",
        model={"type": "prior", "kind": "classifier", "labels": ["open_cover", "close_cover", "noop"], "rules": []},
        choices=[
            Choice("open_cover", action=ActionSpec("cover.open_cover", "cover.living_blinds")),
            Choice("close_cover", action=ActionSpec("cover.close_cover", "cover.living_blinds")),
            Choice("noop"),
        ],
    )
    graph.roots.append("cover:cover.living_blinds")

    qs, bindings = build_speculative_questions(graph, cat)
    qids = {q.id for q in qs}
    assert "light:light.kitchen@enter_off" in qids
    assert "light:light.kitchen@brightness" in qids
    assert "cover:cover.living_blinds@current" in qids
    assert bindings["light:light.kitchen@enter_off"].scenario == "occ=1,on=0"


def test_parse_systemone_response_all_three_types():
    qs = [
        System1Question("q1", "choice", "what?", {"turn_on": "on", "noop": "none"}),
        System1Question("q2", "noul", "dark?", {}),
        System1Question("q3", "score", "bright?", [l for l, _ in DEFAULT_BRIGHTNESS_LEVELS]),
    ]
    raw = {
        "answers": {
            "q1": {"type": "choice", "choice": "turn_on", "confidence": 0.88, "probabilities": {"turn_on": 0.88, "noop": 0.12}},
            "q2": {"type": "noul", "noul": 0.91},
            "q3": {"type": "score", "score": 1.0, "probabilities": {"0": 0.0, "1": 1.0, "2": 0.0, "3": 0.0}},
        }
    }
    parsed = parse_systemone_response(raw, qs)
    assert parsed["q1"].choice == "turn_on"
    assert parsed["q1"].probs["turn_on"] == pytest.approx(0.88)
    assert parsed["q2"].choice == "true"
    assert parsed["q2"].probs["false"] == pytest.approx(0.09)
    assert score_to_value(parsed["q3"], DEFAULT_BRIGHTNESS_LEVELS) == pytest.approx(40.0)


@pytest.mark.asyncio
async def test_kev_provider_request_and_circuit_breaker():
    now = [100.0]
    calls = []

    async def fake_post(url, payload, headers, timeout):
        calls.append((url, payload, headers))
        if len(calls) == 1:
            return {
                "answers": {
                    "q1": {"type": "choice", "choice": "turn_on", "confidence": 0.9, "probabilities": {"turn_on": 0.9, "noop": 0.1}}
                }
            }
        raise TimeoutError("mac asleep")

    prov = KevProvider(
        "http://192.168.1.20:8009",
        model="kev-latest",
        api_key="secret",
        max_failures=2,
        cooldown_s=60.0,
        http_post=fake_post,
        clock=lambda: now[0],
    )
    assert isinstance(prov, System1Provider)
    q = [System1Question("q1", "choice", "turn on?", {"turn_on": "on", "noop": "stay"})]

    ans = await prov.ask({"room": "kitchen"}, q)
    assert ans["q1"].choice == "turn_on"
    assert calls[0][0] == "http://192.168.1.20:8009/v1/systemone"
    assert calls[0][2]["Authorization"] == "Bearer secret"

    # Two failures trip circuit breaker
    for _ in range(2):
        with pytest.raises(TimeoutError):
            await prov.ask({"room": "kitchen"}, q)
    assert prov.available is False
    with pytest.raises(RuntimeError, match="circuit breaker"):
        await prov.ask({"room": "kitchen"}, q)

    # After cooldown expires, provider becomes available again
    now[0] += 61.0
    assert prov.available is True

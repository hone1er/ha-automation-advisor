"""Tests for realtime/models.py v2: PosteriorClassifier, crossed features, and Stage 3 full AI."""

from __future__ import annotations

import json
import pytest

from custom_components.automation_advisor.realtime.contract import Classifier
from custom_components.automation_advisor.realtime.models import (
    LogisticClassifier,
    PosteriorClassifier,
    PriorClassifier,
    bucket_key,
    feature_value,
    model_from_dict,
    train_logistic,
    validate_model,
)
from custom_components.automation_advisor.realtime.rdm import (
    ActionSpec,
    Choice,
    Decision,
    DecisionGraph,
    compile_graph,
    validate_graph,
)


def _prior():
    return PriorClassifier(
        labels=["turn_on", "turn_off", "noop"],
        rules=[
            {
                "when": [
                    {"feature": "area_occupied:kitchen", "op": "==", "value": 1},
                    {"feature": "area_dark:kitchen", "op": "==", "value": 1},
                    {"feature": "on:light.kitchen", "op": "==", "value": 0},
                ],
                "label": "turn_on",
                "weight": 4.0,
            }
        ],
        default="noop",
        base=2.0,
    )


def test_bucket_key_quantises_hours_and_binaries():
    x = {"area_occupied:kitchen": 1.0, "area_dark:kitchen": 0.0, "time.hour": 21.7}
    k = bucket_key(x, ["area_occupied:kitchen", "area_dark:kitchen", "time.hour:4", "mode.sleep"])
    assert k == "1|0|20|?"


def test_posterior_cold_start_matches_prior_and_adapts_online():
    prior = _prior()
    post = PosteriorClassifier(
        labels=["turn_on", "turn_off", "noop"],
        buckets=["area_occupied:kitchen", "area_dark:kitchen", "time.hour:4", "on:light.kitchen"],
        prior=prior,
        prior_strength=3.0,
        decay=0.98,
    )
    assert isinstance(post, Classifier)
    x = {
        "area_occupied:kitchen": 1.0,
        "area_dark:kitchen": 1.0,
        "time.hour": 22.5,
        "on:light.kitchen": 0.0,
    }
    # Cold start equals prior exactly
    assert post.predict_proba(x) == pytest.approx(prior.predict_proba(x))
    assert post.explain(x)["learned_changed_outcome"] is False

    # User overrides 3 times in this bucket -> posterior flips from turn_on to noop!
    for _ in range(3):
        post.observe(x, "noop", weight=1.5)
    p = post.predict_proba(x)
    assert p["noop"] > p["turn_on"]
    exp = post.explain(x)
    assert exp["prior_choice"] == "turn_on"
    assert exp["posterior_choice"] == "noop"
    assert exp["learned_changed_outcome"] is True


def test_posterior_stage3_full_ai_zero_prior_strength():
    prior = _prior()
    post = PosteriorClassifier(
        labels=["turn_on", "turn_off", "noop"],
        buckets=["area_occupied:kitchen", "area_dark:kitchen"],
        prior=prior,
        prior_strength=0.0,
    )
    x = {"area_occupied:kitchen": 1.0, "area_dark:kitchen": 1.0, "on:light.kitchen": 0.0}
    # Unseen bucket with prior_strength=0 returns uniform (safely abstains below min_confidence)
    p = post.predict_proba(x)
    assert p["turn_on"] == pytest.approx(1 / 3)
    # Calibrating with external System-1 (Kev) probabilities uses Kev + counts only, ignoring prior!
    cal = post.calibrate(x, {"turn_on": 0.05, "turn_off": 0.05, "noop": 0.90}, external_strength=4.0)
    assert cal["noop"] == pytest.approx(0.90)
    # After user misses (wants turn_on), calibration shifts toward turn_on
    for _ in range(5):
        post.observe(x, "turn_on", weight=1.5)
    cal2 = post.calibrate(x, {"turn_on": 0.2, "turn_off": 0.0, "noop": 0.8}, external_strength=4.0)
    assert cal2["turn_on"] > cal2["noop"]


def test_posterior_roundtrip_and_rdm_validation():
    post = PosteriorClassifier(
        labels=["turn_on", "turn_off", "noop"],
        buckets=["area_occupied:kitchen", "area_dark:kitchen", "time.hour:4"],
        prior=_prior(),
        prior_strength=2.5,
    )
    post.observe({"area_occupied:kitchen": 1.0, "area_dark:kitchen": 1.0, "time.hour": 7.0}, "noop", 2.0)
    d = json.loads(json.dumps(post.to_dict()))
    assert validate_model(d) == []
    rebuilt = model_from_dict(d)
    assert isinstance(rebuilt, PosteriorClassifier)
    x = {"area_occupied:kitchen": 1.0, "area_dark:kitchen": 1.0, "time.hour": 7.0, "on:light.kitchen": 0.0}
    assert rebuilt.predict_proba(x) == pytest.approx(post.predict_proba(x), rel=1e-3)

    # Validates and compiles seamlessly inside an RDM DecisionGraph
    g = DecisionGraph(
        decisions={
            "light:light.kitchen": Decision(
                id="light:light.kitchen",
                kind="classifier",
                target="light.kitchen",
                model=d,
                choices=[
                    Choice("turn_on", action=ActionSpec("light.turn_on", "light.kitchen")),
                    Choice("turn_off", action=ActionSpec("light.turn_off", "light.kitchen")),
                    Choice("noop"),
                ],
            )
        },
        roots=["light:light.kitchen"],
    )
    assert validate_graph(g, known_entities={"light.kitchen"}, model_validator=validate_model) == []
    compiled = compile_graph(g)
    assert "area_occupied:kitchen" in compiled.inputs("light:light.kitchen")
    assert "time.hour" in compiled.inputs("light:light.kitchen")


def test_crossed_interaction_features_in_logistic():
    assert feature_value({"a": 2.0, "b": 3.0}, "a*b") == 6.0
    assert feature_value({"a": 2.0}, "a*b") == 0.0

    # XOR-like interaction: act ONLY when occ=1 AND dark=1 (impossible for purely additive linear)
    X, y = [], []
    for _ in range(30):
        for occ in (0.0, 1.0):
            for dark in (0.0, 1.0):
                X.append({"occ": occ, "dark": dark})
                y.append("turn_on" if (occ == 1.0 and dark == 1.0) else "noop")
    m = train_logistic(X, y, inputs=["occ", "dark", "occ*dark"], labels=["turn_on", "noop"], epochs=200)
    assert isinstance(m, LogisticClassifier)
    assert m.inputs == ["occ", "dark"]  # raw features exposed for ContextStore
    assert m.predict_proba({"occ": 1.0, "dark": 1.0})["turn_on"] > 0.9
    assert m.predict_proba({"occ": 1.0, "dark": 0.0})["noop"] > 0.9
    assert m.predict_proba({"occ": 0.0, "dark": 1.0})["noop"] > 0.9
    rebuilt = model_from_dict(m.to_dict())
    assert rebuilt.predict_proba({"occ": 1.0, "dark": 1.0}) == pytest.approx(
        m.predict_proba({"occ": 1.0, "dark": 1.0})
    )

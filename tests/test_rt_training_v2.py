"""Tests for realtime/training.py v2: online posterior, LODO, brightness regressors, Kev JSONL."""

from __future__ import annotations

from datetime import date, datetime, timezone
import pytest

from custom_components.automation_advisor.analysis import CAUSE_MANUAL, Event
from custom_components.automation_advisor.realtime.bootstrap import build_default_graph
from custom_components.automation_advisor.realtime.contract import DecisionOutcome
from custom_components.automation_advisor.realtime.models import PosteriorClassifier, model_from_dict
from custom_components.automation_advisor.realtime.training import (
    apply_outcomes_to_graph,
    export_kev_jsonl,
    train_brightness_regressors,
    train_graph_lodo,
    wrap_with_posterior,
)

UTC = timezone.utc


def _catalog():
    return {
        "areas": [{"id": "kitchen", "name": "Kitchen"}],
        "devices": [],
        "entities": {
            "binary_sensor.kitchen_motion": {"name": "Kitchen Motion", "area_id": "kitchen", "device_class": "motion"},
            "light.kitchen": {"name": "Kitchen Light", "area_id": "kitchen"},
        },
    }


def test_wrap_with_posterior_and_apply_outcomes_including_takeover_filter():
    cat = _catalog()
    graph, _ = build_default_graph(cat)
    wrapped = wrap_with_posterior(graph, cat, prior_strength=2.0)
    dec = wrapped.decisions["light:light.kitchen"]
    assert dec.model["type"] == "posterior"

    feats_occ = {"area_occupied:kitchen": 1.0, "area_dark:kitchen": 1.0, "time.hour": 7.0, "on:light.kitchen": 0.0}
    feats_vac = {**feats_occ, "area_occupied:kitchen": 0.0}
    outcomes = [
        # Three user overrides in the morning dark bucket -> should flip posterior to noop
        DecisionOutcome(100.0, "light:light.kitchen", "light.kitchen", "overridden", "light.turn_on", "off", feats_occ, "turn_on", weight=1.5),
        DecisionOutcome(200.0, "light:light.kitchen", "light.kitchen", "overridden", "light.turn_on", "off", feats_occ, "turn_on", weight=1.5),
        DecisionOutcome(300.0, "light:light.kitchen", "light.kitchen", "overridden", "light.turn_on", "off", feats_occ, "turn_on", weight=1.5),
        # Takeover imitation while room is VACANT must be skipped (nobody there to react)
        DecisionOutcome(400.0, "light:light.kitchen", "light.kitchen", "confirmed", "light.turn_off", None, feats_vac, "turn_off", weight=1.0, source="takeover"),
        # Engine confirmed turn_on in a VACANT room must ALSO be skipped (no self-reinforcement)
        DecisionOutcome(450.0, "light:light.kitchen", "light.kitchen", "confirmed", "light.turn_on", None, feats_vac, "turn_on", weight=1.0, source="engine"),
        # Engine confirmed turn_off even in an occupied room is skipped (no signal)
        DecisionOutcome(475.0, "light:light.kitchen", "light.kitchen", "confirmed", "light.turn_off", None, feats_occ, "turn_off", weight=1.0, source="engine"),
        # Missed turn_off must NOT teach instant turn_off in (occ=0, on=1)
        DecisionOutcome(480.0, "light:light.kitchen", "light.kitchen", "missed", None, "off", feats_vac, "noop", weight=1.0, source="engine"),
        # Missed turn_on in a VACANT room must NOT teach empty-room turn_on
        DecisionOutcome(490.0, "light:light.kitchen", "light.kitchen", "missed", None, "on", feats_vac, "noop", weight=1.0, source="engine"),
        # Takeover imitation while room is OCCUPIED is accepted with capped weight (<= 0.25)
        DecisionOutcome(500.0, "light:light.kitchen", "light.kitchen", "confirmed", "light.turn_on", None, feats_occ, "turn_on", weight=1.0, source="takeover"),
    ]
    updated, rep = apply_outcomes_to_graph(wrapped, outcomes, cat, takeover_weight=0.4)
    assert rep["applied"] == 4
    assert rep["skipped"] == 5
    post = model_from_dict(updated.decisions["light:light.kitchen"].model)
    assert isinstance(post, PosteriorClassifier)
    p = post.predict_proba(feats_occ)
    assert p["noop"] > p["turn_on"]


def test_train_brightness_regressors_learns_dim_evening():
    cat = _catalog()
    graph, _ = build_default_graph(cat)
    # Bootstrap default at 19:00 is 100%, but this user consistently picks 30% at 19:00 and 90% at 10:00
    attr_events = []
    for day in range(1, 11):
        t_morn = datetime(2026, 11, day, 10, 0, tzinfo=UTC).timestamp()
        t_eve = datetime(2026, 11, day, 19, 0, tzinfo=UTC).timestamp()
        attr_events.append({"ts": t_morn, "entity_id": "light.kitchen", "attr": "brightness_pct", "value": 90.0, "cause": CAUSE_MANUAL})
        attr_events.append({"ts": t_eve, "entity_id": "light.kitchen", "attr": "brightness_pct", "value": 30.0, "cause": CAUSE_MANUAL})
    merged, rep = train_brightness_regressors(attr_events, graph, UTC, min_samples=8)
    assert merged is not None
    assert "brightness:light.kitchen" in rep["promoted"]
    assert rep["regressors"]["brightness:light.kitchen"]["mae_after"] < rep["regressors"]["brightness:light.kitchen"]["mae_before"]


def test_export_kev_jsonl_format_and_day_split():
    cat = _catalog()
    graph, _ = build_default_graph(cat)
    outcomes = []
    for day in range(1, 6):
        t = datetime(2026, 11, day, 21, 0, tzinfo=UTC).timestamp()
        feats = {"area_occupied:kitchen": 1.0, "area_dark:kitchen": 1.0, "time.hour": 21.0, "on:light.kitchen": 0.0}
        outcomes.append(
            DecisionOutcome(t, "light:light.kitchen", "light.kitchen", "missed", None, "on", feats, "noop", source="engine")
        )
    train_recs, eval_recs = export_kev_jsonl(outcomes, cat, graph, UTC, eval_ratio=0.2)
    assert len(train_recs) == 4
    assert len(eval_recs) == 1
    sample = train_recs[0]
    assert "state" in sample and "questions" in sample
    q = next(iter(sample["questions"].values()))
    assert q["type"] == "choice"
    assert q["label"] == "turn_on"
    assert "turn_on" in q["criteria"]


def test_train_graph_lodo_runs_and_handles_sparse_days():
    cat = _catalog()
    graph, _ = build_default_graph(cat)
    events = []
    sun = {}
    for day in range(1, 6):
        d = date(2026, 11, day)
        sun[d] = (
            datetime(2026, 11, day, 7, 0, tzinfo=UTC).timestamp(),
            datetime(2026, 11, day, 18, 0, tzinfo=UTC).timestamp(),
        )
        t = datetime(2026, 11, day, 14, 0, tzinfo=UTC).timestamp()
        events.append(Event(t, "binary_sensor.kitchen_motion", "off", "on", CAUSE_MANUAL))
        events.append(Event(t + 10, "light.kitchen", "off", "on", CAUSE_MANUAL))
        events.append(Event(t + 60, "binary_sensor.kitchen_motion", "on", "off", CAUSE_MANUAL))
        events.append(Event(t + 120, "light.kitchen", "on", "off", CAUSE_MANUAL))
    now = datetime(2026, 11, 6, 0, 0, tzinfo=UTC).timestamp()
    merged, rep = train_graph_lodo(events, graph, cat, UTC, now, sun=sun, min_samples=10, min_positive=4)
    assert rep["method"] == "lodo"
    assert "light:light.kitchen" in rep["roots"]

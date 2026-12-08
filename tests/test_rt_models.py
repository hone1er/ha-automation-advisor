"""Tests for realtime/models.py: discriminative models, registry, validation, trainers."""

from __future__ import annotations

import json
import math
import random
import time

import pytest

from custom_components.automation_advisor.realtime.contract import Classifier, Regressor
from custom_components.automation_advisor.realtime.models import (
    BlendClassifier,
    BlendRegressor,
    LinearRegressor,
    LogisticClassifier,
    PriorClassifier,
    PriorRegressor,
    evaluate_classifier,
    evaluate_regressor,
    model_from_dict,
    train_linear,
    train_logistic,
    validate_model,
)


def cond(feature, op, value):
    return {"feature": feature, "op": op, "value": value}


PRIOR_CLS = {
    "type": "prior", "kind": "classifier", "labels": ["turn_on", "turn_off", "noop"],
    "default": "noop", "base": 1.0,
    "rules": [
        {"when": [cond("area_dark:kitchen", "==", 1), cond("area_occupied:kitchen", ">=", 1)],
         "label": "turn_on", "weight": 4.0},
        {"when": [cond("area_vacant_s:kitchen", ">", 600)], "label": "turn_off", "weight": 3.0},
    ],
}
PRIOR_REG = {
    "type": "prior", "kind": "regressor", "default": 80.0,
    "rules": [{"when": [cond("time.hour", ">=", 22)], "value": 20.0},
              {"when": [cond("time.hour", "<", 6)], "value": 10.0},
              {"when": [cond("time.hour", ">=", 20)], "value": 50.0}],
}
LOGISTIC = {
    "type": "logistic", "inputs": ["a", "b"], "labels": ["x", "y"],
    "weights": {"x": [1.0, -2.0], "y": [0.0, 0.5]}, "bias": {"x": 0.1, "y": -0.3},
    "mean": [1.0, 2.0], "scale": [2.0, 0.5],
}
LINEAR = {"type": "linear", "inputs": ["a", "b"], "weights": [3.0, -1.0], "bias": 5.0,
          "mean": [1.0, 0.0], "scale": [2.0, 1.0]}


def softmax(d):
    m = max(d.values())
    e = {k: math.exp(v - m) for k, v in d.items()}
    t = sum(e.values())
    return {k: v / t for k, v in e.items()}


# ------------------------------------------------------------------------------- priors


def test_prior_classifier_softmax_target():
    m = model_from_dict(PRIOR_CLS)
    assert isinstance(m, PriorClassifier) and isinstance(m, Classifier)
    p = m.predict_proba({"area_dark:kitchen": 1.0, "area_occupied:kitchen": 1.0})
    assert p["turn_on"] >= 0.9
    assert sum(p.values()) == pytest.approx(1.0)
    assert p == pytest.approx(softmax({"turn_on": 4.0, "turn_off": 0.0, "noop": 1.0}))


def test_prior_classifier_absent_features_and_inputs():
    m = model_from_dict(PRIOR_CLS)
    assert m.inputs == ["area_dark:kitchen", "area_occupied:kitchen", "area_vacant_s:kitchen"]
    # absent occupied -> rule is False, even though `!=`-style ops would hold for 0.0
    p = m.predict_proba({"area_dark:kitchen": 1.0})
    assert max(p, key=p.get) == "noop"
    assert p == pytest.approx(softmax({"turn_on": 0.0, "turn_off": 0.0, "noop": 1.0}))
    neg = PriorClassifier(["a", "noop"], [{"when": [cond("f", "!=", 1)], "label": "a", "weight": 5}])
    assert neg.predict_proba({})["a"] < 0.5
    assert neg.predict_proba({"f": 0.0})["a"] > 0.9


def test_prior_classifier_rules_sum():
    m = PriorClassifier(["a", "noop"], [{"when": [cond("f", ">", 0)], "label": "a", "weight": 1},
                                        {"when": [cond("g", "<=", 2)], "label": "a", "weight": 2}],
                        base=0.5)
    assert m.predict_proba({"f": 1, "g": 2}) == pytest.approx(softmax({"a": 3.0, "noop": 0.5}))


def test_prior_regressor_first_match_wins():
    m = model_from_dict(PRIOR_REG)
    assert isinstance(m, PriorRegressor) and isinstance(m, Regressor)
    assert m.predict({"time.hour": 23.0}) == 20.0
    assert m.predict({"time.hour": 21.0}) == 50.0
    assert m.predict({"time.hour": 3.0}) == 10.0
    assert m.predict({"time.hour": 12.0}) == 80.0
    assert m.predict({}) == 80.0  # absent -> no rule holds (not "0 < 6")
    assert m.inputs == ["time.hour"]


# ------------------------------------------------------------------------------- learned


def test_logistic_matches_manual_computation():
    m = model_from_dict(LOGISTIC)
    assert isinstance(m, LogisticClassifier)
    x = {"a": 3.0, "b": 1.0}
    za, zb = (3 - 1) / 2, (1 - 2) / 0.5
    expect = softmax({"x": 0.1 + za - 2 * zb, "y": -0.3 + 0.5 * zb})
    assert m.predict_proba(x) == pytest.approx(expect)
    # absent features read as 0.0
    za, zb = (0 - 1) / 2, (0 - 2) / 0.5
    assert m.predict_proba({}) == pytest.approx(softmax({"x": 0.1 + za - 2 * zb, "y": -0.3 + 0.5 * zb}))


def test_linear_matches_manual_computation():
    m = model_from_dict(LINEAR)
    assert isinstance(m, LinearRegressor)
    assert m.predict({"a": 5.0, "b": 2.0}) == pytest.approx(5.0 + 3.0 * 2.0 - 2.0)
    assert m.predict({}) == pytest.approx(5.0 + 3.0 * -0.5)


# ------------------------------------------------------------------------------- blends


def test_blend_classifier_weighting_and_label_union():
    prior = {"type": "prior", "kind": "classifier", "labels": ["on", "noop"], "default": "noop",
             "rules": [{"when": [cond("f", ">", 0)], "label": "on", "weight": 3}]}
    learned = {"type": "logistic", "inputs": ["f"], "labels": ["noop", "dim"],
               "weights": {"noop": [0.0], "dim": [1.0]}, "bias": {"noop": 0.0, "dim": 0.0}}
    d = {"type": "blend", "prior": prior, "learned": learned, "n": 30, "k": 10}
    m = model_from_dict(d)
    assert isinstance(m, BlendClassifier) and m.kind == "classifier"
    assert m.labels == ["on", "noop", "dim"]
    x = {"f": 1.0}
    pp, pl = model_from_dict(prior).predict_proba(x), model_from_dict(learned).predict_proba(x)
    p = m.predict_proba(x)
    for lab in m.labels:
        assert p[lab] == pytest.approx((10 * pp.get(lab, 0) + 30 * pl.get(lab, 0)) / 40)
    assert sum(p.values()) == pytest.approx(1.0)
    # n=0 -> pure prior
    p0 = model_from_dict({**d, "n": 0}).predict_proba(x)
    assert p0["on"] == pytest.approx(pp["on"]) and p0["dim"] == 0.0


def test_blend_regressor():
    d = {"type": "blend", "kind": "regressor", "prior": PRIOR_REG, "learned": LINEAR, "n": 3, "k": 1}
    m = model_from_dict(d)
    assert isinstance(m, BlendRegressor)
    x = {"time.hour": 12.0, "a": 1.0, "b": 0.0}
    assert m.predict(x) == pytest.approx((1 * 80.0 + 3 * 5.0) / 4)
    assert set(m.inputs) == {"time.hour", "a", "b"}
    # kind inferred from the parts when omitted
    assert isinstance(model_from_dict({k: v for k, v in d.items() if k != "kind"}), BlendRegressor)


# ------------------------------------------------------------------------------- round-trip


@pytest.mark.parametrize("d", [
    PRIOR_CLS, PRIOR_REG, LOGISTIC, LINEAR,
    {"type": "blend", "kind": "classifier", "prior": PRIOR_CLS,
     "learned": {**LOGISTIC, "inputs": ["area_dark:kitchen", "time.hour"], "labels": ["turn_on", "noop"],
                 "weights": {"turn_on": [1.0, 0.1], "noop": [0.0, 0.0]}, "bias": {"turn_on": 0, "noop": 0}},
     "n": 7, "k": 20.0},
    {"type": "blend", "kind": "regressor", "prior": PRIOR_REG, "learned": LINEAR, "n": 5, "k": 2},
])
def test_round_trip(d):
    m = model_from_dict(d)
    m2 = model_from_dict(json.loads(json.dumps(m.to_dict())))  # JSON is the storage path
    assert m2.to_dict() == m.to_dict()
    rng = random.Random(1)
    keys = ["area_dark:kitchen", "area_occupied:kitchen", "area_vacant_s:kitchen", "time.hour",
            "a", "b"]
    for _ in range(50):
        x = {k: rng.choice([0.0, 1.0, rng.uniform(-5, 1000)]) for k in keys if rng.random() < 0.8}
        if m.kind == "classifier":
            assert m2.predict_proba(x) == m.predict_proba(x)
        else:
            assert m2.predict(x) == m.predict(x)


def test_trained_models_round_trip():
    X, y = _dataset(300, random.Random(3))
    m = train_logistic(X, y, INPUTS, epochs=20)
    assert model_from_dict(m.to_dict()).predict_proba(X[0]) == m.predict_proba(X[0])
    lin = train_linear(X, [x.get("time.hour", 0.0) for x in X], INPUTS)
    assert model_from_dict(lin.to_dict()).predict(X[0]) == lin.predict(X[0])


# ------------------------------------------------------------------------------- validation


@pytest.mark.parametrize(("d", "msg"), [
    ({"type": "tree", "kind": "classifier"}, "unknown type"),
    ({"type": "tree"}, "unknown type"),
    ({"labels": ["noop"]}, "unknown type"),
    ({"type": "blend", "n": 1, "k": 1}, "blend.prior: expected an object"),
    ({"type": "blend", "prior": PRIOR_CLS, "learned": "x", "n": 1, "k": 1}, "blend.learned"),
    ({"type": "prior", "kind": "widget"}, "unknown kind"),
    ({**PRIOR_CLS, "rules": [{"when": [cond("f", "=~", 1)], "label": "noop", "weight": 1}]}, "unknown op"),
    ({**PRIOR_CLS, "rules": [{"when": [], "label": "explode", "weight": 1}]}, "not in labels"),
    ({**PRIOR_CLS, "default": "nothing"}, "default label"),
    ({**PRIOR_CLS, "rules": [{"when": [cond("f", ">", "high")], "label": "noop"}]}, "expected a number"),
    ({**PRIOR_CLS, "rules": [{"when": [], "label": "noop", "weight": True}]}, "expected a number"),
    ({**PRIOR_CLS, "base": float("nan")}, "finite"),
    ({k: v for k, v in PRIOR_REG.items() if k != "default"} | {"kind": "regressor"}, "default"),
    ({**LOGISTIC, "labels": ["x", "z"]}, "must equal labels"),
    ({**LOGISTIC, "weights": {"x": [1.0], "y": [0.0, 0.5]}}, "expected 2 values"),
    ({**LOGISTIC, "scale": [1.0, 0.0]}, "> 0"),
    ({**LOGISTIC, "kind": "regressor"}, "kind must be"),
    ({**LINEAR, "weights": [1.0, "2"]}, "expected a number"),
    ({"type": "blend", "kind": "classifier", "prior": PRIOR_CLS, "learned": LINEAR, "n": 1, "k": 1},
     "must both be"),
    ({"type": "blend", "kind": "classifier", "prior": PRIOR_CLS, "learned": PRIOR_CLS, "n": -1, "k": 1},
     "n and k"),
    ("not a dict", "expected an object"),
])
def test_validation_errors(d, msg):
    with pytest.raises(ValueError, match=msg):
        model_from_dict(d)
    problems = validate_model(d)
    assert len(problems) == 1 and msg in problems[0]


def test_validate_model_ok():
    for d in (PRIOR_CLS, PRIOR_REG, LOGISTIC, LINEAR):
        assert validate_model(d) == []
    assert validate_model(None)  # no raise


# ------------------------------------------------------------------------------- training

INPUTS = ["area_dark:kitchen", "area_occupied:kitchen", "time.hour", "weather.cloud"]


def _dataset(n, rng):
    """turn_on iff dark and occupied; ~90% noop. Noise features included; some absent."""
    X, y = [], []
    for _ in range(n):
        on = rng.random() < 0.1
        if on:
            dark = occ = 1.0
        else:
            dark, occ = rng.choice([(0.0, 0.0), (0.0, 1.0), (1.0, 0.0), (0.0, 0.0)])
        x = {"area_dark:kitchen": dark, "area_occupied:kitchen": occ,
             "time.hour": rng.uniform(0, 24), "weather.cloud": rng.uniform(0, 100)}
        if not dark and rng.random() < 0.3:
            del x["area_dark:kitchen"]  # absent == 0.0
        X.append(x)
        y.append("turn_on" if on else "noop")
    return X, y


def test_train_logistic_recovers_rule_under_imbalance():
    X, y = _dataset(1500, random.Random(0))
    Xt, yt = _dataset(1000, random.Random(1))
    assert y.count("noop") / len(y) > 0.85
    m = train_logistic(X, y, INPUTS, labels=["turn_on", "noop"])
    ev = evaluate_classifier(m, Xt, yt)
    assert ev["per_label"]["turn_on"]["recall"] >= 0.9
    assert ev["per_label"]["turn_on"]["precision"] >= 0.9
    assert ev["accuracy"] >= 0.95
    assert ev["log_loss"] < 0.3
    assert ev["n"] == 1000


def test_train_logistic_deterministic_and_minibatch():
    X, y = _dataset(400, random.Random(5))
    a = train_logistic(X, y, INPUTS, epochs=30, seed=7, batch_size=64)
    b = train_logistic(X, y, INPUTS, epochs=30, seed=7, batch_size=64)
    assert a.to_dict() == b.to_dict()
    assert evaluate_classifier(a, X, y)["per_label"]["turn_on"]["recall"] >= 0.9
    with pytest.raises(ValueError):
        train_logistic(X, y, INPUTS, labels=["noop"])


def test_train_linear_recovers_coefficients():
    rng = random.Random(2)
    X, y = [], []
    for _ in range(500):
        x = {"a": rng.uniform(0, 10), "b": rng.uniform(-5, 5), "c": rng.gauss(100, 20)}
        X.append(x)
        y.append(3.0 * x["a"] - 2.0 * x["b"] + 0.5 * x["c"] + 7.0 + rng.gauss(0, 0.1))
    m = train_linear(X, y, ["a", "b", "c"], l2=1e-4)
    for k, coef in (("a", 3.0), ("b", -2.0), ("c", 0.5)):
        x0 = {"a": 1.0, "b": 1.0, "c": 1.0}
        assert m.predict({**x0, k: 2.0}) - m.predict(x0) == pytest.approx(coef, rel=0.02)
    assert m.predict({"a": 0.0, "b": 0.0, "c": 0.0}) == pytest.approx(7.0, abs=0.5)
    ev = evaluate_regressor(m, X, y)
    assert ev["mae"] < 0.2 and ev["rmse"] < 0.2 and ev["n"] == 500


def test_evaluate_regressor_values():
    m = PriorRegressor([], 1.0)
    ev = evaluate_regressor(m, [{}, {}], [0.0, 3.0])
    assert ev["mae"] == pytest.approx(1.5) and ev["rmse"] == pytest.approx(math.sqrt(2.5))


# ------------------------------------------------------------------------------- speed


def test_predict_proba_benchmark():
    inputs = [f"f{i}" for i in range(10)]
    labels = ["turn_on", "turn_off", "noop"]
    rng = random.Random(0)
    m = LogisticClassifier(inputs, labels, {lab: [rng.uniform(-1, 1) for _ in inputs] for lab in labels},
                           dict.fromkeys(labels, 0.0), [0.5] * 10, [2.0] * 10)
    x = {k: rng.random() for k in inputs[:8]}
    t0 = time.perf_counter()
    for _ in range(100_000):
        m.predict_proba(x)
    assert time.perf_counter() - t0 < 3.0

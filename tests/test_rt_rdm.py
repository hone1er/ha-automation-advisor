"""Tests for the Recursive Decision Model (realtime/rdm.py), using stub models only."""

from __future__ import annotations

import time

import pytest

from custom_components.automation_advisor.realtime.contract import (
    ActionSpec,
    Choice,
    Decision,
    DecisionGraph,
)
from custom_components.automation_advisor.realtime.rdm import (
    compile_graph,
    decision_from_dict,
    decision_to_dict,
    graph_from_dict,
    graph_to_dict,
    merge_graphs,
    model_labels,
    validate_graph,
)

# ------------------------------------------------------------------------------- stub models


class StubClassifier:
    """{"type": "stub_c", "labels": [...], "inputs": [...], "probs": {...}} or "pick_by": feature
    -> label index (prob 1.0); "raise": message."""

    kind = "classifier"

    def __init__(self, d: dict) -> None:
        self.d = d
        self.labels = list(d["labels"])
        self.inputs = list(d.get("inputs", []))

    def predict_proba(self, x):
        if "raise" in self.d:
            raise RuntimeError(self.d["raise"])
        if "pick_by" in self.d:
            idx = int(x.get(self.d["pick_by"], 0.0))
            return {lab: 1.0 if i == idx else 0.0 for i, lab in enumerate(self.labels)}
        return dict(self.d["probs"])

    def to_dict(self):
        return self.d


class StubRegressor:
    """{"type": "stub_r", "inputs": [...], "value": v} or "from": feature (value = x[feature])."""

    kind = "regressor"

    def __init__(self, d: dict) -> None:
        self.d = d
        self.inputs = list(d.get("inputs", []))

    def predict(self, x):
        if "from" in self.d:
            return x.get(self.d["from"], 0.0)
        return self.d["value"]

    def to_dict(self):
        return self.d


BUILT: list[dict] = []


def factory(d: dict):
    BUILT.append(d)
    return StubRegressor(d) if d["type"] == "stub_r" else StubClassifier(d)


def clf(did, labels, choices, inputs=(), probs=None, pick_by=None, **kw) -> Decision:
    model = {"type": "stub_c", "labels": list(labels), "inputs": list(inputs)}
    if probs is not None:
        model["probs"] = probs
    if pick_by is not None:
        model["pick_by"] = pick_by
    return Decision(id=did, kind="classifier", model=model, choices=choices, **kw)


def reg(did, inputs=(), value=None, frm=None, **kw) -> Decision:
    model = {"type": "stub_r", "inputs": list(inputs)}
    if frm is not None:
        model["from"] = frm
    else:
        model["value"] = value
    return Decision(id=did, kind="regressor", model=model, **kw)


def graph(*decs: Decision, roots=None, max_depth=4) -> DecisionGraph:
    return DecisionGraph(decisions={d.id: d for d in decs}, roots=roots or [decs[0].id],
                         max_depth=max_depth)


def on(entity="light.kitchen", **data_from) -> ActionSpec:
    return ActionSpec("light.turn_on", entity, data={"transition": 1}, data_from=dict(data_from))


def three_level() -> DecisionGraph:
    """root --(go)--> mid --(deeper)--> leaf --(on)--> light.turn_on with brightness regressor."""
    return graph(
        clf("root", ["go", "noop"], [Choice("go", call="mid"), Choice("noop")], ["f.a"], pick_by="f.a"),
        clf("mid", ["deeper", "noop"], [Choice("deeper", call="leaf"), Choice("noop")], ["f.b"],
            pick_by="f.b"),
        clf("leaf", ["on", "off"], [Choice("on", action=on(brightness_pct="bri")),
                                    Choice("off", action=ActionSpec("light.turn_off", "light.kitchen"))],
            ["f.c"], pick_by="f.c"),
        reg("bri", ["f.lux"], frm="f.lux", clamp=(1.0, 100.0), round_to=5.0),
    )


def fn_for(values: dict):
    calls: list[list[str]] = []

    def features_fn(names):
        calls.append(list(names))
        return {k: v for k, v in values.items() if k in names}

    return features_fn, calls


# ------------------------------------------------------------------------------- serialisation


def test_round_trip():
    g = three_level()
    g.decisions["root"].triggers = ["f.a", "f.z"]
    g.decisions["root"].target = "light.kitchen"
    d = graph_to_dict(g)
    assert d["decisions"]["bri"]["clamp"] == [1.0, 100.0]
    g2 = graph_from_dict(d)
    assert g2 == g
    assert graph_to_dict(g2) == d
    assert decision_from_dict(decision_to_dict(g.decisions["leaf"])) == g.decisions["leaf"]


def test_from_dict_defaults_and_missing_id():
    g = graph_from_dict({"decisions": {"x": {"kind": "regressor", "model": {"type": "stub_r"}}}})
    dec = g.decisions["x"]
    assert dec.id == "x" and dec.choices == [] and dec.min_confidence == 0.6 and dec.clamp is None
    assert g.roots == [] and g.max_depth == 4 and g.version == 1 and g.source == "bootstrap"


@pytest.mark.parametrize(("bad", "msg"), [
    ([], "graph must be an object"),
    ({}, "missing required key 'decisions'"),
    ({"decisions": {"x": {"model": {}}}}, "'kind'"),
    ({"decisions": {"x": {"kind": "oracle", "model": {}}}}, "kind must be one of"),
    ({"decisions": {"x": {"kind": "regressor"}}}, "'model'"),
    ({"decisions": {"x": {"id": "y", "kind": "regressor", "model": {}}}}, "does not match"),
    ({"decisions": {"x": {"kind": "regressor", "model": {}, "clamp": [1]}}}, "clamp"),
    ({"decisions": {"x": {"kind": "classifier", "model": {}, "choices": [{"call": "y"}]}}}, "'id'"),
    ({"decisions": {"x": {"kind": "classifier", "model": {},
                          "choices": [{"id": "a", "action": {"service": "light.turn_on"}}]}}},
     "entity_id"),
    ({"decisions": {}, "roots": "x"}, "roots"),
    ({"decisions": {}, "max_depth": True}, "max_depth"),
])
def test_from_dict_malformed(bad, msg):
    with pytest.raises(ValueError, match=msg):
        graph_from_dict(bad)


# ------------------------------------------------------------------------------- validation


def test_valid_graph_has_no_problems():
    assert validate_graph(three_level(), known_entities={"light.kitchen"}) == []


def test_model_labels_blend_union():
    m = {"type": "blend", "prior": {"type": "prior", "labels": ["a", "b"]},
         "learned": {"type": "logistic", "labels": ["b", "c"]}}
    assert model_labels(m) == ["a", "b", "c"]
    assert model_labels({"type": "prior"}) is None


def _problems(g, **kw) -> str:
    return "\n".join(validate_graph(g, **kw))


def test_validation_problems():
    g = three_level()
    g.roots.append("ghost")
    g.decisions["root"].choices[0].call = "nowhere"
    g.decisions["mid"].choices.append(Choice("extra"))
    g.decisions["mid"].min_confidence = 1.5
    leaf = g.decisions["leaf"]
    leaf.choices[0].action.data_from = {"brightness_pct": "mid", "kelvin": "missing"}
    leaf.choices[1].action = ActionSpec("switch.turn_off", "light.kitchen")
    g.decisions["empty"] = clf("empty", ["a"], [])
    g.decisions["r2"] = reg("r2", value=1.0, choices=[Choice("x")])
    g.decisions["bad"] = clf("bad", ["a", "b"], [Choice("a", action=ActionSpec("lock.unlock", "lock.door")),
                                                 Choice("c", action=on("light.attic"))])
    p = _problems(g, known_entities={"light.kitchen"})
    assert "root 'ghost': unknown decision" in p
    assert "calls unknown decision 'nowhere'" in p
    assert "choices not among model labels: ['extra']" in p
    assert "min_confidence 1.5 outside [0, 1]" in p
    assert "refers to non-regressor 'mid'" in p
    assert "refers to unknown decision 'missing'" in p
    assert "does not match entity 'light.kitchen'" in p
    assert "classifier has no choices" in p
    assert "regressor must not have choices" in p
    assert "service 'lock.unlock' is not allowed" in p
    assert "model labels without a choice: ['b']" in p
    assert "entity 'light.attic' is unknown or excluded" in p
    assert "entity 'lock.door' is unknown or excluded" in p
    # known_entities omitted: no entity problems
    assert "unknown or excluded" not in _problems(g)


def test_validation_cycle_and_depth():
    g = graph(
        clf("a", ["x"], [Choice("x", call="b")], min_confidence=0.0),
        clf("b", ["x"], [Choice("x", call="a")], min_confidence=0.0),
    )
    assert "cycle: a -> b -> a" in _problems(g)
    chain = [clf(f"d{i}", ["x"], [Choice("x", call=f"d{i + 1}")]) for i in range(4)]
    chain.append(clf("d4", ["x"], [Choice("x")]))
    assert validate_graph(graph(*chain, max_depth=4)) == []
    assert "chain depth 4 exceeds max_depth 3" in _problems(graph(*chain, max_depth=3))
    # depth also follows data_from edges
    g = graph(clf("a", ["on"], [Choice("on", action=on(brightness_pct="r"))]), reg("r", value=1), max_depth=0)
    assert "chain depth 1 exceeds max_depth 0" in _problems(g)


def test_model_validator_prefixed():
    g = graph(reg("r", value=1.0))
    assert validate_graph(g, model_validator=lambda m: ["bad weights"]) == ["r: bad weights"]

    def boom(m):
        raise KeyError("w")

    assert "r: model validation failed" in _problems(g, model_validator=boom)


# ------------------------------------------------------------------------------- evaluation


def test_evaluate_three_levels_with_regressor():
    BUILT.clear()
    cg = compile_graph(three_level(), factory)
    assert len(BUILT) == 4  # each model built once
    fn, calls = fn_for({"f.a": 0, "f.b": 0, "f.c": 0, "f.lux": 63.2})
    out = cg.evaluate("root", fn)
    assert calls == [["f.a", "f.b", "f.c", "f.lux"]]
    assert not out.abstained and out.reason == ""
    assert len(out.actions) == 1
    act = out.actions[0]
    assert (act.service, act.entity_id) == ("light.turn_on", "light.kitchen")
    assert act.data == {"transition": 1, "brightness_pct": 65}
    assert isinstance(act.data["brightness_pct"], int)
    assert [(s.decision_id, s.depth, s.output) for s in out.trace] == [
        ("root", 0, "go"), ("mid", 1, "deeper"), ("leaf", 2, "on"), ("bri", 3, 65)]
    assert out.trace[0].confidence == 1.0 and out.trace[0].probs == {"go": 1.0, "noop": 0.0}
    assert len(BUILT) == 4  # evaluation never rebuilds


def test_evaluate_clamp_and_noop_and_other_branch():
    cg = compile_graph(three_level(), factory)
    fn, _ = fn_for({"f.lux": 500.0})
    assert cg.evaluate("root", fn).actions[0].data["brightness_pct"] == 100
    fn, _ = fn_for({"f.lux": -3.0})
    assert cg.evaluate("root", fn).actions[0].data["brightness_pct"] == 1
    fn, _ = fn_for({"f.a": 1})
    out = cg.evaluate("root", fn)
    assert out.actions == [] and out.reason == "noop" and not out.abstained
    fn, _ = fn_for({"f.c": 1})
    out = cg.evaluate("root", fn)
    assert out.actions[0].service == "light.turn_off" and out.actions[0].data == {}


def test_fractional_round_to():
    g = graph(clf("a", ["on"], [Choice("on", action=on(temp="t"))], min_confidence=0.0, probs={"on": 1.0}),
              reg("t", value=21.37, round_to=0.5))
    out = compile_graph(g, factory).evaluate("a", fn_for({})[0])
    assert out.actions[0].data["temp"] == 21.5 and isinstance(out.actions[0].data["temp"], float)


def test_low_confidence_abstains():
    g = graph(clf("a", ["on", "noop"], [Choice("on", action=on()), Choice("noop")],
                  probs={"on": 0.55, "noop": 0.45}))
    out = compile_graph(g, factory).evaluate("a", fn_for({})[0])
    assert out.abstained and out.reason == "low_confidence" and out.actions == []
    assert out.trace[0].output == "on" and out.trace[0].confidence == 0.55


def test_tie_broken_by_choice_order():
    g = graph(clf("a", ["x", "y"], [Choice("y"), Choice("x", action=on())], probs={"x": 0.5, "y": 0.5},
                  min_confidence=0.5))
    out = compile_graph(g, factory).evaluate("a", fn_for({})[0])
    assert out.trace[0].output == "y" and out.reason == "noop"


def test_max_depth_abstains():
    chain = [clf(f"d{i}", ["x"], [Choice("x", call=f"d{i + 1}")], probs={"x": 1.0}) for i in range(5)]
    chain.append(clf("d5", ["x"], [Choice("x", action=on())], probs={"x": 1.0}))
    out = compile_graph(graph(*chain, max_depth=4), factory).evaluate("d0", fn_for({})[0])
    assert out.abstained and out.reason == "max_depth" and out.actions == []
    assert len(out.trace) == 5
    out = compile_graph(graph(*chain, max_depth=5), factory).evaluate("d0", fn_for({})[0])
    assert not out.abstained and len(out.actions) == 1


def test_cycle_abstains():
    g = graph(clf("a", ["x"], [Choice("x", call="b")], probs={"x": 1.0}),
              clf("b", ["x"], [Choice("x", call="a")], probs={"x": 1.0}), max_depth=10)
    out = compile_graph(g, factory).evaluate("a", fn_for({})[0])
    assert out.abstained and out.reason == "cycle"
    g = graph(clf("s", ["x"], [Choice("x", call="s")], probs={"x": 1.0}))
    assert compile_graph(g, factory).evaluate("s", fn_for({})[0]).reason == "cycle"


def test_model_exception_becomes_error():
    g = three_level()
    g.decisions["mid"].model["raise"] = "weights corrupt"
    out = compile_graph(g, factory).evaluate("root", fn_for({})[0])
    assert out.abstained and out.reason == "error: weights corrupt" and out.actions == []

    def broken_fn(names):
        raise OSError("store gone")

    out = compile_graph(three_level(), factory).evaluate("root", broken_fn)
    assert out.abstained and out.reason == "error: store gone"


def test_unknown_root_does_not_raise():
    out = compile_graph(three_level(), factory).evaluate("nope", fn_for({})[0])
    assert out.abstained and out.reason.startswith("error:")


def test_triggers_and_inputs():
    g = three_level()
    cg = compile_graph(g, factory)
    assert cg.roots == ["root"] and cg.graph is g
    assert cg.triggers("root") == ["f.a"]
    assert cg.inputs("root") == {"f.a", "f.b", "f.c", "f.lux"}
    g.decisions["root"].triggers = ["on:binary_sensor.motion"]
    assert compile_graph(g, factory).triggers("root") == ["on:binary_sensor.motion"]


def test_features_fn_called_once_per_evaluate():
    cg = compile_graph(three_level(), factory)
    fn, calls = fn_for({"f.lux": 40})
    for _ in range(3):
        cg.evaluate("root", fn)
    assert len(calls) == 3


# ------------------------------------------------------------------------------- merge


def test_merge():
    base = three_level()
    base.version = 3
    new_leaf = clf("leaf", ["on"], [Choice("on", action=on())], probs={"on": 1.0})
    overlay = DecisionGraph(decisions={"leaf": new_leaf, "other": reg("other", value=2)},
                            roots=["other", "root"], version=1, source="llm")
    m = merge_graphs(base, overlay)
    assert m.roots == ["root", "other"] and m.version == 4 and m.source == "merged"
    assert m.decisions["leaf"] == new_leaf and m.decisions["leaf"] is not new_leaf
    assert set(m.decisions) == {"root", "mid", "leaf", "bri", "other"}
    assert base.decisions["leaf"].choices[0].id == "on" and len(base.decisions["leaf"].choices) == 2
    assert merge_graphs(base, overlay, source="llm").source == "llm"


# ------------------------------------------------------------------------------- benchmark


def test_benchmark_10k_evaluations():
    cg = compile_graph(three_level(), factory)
    fn, _ = fn_for({"f.lux": 42.0})
    start = time.perf_counter()
    for _ in range(10_000):
        out = cg.evaluate("root", fn)
    elapsed = time.perf_counter() - start
    assert out.actions[0].data["brightness_pct"] == 40
    assert elapsed < 1.5, f"10k evaluations took {elapsed:.3f}s"

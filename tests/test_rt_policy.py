"""Real-time control: the no-LLM bootstrap graph and the LLM choice-crafter (policy_llm)."""

from __future__ import annotations

import copy

import pytest

from custom_components.automation_advisor import llm
from custom_components.automation_advisor.realtime import bootstrap, models, policy_llm, rdm

CATALOG = {
    "areas": [{"id": "kitchen", "name": "Kitchen"}, {"id": "hallway", "name": "Hallway"},
              {"id": "garage", "name": "Garage"}],
    "devices": [],
    "entities": {
        "light.kitchen": {"name": "Kitchen light", "area": "Kitchen", "area_id": "kitchen"},
        "light.kitchen_strip": {"name": "Strip", "area": "Kitchen", "area_id": "kitchen"},
        "binary_sensor.kitchen_motion": {"name": "Kitchen motion", "area": "Kitchen",
                                         "area_id": "kitchen", "device_class": "motion"},
        "sensor.kitchen_lux": {"name": "Kitchen lux", "area": "Kitchen", "area_id": "kitchen",
                               "device_class": "illuminance"},
        "light.hallway": {"name": "Hallway light", "area": "Hallway", "area_id": "hallway"},
        "light.porch": {"name": "Porch", "area": None, "area_id": None},
        "lock.front": {"name": "Front door", "area": "Hallway", "area_id": "hallway"},
        "cover.garage_door": {"name": "Garage door", "area": "Garage", "area_id": "garage",
                              "device_class": "garage"},
        "switch.fan": {"name": "Fan", "area": "Kitchen", "area_id": "kitchen"},
    },
}


def _base():
    return bootstrap.build_default_graph(CATALOG, excluded={"light.kitchen_strip"})


# --------------------------------------------------------------------------- bootstrap


def test_bootstrap_covers_sensed_lights_only():
    graph, notes = _base()
    assert graph.source == "bootstrap"
    assert graph.roots == ["light:light.kitchen"]
    assert set(graph.decisions) == {"light:light.kitchen", "brightness:light.kitchen"}
    root = graph.decisions["light:light.kitchen"]
    assert root.target == "light.kitchen" and root.min_confidence == 0.7
    assert root.triggers == ["area_occupied:kitchen", "area_dark:kitchen", "area_vacant_s:kitchen",
                             "on:light.kitchen"]
    on = next(c for c in root.choices if c.id == "turn_on")
    assert on.action.data_from == {"brightness_pct": "brightness:light.kitchen"}
    assert any("light.hallway" in n and "Hallway" in n for n in notes)
    assert any("light.porch" in n and "area" in n for n in notes)
    assert not any("kitchen_strip" in n for n in notes)
    assert rdm.validate_graph(graph, known_entities=set(CATALOG["entities"]),
                              model_validator=models.validate_model) == []
    # deterministic and serializable
    assert rdm.graph_to_dict(_base()[0]) == rdm.graph_to_dict(graph)
    assert rdm.graph_to_dict(rdm.graph_from_dict(rdm.graph_to_dict(graph))) == rdm.graph_to_dict(graph)


def _features(values):
    return lambda names: {k: v for k, v in values.items() if k in names}


def test_bootstrap_graph_evaluates():
    compiled = rdm.compile_graph(_base()[0])
    root = "light:light.kitchen"
    night = {"time.hour": 23.5, "area_occupied:kitchen": 1.0, "area_dark:kitchen": 1.0,
             "area_vacant_s:kitchen": 0.0, "on:light.kitchen": 0.0}
    out = compiled.evaluate(root, _features(night))
    assert not out.abstained, out.reason
    assert [(a.service, a.entity_id, a.data) for a in out.actions] == [
        ("light.turn_on", "light.kitchen", {"brightness_pct": 15})]

    evening = {**night, "time.hour": 20.5}
    assert compiled.evaluate(root, _features(evening)).actions[0].data == {"brightness_pct": 60}

    bright = {**night, "area_dark:kitchen": 0.0}
    out = compiled.evaluate(root, _features(bright))
    assert out.actions == [] and out.reason == "noop"

    vacant = {**night, "area_occupied:kitchen": 0.0, "area_vacant_s:kitchen": 900.0,
              "on:light.kitchen": 1.0}
    out = compiled.evaluate(root, _features(vacant))
    assert [(a.service, a.entity_id) for a in out.actions] == [("light.turn_off", "light.kitchen")]

    briefly_vacant = {**vacant, "area_vacant_s:kitchen": 120.0}
    assert compiled.evaluate(root, _features(briefly_vacant)).actions == []


# --------------------------------------------------------------------------- policy_llm


def _fan_decision(**over):
    d = {"id": "fan:switch.fan", "kind": "classifier", "target": "switch.fan", "min_confidence": 0.7,
         "model": {"type": "prior", "kind": "classifier", "labels": ["turn_on", "noop"], "default": "noop",
                   "base": 1.0, "rules": [{"when": [{"feature": "num:sensor.kitchen_lux", "op": ">",
                                                     "value": 500}], "label": "turn_on", "weight": 4}]},
         "choices": [{"id": "turn_on", "call": None,
                      "action": {"service": "switch.turn_on", "entity_id": "switch.fan"}},
                     {"id": "noop", "action": None, "call": None}]}
    d.update(over)
    return d


def _proposal(dec=None, roots=("fan:switch.fan",)):
    dec = dec or _fan_decision()
    return {"decisions": {dec["id"]: dec}, "roots": list(roots), "notes": "fan when hot"}


def test_prompt_mentions_essentials():
    base, _ = _base()
    prompt = policy_llm.build_prompt(CATALOG, base, {"overrides": {"light.kitchen": 3}},
                                     "keep the hallway dim after 11pm")
    for needle in ("area_occupied:<area_id>", "light.turn_on",
                   "\"type\": \"prior\"", "light:light.kitchen", "keep the hallway dim after 11pm",
                   "light.kitchen\":3", "binary_sensor.kitchen_motion", "max depth 4"):
        assert needle in prompt, needle
    assert "light.porch" not in prompt  # no area: left out of the catalog
    assert "lock.unlock" not in prompt


def test_parse_accepts_good_proposal():
    base, _ = _base()
    before = rdm.graph_to_dict(base)
    graph, problems = policy_llm.parse_proposal(_proposal(), CATALOG, base)
    assert problems == []
    assert graph.source == "llm"
    assert graph.roots == ["light:light.kitchen", "fan:switch.fan"]
    assert "brightness:light.kitchen" in graph.decisions
    assert rdm.graph_to_dict(base) == before  # base untouched


def test_parse_accepts_changed_decision():
    base, _ = _base()
    dec = rdm.graph_to_dict(base)["decisions"]["brightness:light.kitchen"]
    dec["model"]["rules"].insert(0, {"when": [{"feature": "time.hour", "op": ">=", "value": 22}],
                                     "value": 10})
    graph, problems = policy_llm.parse_proposal({"decisions": {dec["id"]: dec}, "roots": []}, CATALOG, base)
    assert problems == []
    assert graph.decisions["brightness:light.kitchen"].model["rules"][0]["value"] == 10


@pytest.mark.parametrize(("change", "expect"), [
    ({"choices": [{"id": "turn_on", "action": {"service": "lock.unlock", "entity_id": "lock.front"}},
                  {"id": "noop"}]}, "lock.unlock"),
    ({"choices": [{"id": "turn_on", "action": {"service": "switch.turn_on", "entity_id": "switch.nope"}},
                  {"id": "noop"}]}, "switch.nope"),
    ({"choices": [{"id": "turn_on", "action": {"service": "cover.open_cover",
                                               "entity_id": "cover.garage_door"}}, {"id": "noop"}]},
     "garage"),
    ({"model": {"type": "logistic", "labels": ["turn_on", "noop"], "weights": [[9]]}}, "prior"),
    ({"target": "switch.ghost"}, "switch.ghost"),
])
def test_parse_rejects_unsafe(change, expect):
    base, _ = _base()
    graph, problems = policy_llm.parse_proposal(_proposal(_fan_decision(**change)), CATALOG, base)
    assert graph is None
    assert any(expect in p for p in problems), problems


def test_parse_rejects_cycle():
    base, _ = _base()
    a = _fan_decision(id="a", choices=[{"id": "turn_on", "call": "b"}, {"id": "noop"}])
    b = _fan_decision(id="b", target=None, choices=[{"id": "turn_on", "call": "a"}, {"id": "noop"}])
    graph, problems = policy_llm.parse_proposal({"decisions": {"a": a, "b": b}, "roots": ["a"]},
                                                CATALOG, base)
    assert graph is None
    assert any("cycle" in p for p in problems), problems


def test_parse_rejects_garbage():
    base, _ = _base()
    assert policy_llm.parse_proposal({"decisions": {}, "roots": []}, CATALOG, base)[0] is None
    assert policy_llm.parse_proposal({"decisions": {"x": 3}}, CATALOG, base)[0] is None
    assert policy_llm.parse_proposal({"decisions": {"x": {"kind": "classifier"}}}, CATALOG, base)[0] is None


async def test_async_propose_retries_once(monkeypatch):
    base, _ = _base()
    bad = _proposal(_fan_decision(choices=[
        {"id": "turn_on", "action": {"service": "lock.unlock", "entity_id": "lock.front"}}, {"id": "noop"}]))
    answers = [bad, _proposal()]
    calls = []

    async def fake_ask(hass, **kwargs):
        calls.append(kwargs)
        return copy.deepcopy(answers[len(calls) - 1])

    monkeypatch.setattr(llm, "_ask_json", fake_ask)
    graph, problems, notes = await policy_llm.async_propose(object(), "ai_task.x", CATALOG, base,
                                                            request="fan when bright")
    assert problems == [] and graph is not None and "fan:switch.fan" in graph.decisions
    assert notes == "fan when hot"
    assert len(calls) == 2
    assert calls[0]["task_name"] == "automation_advisor_realtime" and calls[0]["entity_id"] == "ai_task.x"
    assert "lock.unlock" in calls[1]["instructions"] and "rejected" in calls[1]["instructions"]


async def test_async_propose_gives_up_after_one_retry(monkeypatch):
    base, _ = _base()
    calls = []

    async def fake_ask(hass, **kwargs):
        calls.append(kwargs)
        return _proposal(_fan_decision(model={"type": "linear", "weights": [1]}))

    monkeypatch.setattr(llm, "_ask_json", fake_ask)
    graph, problems, _ = await policy_llm.async_propose(object(), "ai_task.x", CATALOG, base)
    assert graph is None and problems and len(calls) == 2


@pytest.mark.parametrize("ctype,rtype", [("CLASSIFIER_PRIOR", "REGRESSOR_PRIOR"),
                                         ("Prior", "prior_regressor"), ("prior-classifier", "PRIOR")])
def test_parse_fixes_mislabelled_prior_types(ctype, rtype):
    """A real gemma4 answer wrote the prompt's template names as the model type."""
    base, _ = _base()
    light = copy.deepcopy(rdm.decision_to_dict(base.decisions["light:light.kitchen"]))
    bright = copy.deepcopy(rdm.decision_to_dict(base.decisions["brightness:light.kitchen"]))
    light["model"]["type"], bright["model"]["type"] = ctype, rtype
    if ctype == "Prior":
        light["model"].pop("kind")  # kind taken from the decision
    bright["model"].pop("kind")
    light["description"] = "Kitchen light on when occupied"
    graph, problems = policy_llm.parse_proposal(
        {"decisions": {"light:light.kitchen": light, "brightness:light.kitchen": bright},
         "roots": ["light:light.kitchen"]}, CATALOG, base)
    assert problems == []
    assert graph.decisions["light:light.kitchen"].model["type"] == "prior"
    assert graph.decisions["brightness:light.kitchen"].model["kind"] == "regressor"


def test_parse_still_rejects_learned_models():
    base, _ = _base()
    dec = _fan_decision()
    dec["model"] = {"type": "LOGISTIC", "inputs": [], "labels": ["turn_on", "noop"],
                    "weights": {"turn_on": [], "noop": []}, "bias": {"turn_on": 9, "noop": 0}}
    graph, problems = policy_llm.parse_proposal(_proposal(dec), CATALOG, base)
    assert graph is None and "must be \"prior\"" in problems[0]


def test_prompt_example_is_itself_a_valid_proposal():
    """The worked example in the prompt must pass the same checks as a real answer."""
    import json
    import re

    text = policy_llm.build_prompt(CATALOG, _base()[0], None, None)
    start = text.index("COMPLETE EXAMPLE")
    blob = text[text.index("{", start):]
    depth = 0
    for i, ch in enumerate(blob):
        depth += ch == "{"
        depth -= ch == "}"
        if depth == 0:
            blob = blob[: i + 1]
            break
    example = json.loads(re.sub(r"\bnull\b", "null", blob))
    graph, problems = policy_llm.parse_proposal(example, CATALOG, _base()[0])
    assert problems == [] and "\"type\": \"prior\"" in text and "CLASSIFIER_PRIOR" not in text

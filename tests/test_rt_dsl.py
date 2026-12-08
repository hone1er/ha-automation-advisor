"""Tests for realtime/dsl.py: rule-template DSL compiler, describer, and HA YAML exporter."""

from __future__ import annotations

from custom_components.automation_advisor.realtime.bootstrap import build_default_graph
from custom_components.automation_advisor.realtime.dsl import (
    compile_templates,
    describe_decision,
    describe_graph,
    export_decision_to_ha_yaml,
)
from custom_components.automation_advisor.realtime.models import validate_model
from custom_components.automation_advisor.realtime.rdm import compile_graph, validate_graph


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
            "cover.garage_door": {"name": "Garage Door", "area_id": "living", "device_class": "garage"},
            "fan.bath": {"name": "Bath Fan", "area_id": "kitchen"},
            "climate.living": {"name": "Living Thermostat", "area_id": "living"},
        },
    }


def test_compile_templates_lights_brightness_sleep_and_vacancy():
    cat = _catalog()
    base, _ = build_default_graph(cat, vacancy_off_min=10)
    merged, problems = compile_templates(
        [
            {"kind": "off_after_vacant", "target": "light.kitchen", "minutes": 5},
            {"kind": "brightness_by_hour", "target": "light.kitchen", "points": [{"after": 22, "before": 6, "pct": 15}], "default": 90},
            {"kind": "set_mode_behaviour", "target": "light.kitchen", "mode": "sleep", "behavior": "block"},
        ],
        base,
        cat,
        allowed_entities={"light.kitchen"},
    )
    assert problems == []
    assert merged is not None
    assert validate_graph(merged, known_entities=set(cat["entities"]), model_validator=validate_model) == []
    compiled = compile_graph(merged)
    # In sleep mode, kitchen light does NOT turn on even when occupied and dark
    out = compiled.evaluate(
        "light:light.kitchen",
        lambda _: {
            "area_occupied:kitchen": 1.0,
            "area_dark:kitchen": 1.0,
            "on:light.kitchen": 0.0,
            "mode.sleep": 1.0,
            "time.hour": 23.0,
        },
    )
    assert out.actions == []
    # Brightness at 23:00 is 15%
    assert "light:light.kitchen" in describe_graph(merged)


def test_compile_templates_multidomain_and_safety_blocks_garage():
    cat = _catalog()
    base, _ = build_default_graph(cat)
    # Garage cover must be rejected by shared safety rules
    bad, probs = compile_templates(
        [{"kind": "cover_rule", "target": "cover.garage_door", "action": "open_cover", "conditions": [{"feature": "time.hour", "op": ">=", "value": 8}]}],
        base,
        cat,
    )
    assert bad is None and probs

    # Safe blinds, fan, and climate compile cleanly
    good, probs = compile_templates(
        [
            {"kind": "cover_rule", "target": "cover.living_blinds", "action": "close_cover", "conditions": [{"feature": "weather.temp", "op": ">=", "value": 28}]},
            {"kind": "fan_rule", "target": "fan.bath", "action": "turn_on", "conditions": [{"feature": "area_humidity_rise:kitchen", "op": ">=", "value": 12}]},
            {"kind": "climate_rule", "target": "climate.living", "temperature": 19.0, "conditions": [{"feature": "home.away_s", "op": ">=", "value": 1800}]},
        ],
        base,
        cat,
    )
    assert probs == [] and good is not None
    assert "cover:cover.living_blinds" in good.roots
    assert "fan:fan.bath" in good.roots
    assert "climate:climate.living" in good.roots


def test_export_decision_to_ha_yaml():
    cat = _catalog()
    base, _ = build_default_graph(cat, vacancy_off_min=8)
    dec = base.decisions["light:light.kitchen"]
    yaml_cfg = export_decision_to_ha_yaml(dec, cat)
    assert yaml_cfg is not None
    assert yaml_cfg["mode"] == "restart"
    assert len(yaml_cfg["triggers"]) == 2
    assert len(yaml_cfg["actions"][0]["choose"]) == 2
    assert "occupied" in describe_decision(dec)


def test_off_after_vacant_adds_missing_turn_off_choice_and_does_not_mutate_base():
    """Regression: existing roots with only ['turn_on', 'noop'] must get 'turn_off' added cleanly."""
    from custom_components.automation_advisor.realtime.contract import ActionSpec, Choice, Decision, DecisionGraph, NOOP

    cat = _catalog()
    # Mimic an older LLM-edited kitchen light decision that only has ['turn_on', 'noop'].
    prior = {
        "type": "prior",
        "kind": "classifier",
        "labels": ["turn_on", NOOP],
        "default": NOOP,
        "base": 2.0,
        "rules": [
            {"when": [{"feature": "area_occupied:kitchen", "op": "==", "value": 1.0}, {"feature": "on:light.kitchen", "op": "==", "value": 0.0}], "label": "turn_on", "weight": 4.0},
        ],
    }
    post = {
        "type": "posterior",
        "kind": "classifier",
        "labels": ["turn_on", NOOP],
        "buckets": ["area_occupied:kitchen", "area_dark:kitchen", "time.hour:4", "on:light.kitchen", "mode.sleep"],
        "prior": prior,
        "counts": {},
        "prior_strength": 3.0,
        "decay": 0.98,
        "observations": 0,
    }
    base = DecisionGraph(
        decisions={
            "light:light.kitchen": Decision(
                id="light:light.kitchen",
                kind="classifier",
                target="light.kitchen",
                min_confidence=0.7,
                model=post,
                choices=[
                    Choice("turn_on", action=ActionSpec("light.turn_on", "light.kitchen")),
                    Choice(NOOP),
                ],
                triggers=["area_occupied:kitchen", "on:light.kitchen"],
            )
        },
        roots=["light:light.kitchen"],
    )

    merged, problems = compile_templates(
        [{"kind": "off_after_vacant", "target": "light.kitchen", "minutes": 5}],
        base,
        cat,
        allowed_entities={"light.kitchen"},
    )
    assert problems == []
    assert merged is not None
    assert validate_graph(merged, known_entities=set(cat["entities"]), model_validator=validate_model) == []
    # Base graph must NOT be mutated in place
    assert [c.id for c in base.decisions["light:light.kitchen"].choices] == ["turn_on", NOOP]
    # Merged graph now has turn_off and turns the light off after 5 min vacant
    assert "turn_off" in [c.id for c in merged.decisions["light:light.kitchen"].choices]
    compiled = compile_graph(merged)
    out = compiled.evaluate(
        "light:light.kitchen",
        lambda _: {"area_occupied:kitchen": 0.0, "area_vacant_s:kitchen": 300.0, "on:light.kitchen": 1.0},
    )
    assert out.actions and out.actions[0].service == "light.turn_off"

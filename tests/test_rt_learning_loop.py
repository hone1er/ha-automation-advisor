"""The learning loop end to end, with the real context, bootstrap, posterior, training and cache:
which outcomes teach the posterior, that counts accumulate and survive serialisation, that the
features of a miss describe the moment before the person acted, that the engine can actually hit
the System-1 cache (also in "awake" mode), and that re-confirm adjustments are guarded."""

from __future__ import annotations

from datetime import UTC

import pytest

from custom_components.automation_advisor.realtime.actuator import RecordingActuator
from custom_components.automation_advisor.realtime.bootstrap import build_default_graph
from custom_components.automation_advisor.realtime.cache import STAGE_BLENDED, SpeculativeCache
from custom_components.automation_advisor.realtime.context import LiveContext
from custom_components.automation_advisor.realtime.contract import (
    HOME_MODE_ENTITY,
    DecisionOutcome,
    EngineSettings,
    Observation,
    ResolvedAction,
    System1Answer,
    System1Question,
)
from custom_components.automation_advisor.realtime.engine import Engine
from custom_components.automation_advisor.realtime.models import model_from_dict
from custom_components.automation_advisor.realtime.rdm import graph_from_dict, graph_to_dict
from custom_components.automation_advisor.realtime.training import (
    apply_outcomes_to_graph,
    wrap_with_posterior,
)

LIGHT, MOTION, LUX, ROOT = "light.kitchen", "binary_sensor.kitchen_motion", "sensor.kitchen_lux", "light:light.kitchen"
CAT = {"areas": [{"id": "kitchen", "name": "Kitchen"}], "entities": {
    MOTION: {"area_id": "kitchen", "device_class": "motion"},
    LUX: {"area_id": "kitchen", "device_class": "illuminance"},
    LIGHT: {"area_id": "kitchen", "name": "Kitchen light"}}}


def _graph():
    graph, _ = build_default_graph(CAT, domains=("light",))
    return wrap_with_posterior(graph, CAT)


def _counts(graph) -> dict:
    return model_from_dict(graph.decisions[ROOT].model).to_dict()["counts"]


def _total(counts: dict) -> float:
    return sum(sum(v.values()) if isinstance(v, dict) else float(v) for v in counts.values())


def _outcome(kind: str, **kw) -> DecisionOutcome:
    feats = {"area_occupied:kitchen": 1.0, "area_dark:kitchen": 1.0, "on:light.kitchen": 0.0, "time.hour": 21.0}
    base = dict(ts=1.0, root=ROOT, target=LIGHT, outcome=kind, features=feats)
    base.update(kw)
    return DecisionOutcome(**base)


def test_acted_and_shadow_outcomes_do_not_teach_the_posterior() -> None:
    graph = _graph()
    before = _total(_counts(graph))
    merged, rep = apply_outcomes_to_graph(graph, [
        _outcome("acted", action="light.turn_on", choice="turn_on"),
        _outcome("acted", action="light.turn_on", choice="turn_on", shadow=True)], CAT)
    assert rep["applied"] == 0 and _total(_counts(merged)) == before


def test_counts_accumulate_over_folds_and_survive_serialisation_and_rewrap() -> None:
    graph = _graph()
    g1, r1 = apply_outcomes_to_graph(graph, [_outcome("missed", person_state="on")], CAT)
    g2, r2 = apply_outcomes_to_graph(g1, [_outcome("missed", person_state="on")], CAT)
    assert r1["applied"] == 1 and r2["applied"] == 1
    assert _total(_counts(g2)) > _total(_counts(g1)) > _total(_counts(graph))
    reloaded = graph_from_dict(graph_to_dict(g2))  # the controller's Store round trip
    assert _counts(reloaded) == _counts(g2)
    assert _counts(wrap_with_posterior(reloaded, CAT)) == _counts(g2)  # re-wrap keeps counts


def test_override_teaches_noop_in_that_context() -> None:
    graph = _graph()
    merged, rep = apply_outcomes_to_graph(
        graph, [_outcome("overridden", action="light.turn_on", choice="turn_on", person_state="off",
                         weight=5.0)] * 3, CAT)
    assert rep["applied"] == 3
    x = {"area_occupied:kitchen": 1.0, "area_dark:kitchen": 1.0, "on:light.kitchen": 0.0, "time.hour": 21.0}
    before = model_from_dict(graph.decisions[ROOT].model).predict_proba(x)
    after = model_from_dict(merged.decisions[ROOT].model).predict_proba(x)
    assert after["noop"] > before["noop"] and after["turn_on"] < before["turn_on"]


def _engine(cache=None):
    ctx = LiveContext(UTC, {MOTION: "kitchen", LUX: "kitchen", LIGHT: "kitchen"},
                      {MOTION: "motion", LUX: "illuminance"})
    t = 1_000_000.0
    ctx.seed([Observation(MOTION, "off", {}, t), Observation(LUX, "5", {}, t), Observation(LIGHT, "off", {}, t),
              Observation(HOME_MODE_ENTITY, "awake", {}, t)])
    outcomes: list[DecisionOutcome] = []
    act = RecordingActuator()
    eng = Engine(ctx, act, EngineSettings(enabled=True), clock=lambda: t + 10, cache=cache,
                 on_outcome=outcomes.append)
    eng.load(_graph())
    return eng, ctx, act, outcomes, t


def test_missed_features_describe_the_moment_before_the_person_acted() -> None:
    eng, ctx, act, outcomes, t = _engine()
    eng.on_observation(Observation(LIGHT, "on", {}, t + 10, old_state="off"))  # manual, no engine action
    miss = [o for o in outcomes if o.outcome == "missed"]
    assert miss and miss[0].features["on:light.kitchen"] == 0.0  # not the post-change 1.0


class _Kev:
    name = "kev:fake"
    available = True

    async def ask(self, state: dict, questions: list[System1Question]) -> dict[str, System1Answer]:
        out = {}
        for q in questions:
            if q.kind == "score":
                out[q.id] = System1Answer(id=q.id, kind="score", score=2.0, probs={"2": 1.0}, confidence=1.0)
            else:
                out[q.id] = System1Answer(id=q.id, kind="choice", choice="turn_on",
                                          probs={"turn_on": 0.95, "turn_off": 0.01, "noop": 0.04},
                                          confidence=0.95)
        return out


@pytest.mark.asyncio
async def test_engine_reaches_a_cache_hit_in_awake_mode() -> None:
    eng, ctx, act, outcomes, t = _engine()
    cache = SpeculativeCache(_Kev(), eng.graph, CAT, default_stage=STAGE_BLENDED, clock=lambda: t + 10)
    eng.cache = cache
    # refresh with whole-house features, the way the controller builds them
    keys = ["time.hour", "time.is_weekend", "mode.auto", "mode.awake", "mode.sleep", "mode.away",
            "mode.guest", "mode.movie", "mode.vacation", "area_occupied:kitchen", "area_dark:kitchen",
            "on:light.kitchen"]
    assert await cache.async_refresh(ctx.features(keys, t + 10)) >= 1
    recs = eng.on_observation(Observation(MOTION, "on", {}, t + 10, old_state="off"))
    assert recs and recs[0].status == "acted" and "from cache" in recs[0].reason
    assert cache.stats()["hits"] >= 1


def test_reconfirm_adjustment_goes_through_the_guards() -> None:
    eng, ctx, act, outcomes, t = _engine()
    assert eng.execute_guarded(ResolvedAction("cover.open_cover", "cover.garage_door"), ROOT) == "skipped:unsafe"
    assert act.actions == []
    eng.hold(LIGHT, 600)
    assert eng.execute_guarded(ResolvedAction("light.turn_on", LIGHT, {"brightness_pct": 50}), ROOT) == "skipped:hold"
    eng.clear_hold(LIGHT)
    assert eng.execute_guarded(ResolvedAction("light.turn_on", LIGHT, {"brightness_pct": 50}), ROOT) == "acted"
    assert act.actions[-1].data["brightness_pct"] == 50


def test_shadow_domains_and_fahrenheit_bootstrap() -> None:
    eng, ctx, act, outcomes, t = _engine()
    from dataclasses import replace

    eng.set_settings(replace(eng.settings, shadow_domains=frozenset({"light"})))
    recs = eng.on_observation(Observation(MOTION, "on", {}, t + 10, old_state="off"))
    assert recs[0].status == "shadow" and "not switched on yet" in recs[0].reason and act.actions == []

    cat = {"entities": {"climate.hall": {"area_id": "hall"}, "cover.blinds": {"device_class": "blind"}},
           "areas": []}
    graph, _ = build_default_graph(cat, temp_unit="°F")
    labels = [c.id for c in graph.decisions["climate:climate.hall"].choices]
    assert labels[:4] == ["set_63", "set_68", "set_81", "set_75"]
    hot = [r for r in graph.decisions["cover:cover.blinds"].model["rules"] if r["label"] == "close_cover"][0]
    assert {"feature": "weather.temp", "op": ">=", "value": 81.0} in hot["when"]


def test_media_is_never_switched_off_while_playing() -> None:
    from custom_components.automation_advisor.realtime.rdm import compile_graph

    cat = {"entities": {"binary_sensor.m": {"area_id": "living", "device_class": "motion"},
                        "media_player.tv": {"area_id": "living"}}, "areas": []}
    graph, _ = build_default_graph(cat)
    c = compile_graph(graph)
    x = {"on:media_player.tv": 1.0, "area_occupied:living": 0.0, "area_vacant_s:living": 5000.0}
    root = "media_player:media_player.tv"
    assert c.evaluate(root, lambda n: {k: v for k, v in x.items() if k in n}).actions
    playing = {**x, "area_media:living": 1.0}
    assert not c.evaluate(root, lambda n: {k: v for k, v in playing.items() if k in n}).actions

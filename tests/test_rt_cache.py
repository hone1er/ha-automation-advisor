"""Tests for realtime/cache.py: SpeculativeCache, 3-stage graduation, and no-flicker re-confirm."""

from __future__ import annotations

import pytest

from custom_components.automation_advisor.realtime.bootstrap import build_default_graph
from custom_components.automation_advisor.realtime.cache import (
    STAGE_ASSISTED,
    STAGE_BLENDED,
    STAGE_FULL_AI,
    SpeculativeCache,
    compute_scoreboard,
    evaluate_graduation,
)
from custom_components.automation_advisor.realtime.contract import (
    Decision,
    DecisionCache,
    DecisionGraph,
    DecisionOutcome,
    ResolvedAction,
    System1Answer,
    System1Question,
)
from custom_components.automation_advisor.realtime.models import PosteriorClassifier, model_from_dict


class _FakeProvider:
    def __init__(self, action_probs=None, brightness_idx=1, available=True):
        self.name = "kev:fake"
        self._available = available
        self.action_probs = action_probs or {"turn_on": 0.90, "turn_off": 0.02, "noop": 0.08}
        self.brightness_idx = brightness_idx
        self.calls = 0

    @property
    def available(self) -> bool:
        return self._available

    async def ask(self, state: dict, questions: list[System1Question]) -> dict[str, System1Answer]:
        self.calls += 1
        out: dict[str, System1Answer] = {}
        for q in questions:
            if q.kind == "score":
                out[q.id] = System1Answer(
                    id=q.id,
                    kind="score",
                    score=float(self.brightness_idx),
                    probs={str(self.brightness_idx): 1.0},
                    confidence=1.0,
                )
            else:
                top = max(self.action_probs, key=self.action_probs.__getitem__)
                out[q.id] = System1Answer(
                    id=q.id,
                    kind="choice",
                    choice=top,
                    probs=dict(self.action_probs),
                    confidence=self.action_probs[top],
                )
        return out


def _setup_graph_and_catalog():
    cat = {
        "areas": [{"id": "kitchen", "name": "Kitchen"}],
        "devices": [],
        "entities": {
            "binary_sensor.kitchen_motion": {"name": "Kitchen Motion", "area_id": "kitchen", "device_class": "motion"},
            "light.kitchen": {"name": "Kitchen Light", "area_id": "kitchen"},
        },
    }
    graph, _ = build_default_graph(cat)
    root = graph.decisions["light:light.kitchen"]
    post = PosteriorClassifier(
        labels=["turn_on", "turn_off", "noop"],
        buckets=["area_occupied:kitchen", "area_dark:kitchen", "time.hour:4", "on:light.kitchen"],
        prior=model_from_dict(root.model),  # type: ignore[arg-type]
        prior_strength=2.0,
    )
    graph.decisions[root.id] = Decision(
        id=root.id,
        kind=root.kind,
        target=root.target,
        model=post.to_dict(),
        choices=root.choices,
        min_confidence=root.min_confidence,
        triggers=root.triggers,
    )
    return graph, cat


@pytest.mark.asyncio
async def test_speculative_cache_stages_and_debounce():
    graph, cat = _setup_graph_and_catalog()
    prov = _FakeProvider(brightness_idx=1)  # 40%
    now = [1000.0]
    cache = SpeculativeCache(prov, graph, cat, default_stage=STAGE_ASSISTED, clock=lambda: now[0])
    assert isinstance(cache, DecisionCache)

    slow_feats = {"time.hour": 21.0, "area_dark:kitchen": 1.0, "area_occupied:kitchen": 0.0, "on:light.kitchen": 0.0}
    n = await cache.async_refresh(slow_feats)
    assert n == 1
    assert prov.calls == 1
    # Unchanged quantised house state is debounced (0 calls)
    assert await cache.async_refresh({**slow_feats, "time.hour": 21.3}) == 0
    assert prov.calls == 1

    enter_feats = {**slow_feats, "area_occupied:kitchen": 1.0}
    # Stage 1 (Assisted): shadow-records Kev prediction and returns None so local decides
    assert cache.lookup("light:light.kitchen", enter_feats) is None
    assert cache.stats()["hits"] == 1

    # Stage 2 (Blended): returns Kev + calibrated brightness (40%)
    cache.set_stage("light:light.kitchen", STAGE_BLENDED)
    out = cache.lookup("light:light.kitchen", enter_feats)
    assert out is not None and not out.abstained
    assert out.actions[0].service == "light.turn_on"
    assert out.actions[0].data["brightness_pct"] == 40

    # Vacancy turn-off (occupied=0, on=1) stays local -> lookup returns None
    vacant_feats = {**slow_feats, "area_occupied:kitchen": 0.0, "on:light.kitchen": 1.0}
    assert cache.lookup("light:light.kitchen", vacant_feats) is None

    # Unknown/unavailable target state (on:<target> absent) must NOT trigger speculative turn_on
    unknown_feats = {"time.hour": 21.0, "area_dark:kitchen": 1.0, "area_occupied:kitchen": 1.0}
    assert cache.lookup("light:light.kitchen", unknown_feats) is None


@pytest.mark.asyncio
async def test_stage3_full_ai_ignores_prior_and_respects_offline_policy():
    graph, cat = _setup_graph_and_catalog()
    # Prior strongly wants turn_on, but Kev says noop (92%)
    prov = _FakeProvider(action_probs={"turn_on": 0.05, "turn_off": 0.03, "noop": 0.92})
    now = [1000.0]
    cache = SpeculativeCache(
        prov, graph, cat, default_stage=STAGE_FULL_AI, offline_policy="abstain", clock=lambda: now[0]
    )
    feats = {"time.hour": 21.0, "area_dark:kitchen": 1.0, "area_occupied:kitchen": 1.0, "on:light.kitchen": 0.0}
    await cache.async_refresh(feats)
    out = cache.lookup("light:light.kitchen", feats)
    assert out is not None
    assert out.actions == [] and out.reason == "noop"

    # When TTL expires (Kev offline), offline_policy="abstain" returns explicit abstention
    now[0] += 700.0
    out_exp = cache.lookup("light:light.kitchen", feats)
    assert out_exp is not None and out_exp.abstained and out_exp.reason == "kev_offline_abstain"


@pytest.mark.asyncio
async def test_reconfirm_enforces_no_flicker_invariant():
    graph, cat = _setup_graph_and_catalog()
    prov = _FakeProvider(action_probs={"turn_on": 0.92, "turn_off": 0.02, "noop": 0.06}, brightness_idx=1)
    now = [2000.0]
    outcomes: list[DecisionOutcome] = []
    cache = SpeculativeCache(
        prov, graph, cat, default_stage=STAGE_BLENDED, no_flicker_s=30.0,
        on_outcome=outcomes.append, clock=lambda: now[0]
    )
    feats = {"time.hour": 21.0, "area_dark:kitchen": 1.0, "area_occupied:kitchen": 1.0, "on:light.kitchen": 0.0}
    await cache.async_refresh(feats)
    out = cache.lookup("light:light.kitchen", feats)
    assert out is not None and out.actions
    executed = out.actions[0]

    # Case A: Re-confirm agrees on turn_on but refines brightness (40% -> 100%) -> allowed!
    prov.brightness_idx = 3
    now[0] += 1.0
    rc_ok = await cache.async_reconfirm("light:light.kitchen", executed, feats)
    assert rc_ok.agreed is True and rc_ok.allow_adjustment is True
    assert rc_ok.adjustment is not None and rc_ok.adjustment.data["brightness_pct"] == 100

    # Case B: Re-confirm disagrees (wants noop/turn_off) 2s later -> NO FLICKER, logs feedback only!
    prov.action_probs = {"turn_on": 0.05, "turn_off": 0.05, "noop": 0.90}
    now[0] += 1.0
    rc_no = await cache.async_reconfirm("light:light.kitchen", executed, feats)
    assert rc_no.agreed is False
    assert rc_no.allow_adjustment is False
    assert rc_no.blocked_flicker is True
    assert len(outcomes) == 1 and outcomes[0].outcome == "overridden"


def test_evaluate_graduation_promotes_and_demotes():
    g1 = evaluate_graduation(STAGE_ASSISTED, observations=20, agreement_rate=0.86, override_rate=0.05)
    assert g1.action == "promote" and g1.recommended_stage == STAGE_BLENDED

    g2 = evaluate_graduation(STAGE_BLENDED, observations=45, agreement_rate=0.91, override_rate=0.02)
    assert g2.action == "promote" and g2.recommended_stage == STAGE_FULL_AI

    g_demote = evaluate_graduation(STAGE_FULL_AI, observations=10, agreement_rate=0.60, override_rate=0.30)
    assert g_demote.action == "demote" and g_demote.recommended_stage == STAGE_BLENDED


@pytest.mark.asyncio
async def test_stage2_low_confidence_falls_back_to_local_graph_and_engine_acts():
    """Stage 2 low-confidence Kev answer returns None (shadow-logged) so Engine falls back to local graph."""
    from datetime import datetime, timezone

    from custom_components.automation_advisor.realtime.context import LiveContext
    from custom_components.automation_advisor.realtime.contract import Observation
    from custom_components.automation_advisor.realtime.engine import Engine, EngineSettings

    graph, cat = _setup_graph_and_catalog()
    # Kev leans turn_on at 0.55 (calibrated with default prior_strength=2.0 stays below min_confidence=0.70,
    # whereas the local posterior alone is confident enough to turn the light on).
    prov = _FakeProvider(action_probs={"turn_on": 0.55, "turn_off": 0.05, "noop": 0.40})
    now = [1_760_000_000.0]
    cache = SpeculativeCache(
        prov,
        graph,
        cat,
        default_stage=STAGE_BLENDED,
        offline_policy="abstain",
        clock=lambda: now[0],
    )

    # Refresh cache for evening dark kitchen.
    feats = {"time.hour": 21.0, "area_dark:kitchen": 1.0, "area_occupied:kitchen": 1.0, "on:light.kitchen": 0.0}
    await cache.async_refresh(feats)

    # Direct cache lookup at Stage 2 must return None (not abstained Outcome) and shadow-log it.
    assert cache.lookup("light:light.kitchen", feats) is None
    assert len(cache._shadow_predictions) == 1
    assert cache._shadow_predictions[0]["low_confidence"] is True

    # End-to-end with Engine: entering dark occupied room STILL turns light on from the local graph!
    ctx = LiveContext(
        timezone.utc,
        areas={"binary_sensor.kitchen_motion": "kitchen", "light.kitchen": "kitchen"},
        device_classes={"binary_sensor.kitchen_motion": "motion"},
    )
    ts_evening = datetime(2026, 10, 10, 21, 0, tzinfo=timezone.utc).timestamp()
    now[0] = ts_evening
    await cache.async_refresh(feats, force=True)
    ctx.update(Observation("sun.sun", "below_horizon", {"elevation": -15.0}, ts_evening - 10))
    ctx.update(Observation("light.kitchen", "off", {}, ts_evening - 10))

    sent: list[ResolvedAction] = []

    class _Actuator:
        def execute(self, action: ResolvedAction) -> str | None:
            sent.append(action)
            return "ctx-1"

    engine = Engine(
        ctx,
        _Actuator(),
        EngineSettings(enabled=True, shadow=False),
        clock=lambda: now[0],
        cache=cache,
    )
    engine.load(graph)
    obs = Observation("binary_sensor.kitchen_motion", "on", {}, ts_evening, old_state="off")
    ctx.update(obs)
    recs = engine.on_observation(obs)
    assert any(a.service == "light.turn_on" and a.entity_id == "light.kitchen" for a in sent)
    assert any(r.status == "acted" and "from cache" not in r.reason for r in recs)

    # Stage 3 with offline_policy="abstain" still abstains explicitly on low confidence.
    cache.set_stage("light:light.kitchen", STAGE_FULL_AI)
    out_s3 = cache.lookup("light:light.kitchen", feats)
    assert out_s3 is not None and out_s3.abstained and out_s3.reason == "low_confidence"


@pytest.mark.asyncio
async def test_stage2_kev_noop_vetoes_cold_start_prior_turn_on():
    """When Kev predicts noop (~61%, e.g. a smart plug exposed as light), Stage 2 returns noop instead of falling back to prior turn_on."""
    graph, cat = _setup_graph_and_catalog()
    prov = _FakeProvider(action_probs={"turn_on": 0.30, "turn_off": 0.09, "noop": 0.61})
    cache = SpeculativeCache(prov, graph, cat, default_stage=STAGE_BLENDED, clock=lambda: 1000.0)
    feats = {"time.hour": 21.0, "area_dark:kitchen": 1.0, "area_occupied:kitchen": 1.0, "on:light.kitchen": 0.0}
    await cache.async_refresh(feats)
    out = cache.lookup("light:light.kitchen", feats)
    assert out is not None and not out.abstained
    assert out.actions == [] and out.reason == "noop"


@pytest.mark.asyncio
async def test_kev_shadow_outcomes_persist_with_debounce_and_compute_scoreboard():
    """Stage 1 emits debounced kev_shadow DecisionOutcomes and compute_scoreboard scores agreement & graduation."""
    graph, cat = _setup_graph_and_catalog()
    prov = _FakeProvider(action_probs={"turn_on": 0.88, "turn_off": 0.02, "noop": 0.10})
    now = [10_000.0]
    emitted: list[DecisionOutcome] = []
    cache = SpeculativeCache(
        prov,
        graph,
        cat,
        default_stage=STAGE_ASSISTED,
        on_outcome=emitted.append,
        clock=lambda: now[0],
        shadow_emit_cooldown_s=30.0,
    )
    feats = {"time.hour": 21.0, "area_dark:kitchen": 1.0, "area_occupied:kitchen": 1.0, "on:light.kitchen": 0.0}
    await cache.async_refresh(feats)

    # First lookup emits a persisted kev_shadow outcome; immediate repeat within 30s is debounced.
    assert cache.lookup("light:light.kitchen", feats) is None
    assert cache.lookup("light:light.kitchen", feats) is None
    assert len(emitted) == 1
    assert emitted[0].source == "kev_shadow"
    assert emitted[0].shadow is True
    assert emitted[0].choice == "turn_on"
    assert emitted[0].action == "light.turn_on"

    # After cooldown passes, another lookup emits again.
    now[0] += 35.0
    assert cache.lookup("light:light.kitchen", feats) is None
    assert len(emitted) == 2

    # Build 18 synthetic kev_shadow + confirmed/overridden pairs to test graduation recommendation.
    root_id = "light:light.kitchen"
    outcomes: list[DecisionOutcome] = []
    base_ts = 20_000.0
    for i in range(16):
        t = base_ts + i * 400.0
        outcomes.append(
            DecisionOutcome(
                ts=t, root=root_id, target="light.kitchen", outcome="acted",
                action="light.turn_on", choice="turn_on", shadow=True, source="kev_shadow",
            )
        )
        outcomes.append(
            DecisionOutcome(
                ts=t + 1.0, root=root_id, target="light.kitchen", outcome="acted",
                action="light.turn_on", choice="turn_on", shadow=False, source="engine",
            )
        )
        outcomes.append(
            DecisionOutcome(
                ts=t + 90.0, root=root_id, target="light.kitchen", outcome="confirmed",
                action="light.turn_on", choice="turn_on", shadow=False, source="engine",
            )
        )
    # One case where local turned on, person overrode, and Kev had predicted noop -> Kev AGREED with person!
    t_ov = base_ts + 17 * 400.0
    outcomes.append(
        DecisionOutcome(
            ts=t_ov, root=root_id, target="light.kitchen", outcome="acted",
            choice="noop", shadow=True, source="kev_shadow",
        )
    )
    outcomes.append(
        DecisionOutcome(
            ts=t_ov + 15.0, root=root_id, target="light.kitchen", outcome="overridden",
            action="light.turn_on", person_state="off", choice="turn_on", shadow=False, source="engine",
        )
    )

    board = compute_scoreboard(
        outcomes, graph, cat, stages={root_id: STAGE_ASSISTED}, kev_available=True, now=t_ov + 100.0
    )
    rs = board["roots"][root_id]
    assert rs["kev_predictions"] == 17
    assert rs["kev_scored"] == 17
    assert rs["kev_agreed"] == 17
    assert rs["kev_agreement_rate"] == 1.0
    assert rs["kev_vs_local_agreed"] == 16
    assert rs["graduation"]["action"] == "promote"
    assert rs["graduation"]["recommended_stage"] == STAGE_BLENDED

    area = board["areas"]["kitchen"]
    assert area["kev_agreement_rate"] == 1.0
    assert area["graduation"]["action"] == "promote"

    # High override rate at Stage 2 triggers demotion even with zero new kev_shadow records.
    bad_outcomes = [
        DecisionOutcome(
            ts=base_ts + i * 60.0, root=root_id, target="light.kitchen",
            outcome="overridden" if i < 4 else "confirmed",
            action="light.turn_on", choice="turn_on", source="engine",
        )
        for i in range(8)
    ]
    board_bad = compute_scoreboard(
        bad_outcomes, graph, cat, stages={root_id: STAGE_BLENDED}, kev_available=True, now=base_ts + 1000.0
    )
    assert board_bad["roots"][root_id]["graduation"]["action"] == "demote"
    assert board_bad["roots"][root_id]["graduation"]["recommended_stage"] == STAGE_ASSISTED

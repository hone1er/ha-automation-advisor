"""Offline fake-clock simulator that drives the REAL Engine over recorded archive history.

Unlike ``training._replay`` (which only extracts per-sample features), this module instantiates a
real ``LiveContext``, ``Engine``, and ``RecordingActuator`` driven by a controllable fake clock, so
all guards (holds, override back-off, rate limit, already-in-state, shadow mode, blocked targets)
behave identically to production Home Assistant.

Also supports:
- Shadow-on-blocked comparison (measuring what the dynamic engine *would* do alongside existing
  automations).
- Head-to-head comparison of two DecisionGraphs (``compare_graphs``) for pre-apply replay
  verification in ``policy_llm.py`` and ``training.py``.
- Measuring ``learned_changed_outcomes`` (how often learned counts / neural System-1 changed the
  decision relative to the cold-start prior alone).
- CLI inspection against a real SQLite archive (e.g. ``mac_advisor/.storage/automation_advisor.db``).
"""

from __future__ import annotations

import argparse
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timezone, tzinfo
import heapq
import inspect
import json
import math
import time
from typing import Any

from .. import analysis as A
from ..archive import Archive
from .actuator import RecordingActuator
from .bootstrap import build_default_graph
from .context import ON_STATES, UNKNOWN_STATES, LiveContext
from .contract import (
    NOOP,
    DecisionGraph,
    DecisionRecord,
    EngineSettings,
    Observation,
    ResolvedAction,
)
from .engine import Engine, expected_state
from .models import PosteriorClassifier, model_from_dict
from .rdm import compile_graph
from .training import synthetic_sun_observations

__all__ = [
    "SimulationResult",
    "SimulationDiff",
    "simulate_graph",
    "compare_graphs",
    "infer_catalog_from_events",
]

AGREE_WINDOW_S = 180.0
MISS_WINDOW_S = 120.0
UNDO_WINDOW_S = 90.0
SIM_TICK_S = 30.0
OFF_STATES = frozenset({"off", "closed", "paused", "idle"})
_SERVICE_TARGET_STATE = {
    "turn_on": "on",
    "turn_off": "off",
    "open_cover": "open",
    "close_cover": "closed",
    "media_pause": "paused",
}


class _FakeClock:
    __slots__ = ("now",)

    def __init__(self, start: float) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


def _state_bucket(state: str | None) -> str | None:
    if state is None or state.lower() in UNKNOWN_STATES:
        return None
    if state in OFF_STATES:
        return "off"
    if state in ON_STATES:
        return "on"
    return state


def _action_target_bucket(service: str) -> str | None:
    exp = expected_state(service) or _SERVICE_TARGET_STATE.get(service.split(".", 1)[-1])
    return _state_bucket(exp) if exp else None


@dataclass(slots=True)
class TargetMetrics:
    target: str
    actions: int = 0
    shadow_actions: int = 0
    agreed_person: int = 0
    agreed_automation: int = 0
    helpful_off: int = 0
    false_actions: int = 0
    overridden: int = 0
    unclear: int = 0
    missed_person: int = 0
    person_actions: int = 0
    automation_actions: int = 0
    saved_min: float = 0.0
    learned_changed: int = 0
    evaluations_compared: int = 0

    @property
    def total_acted(self) -> int:
        return self.actions + self.shadow_actions

    @property
    def person_agreement_rate(self) -> float:
        denom = self.agreed_person + self.false_actions + self.overridden
        return self.agreed_person / denom if denom else 0.0

    @property
    def overall_good_rate(self) -> float:
        denom = self.total_acted
        return (self.agreed_person + self.agreed_automation + self.helpful_off) / denom if denom else 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "actions": self.actions,
            "shadow_actions": self.shadow_actions,
            "agreed_person": self.agreed_person,
            "agreed_automation": self.agreed_automation,
            "helpful_off": self.helpful_off,
            "false_actions": self.false_actions,
            "overridden": self.overridden,
            "unclear": self.unclear,
            "missed_person": self.missed_person,
            "person_actions": self.person_actions,
            "automation_actions": self.automation_actions,
            "saved_min": round(self.saved_min, 1),
            "learned_changed": self.learned_changed,
            "evaluations_compared": self.evaluations_compared,
            "person_agreement_rate": round(self.person_agreement_rate, 3),
            "overall_good_rate": round(self.overall_good_rate, 3),
        }


@dataclass(slots=True)
class SimulationResult:
    days: float = 0.0
    events: int = 0
    actions: int = 0
    shadow_actions: int = 0
    agreed_person: int = 0
    agreed_automation: int = 0
    helpful_off: int = 0
    false_actions: int = 0
    overridden: int = 0
    unclear: int = 0
    missed_person: int = 0
    person_actions: int = 0
    automation_actions: int = 0
    saved_min: float = 0.0
    learned_changed: int = 0
    evaluations_compared: int = 0
    p50_ms: float | None = None
    p95_ms: float | None = None
    max_ms: float | None = None
    per_target: dict[str, TargetMetrics] = field(default_factory=dict)
    examples: list[str] = field(default_factory=list)
    engine_stats: dict[str, Any] = field(default_factory=dict)

    @property
    def total_acted(self) -> int:
        return self.actions + self.shadow_actions

    @property
    def good_rate(self) -> float:
        return (
            (self.agreed_person + self.agreed_automation + self.helpful_off) / self.total_acted
            if self.total_acted
            else 0.0
        )

    @property
    def false_action_rate(self) -> float:
        return (self.false_actions + self.overridden) / self.total_acted if self.total_acted else 0.0

    @property
    def person_coverage(self) -> float:
        return (
            (self.person_actions - self.missed_person) / self.person_actions
            if self.person_actions
            else 0.0
        )

    @property
    def learned_divergence_rate(self) -> float:
        return (
            self.learned_changed / self.evaluations_compared
            if self.evaluations_compared
            else 0.0
        )

    def score(self) -> float:
        """Composite replay quality score (higher is better; penalises false/overridden actions)."""
        return (
            1.5 * self.agreed_person
            + 0.75 * self.agreed_automation
            + 1.0 * self.helpful_off
            - 2.5 * (self.false_actions + self.overridden)
            - 0.3 * self.missed_person
        )

    def summary(self) -> str:
        if self.total_acted == 0:
            return (
                f"Simulated {self.days:.1f} days ({self.events} events): "
                f"0 actions ({self.person_actions} person actions, {self.missed_person} missed)."
            )
        bits = [
            f"{self.agreed_person} matched person",
            f"{self.agreed_automation} matched automation",
            f"{self.helpful_off} helpful off ({self.saved_min / 60:.1f} h saved)",
            f"{self.false_actions + self.overridden} unwanted/overridden",
        ]
        if self.person_actions:
            bits.append(
                f"covered {self.person_actions - self.missed_person}/{self.person_actions} person actions"
            )
        if self.evaluations_compared:
            bits.append(
                f"learned changed {self.learned_changed}/{self.evaluations_compared} decisions"
            )
        return (
            f"Simulated {self.days:.1f} days: {self.total_acted} action(s) — "
            + ", ".join(bits)
            + "."
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "days": round(self.days, 2),
            "events": self.events,
            "actions": self.actions,
            "shadow_actions": self.shadow_actions,
            "agreed_person": self.agreed_person,
            "agreed_automation": self.agreed_automation,
            "helpful_off": self.helpful_off,
            "false_actions": self.false_actions,
            "overridden": self.overridden,
            "unclear": self.unclear,
            "missed_person": self.missed_person,
            "person_actions": self.person_actions,
            "automation_actions": self.automation_actions,
            "saved_min": round(self.saved_min, 1),
            "good_rate": round(self.good_rate, 3),
            "false_action_rate": round(self.false_action_rate, 3),
            "person_coverage": round(self.person_coverage, 3),
            "learned_changed": self.learned_changed,
            "evaluations_compared": self.evaluations_compared,
            "learned_divergence_rate": round(self.learned_divergence_rate, 3),
            "score": round(self.score(), 2),
            "p50_ms": self.p50_ms,
            "p95_ms": self.p95_ms,
            "max_ms": self.max_ms,
            "per_target": {k: v.as_dict() for k, v in sorted(self.per_target.items())},
            "examples": list(self.examples[:10]),
            "summary": self.summary(),
        }


@dataclass(slots=True)
class SimulationDiff:
    baseline: SimulationResult
    candidate: SimulationResult
    verdict: str  # "improved" | "neutral" | "regressed"
    delta_score: float
    delta_false_actions: int
    delta_agreed_person: int
    delta_saved_min: float
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "delta_score": round(self.delta_score, 2),
            "delta_false_actions": self.delta_false_actions,
            "delta_agreed_person": self.delta_agreed_person,
            "delta_saved_min": round(self.delta_saved_min, 1),
            "reason": self.reason,
            "baseline": self.baseline.as_dict(),
            "candidate": self.candidate.as_dict(),
        }


def _build_engine(
    ctx: LiveContext,
    actuator: RecordingActuator,
    settings: EngineSettings,
    clock: _FakeClock,
    *,
    cache: Any = None,
    on_outcome: Any = None,
) -> Engine:
    """Construct Engine with optional v2 kwargs only when supported by Engine.__init__."""
    sig = inspect.signature(Engine.__init__)
    kwargs: dict[str, Any] = {"clock": clock}
    if cache is not None and "cache" in sig.parameters:
        kwargs["cache"] = cache
    if on_outcome is not None and "on_outcome" in sig.parameters:
        kwargs["on_outcome"] = on_outcome
    return Engine(ctx, actuator, settings, **kwargs)


def _prior_models_for(graph: DecisionGraph) -> dict[str, Any]:
    """Extract cold-start prior classifier for each root so we can measure learned-vs-prior divergence."""
    priors: dict[str, Any] = {}
    for rid in graph.roots:
        dec = graph.decisions.get(rid)
        if dec is None or dec.kind != "classifier":
            continue
        m = dec.model
        if isinstance(m, dict):
            if m.get("type") == "posterior" and isinstance(m.get("prior"), dict):
                priors[rid] = model_from_dict(m["prior"])
            elif m.get("type") == "blend" and isinstance(m.get("prior"), dict):
                priors[rid] = model_from_dict(m["prior"])
    return priors


def _choice_from_probs(probs: dict[str, float], labels: list[str], min_conf: float) -> str:
    best, conf = NOOP, -1.0
    for lab in labels:
        p = probs.get(lab, 0.0)
        if p > conf:
            best, conf = lab, p
    return best if conf >= min_conf else NOOP


def simulate_graph(
    events: list[A.Event],
    graph: DecisionGraph,
    catalog: dict,
    tz: tzinfo,
    *,
    sun: dict[date, tuple[float, float]] | None = None,
    settings: EngineSettings | None = None,
    tick_s: float = SIM_TICK_S,
    agree_window_s: float = AGREE_WINDOW_S,
    miss_window_s: float = MISS_WINDOW_S,
    override_window_s: float = UNDO_WINDOW_S,
    cache: Any = None,
    on_outcome: Any = None,
) -> SimulationResult:
    """Replay ``events`` through a real ``Engine`` on a fake clock and score every decision."""
    evs = sorted(
        (
            e
            for e in (events or [])
            if isinstance(e, A.Event)
            and isinstance(e.entity_id, str)
            and isinstance(e.ts, (int, float))
            and math.isfinite(e.ts)
            and not (e.entity_id.startswith("automation.") and e.new == "triggered")
        ),
        key=lambda e: (e.ts, e.entity_id, str(e.old), str(e.new), str(e.cause)),
    )
    res = SimulationResult(events=len(evs))
    if not evs:
        return res

    t_start, t_end = float(evs[0].ts), float(evs[-1].ts)
    res.days = max(0.0, (t_end - t_start) / 86400.0)

    entities: dict[str, dict] = (catalog or {}).get("entities") or {}
    areas = {e: i["area_id"] for e, i in entities.items() if isinstance(i, dict) and i.get("area_id")}
    classes = {e: i.get("device_class") for e, i in entities.items() if isinstance(i, dict)}

    sun_obs = synthetic_sun_observations(sun, t_start, t_end, tz) if sun else []
    ev_stream = (
        (
            float(e.ts),
            0,
            i,
            Observation(
                e.entity_id,
                e.new,
                {},
                float(e.ts),
                parent_id=None if e.cause in A.MANUAL_CAUSES else f"sim:{e.cause}",
                user_id="sim" if e.cause in A.MANUAL_CAUSES else None,
                old_state=e.old,
            ),
            e.cause,
        )
        for i, e in enumerate(evs)
    )
    sun_stream = ((o.ts, 1, i, o, A.CAUSE_OTHER) for i, o in enumerate(sun_obs))
    merged: list[tuple[Observation, str]] = [
        (o, cause) for _, _, _, o, cause in heapq.merge(ev_stream, sun_stream)
    ]

    # Index future real state changes per entity for scoring engine decisions and misses.
    by_entity_ts: dict[str, list[float]] = defaultdict(list)
    by_entity_ev: dict[str, list[tuple[float, str | None, str]]] = defaultdict(list)
    seeds: list[Observation] = []
    seen_ent: set[str] = set()
    for obs, cause in merged:
        eid = obs.entity_id
        if eid not in seen_ent:
            seen_ent.add(eid)
            if obs.old_state is not None:
                seeds.append(Observation(eid, obs.old_state, {}, t_start))
        b = _state_bucket(obs.state)
        if b is not None:
            by_entity_ts[eid].append(obs.ts)
            by_entity_ev[eid].append((obs.ts, b, cause))

    clock = _FakeClock(t_start)
    ctx = LiveContext(tz, areas, classes)
    ctx.seed(seeds)
    actuator = RecordingActuator()
    eng_settings = settings or EngineSettings(enabled=True, shadow=False, log_size=5000)
    engine = _build_engine(ctx, actuator, eng_settings, clock, cache=cache, on_outcome=on_outcome)
    engine.load(graph)

    # Track roots & targets for miss accounting and learned-vs-prior comparison.
    root_targets = {
        rid: graph.decisions[rid].target
        for rid in graph.roots
        if rid in graph.decisions and graph.decisions[rid].target
    }
    governed_targets = set(root_targets.values())
    priors = _prior_models_for(graph)
    compiled = compile_graph(graph)
    recent_engine_actions: dict[str, list[tuple[float, str]]] = defaultdict(list)

    # Track real historical state of each entity so simulated unwanted turn_ons are never later
    # miscounted as "helpful_off" when the engine turns them back off, and track claimed_off_until
    # so a single real "on" interval can never be credited for helpful_off / saved_min twice!
    real_state: dict[str, str | None] = {o.entity_id: _state_bucket(o.state) for o in seeds}
    claimed_off_until: dict[str, float] = {}

    def target_m(eid: str) -> TargetMetrics:
        tm = res.per_target.get(eid)
        if tm is None:
            tm = res.per_target[eid] = TargetMetrics(target=eid)
        return tm

    def _next_real(eid: str, t: float) -> tuple[float, str | None, str] | None:
        tss = by_entity_ts.get(eid)
        if not tss:
            return None
        i = bisect_right(tss, t)
        return by_entity_ev[eid][i] if i < len(tss) else None

    def _is_area_occupied_or_soon(eid: str, t: float) -> bool | None:
        area = areas.get(eid)
        if not area:
            return None
        occ = ctx.features([f"area_occupied:{area}"], t).get(f"area_occupied:{area}")
        if occ is None:
            return None
        if occ >= 0.5:
            return True
        # Check if motion fires within 120s (meaning someone was still in the room).
        for sensor_id in ctx.entities_for(f"area_occupied:{area}"):
            nxt = _next_real(sensor_id, t)
            if nxt is not None and nxt[1] == "on" and nxt[0] - t <= 120.0:
                return True
        return False

    def _add_example(t: float, text: str) -> None:
        if len(res.examples) < 10:
            when = datetime.fromtimestamp(t, tz).strftime("%a %d %b %H:%M")
            res.examples.append(f"{when}: {text}")

    def _score_record(rec: DecisionRecord) -> None:
        if rec.status not in ("acted", "shadow") or not rec.actions:
            return
        # Compare learned/active outcome against cold-start prior if available.
        if rec.root in priors and rec.trace:
            dec = graph.decisions[rec.root]
            p_model = priors[rec.root]
            feats = ctx.features(compiled.inputs(rec.root), rec.ts)
            p_choice = _choice_from_probs(
                p_model.predict_proba(feats), [c.id for c in dec.choices], dec.min_confidence
            )
            chosen = rec.trace[0].output
            res.evaluations_compared += 1
            if rec.target:
                target_m(rec.target).evaluations_compared += 1
            if chosen != p_choice:
                res.learned_changed += 1
                if rec.target:
                    target_m(rec.target).learned_changed += 1

        for act in rec.actions:
            eid = act.entity_id
            tm = target_m(eid)
            if rec.status == "acted":
                res.actions += 1
                tm.actions += 1
            else:
                res.shadow_actions += 1
                tm.shadow_actions += 1
            desired = _action_target_bucket(act.service)
            if desired is None:
                res.unclear += 1
                tm.unclear += 1
                continue
            recent_engine_actions[eid].append((rec.ts, desired))
            nxt = _next_real(eid, rec.ts)
            if nxt is not None and nxt[1] == desired and nxt[0] - rec.ts <= agree_window_s:
                # Check if a person reversed that change straight away (undo / HA 5s context reuse).
                after = _next_real(eid, nxt[0])
                reversed_fast = (
                    after is not None
                    and after[1] != desired
                    and after[0] - nxt[0] <= override_window_s
                    and (
                        after[2] in A.MANUAL_CAUSES
                        or (after[0] - nxt[0] <= A.CONTEXT_REUSE_S)
                    )
                )
                if reversed_fast:
                    res.overridden += 1
                    tm.overridden += 1
                    _add_example(rec.ts, f"{eid} {act.service}: reversed within {after[0] - nxt[0]:.0f}s")
                elif nxt[2] in A.MANUAL_CAUSES:
                    res.agreed_person += 1
                    tm.agreed_person += 1
                else:
                    res.agreed_automation += 1
                    tm.agreed_automation += 1
                continue

            if desired == "off":
                # Only count helpful_off when the device was REALLY on in historical reality and
                # this real on-interval has not already been credited!
                if real_state.get(eid) != "on" or rec.ts < claimed_off_until.get(eid, -1.0):
                    continue
                there = _is_area_occupied_or_soon(eid, rec.ts)
                if there is None:
                    res.unclear += 1
                    tm.unclear += 1
                elif there:
                    res.false_actions += 1
                    tm.false_actions += 1
                    _add_example(rec.ts, f"{eid} {act.service}: room was occupied")
                else:
                    res.helpful_off += 1
                    tm.helpful_off += 1
                    end_ts = nxt[0] if nxt is not None else t_end
                    claimed_off_until[eid] = end_ts
                    saved = max(0.0, (end_ts - rec.ts) / 60.0)
                    res.saved_min += saved
                    tm.saved_min += saved
            else:
                res.false_actions += 1
                tm.false_actions += 1
                _add_example(rec.ts, f"{eid} {act.service}: no matching change followed")

    def _apply_simulated_acts(recs: list[DecisionRecord]) -> None:
        """Feed each non-shadow engine action's resulting state back into LiveContext with the
        actuator's own context_id, matching real HA state updates so ticks don't re-fire."""
        for rec in recs:
            if rec.status != "acted" or not rec.actions:
                continue
            for act in rec.actions:
                exp = expected_state(act.service)
                if exp is None:
                    continue
                ctx_id = actuator.ids[-1] if actuator.ids else None
                engine.on_observation(
                    Observation(
                        entity_id=act.entity_id,
                        state=exp,
                        attributes=dict(act.data),
                        ts=rec.ts,
                        context_id=ctx_id,
                        old_state=ctx.state(act.entity_id),
                    )
                )

    next_tick = t_start + tick_s
    for obs, cause in merged:
        while next_tick <= obs.ts:
            clock.now = next_tick
            tick_recs = engine.on_tick(next_tick)
            for rec in tick_recs:
                _score_record(rec)
            _apply_simulated_acts(tick_recs)
            next_tick += tick_s

        clock.now = obs.ts
        eid = obs.entity_id
        real_b = _state_bucket(obs.state)
        if real_b is not None:
            real_state[eid] = real_b
        if eid in governed_targets:
            b = _state_bucket(obs.state)
            if b is not None:
                tm = target_m(eid)
                if cause in A.MANUAL_CAUSES:
                    tm.person_actions += 1
                    res.person_actions += 1
                    # Did the engine already predict this action recently?
                    acts = recent_engine_actions.get(eid, [])
                    covered = any(
                        t >= obs.ts - miss_window_s and t <= obs.ts + 2.0 and st == b
                        for t, st in acts
                    )
                    if not covered:
                        tm.missed_person += 1
                        res.missed_person += 1
                elif cause == A.CAUSE_AUTOMATION:
                    tm.automation_actions += 1
                    res.automation_actions += 1

        obs_recs = engine.on_observation(obs)
        for rec in obs_recs:
            _score_record(rec)
        _apply_simulated_acts(obs_recs)

    stats = engine.stats()
    res.engine_stats = stats
    res.p50_ms = stats.get("p50_ms")
    res.p95_ms = stats.get("p95_ms")
    res.max_ms = stats.get("max_ms")
    return res


def compare_graphs(
    events: list[A.Event],
    baseline: DecisionGraph,
    candidate: DecisionGraph,
    catalog: dict,
    tz: tzinfo,
    *,
    sun: dict[date, tuple[float, float]] | None = None,
    settings: EngineSettings | None = None,
    candidate_cache: Any = None,
) -> SimulationDiff:
    """Replay baseline vs candidate graphs identically and determine whether candidate improved."""
    base_res = simulate_graph(events, baseline, catalog, tz, sun=sun, settings=settings)
    cand_res = simulate_graph(
        events, candidate, catalog, tz, sun=sun, settings=settings, cache=candidate_cache
    )
    d_score = cand_res.score() - base_res.score()
    d_false = (cand_res.false_actions + cand_res.overridden) - (
        base_res.false_actions + base_res.overridden
    )
    d_agreed = cand_res.agreed_person - base_res.agreed_person
    d_saved = cand_res.saved_min - base_res.saved_min

    if d_false > 0 and d_score <= 0:
        verdict = "regressed"
        reason = f"more unwanted actions (+{d_false}) and lower replay score ({d_score:+.1f})"
    elif d_score > 0.5 and d_false <= 0:
        verdict = "improved"
        reason = f"score {d_score:+.1f}, unwanted {d_false:+d}, person matches {d_agreed:+d}"
    elif d_score < -0.5:
        verdict = "regressed"
        reason = f"lower replay score ({d_score:+.1f}, unwanted {d_false:+d})"
    else:
        verdict = "neutral"
        reason = f"similar replay outcome (score {d_score:+.1f}, unwanted {d_false:+d})"

    return SimulationDiff(
        baseline=base_res,
        candidate=cand_res,
        verdict=verdict,
        delta_score=d_score,
        delta_false_actions=d_false,
        delta_agreed_person=d_agreed,
        delta_saved_min=d_saved,
        reason=reason,
    )


def infer_catalog_from_events(events: list[A.Event]) -> dict:
    """Best-effort synthetic catalog when running the CLI on a standalone SQLite archive.

    Assigns an inferred area ONLY when an explicit room keyword appears in the entity slug; entities
    without a matching room stay unassigned (``area_id=None``) instead of being lumped into one
    catch-all area that would couple unrelated motion sensors and lights.
    """
    entity_ids = sorted({e.entity_id for e in events if not e.entity_id.startswith("automation.")})
    area_keywords = ("kitchen", "basement", "living", "bedroom", "hallway", "bathroom", "office", "garage")
    areas_seen: set[str] = set()
    entities: dict[str, dict[str, Any]] = {}
    for eid in entity_ids:
        domain, _, slug = eid.partition(".")
        area_id = next((kw for kw in area_keywords if kw in slug.lower()), None)
        if area_id:
            areas_seen.add(area_id)
        dc: str | None = None
        if domain == "binary_sensor":
            if any(w in slug.lower() for w in ("motion", "occupancy", "presence")):
                dc = "motion"
            elif any(w in slug.lower() for w in ("door", "window", "contact")):
                dc = "door"
        elif domain == "sensor":
            if "illuminance" in slug.lower() or "lux" in slug.lower():
                dc = "illuminance"
            elif "temp" in slug.lower():
                dc = "temperature"
            elif "humid" in slug.lower():
                dc = "humidity"
        entities[eid] = {
            "name": slug.replace("_", " ").title(),
            "area_id": area_id,
            "area": area_id.title() if area_id else None,
            "device_class": dc,
        }
    return {
        "areas": [{"id": a, "name": a.title()} for a in sorted(areas_seen)],
        "devices": [],
        "entities": entities,
    }


def _approx_sun_table(events: list[A.Event], tz: tzinfo) -> dict[date, tuple[float, float]]:
    days = {datetime.fromtimestamp(e.ts, tz).date() for e in events}
    out: dict[date, tuple[float, float]] = {}
    for d in days:
        rise = datetime(d.year, d.month, d.day, 7, 0, tzinfo=tz).timestamp()
        sset = datetime(d.year, d.month, d.day, 17, 30, tzinfo=tz).timestamp()
        out[d] = (rise, sset)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Simulate a realtime DecisionGraph over an archive DB.")
    parser.add_argument("--db", required=True, help="Path to automation_advisor.db")
    parser.add_argument("--catalog", default=None, help="Path to a real HA catalog JSON (areas + entities)")
    parser.add_argument("--shadow", action="store_true", help="Run engine in shadow mode")
    parser.add_argument("--vacancy-min", type=float, default=10.0, help="Bootstrap vacancy timeout (min)")
    parser.add_argument("--json", action="store_true", help="Print full JSON report")
    args = parser.parse_args(argv)

    archive = Archive(args.db)
    archive.open()
    try:
        events = archive.since(0.0)
    finally:
        archive.close()
    tz = datetime.now().astimezone().tzinfo or timezone.utc
    if args.catalog:
        with open(args.catalog, encoding="utf-8") as fh:
            catalog = json.load(fh)
    else:
        catalog = infer_catalog_from_events(events)
    graph, notes = build_default_graph(catalog, vacancy_off_min=args.vacancy_min)
    sun = _approx_sun_table(events, tz)
    res = simulate_graph(
        events,
        graph,
        catalog,
        tz,
        sun=sun,
        settings=EngineSettings(enabled=True, shadow=args.shadow, log_size=5000),
    )
    if args.json:
        print(json.dumps({"notes": notes, "result": res.as_dict()}, indent=2))
    else:
        print(res.summary())
        print(f"Latency: p50={res.p50_ms}ms p95={res.p95_ms}ms max={res.max_ms}ms")
        for tid, tm in sorted(res.per_target.items()):
            print(
                f"  {tid}: acted={tm.total_acted} person_ok={tm.agreed_person} "
                f"auto_ok={tm.agreed_automation} helpful_off={tm.helpful_off} "
                f"false={tm.false_actions} over={tm.overridden} "
                f"missed_person={tm.missed_person}/{tm.person_actions}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

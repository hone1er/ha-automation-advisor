"""Speculative Decision Cache + 3-Stage Graduation for System-1 AI Control.

Design invariants:
1. **Sub-5ms sync hot path**: ``Engine`` calls ``cache.lookup(root, features)`` synchronously in
   O(1). No network I/O ever touches the hot path.
2. **Quantised keys match what Kev sees**: A cache entry is keyed by the exact quantised scenario
   Kev answered (``scenario`` + ``hour_bucket`` + ``dark`` + ``home_mode`` + ``active_intent``).
   Timer-driven decisions (vacancy turn-off countdowns) are NOT cached — they return ``None`` so
   the local adaptive-vacancy engine handles them cleanly.
3. **3-Stage Graduation Path to Full AI Control** (per root or per area):
   - Stage 1 (``assisted``): Kev runs in shadow only (recorded for agreement metrics); ``lookup``
     returns ``None`` so the local online posterior decides.
   - Stage 2 (``blended``): Kev probabilities are calibrated online with the root's
     ``PosteriorClassifier`` (light prior + online override/miss counts).
   - Stage 3 (``full_ai``): ``prior_weight = 0.0``. Hand-written decision rules are completely
     detached; Kev + online override calibration drives 100% of decisions under hard safety rails.
     When Kev is offline, ``offline_policy`` explicitly selects ``"local_posterior"`` (default)
     or ``"abstain"``.
4. **No-Flicker Async Re-Confirm**: Re-confirming after a cached action NEVER reverses an on/off
   or open/close within ``no_flicker_s`` (default 30 s). It may adjust continuous attributes
   (brightness/position/percentage), cancel a still-pending action, or emit a feedback outcome.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
import math
import time
from typing import Any

from .contract import (
    HOME_MODES,
    NOOP,
    DecisionGraph,
    DecisionOutcome,
    Features,
    Outcome,
    OutcomeSink,
    ResolvedAction,
    Step,
    System1Answer,
    System1Provider,
)
from .models import PosteriorClassifier, model_from_dict
from .providers.kev import (
    DEFAULT_BRIGHTNESS_LEVELS,
    QuestionBinding,
    build_house_state,
    build_speculative_questions,
    score_to_value,
)

__all__ = [
    "STAGE_ASSISTED",
    "STAGE_BLENDED",
    "STAGE_FULL_AI",
    "GraduationStatus",
    "ReconfirmDecision",
    "SpeculativeCache",
    "compute_scoreboard",
    "evaluate_graduation",
]

STAGE_ASSISTED = 1  # Prior pseudo-counts + online posterior; Kev shadow-scored
STAGE_BLENDED = 2   # Kev + online posterior calibration (shrinking prior)
STAGE_FULL_AI = 3   # prior_weight = 0; Kev + online calibration under hard safety rails only

DEFAULT_TTL_S = 600.0
DEFAULT_NO_FLICKER_S = 30.0
DEFAULT_KEV_STRENGTH = 6.0
STAGE2_MAX_PRIOR_STRENGTH = 1.0
STAGE2_NOOP_MIN_CONF = 0.50
_BINARY_SERVICES = frozenset({
    "light.turn_on", "light.turn_off",
    "switch.turn_on", "switch.turn_off",
    "fan.turn_on", "fan.turn_off",
    "cover.open_cover", "cover.close_cover",
    "input_boolean.turn_on", "input_boolean.turn_off",
})


def _hour_bucket(features: Features) -> int:
    h = features.get("time.hour")
    if h is None:
        return -1
    hr = int(h) % 24
    if hr < 5:
        return 0
    if hr < 9:
        return 1
    if hr < 12:
        return 2
    if hr < 17:
        return 3
    if hr < 21:
        return 4
    return 5


def _home_mode(features: Features) -> str:
    for m in HOME_MODES:
        if features.get(f"mode.{m}", 0.0) >= 0.5:
            return m
    return "auto"


def _active_intents_key(features: Features) -> tuple[str, ...]:
    return tuple(sorted(k for k, v in features.items() if k.startswith("intent:") and v >= 0.5))


@dataclass(slots=True)
class _CacheEntry:
    ts: float
    ttl_s: float
    scenario: str
    probs: dict[str, float]
    brightness_pct: int | None
    context_sig: tuple
    confidence: float
    provider: str


@dataclass(frozen=True, slots=True)
class ReconfirmDecision:
    """Result of an async no-flicker re-confirmation after a speculative action."""

    agreed: bool
    allow_adjustment: bool
    adjustment: ResolvedAction | None = None
    blocked_flicker: bool = False
    reason: str = ""


@dataclass(frozen=True, slots=True)
class GraduationStatus:
    """Per-room / per-root readiness for Stage 1 -> 2 -> 3 graduation (or demotion)."""

    current_stage: int
    recommended_stage: int
    action: str  # "stay" | "promote" | "demote"
    agreement_rate: float
    override_rate: float
    observations: int
    reason: str


def evaluate_graduation(
    current_stage: int,
    *,
    observations: int,
    agreement_rate: float,
    override_rate: float,
    kev_available: bool = True,
    min_obs_stage2: int = 15,
    min_obs_stage3: int = 40,
) -> GraduationStatus:
    """Determine whether a root/room should stay, promote toward Full AI, or auto-demote."""
    # Auto-demote immediately if override rate spikes with enough samples.
    if current_stage > STAGE_ASSISTED and observations >= 6 and override_rate >= 0.25:
        return GraduationStatus(
            current_stage=current_stage,
            recommended_stage=max(STAGE_ASSISTED, current_stage - 1),
            action="demote",
            agreement_rate=round(agreement_rate, 3),
            override_rate=round(override_rate, 3),
            observations=observations,
            reason=f"override rate {override_rate:.0%} >= 25% across {observations} outcomes",
        )
    if current_stage == STAGE_ASSISTED:
        if kev_available and observations >= min_obs_stage2 and agreement_rate >= 0.80 and override_rate <= 0.10:
            return GraduationStatus(
                current_stage=current_stage,
                recommended_stage=STAGE_BLENDED,
                action="promote",
                agreement_rate=round(agreement_rate, 3),
                override_rate=round(override_rate, 3),
                observations=observations,
                reason=f"agreement {agreement_rate:.0%}, overrides {override_rate:.0%} ({observations} obs)",
            )
    elif current_stage == STAGE_BLENDED:
        if kev_available and observations >= min_obs_stage3 and agreement_rate >= 0.88 and override_rate <= 0.05:
            return GraduationStatus(
                current_stage=current_stage,
                recommended_stage=STAGE_FULL_AI,
                action="promote",
                agreement_rate=round(agreement_rate, 3),
                override_rate=round(override_rate, 3),
                observations=observations,
                reason=f"high agreement {agreement_rate:.0%}, low overrides {override_rate:.0%} ({observations} obs)",
            )
    return GraduationStatus(
        current_stage=current_stage,
        recommended_stage=current_stage,
        action="stay",
        agreement_rate=round(agreement_rate, 3),
        override_rate=round(override_rate, 3),
        observations=observations,
        reason="thresholds not yet met for stage change",
    )


_ON_LIKE = frozenset({"on", "open", "opening", "playing", "unlocked", "home", "detected"})
_OFF_LIKE = frozenset({"off", "closed", "closing", "paused", "idle", "locked", "not_home"})
_SERVICE_TO_STATE_CLASS = {
    "turn_on": "on",
    "open_cover": "on",
    "turn_off": "off",
    "close_cover": "off",
    "media_pause": "off",
}


def _choice_for_person_state(dec: Any, person_state: str | None) -> str | None:
    if not person_state or dec is None:
        return None
    st = str(person_state).lower()
    want = "on" if st in _ON_LIKE else ("off" if st in _OFF_LIKE else None)
    if want is None:
        return None
    for c in getattr(dec, "choices", ()) or ():
        act = getattr(c, "action", None)
        if act is None:
            continue
        svc = str(act.service).split(".", 1)[-1]
        if _SERVICE_TO_STATE_CLASS.get(svc) == want:
            return c.id
    return None


def _noop_choice_id(dec: Any) -> str:
    for c in getattr(dec, "choices", ()) or ():
        if getattr(c, "action", None) is None and getattr(c, "call", None) is None:
            return c.id
    return NOOP


def compute_scoreboard(
    outcomes: Sequence[DecisionOutcome],
    graph: DecisionGraph,
    catalog: dict[str, Any],
    *,
    stages: dict[str, int] | None = None,
    kev_available: bool = True,
    window_s: float = 14 * 86400.0,
    now: float | None = None,
    match_window_s: float = 180.0,
) -> dict[str, Any]:
    """Compute per-root & per-area Kev shadow agreement, override rates, and graduation readiness.

    Pairs persisted ``source="kev_shadow"`` predictions against nearby ground-truth outcomes
    (``confirmed``, ``overridden``, ``missed``, ``reon``) and local/shadow ``acted`` outcomes.
    """
    now_ts = time.time() if now is None else float(now)
    cutoff = now_ts - float(window_s)
    stage_map = {k: int(v) for k, v in (stages or {}).items()}
    entities = (catalog or {}).get("entities") or {}
    area_names = {
        a["id"]: a.get("name") or a["id"]
        for a in ((catalog or {}).get("areas") or [])
        if isinstance(a, dict) and a.get("id")
    }

    by_target_root: dict[str, str] = {}
    for rid in graph.roots:
        dec = graph.decisions.get(rid)
        if dec and dec.target:
            by_target_root[dec.target] = rid

    kev_by_root: dict[str, list[DecisionOutcome]] = {rid: [] for rid in graph.roots}
    truth_by_root: dict[str, list[DecisionOutcome]] = {rid: [] for rid in graph.roots}
    local_acted_by_root: dict[str, list[DecisionOutcome]] = {rid: [] for rid in graph.roots}

    for oc in outcomes or ():
        if oc.ts < cutoff or oc.ts > now_ts + 60.0:
            continue
        rid = oc.root if (oc.root and oc.root in graph.decisions) else by_target_root.get(oc.target)
        if not rid or rid not in kev_by_root:
            continue
        if oc.source == "kev_shadow":
            kev_by_root[rid].append(oc)
        elif oc.outcome in ("confirmed", "overridden", "missed", "reon"):
            truth_by_root[rid].append(oc)
        elif oc.outcome == "acted":
            local_acted_by_root[rid].append(oc)

    root_scores: dict[str, dict[str, Any]] = {}
    area_buckets: dict[str, list[dict[str, Any]]] = {}

    for rid in graph.roots:
        dec = graph.decisions.get(rid)
        if dec is None:
            continue
        target = dec.target or ""
        area_id = (entities.get(target) or {}).get("area_id") if isinstance(entities.get(target), dict) else None
        stage = stage_map.get(rid, STAGE_ASSISTED)
        noop_id = _noop_choice_id(dec)

        truths = sorted(truth_by_root[rid], key=lambda o: o.ts)
        locals_acted = sorted(local_acted_by_root[rid], key=lambda o: o.ts)
        kevs = sorted(kev_by_root[rid], key=lambda o: o.ts)

        n_conf = sum(1 for o in truths if o.outcome == "confirmed")
        n_ov = sum(1 for o in truths if o.outcome == "overridden")
        n_miss = sum(1 for o in truths if o.outcome == "missed")
        n_reon = sum(1 for o in truths if o.outcome == "reon")
        live_denom = n_conf + n_ov + n_reon
        override_rate = (n_ov + n_reon) / live_denom if live_denom else 0.0

        kev_agreed = 0
        kev_disagreed = 0
        kev_vs_local_agreed = 0
        kev_vs_local_total = 0

        for k in kevs:
            k_choice = k.choice
            if not k_choice:
                continue
            # Match nearest ground-truth outcome within match_window_s (confirmed/overridden/missed/reon).
            best_truth = None
            best_dt = match_window_s + 1.0
            for t_oc in truths:
                dt = t_oc.ts - k.ts
                if -30.0 <= dt <= match_window_s and abs(dt) < best_dt:
                    best_truth, best_dt = t_oc, abs(dt)
            if best_truth is not None:
                if best_truth.outcome == "confirmed":
                    desired = best_truth.choice
                    if desired:
                        if k_choice == desired:
                            kev_agreed += 1
                        else:
                            kev_disagreed += 1
                elif best_truth.outcome == "overridden":
                    # User undid the acted choice; agreeing means Kev did NOT recommend the undone choice.
                    undone = best_truth.choice
                    if undone:
                        if k_choice != undone:
                            kev_agreed += 1
                        else:
                            kev_disagreed += 1
                    elif k_choice == noop_id:
                        kev_agreed += 1
                    else:
                        kev_disagreed += 1
                elif best_truth.outcome in ("missed", "reon"):
                    desired = _choice_for_person_state(dec, best_truth.person_state) or best_truth.choice
                    if desired:
                        if k_choice == desired:
                            kev_agreed += 1
                        else:
                            kev_disagreed += 1

            # Also compare against nearby local/shadow-on-blocked acted records.
            best_loc = None
            best_loc_dt = 30.0
            for l_oc in locals_acted:
                dt = abs(l_oc.ts - k.ts)
                if dt <= best_loc_dt and l_oc.choice:
                    best_loc, best_loc_dt = l_oc, dt
            if best_loc is not None:
                kev_vs_local_total += 1
                if k_choice == best_loc.choice:
                    kev_vs_local_agreed += 1

        kev_scored = kev_agreed + kev_disagreed
        kev_agree_rate = (kev_agreed / kev_scored) if kev_scored else None
        kev_vs_local_rate = (kev_vs_local_agreed / kev_vs_local_total) if kev_vs_local_total else None

        # Choose safe inputs for evaluate_graduation:
        # - Demotions always trigger on live override rate regardless of Kev count.
        # - Stage 1 -> 2 promotion requires real scored Kev observations (or live confirmed + kev_vs_local).
        if stage > STAGE_ASSISTED and live_denom >= 6 and override_rate >= 0.25:
            grad_obs = live_denom
            grad_agree = kev_agree_rate if kev_agree_rate is not None else (n_conf / live_denom)
        elif kev_scored > 0:
            grad_obs = kev_scored
            grad_agree = kev_agree_rate or 0.0
        elif stage == STAGE_ASSISTED and kev_vs_local_total > 0 and n_conf > 0:
            grad_obs = min(kev_vs_local_total, n_conf)
            grad_agree = kev_vs_local_rate or 0.0
        else:
            grad_obs = 0 if stage == STAGE_ASSISTED else live_denom
            grad_agree = (n_conf / live_denom) if live_denom else 0.0

        grad = evaluate_graduation(
            stage,
            observations=grad_obs,
            agreement_rate=grad_agree,
            override_rate=override_rate,
            kev_available=kev_available,
        )

        entry = {
            "root": rid,
            "target": target,
            "area_id": area_id,
            "stage": stage,
            "confirmed": n_conf,
            "overridden": n_ov,
            "missed": n_miss,
            "reon": n_reon,
            "observations": n_conf + n_ov + n_miss + n_reon,
            "override_rate": round(override_rate, 3),
            "kev_predictions": len(kevs),
            "kev_scored": kev_scored,
            "kev_agreed": kev_agreed,
            "kev_disagreed": kev_disagreed,
            "kev_agreement_rate": round(kev_agree_rate, 3) if kev_agree_rate is not None else None,
            "kev_vs_local_agreed": kev_vs_local_agreed,
            "kev_vs_local_total": kev_vs_local_total,
            "kev_vs_local_rate": round(kev_vs_local_rate, 3) if kev_vs_local_rate is not None else None,
            "graduation": asdict(grad),
        }
        root_scores[rid] = entry
        if area_id:
            area_buckets.setdefault(area_id, []).append(entry)

    area_scores: dict[str, dict[str, Any]] = {}
    for aid, items in sorted(area_buckets.items()):
        n_conf = sum(i["confirmed"] for i in items)
        n_ov = sum(i["overridden"] for i in items)
        n_miss = sum(i["missed"] for i in items)
        n_reon = sum(i["reon"] for i in items)
        live_denom = n_conf + n_ov + n_reon
        ov_rate = (n_ov + n_reon) / live_denom if live_denom else 0.0
        k_pred = sum(i["kev_predictions"] for i in items)
        k_ag = sum(i["kev_agreed"] for i in items)
        k_dis = sum(i["kev_disagreed"] for i in items)
        k_scored = k_ag + k_dis
        k_rate = (k_ag / k_scored) if k_scored else None
        kl_ag = sum(i["kev_vs_local_agreed"] for i in items)
        kl_tot = sum(i["kev_vs_local_total"] for i in items)
        kl_rate = (kl_ag / kl_tot) if kl_tot else None

        # Area graduation: surface demotion first if any root should demote, else evaluate min stage.
        demote = next((i for i in items if i["graduation"]["action"] == "demote"), None)
        if demote is not None:
            area_grad = dict(demote["graduation"])
        else:
            min_stage = min(i["stage"] for i in items)
            a_obs = k_scored if k_scored > 0 else (min(kl_tot, n_conf) if min_stage == STAGE_ASSISTED else live_denom)
            a_agree = k_rate if k_rate is not None else (kl_rate if kl_rate is not None else (n_conf / live_denom if live_denom else 0.0))
            area_grad = asdict(
                evaluate_graduation(
                    min_stage,
                    observations=a_obs,
                    agreement_rate=a_agree,
                    override_rate=ov_rate,
                    kev_available=kev_available,
                )
            )
        area_scores[aid] = {
            "area_id": aid,
            "name": area_names.get(aid, aid),
            "roots": [i["root"] for i in items],
            "confirmed": n_conf,
            "overridden": n_ov,
            "missed": n_miss,
            "reon": n_reon,
            "observations": n_conf + n_ov + n_miss + n_reon,
            "override_rate": round(ov_rate, 3),
            "kev_predictions": k_pred,
            "kev_scored": k_scored,
            "kev_agreed": k_ag,
            "kev_disagreed": k_dis,
            "kev_agreement_rate": round(k_rate, 3) if k_rate is not None else None,
            "kev_vs_local_agreed": kl_ag,
            "kev_vs_local_total": kl_tot,
            "kev_vs_local_rate": round(kl_rate, 3) if kl_rate is not None else None,
            "graduation": area_grad,
        }

    return {"ts": now_ts, "window_s": window_s, "roots": root_scores, "areas": area_scores}


class SpeculativeCache:
    """Implements ``contract.DecisionCache`` backed by an async ``System1Provider`` (e.g. Kev)."""

    def __init__(
        self,
        provider: System1Provider,
        graph: DecisionGraph,
        catalog: dict[str, Any],
        *,
        ttl_s: float = DEFAULT_TTL_S,
        no_flicker_s: float = DEFAULT_NO_FLICKER_S,
        kev_strength: float = DEFAULT_KEV_STRENGTH,
        default_stage: int = STAGE_ASSISTED,
        stages: dict[str, int] | None = None,
        offline_policy: str = "local_posterior",  # "local_posterior" | "abstain"
        on_outcome: OutcomeSink | None = None,
        clock: Callable[[], float] = time.time,
        shadow_emit_cooldown_s: float = 30.0,
    ) -> None:
        if offline_policy not in ("local_posterior", "abstain"):
            raise ValueError(f"offline_policy must be 'local_posterior' or 'abstain', got {offline_policy!r}")
        self.provider = provider
        self.graph = graph
        self.catalog = catalog
        self.ttl_s = float(ttl_s)
        self.no_flicker_s = float(no_flicker_s)
        self.kev_strength = float(kev_strength)
        self.default_stage = int(default_stage)
        self.stages: dict[str, int] = dict(stages or {})
        self.offline_policy = offline_policy
        self.on_outcome = on_outcome
        self._clock = clock
        self.shadow_emit_cooldown_s = float(shadow_emit_cooldown_s)

        self._entries: dict[tuple[str, str], _CacheEntry] = {}  # (root, scenario) -> entry
        self._last_state_sig: tuple | None = None
        self._last_binary_act: dict[str, tuple[float, str]] = {}  # target -> (ts, service)
        self._last_shadow_emit: dict[str, tuple[float, str]] = {}  # root -> (ts, choice)
        self._posteriors: dict[str, PosteriorClassifier] = {}
        self._refresh_count = 0
        self._hits = 0
        self._misses = 0
        self._shadow_predictions: list[dict[str, Any]] = []
        self._index_posteriors()

    def _index_posteriors(self) -> None:
        self._posteriors.clear()
        for rid, dec in self.graph.decisions.items():
            if dec.kind == "classifier" and isinstance(dec.model, dict) and dec.model.get("type") == "posterior":
                m = model_from_dict(dec.model)
                if isinstance(m, PosteriorClassifier):
                    self._posteriors[rid] = m

    def set_graph(self, graph: DecisionGraph, catalog: dict[str, Any] | None = None) -> None:
        self.graph = graph
        if catalog is not None:
            self.catalog = catalog
        self._index_posteriors()
        self._entries.clear()
        self._last_state_sig = None

    def stage_for(self, root: str) -> int:
        return self.stages.get(root, self.default_stage)

    def set_stage(self, root: str, stage: int) -> None:
        if stage not in (STAGE_ASSISTED, STAGE_BLENDED, STAGE_FULL_AI):
            raise ValueError(f"stage must be 1, 2 or 3, got {stage!r}")
        self.stages[root] = stage
        # When migrating a root to Stage 3 (Full AI), detach rule prior weight on its posterior.
        post = self._posteriors.get(root)
        if post is not None and stage == STAGE_FULL_AI:
            post.prior_strength = 0.0

    # ------------------------------------------------------------------ quantised signatures

    def _context_sig(self, root: str, features: Features) -> tuple:
        dec = self.graph.decisions.get(root)
        target = dec.target if dec else None
        area = (self.catalog.get("entities") or {}).get(target or "", {}).get("area_id") or ""
        dark = features.get(f"area_dark:{area}")
        dark_b = -1 if dark is None else (1 if dark >= 0.5 else 0)
        return (
            _hour_bucket(features),
            dark_b,
            _home_mode(features),
            _active_intents_key(features),
        )

    def _scenario_for(self, root: str, features: Features) -> str | None:
        """Map live root features to the hypothetical scenario Kev answered, or None (local-only)."""
        dec = self.graph.decisions.get(root)
        if dec is None or not dec.target:
            return None
        target = dec.target
        domain = target.split(".", 1)[0]
        area = (self.catalog.get("entities") or {}).get(target, {}).get("area_id") or ""
        if domain == "light":
            occ = features.get(f"area_occupied:{area}")
            on_v = features.get(f"on:{target}")
            # Vacancy turn-offs stay local (timer-based). Speculative cache covers motion/entry
            # turn-on only when the light is KNOWN to be off (never fire on unknown/unavailable state).
            if occ is not None and occ >= 0.5 and on_v is not None and on_v < 0.5:
                return "occ=1,on=0"
            return None
        return "current"

    def _house_sig(self, features: Features, room_modes: dict[str, str] | None = None) -> tuple:
        area_ids = sorted(
            {a["id"] for a in (self.catalog.get("areas") or [])}
            | {
                info["area_id"]
                for info in (self.catalog.get("entities") or {}).values()
                if isinstance(info, dict) and info.get("area_id")
            }
        )
        area_bits = tuple(
            (
                aid,
                1 if features.get(f"area_dark:{aid}", 0.0) >= 0.5 else 0,
                round(features.get(f"area_temp:{aid}", 0.0)),
                round(features.get(f"area_humidity_rise:{aid}", 0.0) / 5.0),
                1 if features.get(f"area_media:{aid}", 0.0) >= 0.5 else 0,
                (room_modes or {}).get(aid, "auto"),
            )
            for aid in area_ids
        )
        return (
            _hour_bucket(features),
            1 if features.get("time.is_weekend", 0.0) >= 0.5 else 0,
            _home_mode(features),
            1 if features.get("home.anyone_home", 1.0) >= 0.5 else 0,
            1 if features.get("home.away_s", 0.0) >= 1800.0 else 0,
            _active_intents_key(features),
            area_bits,
        )

    # ------------------------------------------------------------------ slow-path refresh

    async def async_refresh(
        self,
        features: Features,
        *,
        room_modes: dict[str, str] | None = None,
        force: bool = False,
        roots: list[str] | None = None,
    ) -> int:
        """Debounced, batched refresh: send ONE whole-house state + all speculative questions."""
        if not self.provider.available:
            return 0
        hsig = self._house_sig(features, room_modes)
        if not force and hsig == self._last_state_sig and self._entries:
            return 0
        active_intents = [k.split(":", 1)[1] for k in _active_intents_key(features)]
        state = build_house_state(
            features, self.catalog, active_intents=active_intents, room_modes=room_modes
        )
        questions, bindings = build_speculative_questions(self.graph, self.catalog, roots=roots)
        if not questions:
            return 0
        answers = await self.provider.ask(state, questions)
        now = self._clock()

        # Gather brightness answers per (root, scenario) first.
        brightness_by_key: dict[tuple[str, str], int] = {}
        for qid, ans in answers.items():
            b = bindings.get(qid)
            if b is not None and b.role == "brightness":
                brightness_by_key[(b.root, b.scenario)] = int(
                    round(score_to_value(ans, DEFAULT_BRIGHTNESS_LEVELS))
                )

        stored = 0
        for qid, ans in answers.items():
            b = bindings.get(qid)
            if b is None or b.role != "action" or not ans.probs:
                continue
            csig = self._context_sig(b.root, features)
            conf = ans.confidence if ans.confidence is not None else max(ans.probs.values())
            self._entries[(b.root, b.scenario)] = _CacheEntry(
                ts=now,
                ttl_s=self.ttl_s,
                scenario=b.scenario,
                probs=dict(ans.probs),
                brightness_pct=brightness_by_key.get((b.root, b.scenario)),
                context_sig=csig,
                confidence=float(conf),
                provider=self.provider.name,
            )
            stored += 1

        self._last_state_sig = hsig
        self._refresh_count += 1
        return stored

    # ------------------------------------------------------------------ hot-path lookup (sync O(1))

    def lookup(self, root: str, features: Features) -> Outcome | None:
        """Sync O(1) lookup implementing ``contract.DecisionCache``.

        Returns ``Outcome`` when Kev should drive this decision (Stage 2 or Stage 3), or ``None``
        to let ``Engine`` evaluate the local RDM graph.
        """
        dec = self.graph.decisions.get(root)
        if dec is None or dec.kind != "classifier":
            return None
        scenario = self._scenario_for(root, features)
        if scenario is None:
            return None

        stage = self.stage_for(root)
        now = self._clock()
        entry = self._entries.get((root, scenario))
        valid = (
            entry is not None
            and (now - entry.ts) <= entry.ttl_s
            and entry.context_sig == self._context_sig(root, features)
        )

        if not valid:
            self._misses += 1
            if stage == STAGE_FULL_AI and self.offline_policy == "abstain":
                return Outcome(
                    root=root,
                    abstained=True,
                    reason="kev_offline_abstain",
                    trace=[Step(root, 0, None, None, None)],
                )
            return None

        assert entry is not None
        self._hits += 1

        # Stage 1 (Assisted): shadow-record Kev's answer for graduation scoring, let local decide.
        if stage == STAGE_ASSISTED:
            top = max(entry.probs, key=entry.probs.__getitem__)
            top_spec = next((c.action for c in dec.choices if c.id == top), None)
            self._record_shadow_prediction(
                now=now,
                root=root,
                target=dec.target,
                choice=top,
                confidence=entry.probs[top],
                provider=entry.provider,
                action=top_spec.service if top_spec is not None else None,
                features=features,
                probs=entry.probs,
            )
            return None

        # Stage 2 (Blended) or Stage 3 (Full AI): calibrate Kev probs with online posterior counts.
        probs = dict(entry.probs)
        post = self._posteriors.get(root)
        if post is not None:
            saved = post.prior_strength
            if stage == STAGE_FULL_AI:
                # Guarantee zero prior rule weight in Stage 3.
                post.prior_strength = 0.0
            else:
                # Stage 2: Kev is the semantic prior; keep only a light rule anchor so Kev can
                # veto bogus cold-start rules (e.g. smart plugs exposed as lights).
                post.prior_strength = min(saved, STAGE2_MAX_PRIOR_STRENGTH)
            probs = post.calibrate(features, probs, external_strength=self.kev_strength)
            post.prior_strength = saved

        best_choice = None
        best_conf = -1.0
        for c in dec.choices:
            p = probs.get(c.id, 0.0)
            if p > best_conf:
                best_choice, best_conf = c, p

        step = Step(
            decision_id=f"{entry.provider}:{root}",
            depth=0,
            output=best_choice.id if best_choice else None,
            confidence=round(best_conf, 3) if best_choice else None,
            probs={k: round(v, 3) for k, v in probs.items()},
        )
        # Respect a clear Kev noop majority at Stage 2/3 instead of falling back to a rule prior
        # that would force an unwanted turn_on.
        if best_choice is not None and best_choice.action is None and best_conf >= STAGE2_NOOP_MIN_CONF:
            return Outcome(root=root, trace=[step], reason="noop")
        if best_choice is None or best_conf < dec.min_confidence:
            if stage == STAGE_FULL_AI and self.offline_policy == "abstain":
                return Outcome(root=root, trace=[step], abstained=True, reason="low_confidence")
            if best_choice is not None:
                self._record_shadow_prediction(
                    now=now,
                    root=root,
                    target=dec.target,
                    choice=best_choice.id,
                    confidence=best_conf,
                    provider=entry.provider,
                    action=best_choice.action.service if best_choice.action is not None else None,
                    features=features,
                    probs=probs,
                    low_confidence=True,
                )
            return None
        if best_choice.action is None:
            return Outcome(root=root, trace=[step], reason="noop")

        data = dict(best_choice.action.data)
        trace = [step]
        if (
            entry.brightness_pct is not None
            and best_choice.action.service == "light.turn_on"
            and "brightness_pct" in best_choice.action.data_from
        ):
            data["brightness_pct"] = entry.brightness_pct
            trace.append(Step(f"{entry.provider}:brightness:{dec.target}", 1, entry.brightness_pct))

        act = ResolvedAction(best_choice.action.service, best_choice.action.entity_id, data)
        if act.service in _BINARY_SERVICES:
            self._last_binary_act[act.entity_id] = (now, act.service)
        return Outcome(root=root, actions=[act], trace=trace, reason=f"cache:{entry.provider}")

    # ------------------------------------------------------------------ no-flicker async re-confirm

    async def async_reconfirm(
        self,
        root: str,
        executed: ResolvedAction,
        live_features: Features,
        *,
        room_modes: dict[str, str] | None = None,
    ) -> ReconfirmDecision:
        """Re-confirm a speculative action against real live state WITHOUT causing flicker.

        Invariant: never reverses a binary on/off or open/close within ``no_flicker_s``; instead
        logs a disagreement outcome for online learning. Continuous adjustments (brightness/position)
        are allowed.
        """
        if not self.provider.available:
            return ReconfirmDecision(agreed=True, allow_adjustment=False, reason="provider_offline")
        dec = self.graph.decisions.get(root)
        if dec is None:
            return ReconfirmDecision(agreed=True, allow_adjustment=False, reason="unknown_root")

        active_intents = [k.split(":", 1)[1] for k in _active_intents_key(live_features)]
        state = build_house_state(
            live_features, self.catalog, active_intents=active_intents, room_modes=room_modes
        )
        questions, bindings = build_speculative_questions(self.graph, self.catalog, roots=[root])
        if not questions:
            return ReconfirmDecision(agreed=True, allow_adjustment=False, reason="no_questions")

        answers = await self.provider.ask(state, questions)
        action_ans = next(
            (answers[qid] for qid, b in bindings.items() if b.role == "action" and qid in answers),
            None,
        )
        bright_ans = next(
            (answers[qid] for qid, b in bindings.items() if b.role == "brightness" and qid in answers),
            None,
        )
        if action_ans is None or not action_ans.probs:
            return ReconfirmDecision(agreed=True, allow_adjustment=False, reason="no_answer")

        best_id = max(action_ans.probs, key=action_ans.probs.__getitem__)
        chosen_spec = next((c.action for c in dec.choices if c.id == best_id), None)

        # Case 1: Re-confirm agrees on the service — check if brightness can be refined smoothly.
        if chosen_spec is not None and chosen_spec.service == executed.service:
            if (
                bright_ans is not None
                and executed.service == "light.turn_on"
                and "brightness_pct" in executed.data
            ):
                new_b = int(round(score_to_value(bright_ans, DEFAULT_BRIGHTNESS_LEVELS)))
                if abs(new_b - int(executed.data["brightness_pct"])) >= 10:
                    adj = ResolvedAction(
                        executed.service,
                        executed.entity_id,
                        {**executed.data, "brightness_pct": new_b},
                    )
                    return ReconfirmDecision(
                        agreed=True,
                        allow_adjustment=True,
                        adjustment=adj,
                        reason=f"refined brightness {executed.data['brightness_pct']} -> {new_b}",
                    )
            return ReconfirmDecision(agreed=True, allow_adjustment=False, reason="confirmed")

        # Case 2: Re-confirm disagrees with a binary action — enforce no-flicker invariant!
        now = self._clock()
        last = self._last_binary_act.get(executed.entity_id)
        within_window = last is not None and (now - last[0]) < self.no_flicker_s
        if self.on_outcome is not None:
            self.on_outcome(
                DecisionOutcome(
                    ts=now,
                    root=root,
                    target=executed.entity_id,
                    outcome="overridden",
                    action=executed.service,
                    features=dict(live_features),
                    choice=best_id,
                    weight=0.5,
                    source="engine",
                    metadata={"reconfirm_disagreed": True, "reconfirm_choice": best_id},
                )
            )
        if executed.service in _BINARY_SERVICES and within_window:
            return ReconfirmDecision(
                agreed=False,
                allow_adjustment=False,
                blocked_flicker=True,
                reason=f"disagreed ({best_id}) within {self.no_flicker_s:.0f}s no-flicker window; logged only",
            )
        return ReconfirmDecision(
            agreed=False,
            allow_adjustment=False,
            blocked_flicker=False,
            reason=f"reconfirm suggested {best_id}; logged disagreement",
        )

    def _record_shadow_prediction(
        self,
        *,
        now: float,
        root: str,
        target: str | None,
        choice: str,
        confidence: float,
        provider: str,
        action: str | None = None,
        features: Features | None = None,
        probs: dict[str, float] | None = None,
        low_confidence: bool = False,
    ) -> None:
        item: dict[str, Any] = {
            "ts": now,
            "root": root,
            "target": target,
            "choice": choice,
            "confidence": round(confidence, 3),
            "provider": provider,
        }
        if low_confidence:
            item["low_confidence"] = True
        self._shadow_predictions.append(item)
        if len(self._shadow_predictions) > 500:
            self._shadow_predictions = self._shadow_predictions[-500:]
        if self.on_outcome is not None and target:
            prev = self._last_shadow_emit.get(root)
            if prev is None or prev[1] != choice or (now - prev[0]) >= self.shadow_emit_cooldown_s:
                self._last_shadow_emit[root] = (now, choice)
                meta: dict[str, Any] = {
                    "confidence": round(confidence, 3),
                    "provider": provider,
                }
                if low_confidence:
                    meta["low_confidence"] = True
                if probs:
                    meta["probs"] = {k: round(v, 3) for k, v in probs.items()}
                self.on_outcome(
                    DecisionOutcome(
                        ts=now,
                        root=root,
                        target=target,
                        outcome="acted",
                        action=action,
                        features=dict(features or {}),
                        choice=choice,
                        shadow=True,
                        weight=1.0,
                        source="kev_shadow",
                        metadata=meta,
                    )
                )

    def recent_shadow_predictions(self, root: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        items = self._shadow_predictions
        if root is not None:
            items = [p for p in items if p.get("root") == root]
        return list(items[-max(1, limit):])

    def stats(self) -> dict[str, Any]:
        return {
            "provider": self.provider.name,
            "provider_available": self.provider.available,
            "entries": len(self._entries),
            "refreshes": self._refresh_count,
            "hits": self._hits,
            "misses": self._misses,
            "shadow_predictions": len(self._shadow_predictions),
            "stages": dict(self.stages),
            "default_stage": self.default_stage,
            "offline_policy": self.offline_policy,
        }

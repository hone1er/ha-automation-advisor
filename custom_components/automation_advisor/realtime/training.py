"""Training on recorded history: fit each root decision to what the people in this home actually did.

Slow path, BLOCKING (the controller runs ``train_graph`` in an executor). Pure Python.

Method (see docs/realtime-control.md):

1. **Replay.** The archive's events are replayed, in time order, through a fresh ``LiveContext``
   built from the catalog (areas, device classes). Each entity is seeded with the ``old`` state of
   its first event, so features are known from the start. ``automation.*`` "triggered" rows are
   skipped (they are not state). The archive holds no ``sun.sun`` rows: when ``sun`` (local date ->
   (sunrise_ts, sunset_ts)) is given, sun observations are synthesised (see
   ``synthetic_sun_observations``). Weather is not recorded, so weather features are absent.
2. **Samples per root** (classifier roots whose choices are simple on/off/open/close actions on the
   root's target T, plus exactly one no-op choice):
   - every observation on an entity a trigger reads (``LiveContext.entities_for``) that actually
     changes a non-time trigger value (features taken AFTER applying it);
   - every change of T itself (features taken BEFORE applying it, so the label cannot leak);
   - roots with time-dependent triggers (vacancy timers, hour) also get a time-only sample every
     ``TICK_S`` of replay time, like the engine's tick. Nothing happened at a tick, so it is a
     no-op, or dropped when T changes within the window (that change has its own moment).
   Label = what a PERSON (cause in ``MANUAL_CAUSES``) did to T within ``reaction_window_s``: the
   choice whose action leaves T in that state, else no-op. Moments where an automation, a script or
   the engine changed T first are censored (dropped): the person never had to act, so they are
   neither a habit nor evidence against one. Automation-caused events still update the context.
   If a trigger value changes between a moment and the person's action, the earlier moment
   becomes no-op: the action answers the new situation (e.g. motion arriving just before it).
   Moments inside the engine's manual hold (``MANUAL_HOLD_S`` after any change of T) are kept
   for training (they teach that "occupied and on" is normally left alone) but are skipped when
   scoring, unless the scored model would have made that change itself (then the engine made
   it, and there would have been no hold).
3. **Regressors** (brightness) are kept as they are: the archive records states only, no
   attributes, so there is nothing to fit them to.
4. **Split by local day**: the last ``holdout_days`` days with samples are held out. No-op moments
   of the training split are thinned (deterministic stride, at most ``NOOP_RATIO`` x the positives,
   ``MAX_ROWS`` rows in all) and ``models.train_logistic`` is fitted. That trainer weights classes
   "balanced"; the learned biases are shifted back by log(class weight) and by the no-op thinning
   ratio, so the probabilities reflect how often people really act (otherwise every ambiguous
   moment would look like an action). The model is blended with the prior
   (``{"type": "blend", ..., "k": 50}``) and both the CURRENTLY deployed model and the blend are
   scored on the holdout exactly as the engine would act: best choice in choice order, abstain
   below ``min_confidence``, an action that leaves T as it already is counts as nothing.
   Promotion needs enough samples and positives, a better macro F1 over the action labels, and no
   more false actions than the current model (strict count).
5. The promoted decisions are merged over ``base`` (``source="trained"``), validated and compiled.

If the root's current model is already a blend (an earlier training run), its inner prior is
reused, so blends never nest.
"""

from __future__ import annotations

import heapq
import math
import time
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from datetime import date, datetime, tzinfo
from typing import Any

from .. import analysis as A
from .contract import NOOP, Decision, DecisionGraph, DecisionOutcome, Observation, is_time_dependent
from .context import ON_STATES, UNKNOWN_STATES, LiveContext
from .models import (
    BlendRegressor,
    PosteriorClassifier,
    evaluate_regressor,
    model_from_dict,
    train_linear,
    train_logistic,
    validate_model,
)
from .providers.kev import build_house_state, build_speculative_questions
from .rdm import compile_graph, merge_graphs, model_labels, validate_graph

__all__ = [
    "train_graph",
    "synthetic_sun_observations",
    "TICK_S",
    "SUN_STEP_S",
    "MANUAL_HOLD_S",
    "wrap_with_posterior",
    "apply_outcomes_to_graph",
    "train_graph_lodo",
    "train_brightness_regressors",
    "export_kev_jsonl",
]

TICK_S = 120.0  # time-only samples for roots with time-dependent triggers (the engine ticks every 30 s)
SUN_STEP_S = 900.0  # synthetic sun.sun update interval
SUN_PEAK_ELEVATION = 45.0
SUN_NIGHT_ELEVATION = -10.0
MANUAL_HOLD_S = 300.0  # matches EngineSettings.manual_hold_s
NOOP_RATIO = 10  # training no-op moments kept per positive
MAX_ROWS = 2000  # training rows per root (train_logistic is pure Python)
BLEND_K = 50.0
# mini-batch SGD (full batch under-fits: one step per epoch); FIT_BUDGET bounds rows x epochs
FIT_BUDGET, FIT_LR, FIT_BATCH, FIT_L2 = 240_000, 0.1, 32, 1e-4
EXTRA_INPUTS = ("time.sin_day", "time.cos_day")
_SERVICE_STATE = {"turn_on": "on", "open_cover": "on", "turn_off": "off", "close_cover": "off"}


# ------------------------------------------------------------------------------- helpers


def _state_class(state: str | None) -> str | None:
    """"on" / "off" for a known state (open/opening count as on), None when unknown."""
    if state is None or state.lower() in UNKNOWN_STATES:
        return None
    return "on" if state in ON_STATES else "off"


def _local_date(ts: float, tz: tzinfo) -> date:
    return datetime.fromtimestamp(ts, tz).date()


def _round(v: float) -> float:
    return round(v, 4) if math.isfinite(v) else 0.0


def synthetic_sun_observations(sun: dict[date, tuple[float, float]], start: float, end: float,
                               tz: tzinfo) -> list[Observation]:
    """``sun.sun`` observations between ``start`` and ``end`` (the archive has none).

    At sunrise and sunset and every ``SUN_STEP_S`` in between: state above_horizon/below_horizon and
    an approximate "elevation" attribute, ``SUN_PEAK_ELEVATION * sin(pi * day_fraction)`` between
    sunrise and sunset (0 at both ends, 45 degrees at solar noon) and a flat
    ``SUN_NIGHT_ELEVATION`` at night. Good enough for ``area_dark`` in rooms without a lux sensor;
    it ignores season and latitude. Days missing from ``sun`` get no observations (sun features
    keep their last value).
    """
    out: list[Observation] = []
    if not sun or end <= start:
        return out
    times: set[float] = set()
    t = start - (start % SUN_STEP_S)
    while t <= end:
        times.add(t)
        t += SUN_STEP_S
    for rise, set_ in sun.values():
        for x in (rise, set_):
            if start <= x <= end:
                times.add(float(x))
    for t in sorted(times):
        if t < start:
            continue
        day = sun.get(_local_date(t, tz))
        if day is None:
            continue
        rise, set_ = float(day[0]), float(day[1])
        if rise <= t < set_ and set_ > rise:
            elev = SUN_PEAK_ELEVATION * math.sin(math.pi * (t - rise) / (set_ - rise))
            state = "above_horizon"
        else:
            elev, state = SUN_NIGHT_ELEVATION, "below_horizon"
        out.append(Observation("sun.sun", state, {"elevation": round(elev, 2)}, t))
    return out


# ------------------------------------------------------------------------------- per-root spec


@dataclass(slots=True)
class _Root:
    id: str
    dec: Decision
    target: str
    labels: list[str]  # choice ids, in choice order
    noop: str
    by_state: dict[str, str]  # "on"/"off" -> choice id
    choice_state: dict[str, str]  # choice id -> "on"/"off"
    triggers: list[str]
    static: list[str]  # non-time-dependent trigger keys
    inputs: list[str]  # learned-model inputs
    keys: list[str]  # every feature fetched for a sample
    tick: bool
    last: tuple | None = None
    # (ts, features, label, hold_ref, is_change): hold_ref = time of the change of T that put this
    # moment inside the engine's manual hold (None if not held); is_change = a change of T itself
    samples: list[tuple[float, dict[str, float], str, float | None, bool]] = field(default_factory=list)
    censored: int = 0
    held: int = 0
    superseded: int = 0
    tick_dropped: int = 0


def _root_spec(rid: str, dec: Decision, compiled: Any, lux_by_area: dict[str, list[str]],
               area_of: dict[str, str]) -> _Root | str:
    """Spec for a trainable root, or the reason it is not trainable."""
    if dec.kind != "classifier":
        return "not a classifier"
    target = dec.target
    if not target:
        return "no target"
    labels = [c.id for c in dec.choices]
    if sorted(model_labels(dec.model) or []) != sorted(labels):
        return "model labels do not match the choices"
    noops = [c.id for c in dec.choices if c.action is None and c.call is None]
    if len(noops) != 1:
        return "needs exactly one no-op choice"
    by_state: dict[str, str] = {}
    for c in dec.choices:
        if c.call is not None:
            return "has choices that call other decisions"
        if c.action is None:
            continue
        st = _SERVICE_STATE.get(c.action.service.split(".", 1)[-1])
        if c.action.entity_id != target or st is None:
            return f"choice {c.id!r} is not a simple on/off action on {target}"
        if st in by_state:
            return f"choices {by_state[st]!r} and {c.id!r} lead to the same state"
        by_state[st] = c.id
    if not by_state:
        return "no action choices"
    triggers = list(compiled.triggers(rid))
    base_inputs = list(getattr(model_from_dict(dec.model), "inputs", []) or [])
    # Raw lux is deliberately NOT a learned input: an unavailable sensor would read as 0 (pitch
    # dark) in the linear model. area_dark already uses lux and falls back to the sun.
    lux: list[str] = []
    on_key = f"on:{target}"
    inputs = sorted(set(base_inputs) | set(triggers) | set(lux) | set(EXTRA_INPUTS) | {on_key})
    keys = sorted(set(inputs) | compiled.inputs(rid))
    return _Root(id=rid, dec=dec, target=target, labels=labels, noop=noops[0], by_state=by_state,
                 choice_state={v: k for k, v in by_state.items()}, triggers=triggers,
                 static=[k for k in triggers if not is_time_dependent(k)], inputs=inputs, keys=keys,
                 tick=any(is_time_dependent(k) for k in triggers))


# ------------------------------------------------------------------------------- scoring


def _score(model: Any, root: _Root, samples: list[tuple]) -> dict:
    """Holdout metrics of a classifier acting the way the engine would (samples in time order).

    A moment inside the manual hold that followed a change of T is skipped (the engine would not
    act there), unless the model itself would have made that change: then the engine, not a
    person, made it, there would be no hold, and the moment counts.
    """
    on_key = f"on:{root.target}"
    actions = list(root.by_state.values())
    tp = dict.fromkeys(actions, 0)
    pred = dict.fromkeys(actions, 0)
    true = dict.fromkeys(actions, 0)
    false_actions = abstained = skipped = 0
    min_conf = root.dec.min_confidence
    own_changes: set[float] = set()
    for ts, x, t, hold_ref, is_change in samples:
        probs = model.predict_proba(x)
        best, conf = root.noop, -1.0
        for lab in root.labels:  # ties broken by choice order, like rdm
            p = probs.get(lab, 0.0)
            if p > conf:
                best, conf = lab, p
        if conf < min_conf:
            best = root.noop
            abstained += 1
        elif best != root.noop:
            cur = x.get(on_key)
            if cur is not None and (cur >= 0.5) == (root.choice_state[best] == "on"):
                best = root.noop  # already in that state: the engine does nothing
        held = hold_ref is not None and hold_ref not in own_changes
        if held:
            skipped += 1
            continue
        if is_change and best == t != root.noop:
            own_changes.add(ts)
        if t != root.noop:
            true[t] += 1
        if best != root.noop:
            pred[best] += 1
            if best == t:
                tp[best] += 1
            else:
                false_actions += 1
    per: dict[str, dict] = {}
    f1s: list[float] = []
    for lab in actions:
        prec = tp[lab] / pred[lab] if pred[lab] else 0.0
        rec = tp[lab] / true[lab] if true[lab] else 0.0
        f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0.0
        per[lab] = {"precision": _round(prec), "recall": _round(rec), "f1": _round(f1),
                    "support": true[lab], "predicted": pred[lab]}
        if true[lab] or pred[lab]:
            f1s.append(f1)
    return {"action_f1": _round(sum(f1s) / len(f1s)) if f1s else 0.0, "false_actions": false_actions,
            "correct_actions": sum(tp.values()), "abstained": abstained, "held_skipped": skipped,
            "n": len(samples), "per_label": per}


def _thin(items: list, keep: int) -> list:
    """Deterministic, evenly spaced subset of at most ``keep`` items (order kept)."""
    n = len(items)
    if keep >= n:
        return list(items)
    if keep <= 0:
        return []
    return [items[(i * n) // keep] for i in range(keep)]


def _unwrap_prior(model: dict) -> dict:
    """The rule prior inside a model (an earlier training run's blend), so blends never nest."""
    while isinstance(model, dict) and model.get("type") == "blend" and isinstance(model.get("prior"), dict):
        model = model["prior"]
    return model


# ------------------------------------------------------------------------------- replay


def _stream(events: list[A.Event], sun_obs: list[Observation], now: float
            ) -> tuple[list[Observation], list[bool]]:
    """Merged, time-ordered observations and, per observation, whether a person caused it."""
    evs = sorted((e for e in events
                  if isinstance(e, A.Event) and isinstance(e.entity_id, str)
                  and isinstance(e.ts, (int, float)) and math.isfinite(e.ts) and e.ts <= now
                  and not (e.entity_id.startswith("automation.") and e.new == "triggered")),
                 key=lambda e: (e.ts, e.entity_id, str(e.old), str(e.new), str(e.cause)))
    ev_obs = ((float(e.ts), 0, i, Observation(e.entity_id, e.new, {}, float(e.ts), old_state=e.old),
               e.cause in A.MANUAL_CAUSES) for i, e in enumerate(evs))
    sun_it = ((o.ts, 1, i, o, False) for i, o in enumerate(sun_obs))
    obs: list[Observation] = []
    manual: list[bool] = []
    for _, _, _, o, m in heapq.merge(ev_obs, sun_it):
        obs.append(o)
        manual.append(m)
    return obs, manual


def _label(root: _Root, tss: list[float], cls: list[str | None], man: list[bool], first: int, t: float,
           window: float) -> tuple[str | None, float | None]:
    """(choice id a person picked for T within the window after a moment, time they did it); the
    search starts at list position ``first``. (no-op, None) if nobody did; (None, None) if the
    moment is censored."""
    end = t + window
    for j in range(first, len(tss)):
        if tss[j] > end:
            break
        c = cls[j]
        if c is None:
            continue  # unavailable / unknown: not an action
        if not man[j]:
            return None, None  # an automation / script / the engine acted first
        return root.by_state.get(c, root.noop), tss[j]
    return root.noop, None


def _replay(obs: list[Observation], manual: list[bool], roots: list[_Root], ctx: LiveContext,
            tz: tzinfo, window: float) -> None:
    by_target: dict[str, list[_Root]] = {}
    for r in roots:
        by_target.setdefault(r.target, []).append(r)
    # per target: positions in the stream of its changes, their times, state classes, causes
    t_idx: dict[str, list[int]] = {t: [] for t in by_target}
    t_ts: dict[str, list[float]] = {t: [] for t in by_target}
    t_cls: dict[str, list[str | None]] = {t: [] for t in by_target}
    t_man: dict[str, list[bool]] = {t: [] for t in by_target}
    seen: set[str] = set()
    seeds: list[Observation] = []
    t0 = obs[0].ts
    for p, o in enumerate(obs):
        if o.entity_id not in seen:
            seen.add(o.entity_id)
            if o.old_state is not None:
                seeds.append(Observation(o.entity_id, o.old_state, {}, t0))
        if o.entity_id in t_idx:
            t_idx[o.entity_id].append(p)
            t_ts[o.entity_id].append(o.ts)
            t_cls[o.entity_id].append(_state_class(o.state))
            t_man[o.entity_id].append(manual[p])
    ctx.seed(seeds)

    by_entity: dict[str, list[_Root]] = {}
    for r in roots:
        ents: set[str] = set()
        for k in r.triggers:
            ents |= ctx.entities_for(k)
        ents.discard(r.target)  # changes of T are sampled before the update instead
        for e in ents:
            by_entity.setdefault(e, []).append(r)
        r.last = tuple(ctx.features(r.static, t0).get(k) for k in r.static)
    tick_roots = [r for r in roots if r.tick]
    last_change: dict[str, float] = {}
    next_tick = t0 + TICK_S
    # per root: rows (ts, x, label, held) and the positives whose action is still ahead
    rows: dict[str, list[list]] = {r.id: [] for r in roots}
    pending: dict[str, list[tuple[int, float]]] = {r.id: [] for r in roots}

    def add(r: _Root, t: float, x: dict[str, float], labelled: tuple[str | None, float | None],
            is_change: bool = False) -> None:
        label, action_ts = labelled
        if label is None:
            r.censored += 1
            return
        lc = last_change.get(r.target)
        out = rows[r.id]
        out.append([t, x, label, lc if lc is not None and t - lc < MANUAL_HOLD_S else None, is_change])
        if action_ts is not None and action_ts > t:
            pending[r.id].append((len(out) - 1, action_ts))

    def supersede(r: _Root, t: float) -> None:
        """The situation changed before the person acted: the action answers the NEW situation,
        so earlier moments still waiting for it become no-op (e.g. a tick just before motion)."""
        waiting = pending[r.id]
        if waiting:
            out = rows[r.id]
            for i, action_ts in waiting:
                if action_ts > t:
                    out[i][2] = r.noop
                    r.superseded += 1
            waiting.clear()

    for p, o in enumerate(obs):
        ts, eid = o.ts, o.entity_id
        if tick_roots and next_tick <= ts:
            while next_tick <= ts:
                for r in tick_roots:
                    # nothing happened at a tick, so nobody reacted to it: no-op, or dropped when
                    # T changes within the window (that change belongs to its own moment)
                    tgt = r.target
                    pos = bisect_left(t_idx[tgt], p)
                    if pos < len(t_ts[tgt]) and t_ts[tgt][pos] <= next_tick + window:
                        r.tick_dropped += 1
                        continue
                    add(r, next_tick, ctx.features(r.keys, next_tick), (r.noop, None))
                next_tick += TICK_S
        own = by_target.get(eid)
        if own:
            cls = _state_class(o.state)
            if cls is not None:
                for r in own:
                    add(r, ts, ctx.features(r.keys, ts),
                        (r.by_state.get(cls, r.noop), None) if manual[p] else (None, None), True)
        ctx.update(o)
        if own:
            last_change[eid] = ts
            for r in own:
                pending[r.id].clear()
                r.last = tuple(ctx.features(r.static, ts).get(k) for k in r.static)
        for r in by_entity.get(eid, ()):
            cur = tuple(ctx.features(r.static, ts).get(k) for k in r.static)
            if cur == r.last:
                continue
            r.last = cur
            supersede(r, ts)
            tgt = r.target
            pos = bisect_right(t_idx[tgt], p)
            add(r, ts, ctx.features(r.keys, ts),
                _label(r, t_ts[tgt], t_cls[tgt], t_man[tgt], pos, ts, window))
    for r in roots:
        r.samples = [tuple(row) for row in rows[r.id]]  # type: ignore[misc]
        r.held = sum(1 for row in rows[r.id] if row[3] is not None)


# ------------------------------------------------------------------------------- fit one root


def _root_report(target: str | None, inputs: list[str] | None = None, reason: str = "") -> dict:
    """Every root's report entry has the same keys (null / empty where there is nothing)."""
    return {"target": target, "promoted": False, "reason": reason, "inputs": list(inputs or []),
            "current_model": None, "samples": 0, "positives": {}, "censored": 0, "held": 0,
            "superseded": 0, "ticks_dropped": 0, "days": 0, "train_samples": 0, "holdout_samples": 0,
            "holdout_positives": 0, "train_rows": 0, "holdout": None}


def _fit_root(r: _Root, tz: tzinfo, holdout_days: int, min_samples: int, min_positive: int,
              rep: dict) -> dict | None:
    """Train and evaluate one root; the promoted model dict, or None. Fills ``rep``."""
    samples = r.samples
    rep["current_model"] = str(r.dec.model.get("type"))
    rep["samples"] = len(samples)
    rep["positives"] = {lab: sum(1 for s in samples if s[2] == lab) for lab in r.labels if lab != r.noop}
    rep["censored"] = r.censored
    rep["held"] = r.held
    rep["superseded"] = r.superseded
    rep["ticks_dropped"] = r.tick_dropped
    days = sorted({_local_date(s[0], tz) for s in samples})
    rep["days"] = len(days)
    n_pos = sum(rep["positives"].values())
    if n_pos < min_positive:
        rep["reason"] = f"too few person actions ({n_pos} < {min_positive})"
        return None
    if len(samples) < min_samples:
        rep["reason"] = f"too few samples ({len(samples)} < {min_samples})"
        return None
    if len(days) < holdout_days + 1:
        rep["reason"] = f"history spans {len(days)} day(s); need more than {holdout_days} for a holdout"
        return None
    hold = set(days[-holdout_days:]) if holdout_days > 0 else set()
    train = [s for s in samples if _local_date(s[0], tz) not in hold]
    test = [s for s in samples if _local_date(s[0], tz) in hold]
    pos_train = [s for s in train if s[2] != r.noop]
    noop_train = [s for s in train if s[2] == r.noop]
    rep["train_samples"], rep["holdout_samples"] = len(train), len(test)
    rep["holdout_positives"] = sum(1 for s in test if s[2] != r.noop)
    if len(pos_train) < min_positive:
        rep["reason"] = f"too few person actions before the holdout ({len(pos_train)} < {min_positive})"
        return None
    if len(train) < min_samples:
        rep["reason"] = f"too few samples before the holdout ({len(train)} < {min_samples})"
        return None
    if not rep["holdout_positives"]:
        rep["reason"] = "no person actions in the holdout days"
        return None

    pos_keep = _thin(pos_train, MAX_ROWS // 2)
    noop_keep = _thin(noop_train, min(NOOP_RATIO * len(pos_keep), MAX_ROWS - len(pos_keep)))
    rows = sorted(pos_keep + noop_keep, key=lambda s: s[0])
    X = [s[1] for s in rows]
    y = [s[2] for s in rows]
    n = len(rows)
    epochs = max(20, min(150, FIT_BUDGET // max(n, 1)))
    learned = train_logistic(X, y, r.inputs, labels=r.labels, l2=FIT_L2, epochs=epochs, lr=FIT_LR, seed=0,
                             batch_size=FIT_BATCH)
    d = learned.to_dict()
    # Undo the "balanced" class weights and the no-op thinning: shift each label's bias by
    # -log(weight) and the no-op's by +log(1 / kept fraction), restoring real action rates.
    counts = {lab: y.count(lab) for lab in r.labels}
    present = sum(1 for c in counts.values() if c)
    for lab in r.labels:
        if counts[lab]:
            d["bias"][lab] -= math.log(n / (present * counts[lab]))
    if noop_keep and len(noop_train) > len(noop_keep):
        d["bias"][r.noop] += math.log(len(noop_train) / len(noop_keep))
    pos_ratio = len(pos_train) / len(pos_keep) if pos_keep else 1.0
    for lab in r.labels:
        if lab != r.noop and counts[lab] and pos_ratio > 1.0:
            d["bias"][lab] += math.log(pos_ratio)
    d["bias"] = {k: float(v) for k, v in d["bias"].items()}

    candidate = {"type": "blend", "kind": "classifier", "prior": _unwrap_prior(r.dec.model),
                 "learned": d, "n": float(n), "k": BLEND_K}
    current = _score(model_from_dict(r.dec.model), r, test)
    trained = _score(model_from_dict(candidate), r, test)
    rep["holdout"] = {"prior": current, "trained": trained}
    rep["train_rows"] = n
    if trained["false_actions"] > current["false_actions"]:
        rep["reason"] = (f"more false actions on the holdout than the current model "
                         f"({trained['false_actions']} > {current['false_actions']})")
        return None
    if trained["action_f1"] <= current["action_f1"]:
        rep["reason"] = (f"action F1 not better than the current model "
                         f"({trained['action_f1']} <= {current['action_f1']})")
        return None
    rep["reason"] = (f"action F1 {current['action_f1']} -> {trained['action_f1']}, false actions "
                     f"{current['false_actions']} -> {trained['false_actions']}")
    return candidate


# ------------------------------------------------------------------------------- entry point


def train_graph(events: list[A.Event], base: DecisionGraph, catalog: dict, tz: tzinfo, now: float, *,
                sun: dict[date, tuple[float, float]] | None = None, reaction_window_s: float = 120.0,
                holdout_days: int = 3, min_samples: int = 20, min_positive: int = 5
                ) -> tuple[DecisionGraph | None, dict]:
    """Fit the root classifiers of ``base`` to recorded history. BLOCKING; never raises.

    Returns (merged graph with the promoted decisions, or None when nothing improved or the result
    did not validate; a JSON-serialisable report).
    """
    started = time.perf_counter()
    report: dict[str, Any] = {"ok": False, "promoted": [], "reason": "", "events": 0, "observations": 0,
                              "roots": {}, "problems": [],
                              "regressors": "kept as they are: the archive records states only, "
                                            "no brightness or other attributes to learn from",
                              "weather": "not recorded; weather features are absent in training",
                              "sun": "synthetic" if sun else "absent"}
    try:
        graph = _train(events, base, catalog, tz, now, sun, reaction_window_s, holdout_days,
                       min_samples, min_positive, report)
    except Exception as err:  # noqa: BLE001 - a slow-path job must report, not raise
        report["reason"] = f"error: {type(err).__name__}: {err}"
        graph = None
    report["duration_s"] = round(time.perf_counter() - started, 3)
    return graph, report


def _train(events: list[A.Event], base: DecisionGraph, catalog: dict, tz: tzinfo, now: float,
           sun: dict[date, tuple[float, float]] | None, window: float, holdout_days: int,
           min_samples: int, min_positive: int, report: dict) -> DecisionGraph | None:
    entities: dict[str, dict] = (catalog or {}).get("entities") or {}
    area_of = {e: i["area_id"] for e, i in entities.items() if isinstance(i, dict) and i.get("area_id")}
    classes = {e: i.get("device_class") for e, i in entities.items() if isinstance(i, dict)}
    lux_by_area: dict[str, list[str]] = {}
    for e in sorted(area_of):
        if e.startswith("sensor.") and classes.get(e) == "illuminance":
            lux_by_area.setdefault(area_of[e], []).append(e)

    compiled = compile_graph(base)
    roots: list[_Root] = []
    for rid in base.roots:
        dec = base.decisions.get(rid)
        if dec is None:
            continue
        try:
            spec = _root_spec(rid, dec, compiled, lux_by_area, area_of)
        except Exception as err:  # noqa: BLE001
            spec = f"error: {err}"
        if isinstance(spec, str):
            report["roots"][rid] = _root_report(dec.target, reason=f"not trainable: {spec}")
        else:
            roots.append(spec)
    if not roots:
        report["reason"] = "no trainable root decisions"
        return None

    evs = list(events or [])
    report["events"] = len(evs)
    ts_ok = [e.ts for e in evs if isinstance(e, A.Event) and isinstance(e.ts, (int, float))
             and math.isfinite(e.ts) and e.ts <= now]
    sun_obs = synthetic_sun_observations(sun, min(ts_ok), max(ts_ok), tz) if sun and ts_ok else []
    obs, manual = _stream(evs, sun_obs, now)
    report["observations"] = len(obs)
    if not obs:
        report["reason"] = "no recorded history"
        for r in roots:
            report["roots"][r.id] = _root_report(r.target, r.inputs, "no recorded history")
        return None
    ctx = LiveContext(tz, area_of, classes)
    _replay(obs, manual, roots, ctx, tz, window)

    overlay: dict[str, Decision] = {}
    for r in roots:
        rep = _root_report(r.target, r.inputs)
        try:
            model = _fit_root(r, tz, holdout_days, min_samples, min_positive, rep)
        except Exception as err:  # noqa: BLE001 - skip the root, keep the others
            model, rep["reason"] = None, f"error: {type(err).__name__}: {err}"
        if model is not None and not (problems := validate_model(model)):
            dec = Decision(id=r.dec.id, kind=r.dec.kind, model=model, choices=r.dec.choices,
                           target=r.dec.target, min_confidence=r.dec.min_confidence, clamp=r.dec.clamp,
                           round_to=r.dec.round_to, triggers=list(r.triggers),
                           description=r.dec.description)
            overlay[r.id] = dec
            rep["promoted"] = True
        elif model is not None:
            rep["reason"] = f"invalid model: {problems}"
        report["roots"][r.id] = rep

    if not overlay:
        report["reason"] = "nothing improved on the holdout"
        return None
    merged = merge_graphs(base, DecisionGraph(decisions=overlay, roots=[], max_depth=base.max_depth,
                                              version=base.version, source="trained"), source="trained")
    problems = validate_graph(merged, known_entities=set(entities), model_validator=validate_model)
    if not problems:
        try:
            compile_graph(merged)
        except Exception as err:  # noqa: BLE001
            problems = [f"compile failed: {err}"]
    if problems:
        report["problems"] = [str(p) for p in problems]
        report["reason"] = "trained graph did not validate"
        for rid in overlay:
            report["roots"][rid]["promoted"] = False
        return None
    report["ok"] = True
    report["promoted"] = sorted(overlay)
    report["reason"] = f"promoted {len(overlay)} decision(s)"
    return merged


# ------------------------------------------------------------------------------- v2: online posterior, LODO, regressors, Kev JSONL


def _default_buckets(dec: Decision, catalog: dict) -> list[str]:
    target = dec.target or ""
    area = ((catalog or {}).get("entities") or {}).get(target, {}).get("area_id")
    buckets: list[str] = []
    if area:
        buckets.extend([f"area_occupied:{area}", f"area_dark:{area}"])
    buckets.append("time.hour:4")
    if target:
        buckets.append(f"on:{target}")
    buckets.append("mode.sleep")
    return buckets


def wrap_with_posterior(
    graph: DecisionGraph,
    catalog: dict,
    *,
    prior_strength: float = 3.0,
    decay: float = 0.98,
) -> DecisionGraph:
    """Upgrade ``prior`` classifier roots into live online ``PosteriorClassifier`` models.

    Hand-written rules become prior pseudo-counts; every person action, override, or miss updates
    bucket counts immediately without waiting for a noisy batch promotion gate.
    """
    overlay: dict[str, Decision] = {}
    for rid in graph.roots:
        dec = graph.decisions.get(rid)
        if dec is None or dec.kind != "classifier" or not isinstance(dec.model, dict):
            continue
        if dec.model.get("type") == "posterior":
            continue
        prior_dict = _unwrap_prior(dec.model)
        prior_m = model_from_dict(prior_dict)
        if prior_m.kind != "classifier":
            continue
        post = PosteriorClassifier(
            labels=[c.id for c in dec.choices],
            buckets=_default_buckets(dec, catalog),
            prior=prior_m,  # type: ignore[arg-type]
            prior_strength=prior_strength,
            decay=decay,
        )
        overlay[rid] = Decision(
            id=dec.id,
            kind=dec.kind,
            model=post.to_dict(),
            choices=dec.choices,
            target=dec.target,
            min_confidence=dec.min_confidence,
            clamp=dec.clamp,
            round_to=dec.round_to,
            triggers=dec.triggers,
            description=dec.description,
        )
    if not overlay:
        return graph
    return merge_graphs(
        graph,
        DecisionGraph(decisions=overlay, roots=[], max_depth=graph.max_depth, version=graph.version, source="posterior"),
        source=graph.source,
    )


def _label_from_outcome(dec: Decision, outcome: DecisionOutcome) -> str | None:
    """Translate a DecisionOutcome into the supervised choice label for ``dec``."""
    by_state: dict[str, str] = {}
    noop_id = NOOP
    for c in dec.choices:
        if c.action is None and c.call is None:
            noop_id = c.id
        elif c.action is not None:
            st = _SERVICE_STATE.get(c.action.service.split(".", 1)[-1])
            if st:
                by_state[st] = c.id

    if outcome.outcome == "confirmed":
        return outcome.choice if outcome.choice in {c.id for c in dec.choices} else None
    if outcome.outcome == "overridden":
        # User reversed an engine action -> in that context, engine should have done noop (or person_state).
        if outcome.person_state:
            cls = _state_class(outcome.person_state)
            # If the engine turned it on and user immediately turned it off, desired action at trigger was noop.
            if outcome.choice and cls != _SERVICE_STATE.get((outcome.action or "").split(".", 1)[-1]):
                return noop_id
        return noop_id
    if outcome.outcome in ("missed", "reon"):
        if outcome.person_state:
            cls = _state_class(outcome.person_state)
            if cls in by_state:
                return by_state[cls]
        return outcome.choice if outcome.choice in {c.id for c in dec.choices} else None
    return None


def apply_outcomes_to_graph(
    graph: DecisionGraph,
    outcomes: list[DecisionOutcome],
    catalog: dict,
    *,
    takeover_weight: float = 0.4,
    confirmed_weight: float = 0.25,
) -> tuple[DecisionGraph, dict[str, Any]]:
    """Apply persisted DecisionOutcomes to posteriors without empty-room self-reinforcement.

    ``confirmed`` outcomes only count when the room was occupied at decision time (so someone was
    present to object), exclude turn-off/close actions, and are down-weighted (``confirmed_weight``)
    so self-confirmation never outweighs a real person action or override.
    """
    working = wrap_with_posterior(graph, catalog)
    by_target: dict[str, list[str]] = {}
    for rid in working.roots:
        dec = working.decisions.get(rid)
        if dec and dec.target:
            by_target.setdefault(dec.target, []).append(rid)

    posteriors: dict[str, PosteriorClassifier] = {}
    for rid in working.roots:
        dec = working.decisions.get(rid)
        if dec and dec.kind == "classifier" and isinstance(dec.model, dict) and dec.model.get("type") == "posterior":
            m = model_from_dict(dec.model)
            if isinstance(m, PosteriorClassifier):
                posteriors[rid] = m

    applied = 0
    skipped = 0
    per_root: dict[str, int] = {}
    for oc in outcomes:
        rids = [oc.root] if (oc.root and oc.root in posteriors) else by_target.get(oc.target, [])
        if not rids:
            skipped += 1
            continue
        area = ((catalog or {}).get("entities") or {}).get(oc.target, {}).get("area_id")
        if oc.outcome == "confirmed":
            # Prevent self-reinforcement in empty rooms: only learn from confirmed actions when
            # someone was in the room to object, and drop confirmed turn-off/close actions.
            svc = (oc.action or "").split(".", 1)[-1]
            if _SERVICE_STATE.get(svc) == "off" or oc.choice in ("turn_off", "close_cover", "media_pause"):
                skipped += 1
                continue
            if area and oc.features.get(f"area_occupied:{area}", 0.0) < 0.5:
                skipped += 1
                continue
        for rid in rids:
            post = posteriors.get(rid)
            dec = working.decisions.get(rid)
            if post is None or dec is None:
                continue
            label = _label_from_outcome(dec, oc)
            if label is None:
                skipped += 1
                continue
            if oc.outcome in ("missed", "reon"):
                # Posterior buckets don't encode vacancy duration: never learn instant turn_off
                # from missed/reon (adaptive vacancy scale handles turn-off timing), and never
                # learn empty-room turn_on from remote/pre-motion manual flips.
                lbl_spec = next((c.action for c in dec.choices if c.id == label), None)
                lbl_cls = _SERVICE_STATE.get(lbl_spec.service.split(".", 1)[-1]) if lbl_spec else None
                if lbl_cls == "off":
                    skipped += 1
                    continue
                if lbl_cls == "on" and area and oc.features.get(f"area_occupied:{area}", 0.0) < 0.5:
                    skipped += 1
                    continue
            w = float(oc.weight)
            if oc.outcome == "confirmed":
                cap = min(confirmed_weight, takeover_weight) if oc.source == "takeover" else confirmed_weight
                w = min(w, cap)
            post.observe(oc.features, label, weight=max(0.05, w))
            applied += 1
            per_root[rid] = per_root.get(rid, 0) + 1

    if not per_root:
        return working, {"applied": 0, "skipped": skipped, "updated_roots": []}

    overlay = {
        rid: Decision(
            id=working.decisions[rid].id,
            kind=working.decisions[rid].kind,
            model=posteriors[rid].to_dict(),
            choices=working.decisions[rid].choices,
            target=working.decisions[rid].target,
            min_confidence=working.decisions[rid].min_confidence,
            clamp=working.decisions[rid].clamp,
            round_to=working.decisions[rid].round_to,
            triggers=working.decisions[rid].triggers,
            description=working.decisions[rid].description,
        )
        for rid in per_root
    }
    merged = merge_graphs(
        working,
        DecisionGraph(decisions=overlay, roots=[], max_depth=working.max_depth, version=working.version, source="trained"),
        source="trained",
    )
    return merged, {"applied": applied, "skipped": skipped, "updated_roots": sorted(per_root), "per_root": per_root}


def _crossed_inputs_for(r: _Root, area_of: dict[str, str]) -> list[str]:
    """Add explicit domain interaction features (occupied*dark, occupied*sleep) to logistic inputs."""
    out = list(r.inputs)
    area = area_of.get(r.target)
    if area:
        occ, dark = f"area_occupied:{area}", f"area_dark:{area}"
        if occ in out and dark in out and f"{occ}*{dark}" not in out:
            out.append(f"{occ}*{dark}")
        if occ in out and f"{occ}*mode.sleep" not in out:
            out.append(f"{occ}*mode.sleep")
    return out


def train_graph_lodo(
    events: list[A.Event],
    base: DecisionGraph,
    catalog: dict,
    tz: tzinfo,
    now: float,
    *,
    sun: dict[date, tuple[float, float]] | None = None,
    reaction_window_s: float = 120.0,
    min_samples: int = 15,
    min_positive: int = 5,
) -> tuple[DecisionGraph | None, dict[str, Any]]:
    """Leave-One-Day-Out cross-validated training with crossed interaction features.

    Solves the sparse 3-day holdout noise problem by pooling held-out evaluations across EVERY
    day in the archive, then refitting on all data when LODO confirms improvement.
    """
    started = time.perf_counter()
    report: dict[str, Any] = {
        "ok": False,
        "method": "lodo",
        "promoted": [],
        "reason": "",
        "roots": {},
    }
    entities: dict[str, dict] = (catalog or {}).get("entities") or {}
    area_of = {e: i["area_id"] for e, i in entities.items() if isinstance(i, dict) and i.get("area_id")}
    classes = {e: i.get("device_class") for e, i in entities.items() if isinstance(i, dict)}
    lux_by_area: dict[str, list[str]] = {}
    compiled = compile_graph(base)
    roots: list[_Root] = []
    for rid in base.roots:
        dec = base.decisions.get(rid)
        if dec is None:
            continue
        spec = _root_spec(rid, dec, compiled, lux_by_area, area_of)
        if isinstance(spec, str):
            report["roots"][rid] = _root_report(dec.target, reason=f"not trainable: {spec}")
        else:
            roots.append(spec)
    if not roots:
        report["reason"] = "no trainable roots"
        report["duration_s"] = round(time.perf_counter() - started, 3)
        return None, report

    evs = list(events or [])
    ts_ok = [e.ts for e in evs if isinstance(e, A.Event) and math.isfinite(e.ts) and e.ts <= now]
    sun_obs = synthetic_sun_observations(sun, min(ts_ok), max(ts_ok), tz) if sun and ts_ok else []
    obs, manual = _stream(evs, sun_obs, now)
    if not obs:
        report["reason"] = "no recorded history"
        report["duration_s"] = round(time.perf_counter() - started, 3)
        return None, report
    ctx = LiveContext(tz, area_of, classes)
    _replay(obs, manual, roots, ctx, tz, reaction_window_s)

    overlay: dict[str, Decision] = {}
    for r in roots:
        rep = _root_report(r.target, _crossed_inputs_for(r, area_of))
        samples = r.samples
        days = sorted({_local_date(s[0], tz) for s in samples})
        positives = [s for s in samples if s[2] != r.noop]
        rep["samples"], rep["days"] = len(samples), len(days)
        rep["positives"] = {lab: sum(1 for s in samples if s[2] == lab) for lab in r.labels if lab != r.noop}
        if len(positives) < min_positive or len(samples) < min_samples or len(days) < 3:
            rep["reason"] = f"insufficient data ({len(positives)} pos, {len(samples)} samples, {len(days)} days)"
            report["roots"][r.id] = rep
            continue

        x_inputs = _crossed_inputs_for(r, area_of)
        prior_dict = _unwrap_prior(r.dec.model)
        cur_model = model_from_dict(r.dec.model)

        # Pool LODO scores across every day that has at least one person action.
        cur_tp = cur_pred = cur_false = 0
        cand_tp = cand_pred = cand_false = 0
        total_true = 0
        for held_day in days:
            test_fold = [s for s in samples if _local_date(s[0], tz) == held_day]
            if not any(s[2] != r.noop for s in test_fold):
                continue
            train_fold = [s for s in samples if _local_date(s[0], tz) != held_day]
            fold_model = _fit_crossed_blend(train_fold, x_inputs, r, prior_dict)
            if fold_model is None:
                continue
            sc_cur = _score(cur_model, r, test_fold)
            sc_cand = _score(model_from_dict(fold_model), r, test_fold)
            cur_tp += sc_cur["correct_actions"]
            cur_false += sc_cur["false_actions"]
            cur_pred += sc_cur["correct_actions"] + sc_cur["false_actions"]
            cand_tp += sc_cand["correct_actions"]
            cand_false += sc_cand["false_actions"]
            cand_pred += sc_cand["correct_actions"] + sc_cand["false_actions"]
            total_true += sum(v["support"] for v in sc_cur["per_label"].values())

        def _f1(tp: int, pred: int, true_n: int) -> float:
            if not tp or not pred or not true_n:
                return 0.0
            p, rec = tp / pred, tp / true_n
            return 2 * p * rec / (p + rec)

        f1_cur = _f1(cur_tp, cur_pred, total_true)
        f1_cand = _f1(cand_tp, cand_pred, total_true)
        rep["lodo"] = {
            "current": {"f1": _round(f1_cur), "false_actions": cur_false, "correct_actions": cur_tp},
            "candidate": {"f1": _round(f1_cand), "false_actions": cand_false, "correct_actions": cand_tp},
            "support": total_true,
        }
        if cand_false <= cur_false and f1_cand > f1_cur:
            final_model = _fit_crossed_blend(samples, x_inputs, r, prior_dict)
            if final_model is not None and not validate_model(final_model):
                # Preserve any online PosteriorClassifier counts/buckets/prior_strength by placing
                # the promoted blend inside its ``prior`` slot instead of discarding live counts!
                if isinstance(r.dec.model, dict) and r.dec.model.get("type") == "posterior":
                    promoted_model = {**r.dec.model, "prior": final_model}
                else:
                    promoted_model = final_model
                overlay[r.id] = Decision(
                    id=r.dec.id, kind=r.dec.kind, model=promoted_model, choices=r.dec.choices,
                    target=r.dec.target, min_confidence=r.dec.min_confidence, clamp=r.dec.clamp,
                    round_to=r.dec.round_to, triggers=list(r.triggers), description=r.dec.description,
                )
                rep["promoted"] = True
                rep["reason"] = f"LODO F1 {f1_cur:.3f} -> {f1_cand:.3f}, false {cur_false} -> {cand_false}"
        else:
            rep["reason"] = f"LODO did not beat current (F1 {f1_cur:.3f} vs {f1_cand:.3f}, false {cur_false} vs {cand_false})"
        report["roots"][r.id] = rep

    report["duration_s"] = round(time.perf_counter() - started, 3)
    if not overlay:
        report["reason"] = "nothing improved in LODO"
        return None, report
    merged = merge_graphs(
        base,
        DecisionGraph(decisions=overlay, roots=[], max_depth=base.max_depth, version=base.version, source="trained"),
        source="trained",
    )
    report["ok"] = True
    report["promoted"] = sorted(overlay)
    report["reason"] = f"LODO promoted {len(overlay)} decision(s)"
    return merged, report


def _fit_crossed_blend(
    train_samples: list[tuple],
    inputs: list[str],
    r: _Root,
    prior_dict: dict,
) -> dict | None:
    pos = [s for s in train_samples if s[2] != r.noop]
    noop = [s for s in train_samples if s[2] == r.noop]
    if not pos or not noop:
        return None
    pos_keep = _thin(pos, MAX_ROWS // 2)
    noop_keep = _thin(noop, min(NOOP_RATIO * len(pos_keep), MAX_ROWS - len(pos_keep)))
    rows = sorted(pos_keep + noop_keep, key=lambda s: s[0])
    X = [s[1] for s in rows]
    y = [s[2] for s in rows]
    n = len(rows)
    epochs = max(20, min(120, FIT_BUDGET // max(n, 1)))
    learned = train_logistic(
        X, y, inputs, labels=r.labels, l2=1e-2, epochs=epochs, lr=FIT_LR, seed=0, batch_size=FIT_BATCH
    )
    d = learned.to_dict()
    counts = {lab: y.count(lab) for lab in r.labels}
    present = sum(1 for c in counts.values() if c)
    for lab in r.labels:
        if counts[lab]:
            d["bias"][lab] -= math.log(n / (present * counts[lab]))
    if noop_keep and len(noop) > len(noop_keep):
        d["bias"][r.noop] += math.log(len(noop) / len(noop_keep))
    d["bias"] = {k: float(v) for k, v in d["bias"].items()}
    return {"type": "blend", "kind": "classifier", "prior": prior_dict, "learned": d, "n": float(n), "k": 25.0}


def train_brightness_regressors(
    attr_events: list[Any],
    base: DecisionGraph,
    tz: tzinfo,
    *,
    min_samples: int = 8,
) -> tuple[DecisionGraph | None, dict[str, Any]]:
    """Train brightness regressors from persisted ``attr_events`` rows (manual/user brightness picks).

    Accepts either:
      - ``archive.attrs_since()`` tuples: ``(ts, entity_id, attrs_dict, cause)``
      - flat dicts: ``{"ts", "entity_id", "attr", "value", "cause"}``
    Handles both ``brightness`` (0..255) and ``brightness_pct`` (0..100).
    """
    by_entity: dict[str, list[tuple[float, float]]] = {}
    for ev in attr_events:
        if isinstance(ev, (tuple, list)) and len(ev) >= 4:
            ts_raw, eid_raw, attrs, cause = ev[0], ev[1], ev[2], ev[3]
            if cause not in A.MANUAL_CAUSES or not isinstance(attrs, dict):
                continue
            if "brightness_pct" in attrs:
                attr, val_raw = "brightness_pct", attrs["brightness_pct"]
            elif "brightness" in attrs:
                attr, val_raw = "brightness", attrs["brightness"]
            else:
                continue
        elif isinstance(ev, dict):
            if ev.get("cause") not in A.MANUAL_CAUSES:
                continue
            attr = str(ev.get("attr") or "")
            if attr not in ("brightness", "brightness_pct"):
                continue
            ts_raw, eid_raw, val_raw = ev.get("ts"), ev.get("entity_id"), ev.get("value")
        else:
            continue
        try:
            val = float(val_raw)
            ts = float(ts_raw)
        except (TypeError, ValueError):
            continue
        if attr == "brightness":
            val = round(val * 100.0 / 255.0, 2)
        if not (1.0 <= val <= 100.0):
            continue
        by_entity.setdefault(str(eid_raw), []).append((ts, val))

    overlay: dict[str, Decision] = {}
    report: dict[str, Any] = {"promoted": [], "regressors": {}}
    reg_inputs = ["time.sin_day", "time.cos_day", "time.is_weekend"]

    for did, dec in base.decisions.items():
        if dec.kind != "regressor" or not did.startswith("brightness:"):
            continue
        eid = did.split(":", 1)[1]
        pts = sorted(by_entity.get(eid, []))
        if len(pts) < min_samples:
            report["regressors"][did] = {"promoted": False, "samples": len(pts), "reason": "too few samples"}
            continue
        X: list[dict[str, float]] = []
        y: list[float] = []
        for ts, pct in pts:
            dt = datetime.fromtimestamp(ts, tz)
            hr = dt.hour + dt.minute / 60.0
            X.append({
                "time.sin_day": math.sin(2.0 * math.pi * hr / 24.0),
                "time.cos_day": math.cos(2.0 * math.pi * hr / 24.0),
                "time.is_weekend": 1.0 if dt.weekday() >= 5 else 0.0,
            })
            y.append(pct)

        split = max(1, int(len(X) * 0.75))
        X_tr, y_tr, X_te, y_te = X[:split], y[:split], X[split:], y[split:]
        if not X_te:
            continue
        prior_dict = _unwrap_prior(dec.model)
        prior_m = model_from_dict(prior_dict)
        learned_fold = train_linear(X_tr, y_tr, reg_inputs, l2=0.1)
        blend_fold = BlendRegressor(prior_m, learned_fold, n=float(len(X_tr)), k=15.0)  # type: ignore[arg-type]
        cur_err = evaluate_regressor(model_from_dict(dec.model), X_te, y_te)  # type: ignore[arg-type]
        cand_err = evaluate_regressor(blend_fold, X_te, y_te)
        if cand_err["mae"] < cur_err["mae"]:
            full_learned = train_linear(X, y, reg_inputs, l2=0.1)
            full_blend = BlendRegressor(prior_m, full_learned, n=float(len(X)), k=15.0)  # type: ignore[arg-type]
            overlay[did] = Decision(
                id=dec.id, kind=dec.kind, model=full_blend.to_dict(), choices=[],
                target=dec.target, min_confidence=dec.min_confidence, clamp=dec.clamp,
                round_to=dec.round_to, triggers=dec.triggers, description=dec.description,
            )
            report["promoted"].append(did)
            report["regressors"][did] = {
                "promoted": True,
                "samples": len(pts),
                "mae_before": round(cur_err["mae"], 2),
                "mae_after": round(cand_err["mae"], 2),
            }
        else:
            report["regressors"][did] = {
                "promoted": False,
                "samples": len(pts),
                "mae_before": round(cur_err["mae"], 2),
                "mae_after": round(cand_err["mae"], 2),
            }

    if not overlay:
        return None, report
    merged = merge_graphs(
        base,
        DecisionGraph(decisions=overlay, roots=[], max_depth=base.max_depth, version=base.version, source="trained"),
        source="trained",
    )
    return merged, report


def export_kev_jsonl(
    outcomes: list[DecisionOutcome],
    catalog: dict[str, Any],
    graph: DecisionGraph,
    tz: tzinfo,
    *,
    eval_ratio: float = 0.2,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Export labeled ``DecisionOutcome`` rows to exact ``kev.train`` JSONL records.

    Returns ``(train_records, eval_records)`` split by local day so evaluation measures true
    out-of-day generalization for ``kev.train --init_from jaredpalmer/kev-0.8b`` / ``kev-4b``.
    """
    records_by_day: dict[date, list[dict[str, Any]]] = {}
    for oc in outcomes:
        if oc.source == "takeover":
            continue  # fine-tune Kev only on true person-validated outcomes
        rid = oc.root
        if not rid or rid not in graph.decisions:
            continue
        dec = graph.decisions[rid]
        if dec.kind != "classifier":
            continue
        label = _label_from_outcome(dec, oc)
        if label is None:
            continue
        qs, bindings = build_speculative_questions(graph, catalog, roots=[rid])
        action_q = next((q for q in qs if bindings[q.id].role == "action"), None)
        if action_q is None:
            continue
        state = build_house_state(oc.features, catalog)
        crit = action_q.criteria if isinstance(action_q.criteria, dict) else {str(c): "" for c in action_q.criteria}
        if label not in crit:
            continue
        rec = {
            "state": state,
            "questions": {
                action_q.id: {
                    "type": "choice",
                    "instructions": action_q.instructions,
                    "criteria": crit,
                    "label": label,
                }
            },
        }
        day = _local_date(oc.ts, tz)
        records_by_day.setdefault(day, []).append(rec)

    days = sorted(records_by_day)
    if not days:
        return [], []
    n_eval = max(1, int(round(len(days) * eval_ratio))) if len(days) >= 2 else 0
    eval_days = set(days[-n_eval:]) if n_eval else set()
    train_out: list[dict[str, Any]] = []
    eval_out: list[dict[str, Any]] = []
    for d in days:
        (eval_out if d in eval_days else train_out).extend(records_by_day[d])
    return train_out, eval_out

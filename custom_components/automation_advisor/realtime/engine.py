"""Hot path of real-time control: observation -> indexed roots -> RDM evaluate -> guards -> actuator.

Pure Python, synchronous, no I/O and no awaits: it runs inside a Home Assistant @callback.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
import logging
import time
from typing import Any

from .. import safety
from .contract import (
    HOME_MODES,
    Actuator,
    ContextStore,
    DecisionCache,
    DecisionGraph,
    DecisionOutcome,
    DecisionRecord,
    EngineSettings,
    Observation,
    OutcomeSink,
    ResolvedAction,
    Step,
    is_time_dependent,
)

_LOGGER = logging.getLogger(__name__)
SHADOW_REPEAT_S = 60.0

OWN_CONTEXT_TTL_S = 600.0
LATENCY_WINDOW = 500
_NOT_REAL = (None, "unknown", "unavailable")
_ON_LIKE = frozenset({"on", "open", "opening", "playing", "heat", "cool", "heat_cool", "auto", "dry",
                      "fan_only"})
# service -> the state it leaves the entity in (used for "already in state" and override checks)
_EXPECTED = {"turn_on": "on", "turn_off": "off", "open_cover": "open", "close_cover": "closed"}
# expected state -> states that mean a person undid the engine's action
_REVERSAL = {"on": ("off",), "off": ("on",), "open": ("closing", "closed"), "closed": ("opening", "open")}
VACANT_PREFIX = "area_vacant_s:"
VACANCY_SCALE_MAX = 4.0  # a room's vacancy timeout never grows past 4x what the graph says
VACANCY_GROW = 1.5  # people re-lit the room soon after an engine turn-off
VACANCY_GROW_SOFT = 1.25  # motion came back during a soft pre-off dim
VACANCY_DECAY = 0.97  # an engine vacancy turn-off nobody reverted
SETTLE_S = 5.0  # HA stamps our context on a device's reports for ~5 s; transitions add to that
BRIGHTNESS_TOLERANCE_PCT = 15.0
# Anti-flap: whatever a model says, the engine never oscillates a device. Three alternating
# on/off (open/close) engine actions on one entity within FLAP_WINDOW_S, with no person change in
# between, are refused and the entity is held; more than MAX_ACTIONS_PER_HOUR engine actions on one
# entity trip its breaker (shadow-only).
FLAP_WINDOW_S = 300.0
FLAP_HOLD_S = 1800.0
MAX_ACTIONS_PER_HOUR = 12


EXTERNAL_SOURCE = "gemini"


def external_root(entity_id: str) -> str:
    """The decision id of an external decider's choice for a device."""
    return f"{EXTERNAL_SOURCE}:{entity_id}"


def is_external(root: str | None) -> bool:
    return bool(root) and root.startswith(f"{EXTERNAL_SOURCE}:")


def expected_state(service: str) -> str | None:
    """State a service leaves its entity in, or None when it is not a simple on/off/open/close."""
    return _EXPECTED.get(service.split(".", 1)[-1])


def _by_person(obs: Observation) -> bool:
    """A change a person made: from the UI/app/voice (user id), or on the device itself (no
    parent context). Changes started by automations and scripts carry a parent context."""
    return obs.user_id is not None or obs.parent_id is None


def _brightness_pct(attrs: dict[str, Any] | None) -> float | None:
    if not attrs:
        return None
    pct = attrs.get("brightness_pct")
    if isinstance(pct, (int, float)):
        return float(pct)
    bri = attrs.get("brightness")
    if isinstance(bri, (int, float)):
        return round(float(bri) * 100.0 / 255.0, 1)
    return None


@dataclass(slots=True)
class _Loaded:
    """Everything swapped atomically by load()/reindex()."""

    compiled: Any = None
    by_entity: dict[str, tuple[str, ...]] = field(default_factory=dict)
    tick_roots: tuple[str, ...] = ()
    targets: frozenset[str] = frozenset()
    target_root: dict[str, str] = field(default_factory=dict)  # target entity -> its root
    inputs: dict[str, list[str]] = field(default_factory=dict)  # root -> feature keys it reads
    vacancy_area: dict[str, str] = field(default_factory=dict)  # root -> area its timer reads


@dataclass(slots=True)
class _Soft:
    """A vacancy turn-off in its grace period: dimmed now, off at ``due`` unless people return."""

    due: float
    root: str
    area: str
    prev_brightness: int | None
    dim_ts: float
    obs_ts: float


@dataclass(slots=True)
class _ExpectBrightness:
    target_pct: float
    ts: float
    settle_s: float
    root: str
    last_pct: float | None = None


class Engine:
    """Evaluates the decision graph on state changes and ticks, and applies the safety guards."""

    def __init__(
        self,
        store: ContextStore,
        actuator: Actuator,
        settings: EngineSettings,
        clock: Callable[[], float] = time.time,
        compiler: Callable[[DecisionGraph], Any] | None = None,
        *,
        cache: DecisionCache | None = None,
        on_outcome: OutcomeSink | None = None,
    ) -> None:
        self.store = store
        self.actuator = actuator
        self.settings = settings
        self._clock = clock
        self._compiler = compiler
        self._loaded = _Loaded()
        self.records: deque[DecisionRecord] = deque(maxlen=max(1, settings.log_size))
        self._own: dict[str, float] = {}  # context id -> ts
        self._own_order: deque[tuple[float, str]] = deque()
        self._executing = False  # True while actuator.execute() runs (re-entrant writes are ours)
        self._acted: dict[str, tuple[str | None, float, str]] = {}  # entity -> (expected, ts, root)
        self._last_action: dict[str, float] = {}  # entity -> ts of last engine call (rate limit)
        self._last_shadow: dict[str, float] = {}  # entity -> ts of last shadow record
        self._holds: dict[str, float] = {}  # entity -> until ts
        self._latencies: deque[float] = deque(maxlen=LATENCY_WINDOW)
        self._counts: dict[str, int] = {"evaluations": 0, "acted": 0, "shadow": 0, "abstained": 0}
        self._skipped: dict[str, int] = {}
        self.cache = cache
        self.on_outcome = on_outcome
        self._pending: dict[str, DecisionOutcome] = {}  # entity -> acted outcome awaiting confirm
        self._last_off: dict[str, tuple[float, str, str | None]] = {}  # entity -> (ts, root, area)
        self._vacancy_scale: dict[str, float] = {}  # area -> multiplier on its vacancy timeout
        self._overrides: dict[str, deque[float]] = {}  # entity -> recent override timestamps
        self._breaker: dict[str, float] = {}  # entity -> shadow-only until ts
        self._soft: dict[str, _Soft] = {}
        self._binary_hist: dict[str, deque[tuple[float, str]]] = {}  # entity -> engine on/off history
        self._hourly: dict[str, deque[float]] = {}  # entity -> engine action timestamps
        self._expect: dict[str, _ExpectBrightness] = {}
        # An external decider (Gemini, brain.py) owns the decisions: the graph's roots are not
        # evaluated, but every guard, hold and override check still applies to its targets.
        self.external = False
        self.external_targets: frozenset[str] = frozenset()

    # ------------------------------------------------------------------ graph management

    def load(self, graph: DecisionGraph) -> None:
        """Compile and index a graph, then swap it in. On any error the old graph stays."""
        compiler = self._compiler
        if compiler is None:
            from .rdm import compile_graph

            compiler = self._compiler = compile_graph
        compiled = compiler(graph)
        self._loaded = self._build(compiled)

    def reindex(self) -> None:
        """Rebuild the entity index (areas/registry changed); the graph stays the same."""
        if self._loaded.compiled is not None:
            self._loaded = self._build(self._loaded.compiled)

    def _build(self, compiled: Any) -> _Loaded:
        index: dict[str, list[str]] = {}
        tick: list[str] = []
        targets: set[str] = set()
        target_root: dict[str, str] = {}
        inputs: dict[str, list[str]] = {}
        vacancy: dict[str, str] = {}
        decisions = compiled.graph.decisions
        get_inputs = getattr(compiled, "inputs", None)
        for root in compiled.roots:
            target = decisions[root].target
            if target:
                targets.add(target)
                target_root.setdefault(target, root)
            triggers = compiled.triggers(root)
            keys = sorted(get_inputs(root)) if get_inputs is not None else list(triggers)
            inputs[root] = keys
            for k in keys:
                if k.startswith(VACANT_PREFIX):
                    vacancy[root] = k[len(VACANT_PREFIX):]
                    break
            if any(is_time_dependent(f) for f in triggers):
                tick.append(root)
            # Mode and intent changes always re-evaluate the roots that read them (a pause ending
            # in an occupied room, waking up), whatever the graph's triggers say.
            extra = [k for k in keys if k.startswith(("mode.", "intent:")) and k not in triggers]
            for feature in (*triggers, *extra):
                for entity in self.store.entities_for(feature):
                    roots = index.setdefault(entity, [])
                    if root not in roots:
                        roots.append(root)
        return _Loaded(compiled, {e: tuple(r) for e, r in index.items()}, tuple(tick), frozenset(targets),
                       target_root, inputs, vacancy)

    @property
    def graph(self) -> DecisionGraph | None:
        compiled = self._loaded.compiled
        return compiled.graph if compiled is not None else None

    def set_settings(self, settings: EngineSettings) -> None:
        if settings.log_size != self.records.maxlen:
            self.records = deque(self.records, maxlen=max(1, settings.log_size))
        self.settings = settings

    # ------------------------------------------------------------------ hot path

    def on_observation(self, obs: Observation) -> list[DecisionRecord]:
        """Handle one state change. Never raises, never blocks."""
        try:
            self.store.update(obs)
        except Exception:  # noqa: BLE001 - the hot path must never raise into HA
            _LOGGER.exception("Context store update failed for %s", obs.entity_id)
        if self._executing:
            return []  # written synchronously by our own service call (eager task)
        now = self._clock()
        self._expire_own(now)
        entity = obs.entity_id
        out: list[DecisionRecord] = []
        loaded = self._loaded
        # Reversals are checked before own-context: HA keeps stamping the engine's context on an
        # entity for a few seconds, so a quick wall-switch reversal can carry our context id.
        self._sweep(now)
        rec = self._check_reversal(obs, now)
        if rec is not None:
            out.append(rec)
        elif obs.context_id in self._own or obs.parent_id in self._own:
            return []
        elif (entity in loaded.targets or entity in self.external_targets or entity in self._acted
              or entity in self._soft):
            rec = self._check_adjust(obs, now)
            if rec is not None:
                out.append(rec)
            else:
                self._check_manual(obs, now)
        if not self.settings.enabled or loaded.compiled is None:
            return self._log(out)
        out.extend(self._process_soft(now))
        if self.external:
            return self._log(out)
        for root in loaded.by_entity.get(entity, ()):
            rec = self._safe_run(loaded, root, entity, obs.ts, now)
            if rec is not None:
                out.append(rec)
        return self._log(out)

    def on_tick(self, now: float | None = None) -> list[DecisionRecord]:
        """Re-evaluate roots whose triggers include time-dependent features."""
        loaded = self._loaded
        if not self.settings.enabled or loaded.compiled is None:
            return []
        now = self._clock() if now is None else now
        self._expire_own(now)
        self._sweep(now)
        out = self._process_soft(now)
        if self.external:
            return self._log(out)
        for root in loaded.tick_roots:
            rec = self._safe_run(loaded, root, "tick", now, now)
            if rec is not None:
                out.append(rec)
        return self._log(out)

    def _recent_action(self, entity: str, now: float) -> tuple[str | None, float, str] | None:
        acted = self._acted.get(entity)
        if acted is not None and now - acted[1] <= self.settings.override_window_s:
            return acted
        return None

    def _check_reversal(self, obs: Observation, now: float) -> DecisionRecord | None:
        """The user undid an engine action within override_window_s: back off the target."""
        acted = self._recent_action(obs.entity_id, now)
        if acted is None:
            return None
        expected, ts, root = acted
        if obs.state not in _REVERSAL.get(expected, ()):
            return None
        entity, backoff = obs.entity_id, self.settings.override_backoff_s
        self._holds[entity] = max(now + backoff, self._holds.get(entity, 0.0))
        del self._acted[entity]
        self._skip("override")
        self._binary_hist.pop(entity, None)
        self._overridden(entity, obs.state, now)
        if expected == "off":
            off = self._last_off.pop(entity, None)
            if off is not None and off[2]:
                self._grow_vacancy(off[2], VACANCY_GROW)
        return DecisionRecord(
            ts=now, root=root, target=entity, status="skipped:override", trigger=entity,
            reason=f"reversed to {obs.state!r} {now - ts:.0f}s after the engine set {expected!r}; "
            f"backing off {backoff:.0f}s",
        )

    def _check_manual(self, obs: Observation, now: float) -> None:
        """A non-engine state transition of a target (not a reversal): hold it for manual_hold_s."""
        if self._recent_action(obs.entity_id, now) is not None:
            return  # device confirmations / transitional states after an engine action
        state = obs.state
        if state in _NOT_REAL or obs.old_state in _NOT_REAL or obs.old_state == state:
            return  # only real transitions; attribute-only and availability changes are not manual
        entity = obs.entity_id
        self._holds[entity] = max(now + self.settings.manual_hold_s, self._holds.get(entity, 0.0))
        self._skip("manual")
        self._binary_hist.pop(entity, None)
        if not _by_person(obs) or entity in self.settings.blocked:
            return
        # The features describe the moment BEFORE the person acted (the target still in its old
        # state), which is the moment the engine should have decided.
        before = {f"on:{entity}": 1.0 if obs.old_state in _ON_LIKE else 0.0}
        off = self._last_off.get(entity)
        if (state == "on" and off is not None and now - off[0] <= self.settings.reon_window_s):
            del self._last_off[entity]
            if off[2]:
                self._grow_vacancy(off[2], VACANCY_GROW)
            self._emit(entity, "reon", now, root=off[1], action="light.turn_off", person_state=state,
                       override=before)
            return
        root = external_root(entity) if self.external else self._loaded.target_root.get(entity)
        self._emit(entity, "missed", now, root=root, person_state=state, override=before)

    def _check_adjust(self, obs: Observation, now: float) -> DecisionRecord | None:
        """A person changed the brightness of a light the engine just set, or of a light dimmed for
        a soft turn-off. Reports that only move toward the engine's value (a transition running)
        and anything within SETTLE_S are not people."""
        entity = obs.entity_id
        if obs.state != "on" or obs.old_state != "on":
            return None
        pct = _brightness_pct(obs.attributes)
        if pct is None:
            return None
        soft = self._soft.get(entity)
        if soft is not None:
            if now - soft.dim_ts <= SETTLE_S or abs(pct - self.settings.soft_off_pct) <= BRIGHTNESS_TOLERANCE_PCT:
                return None
            del self._soft[entity]
            self._holds[entity] = max(now + self.settings.manual_hold_s, self._holds.get(entity, 0.0))
            self._grow_vacancy(soft.area, VACANCY_GROW)
            self._emit(entity, "reon", now, root=soft.root, action="light.turn_off",
                       person_state=f"brightness:{pct:.0f}")
            return DecisionRecord(ts=now, root=soft.root, target=entity, status="skipped:override",
                                  trigger=entity, reason=f"brightness set to {pct:.0f}% during the soft "
                                  "turn-off; staying on")
        exp = self._expect.get(entity)
        if exp is None:
            return None
        age = now - exp.ts
        if age > self.settings.override_window_s:
            del self._expect[entity]
            return None
        last, exp.last_pct = exp.last_pct, pct
        if age <= exp.settle_s:
            if last is None or abs(pct - exp.target_pct) <= abs(last - exp.target_pct):
                return None  # still converging toward what the engine asked for
        if abs(pct - exp.target_pct) <= BRIGHTNESS_TOLERANCE_PCT:
            return None
        del self._expect[entity]
        self._acted.pop(entity, None)
        backoff = self.settings.override_backoff_s
        self._holds[entity] = max(now + backoff, self._holds.get(entity, 0.0))
        self._skip("override")
        self._overridden(entity, f"brightness:{pct:.0f}", now)
        return DecisionRecord(ts=now, root=exp.root, target=entity, status="skipped:override",
                              trigger=entity, reason=f"brightness changed to {pct:.0f}% {age:.0f}s after "
                              f"the engine set {exp.target_pct:.0f}%; backing off {backoff:.0f}s")

    def _safe_run(self, loaded: _Loaded, root: str, trigger: str, obs_ts: float, now: float
                  ) -> DecisionRecord | None:
        try:
            return self._run_root(loaded, root, trigger, obs_ts, now)
        except Exception as err:  # noqa: BLE001 - never raise into the HA callback
            _LOGGER.exception("Real-time evaluation of %s failed", root)
            self._skip("error")
            return DecisionRecord(ts=now, root=root, target=None, status="skipped:error", trigger=trigger,
                                  reason=f"error: {err}")

    def _run_root(self, loaded: _Loaded, root: str, trigger: str, obs_ts: float, now: float
                  ) -> DecisionRecord | None:
        s = self.settings
        compiled = loaded.compiled
        target = compiled.graph.decisions[root].target
        if target in s.excluded:
            self._skip("excluded")
            return None
        blocked = target in s.blocked
        if blocked and not s.shadow_blocked:
            self._skip("blocked")
            return None
        if target is not None and self._room_mode(target) == "paused":
            self._skip("paused")
            return None
        # Blocked targets are only ever logged, so a hold (e.g. their automation just ran) is moot.
        if target is not None and not blocked and self._held(target, now):
            self._skip("hold")
            return DecisionRecord(ts=now, root=root, target=target, status="skipped:hold", trigger=trigger,
                                  reason=f"held until {self._holds[target]:.0f}")
        t0 = time.perf_counter()
        keys = loaded.inputs.get(root)
        x = self._features(keys, now) if keys is not None else None
        source = "graph"
        try:
            outcome = None
            if self.cache is not None and x is not None:
                try:
                    outcome = self.cache.lookup(root, self._cache_features(x, now))
                except Exception:  # noqa: BLE001 - a broken cache must not stop the graph
                    _LOGGER.exception("Decision cache lookup failed for %s", root)
                    outcome = None
            if outcome is not None:
                source = "cache"
            else:
                outcome = compiled.evaluate(root, self._features_fn(keys, x, now))
        except Exception as err:  # noqa: BLE001
            self._latencies.append((time.perf_counter() - t0) * 1000)
            self._counts["evaluations"] += 1
            self._skip("error")
            return DecisionRecord(ts=now, root=root, target=target, status="skipped:error",
                                  trigger=trigger, reason=f"error: {err}")
        self._latencies.append((time.perf_counter() - t0) * 1000)
        self._counts["evaluations"] += 1

        if outcome.abstained or not outcome.actions:
            self._counts["abstained"] += 1
            if len(outcome.trace) > 1 or outcome.reason != "noop":
                return DecisionRecord(ts=now, root=root, target=target, status="abstained",
                                      trace=list(outcome.trace), trigger=trigger, reason=outcome.reason)
            return None

        choice = outcome.trace[0].output if outcome.trace else None
        statuses: list[str] = []
        kept: list[ResolvedAction] = []
        latency: float | None = None
        reasons: list[str] = []
        for action in outcome.actions:
            status, why = self._guard_action(action, now)
            if status is None:
                continue
            softened = False
            if status == "act":
                action, why = self._soften(action, root, loaded.vacancy_area.get(root), obs_ts, now)
                softened = bool(why)
                status, lat, err = self._execute(action, root, obs_ts, now)
                if softened and status == "acted":
                    # switching it off during the grace period agrees with us: not a reversal
                    self._acted[action.entity_id] = (None, now, root)
                elif softened:
                    self._soft.pop(action.entity_id, None)
                if lat is not None:
                    latency = lat
                why = err or why
            if why:
                reasons.append(why)
            if status in ("acted", "shadow") and not softened:
                self._emit(action.entity_id, "acted", now, root=root, action=action.service,
                           features=x, choice=choice if isinstance(choice, str) else None,
                           shadow=status == "shadow", pending=status == "acted",
                           metadata={"source": source, **({"why": why} if why else {})})
            statuses.append(status)
            kept.append(action)
        if not statuses:
            return None  # every action was already in state / excluded: counted, not logged
        for best in ("acted", "shadow", "skipped:hold", "skipped:rate", "skipped:error", "skipped:unsafe",
                     "skipped:flap", "skipped:unknown_state"):
            if best in statuses:
                break
        reason = "; ".join(dict.fromkeys(reasons)) or outcome.reason
        if source == "cache":
            reason = f"{reason}; from cache" if reason else "from cache"
        return DecisionRecord(ts=now, root=root, target=target, status=best, actions=kept,
                              trace=list(outcome.trace), trigger=trigger, latency_ms=latency,
                              reason=reason)

    def _guard_action(self, action: ResolvedAction, now: float, *, adjust: bool = False
                      ) -> tuple[str | None, str]:
        """Per-action guards. (None, _) = drop silently (counted); ("act", _) = go ahead; else a
        status and why. ``adjust``: a new level for something that is already on."""
        s = self.settings
        entity = action.entity_id
        if entity in s.excluded:
            self._skip("excluded")
            return None, ""
        attrs = self.store.attributes(entity) or {}
        problem = safety.realtime_action_problem(action.service, entity, action.data,
                                                 device_class=attrs.get("device_class"),
                                                 name=attrs.get("friendly_name"))
        if problem:
            self._skip("unsafe")
            return "skipped:unsafe", problem
        blocked = entity in s.blocked
        if blocked and not s.shadow_blocked:
            self._skip("blocked")
            return None, ""
        mode = self._room_mode(entity)
        if mode == "paused":
            self._skip("paused")
            return None, ""
        expected = expected_state(action.service)
        current = self.store.state(entity)
        if current in _NOT_REAL and not blocked:
            # never seen, unknown or unavailable: its state can't be checked and the call would not
            # land anyway, so don't act on it (an unknown state is never "off")
            self._skip("unknown_state")
            return "skipped:unknown_state", f"{entity} state is {current or 'unknown'}"
        if expected is not None and current == expected and not adjust:
            self._skip("in_state")
            return None, ""
        if expected is not None and not adjust and not blocked and self._flapping(entity, expected, now):
            self._holds[entity] = max(now + FLAP_HOLD_S, self._holds.get(entity, 0.0))
            self._skip("flap")
            _LOGGER.warning("Real-time control: refused to flip %s back to %s again within %.0f s; "
                            "holding it for %.0f min", entity, expected, FLAP_WINDOW_S, FLAP_HOLD_S / 60)
            return "skipped:flap", (f"would flip {entity} back to {expected!r} a third time within "
                                    f"{FLAP_WINDOW_S / 60:.0f} min; held {FLAP_HOLD_S / 60:.0f} min")
        if not blocked and self._held(entity, now):
            self._skip("hold")
            return "skipped:hold", ""
        last = self._last_action.get(entity)
        if not blocked and last is not None and now - last < s.min_interval_s:
            self._skip("rate")
            return "skipped:rate", ""
        why = ("an automation controls it" if blocked else "room in shadow mode" if mode == "shadow"
               else "too many overrides recently" if self._tripped(entity, now)
               else f"{entity.split('.', 1)[0]} control is not switched on yet"
               if entity.split(".", 1)[0] in s.shadow_domains else "")
        if s.shadow or why:
            # Nothing really changes in shadow mode, so the same decision would repeat on every
            # trigger; log it at most once a minute per entity.
            if now - self._last_shadow.get(entity, float("-inf")) < SHADOW_REPEAT_S:
                self._skip("shadow_repeat")
                return None, ""
            self._last_shadow[entity] = now
            self._counts["shadow"] += 1
            return "shadow", (f"shadow: {why}" if why else "")
        return "act", ""

    def _soften(self, action: ResolvedAction, root: str, area: str | None, obs_ts: float, now: float
                ) -> tuple[ResolvedAction, str]:
        """Turn a vacancy light.turn_off into a dim + delayed off when soft_off_s is set."""
        s = self.settings
        if (s.soft_off_s <= 0 or action.service != "light.turn_off" or area is None
                or action.entity_id in self._soft or self.store.state(action.entity_id) != "on"):
            return action, ""
        attrs = self.store.attributes(action.entity_id) or {}
        pct = _brightness_pct(attrs)
        if pct is not None and pct <= s.soft_off_pct:
            return action, ""  # already dim: a dim step would not be noticed
        bri = attrs.get("brightness")
        self._soft[action.entity_id] = _Soft(
            due=now + s.soft_off_s, root=root, area=area,
            prev_brightness=int(bri) if isinstance(bri, (int, float)) else None, dim_ts=now, obs_ts=obs_ts)
        dim = ResolvedAction("light.turn_on", action.entity_id,
                             {"brightness_pct": s.soft_off_pct, "transition": 1})
        return dim, f"soft off: dimmed, off in {s.soft_off_s:.0f}s unless someone comes back"

    def _process_soft(self, now: float) -> list[DecisionRecord]:
        """Finish or cancel soft turn-offs: restore if the room is occupied again, else turn off
        when due."""
        out: list[DecisionRecord] = []
        for entity, soft in list(self._soft.items()):
            if self.store.state(entity) != "on":
                del self._soft[entity]  # someone (or something) switched it off already
                continue
            occ = self._features([f"area_occupied:{soft.area}"], now).get(f"area_occupied:{soft.area}")
            if occ == 1.0:
                del self._soft[entity]
                self._grow_vacancy(soft.area, VACANCY_GROW_SOFT)
                data = {"transition": 0}
                if soft.prev_brightness is not None:
                    data["brightness"] = soft.prev_brightness
                action = ResolvedAction("light.turn_on", entity, data)
                status, lat, err = self._execute(action, soft.root, now, now)
                self._acted[entity] = (None, now, soft.root)  # a restore is not reversible as such
                out.append(DecisionRecord(ts=now, root=soft.root, target=entity, status=status,
                                          actions=[action], trigger="soft_off", latency_ms=lat,
                                          reason=err or "someone came back: brightness restored"))
            elif now >= soft.due:
                del self._soft[entity]
                if not self.settings.enabled or self._held(entity, now):
                    continue
                action = ResolvedAction("light.turn_off", entity, {})
                status, lat, err = self._execute(action, soft.root, soft.obs_ts, now)
                if status == "acted":
                    self._emit(entity, "acted", now, root=soft.root, action=action.service, pending=True,
                               metadata={"source": "soft_off"})
                out.append(DecisionRecord(ts=now, root=soft.root, target=entity, status=status,
                                          actions=[action], trigger="soft_off", latency_ms=None,
                                          reason=err or "soft off finished: nobody came back"))
        return self._log(out) if out else out

    def _execute(self, action: ResolvedAction, root: str, obs_ts: float, now: float
                 ) -> tuple[str, float | None, str]:
        entity = action.entity_id
        attrs = self.store.attributes(entity) or {}
        action = ResolvedAction(action.service, entity,
                                safety.safe_action_data(action.service, action.data,
                                                        attrs.get("temperature_unit")
                                                        or self.settings.temp_unit))
        # Record before calling: an eager service can write state (re-entering us) before execute returns.
        self._acted[entity] = (expected_state(action.service), now, root)
        self._last_action[entity] = now
        self._executing = True
        try:
            ctx_id = self.actuator.execute(action)
        except Exception as err:  # noqa: BLE001
            self._acted.pop(entity, None)
            self._skip("error")
            return "skipped:error", None, f"error: {err}"
        finally:
            self._executing = False
        latency = (self._clock() - obs_ts) * 1000
        if ctx_id:
            self._own[ctx_id] = now
            self._own_order.append((now, ctx_id))
        self._counts["acted"] += 1
        self._record_engine_action(entity, expected_state(action.service), now)
        service = action.service
        if service == "light.turn_off" or service.endswith(".turn_off"):
            self._last_off[entity] = (now, root, self._loaded.vacancy_area.get(root))
            self._expect.pop(entity, None)
        elif service == "light.turn_on" and "brightness_pct" in action.data and entity not in self._soft:
            settle = SETTLE_S + float(action.data.get("transition") or 0)
            self._expect[entity] = _ExpectBrightness(float(action.data["brightness_pct"]), now, settle, root)
        return "acted", latency, ""

    # ------------------------------------------------------------------ feedback

    def _emit(self, entity: str, outcome: str, now: float, *, root: str | None = None,
              action: str | None = None, person_state: str | None = None,
              features: dict[str, float] | None = None, choice: str | None = None,
              shadow: bool = False, pending: bool = False, metadata: dict | None = None,
              override: dict[str, float] | None = None) -> None:
        if features is None and root is not None:
            keys = self._loaded.inputs.get(root)
            if keys is not None:
                try:
                    features = self._features(keys, now)
                except Exception:  # noqa: BLE001
                    features = None
        if override and features is not None:
            features = {**features, **{k: v for k, v in override.items() if k in features}}
        rec = DecisionOutcome(ts=now, root=root, target=entity, outcome=outcome, action=action,
                              person_state=person_state, features=dict(features or {}), choice=choice,
                              shadow=shadow, metadata=dict(metadata or {}),
                              source=EXTERNAL_SOURCE if is_external(root) else "engine")
        if pending:
            self._pending[entity] = rec
        sink = self.on_outcome
        if sink is not None:
            try:
                sink(rec)
            except Exception:  # noqa: BLE001 - a learner must never break the hot path
                _LOGGER.exception("Outcome sink failed")

    def _overridden(self, entity: str, person_state: str | None, now: float) -> None:
        acted = self._pending.pop(entity, None)
        self._emit(entity, "overridden", now, root=acted.root if acted else None,
                   action=acted.action if acted else None, person_state=person_state,
                   features=acted.features if acted else None, choice=acted.choice if acted else None)
        s = self.settings
        times = self._overrides.setdefault(entity, deque())
        times.append(now)
        while times and now - times[0] > s.breaker_window_s:
            times.popleft()
        if len(times) >= s.breaker_count:
            self._breaker[entity] = now + s.breaker_hold_s
            times.clear()
            self._skip("breaker")
            _LOGGER.info("Real-time control: %s overridden %d times; shadow-only for %.0f h", entity,
                         s.breaker_count, s.breaker_hold_s / 3600)

    def _sweep(self, now: float) -> None:
        """Acted decisions nobody reversed within the override window are confirmed."""
        window = self.settings.override_window_s
        for entity, rec in list(self._pending.items()):
            if now - rec.ts > window:
                del self._pending[entity]
                if rec.action and rec.action.endswith("turn_off"):
                    off = self._last_off.get(entity)
                    if off is not None and off[2] and now - off[0] > self.settings.reon_window_s:
                        self._decay_vacancy(off[2])
                self._emit(entity, "confirmed", now, root=rec.root, action=rec.action,
                           features=rec.features, choice=rec.choice)

    def _grow_vacancy(self, area: str, factor: float) -> None:
        if not self.settings.adaptive_vacancy or self.external:
            return
        self._vacancy_scale[area] = min(VACANCY_SCALE_MAX, self._vacancy_scale.get(area, 1.0) * factor)

    def _decay_vacancy(self, area: str) -> None:
        scale = self._vacancy_scale.get(area)
        if scale is not None:
            scale = max(1.0, scale * VACANCY_DECAY)
            if scale <= 1.0001:
                del self._vacancy_scale[area]
            else:
                self._vacancy_scale[area] = scale

    def _features(self, names: Iterable[str], now: float) -> dict[str, float]:
        """Context features, with each room's vacancy timer stretched by its learned scale (so
        every vacancy threshold in the graph grows for rooms where people sit still)."""
        x = self.store.features(list(names), now)
        if self._vacancy_scale:
            for k, v in x.items():
                if k.startswith(VACANT_PREFIX):
                    scale = self._vacancy_scale.get(k[len(VACANT_PREFIX):])
                    if scale:
                        x[k] = v / scale
        return x

    def _features_fn(self, keys: list[str] | None, x: dict[str, float] | None, now: float
                     ) -> Callable[[Any], dict[str, float]]:
        """The graph's features callback, answered from the already-fetched root inputs."""
        if keys is None or x is None:
            return lambda names: self._features(names, now)
        keyset = frozenset(keys)

        def fn(names: Any) -> dict[str, float]:
            if keyset.issuperset(names):
                return {n: x[n] for n in names if n in x}
            return self._features(names, now)

        return fn

    def _flapping(self, entity: str, expected: str, now: float) -> bool:
        """This action would be the third alternating engine on/off within FLAP_WINDOW_S."""
        hist = self._binary_hist.get(entity)
        if not hist:
            return False
        while hist and now - hist[0][0] > FLAP_WINDOW_S:
            hist.popleft()
        if len(hist) < 2:
            return False
        (_, a), (_, b) = hist[-2], hist[-1]
        if not (a != b and b != expected):
            return False
        # Someone walking back in right after a vacancy turn-off is not a flap: switching on in an
        # occupied room is always allowed (a loop is still stopped at its next turn-off).
        area = self.settings.target_areas.get(entity)
        if expected in ("on", "open") and area:
            occ = self._features([f"area_occupied:{area}"], now).get(f"area_occupied:{area}")
            if occ == 1.0:
                return False
        return True

    def _record_engine_action(self, entity: str, expected: str | None, now: float) -> None:
        if expected is not None:
            self._binary_hist.setdefault(entity, deque(maxlen=8)).append((now, expected))
        times = self._hourly.setdefault(entity, deque())
        times.append(now)
        while times and now - times[0] > 3600.0:
            times.popleft()
        if len(times) > MAX_ACTIONS_PER_HOUR and not self._tripped(entity, now):
            self._breaker[entity] = now + self.settings.breaker_hold_s
            self._skip("breaker")
            _LOGGER.warning("Real-time control: %d actions on %s within an hour; shadow-only for %.0f h",
                            len(times), entity, self.settings.breaker_hold_s / 3600)

    def _cache_features(self, x: dict[str, float], now: float) -> dict[str, float]:
        """Root inputs plus the house-level context the cache keys on (home mode, hour, every
        active intent), so a lookup sees the same context its refresh saw."""
        keys = [f"mode.{m}" for m in HOME_MODES if f"mode.{m}" not in x]
        if "time.hour" not in x:
            keys.append("time.hour")
        intents = getattr(self.store, "intents", None)
        if callable(intents):
            try:
                keys += [f"intent:{k}" for k in intents(now) if f"intent:{k}" not in x]
            except Exception:  # noqa: BLE001
                pass
        return {**x, **self._features(keys, now)} if keys else x

    def execute_guarded(self, action: ResolvedAction, root: str) -> str:
        """Run one action (e.g. a System-1 re-confirm adjustment) through every guard first:
        safety, exclusions, room mode, holds, rate limit, shadow and breaker."""
        now = self._clock()
        status, why = self._guard_action(action, now)
        if status != "act":
            rec_status = status or "skipped"
        else:
            rec_status, _, why = self._execute(action, root, now, now)
        self._log([DecisionRecord(ts=now, root=root, target=action.entity_id, status=rec_status,
                                  actions=[action], trigger="reconfirm", reason=why or "re-confirm")])
        return rec_status

    def run_external(self, action: ResolvedAction, *, obs_ts: float, trigger: str | None = None,
                     trace: list[Step] | None = None, soft_area: str | None = None, adjust: bool = False,
                     reason: str = "") -> DecisionRecord | None:
        """Run an action an external decider chose, through the same guards, soft turn-off, override
        tracking and log as the graph's own actions. None: nothing to do (already in that state,
        excluded, control switched off)."""
        now = self._clock()
        if not self.settings.enabled:
            return None
        root = external_root(action.entity_id)
        status, why = self._guard_action(action, now, adjust=adjust)
        if status is None:
            return None
        latency: float | None = None
        softened = False
        if status == "act":
            action, why = self._soften(action, root, soft_area, obs_ts, now)
            softened = bool(why)
            status, latency, err = self._execute(action, root, obs_ts, now)
            if softened and status == "acted":
                self._acted[action.entity_id] = (None, now, root)
            elif softened:
                self._soft.pop(action.entity_id, None)
            if soft_area is not None:
                latency = None  # a turn-off that was due later: not a reaction time
            why = err or why
        if status in ("acted", "shadow") and not softened:
            self._emit(action.entity_id, "acted", now, root=root, action=action.service,
                       shadow=status == "shadow", pending=status == "acted")
        rec = DecisionRecord(ts=now, root=root, target=action.entity_id, status=status, actions=[action],
                             trace=list(trace or []), trigger=trigger, latency_ms=latency,
                             reason="; ".join(r for r in (reason, why) if r))
        self._log([rec])
        return rec

    def evaluate_local(self, targets: Iterable[str], trigger: str, label: str) -> list[DecisionRecord]:
        """Let the graph decide for these devices once (the external decider is unreachable)."""
        loaded, wanted, now = self._loaded, set(targets), self._clock()
        if not self.settings.enabled or loaded.compiled is None:
            return []
        out = []
        for root in loaded.compiled.roots:
            if loaded.compiled.graph.decisions[root].target in wanted:
                rec = self._safe_run(loaded, root, trigger, now, now)
                if rec is not None:
                    rec.reason = f"{label}; {rec.reason}" if rec.reason else label
                    out.append(rec)
        return self._log(out)

    def note(self, record: DecisionRecord) -> None:
        """Log a decision that needed no action (shown in the panel)."""
        self._log([record])

    def held_until(self, entity_id: str) -> float | None:
        return self._holds.get(entity_id) if self._held(entity_id, self._clock()) else None

    def _room_mode(self, entity: str) -> str:
        s = self.settings
        if not s.room_modes:
            return "auto"
        area = s.target_areas.get(entity)
        return s.room_modes.get(area, "auto") if area else "auto"

    def _tripped(self, entity: str, now: float) -> bool:
        until = self._breaker.get(entity)
        if until is None:
            return False
        if now >= until:
            del self._breaker[entity]
            return False
        return True

    # ------------------------------------------------------------------ helpers

    def _held(self, entity: str, now: float) -> bool:
        until = self._holds.get(entity)
        if until is None:
            return False
        if now >= until:
            del self._holds[entity]
            return False
        return True

    def _expire_own(self, now: float) -> None:
        order = self._own_order
        while order and now - order[0][0] > OWN_CONTEXT_TTL_S:
            _, ctx_id = order.popleft()
            self._own.pop(ctx_id, None)

    def _skip(self, reason: str) -> None:
        self._skipped[reason] = self._skipped.get(reason, 0) + 1

    def _log(self, records: Iterable[DecisionRecord]) -> list[DecisionRecord]:
        records = list(records)
        self.records.extend(records)
        return records

    # ------------------------------------------------------------------ introspection

    def holds(self) -> dict[str, float]:
        """Active holds/back-offs: entity -> until ts."""
        now = self._clock()
        return {e: until for e, until in self._holds.items() if until > now}

    def clear_hold(self, entity_id: str) -> None:
        self._holds.pop(entity_id, None)
        self._acted.pop(entity_id, None)
        self._breaker.pop(entity_id, None)
        self._overrides.pop(entity_id, None)

    def hold(self, entity_id: str, seconds: float) -> None:
        """Leave a target alone for a while (e.g. after "that was wrong")."""
        now = self._clock()
        self._holds[entity_id] = max(now + seconds, self._holds.get(entity_id, 0.0))

    def breakers(self) -> dict[str, float]:
        """Targets that are shadow-only after repeated overrides: entity -> until ts."""
        now = self._clock()
        return {e: until for e, until in self._breaker.items() if until > now}

    def vacancy_scales(self) -> dict[str, float]:
        """Rooms whose vacancy timeout was stretched because people re-lit them: area -> factor."""
        return {a: round(v, 3) for a, v in self._vacancy_scale.items()}

    def next_due(self) -> float | None:
        """Earliest time the engine needs a tick that is not a state change (soft turn-offs)."""
        return min((soft.due for soft in self._soft.values()), default=None)

    # ------------------------------------------------------------------ persistence

    def export_state(self) -> dict[str, Any]:
        """What must survive a restart: holds, breakers, override history, learned vacancy scales."""
        now = self._clock()
        return {
            "holds": {e: u for e, u in self._holds.items() if u > now},
            "breakers": {e: u for e, u in self._breaker.items() if u > now},
            "overrides": {e: list(t) for e, t in self._overrides.items() if t},
            "vacancy_scale": dict(self._vacancy_scale),
        }

    def restore_state(self, data: dict[str, Any] | None) -> None:
        """Load export_state() output; anything malformed is ignored."""
        if not isinstance(data, dict):
            return
        now = self._clock()

        def times(raw: Any) -> dict[str, float]:
            if not isinstance(raw, dict):
                return {}
            return {str(e): float(u) for e, u in raw.items()
                    if isinstance(u, (int, float)) and u > now}

        self._holds.update(times(data.get("holds")))
        self._breaker.update(times(data.get("breakers")))
        for e, ts in (data.get("overrides") or {}).items() if isinstance(data.get("overrides"), dict) else ():
            if isinstance(ts, list):
                self._overrides[str(e)] = deque(float(t) for t in ts if isinstance(t, (int, float)))
        scales = data.get("vacancy_scale")
        if isinstance(scales, dict):
            for a, v in scales.items():
                if isinstance(v, (int, float)) and 1.0 < v <= VACANCY_SCALE_MAX:
                    self._vacancy_scale[str(a)] = float(v)

    def stats(self) -> dict[str, Any]:
        lat = sorted(self._latencies)

        def pct(p: float) -> float | None:
            if not lat:
                return None
            return round(lat[min(len(lat) - 1, int(round(p * (len(lat) - 1))))], 3)

        compiled = self._loaded.compiled
        graph = compiled.graph if compiled is not None else None
        return {
            **self._counts,
            "skipped": dict(self._skipped),
            "p50_ms": pct(0.50),
            "p95_ms": pct(0.95),
            "max_ms": round(lat[-1], 3) if lat else None,
            "latency_samples": len(lat),
            "graph_version": graph.version if graph else None,
            "graph_source": graph.source if graph else None,
            "roots": len(compiled.roots) if compiled is not None else 0,
            "enabled": self.settings.enabled,
            "shadow_mode": self.settings.shadow,
            "breakers": len(self.breakers()),
            "vacancy_scale": self.vacancy_scales(),
            "soft_off_pending": len(self._soft),
            "cache": self.cache is not None,
        }

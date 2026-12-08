"""Engine v2: shadow on blocked targets, room modes, safety on every action, decision cache,
outcomes (acted / confirmed / overridden / missed / reon), circuit breaker, adaptive vacancy,
soft pre-off, brightness overrides and persisted state."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from custom_components.automation_advisor.realtime.actuator import RecordingActuator
from custom_components.automation_advisor.realtime.contract import (
    Decision,
    DecisionGraph,
    DecisionOutcome,
    EngineSettings,
    Observation,
    Outcome,
    ResolvedAction,
    Step,
)
from custom_components.automation_advisor.realtime.engine import Engine

ON_ROOT = "light:light.kitchen"
LIGHT = "light.kitchen"
MOTION = "binary_sensor.kitchen_motion"
VAC = "area_vacant_s:kitchen"
OCC = "area_occupied:kitchen"


class Store:
    def __init__(self) -> None:
        self.states: dict[str, str | None] = {LIGHT: "off"}
        self.attrs: dict[str, dict[str, Any]] = {}
        self.values: dict[str, float] = {OCC: 1.0, "area_dark:kitchen": 1.0, VAC: 0.0}
        self.deps = {OCC: {MOTION}, "area_dark:kitchen": set(), VAC: {MOTION}}

    def update(self, obs: Observation) -> None:
        self.states[obs.entity_id] = obs.state
        if obs.attributes:
            self.attrs[obs.entity_id] = dict(obs.attributes)

    def features(self, names: Sequence[str], now: float) -> dict[str, float]:
        return {n: self.values[n] for n in names if n in self.values}

    def entities_for(self, name: str) -> set[str]:
        return set(self.deps.get(name, set()))

    def state(self, entity_id: str) -> str | None:
        return self.states.get(entity_id)

    def attributes(self, entity_id: str) -> dict[str, Any]:
        return self.attrs.get(entity_id, {})


class Compiled:
    """Decides from the features: occupied -> on at 80 %, vacant > 600 s -> off, else noop."""

    def __init__(self, target: str = LIGHT, decide: Callable[[dict], Outcome] | None = None) -> None:
        self.roots = [ON_ROOT]
        self.graph = DecisionGraph({ON_ROOT: Decision(id=ON_ROOT, kind="classifier", model={}, target=target)},
                                   roots=self.roots, source="test")
        self.keys = [OCC, "area_dark:kitchen", VAC]
        self.seen: list[dict] = []
        self.decide = decide or self._decide
        self.target = target

    def _decide(self, x: dict) -> Outcome:
        if x.get(OCC) == 1.0 and x.get("area_dark:kitchen") == 1.0:
            return Outcome(ON_ROOT, [ResolvedAction("light.turn_on", self.target, {"brightness_pct": 80})],
                           [Step(ON_ROOT, 0, "turn_on", 0.9)])
        if x.get(VAC, 0.0) > 600:
            return Outcome(ON_ROOT, [ResolvedAction("light.turn_off", self.target)],
                           [Step(ON_ROOT, 0, "turn_off", 0.9)])
        return Outcome(ON_ROOT, trace=[Step(ON_ROOT, 0, "noop", 0.9)], abstained=True, reason="noop")

    def triggers(self, root: str) -> list[str]:
        return self.keys

    def inputs(self, root: str) -> set[str]:
        return set(self.keys)

    def evaluate(self, root: str, features_fn) -> Outcome:
        x = features_fn(sorted(self.keys))
        self.seen.append(x)
        return self.decide(x)


class Clock:
    def __init__(self) -> None:
        self.t = 1_000_000.0

    def __call__(self) -> float:
        return self.t


def make(cache=None, compiled=None, **settings):
    store, act, clock = Store(), RecordingActuator(), Clock()
    compiled = compiled or Compiled()
    outcomes: list[DecisionOutcome] = []
    engine = Engine(store, act, EngineSettings(**{"enabled": True, **settings}), clock=clock,
                    compiler=lambda g: compiled, cache=cache, on_outcome=outcomes.append)
    engine.load(compiled.graph)
    return engine, store, act, clock, outcomes


def motion(clock: Clock, state: str = "on") -> Observation:
    return Observation(MOTION, state, {}, clock.t, old_state="off" if state == "on" else "on")


def light(clock: Clock, state: str, old: str, attrs: dict | None = None, **kw) -> Observation:
    return Observation(LIGHT, state, attrs or {}, clock.t, old_state=old, **kw)


def kinds(outcomes: list[DecisionOutcome]) -> list[str]:
    return [o.outcome for o in outcomes]


# ------------------------------------------------------------------ shadow, modes, safety, cache

def test_blocked_target_is_evaluated_and_logged_as_shadow_without_calling() -> None:
    engine, store, act, clock, outcomes = make(blocked=frozenset({LIGHT}))
    recs = engine.on_observation(motion(clock))
    assert [r.status for r in recs] == ["shadow"] and "automation controls it" in recs[0].reason
    assert act.actions == []
    assert kinds(outcomes) == ["acted"] and outcomes[0].shadow and outcomes[0].features[OCC] == 1.0


def test_blocked_target_ignores_holds_from_its_automation() -> None:
    engine, store, act, clock, _ = make(blocked=frozenset({LIGHT}))
    engine.on_observation(light(clock, "on", "off", parent_id="automation-ctx"))
    store.states[LIGHT] = "off"
    clock.t += 1
    assert [r.status for r in engine.on_observation(motion(clock))] == ["shadow"]


def test_room_modes_paused_and_shadow() -> None:
    engine, store, act, clock, _ = make(room_modes={"kitchen": "paused"}, target_areas={LIGHT: "kitchen"})
    assert engine.on_observation(motion(clock)) == [] and engine.stats()["skipped"]["paused"] == 1
    engine.set_settings(EngineSettings(enabled=True, room_modes={"kitchen": "shadow"},
                                       target_areas={LIGHT: "kitchen"}))
    recs = engine.on_observation(motion(clock))
    assert [r.status for r in recs] == ["shadow"] and act.actions == []


def test_unsafe_action_from_any_source_is_refused() -> None:
    def garage(x: dict) -> Outcome:
        return Outcome(ON_ROOT, [ResolvedAction("cover.open_cover", "cover.garage_door")],
                       [Step(ON_ROOT, 0, "open", 0.99)])

    engine, store, act, clock, _ = make(compiled=Compiled(decide=garage))
    recs = engine.on_observation(motion(clock))
    assert [r.status for r in recs] == ["skipped:unsafe"] and "garage" in recs[0].reason
    assert act.actions == []


def test_protected_switch_and_disallowed_service_are_refused() -> None:
    def fridge(x: dict) -> Outcome:
        return Outcome(ON_ROOT, [ResolvedAction("switch.turn_off", "switch.kitchen_fridge_plug"),
                                 ResolvedAction("lock.unlock", "lock.front_door")],
                       [Step(ON_ROOT, 0, "x", 0.99)])

    engine, store, act, clock, _ = make(compiled=Compiled(decide=fridge))
    recs = engine.on_observation(motion(clock))
    assert recs[0].status == "skipped:unsafe" and act.actions == []


def test_climate_setpoint_is_clamped() -> None:
    def hot(x: dict) -> Outcome:
        return Outcome(ON_ROOT, [ResolvedAction("climate.set_temperature", "climate.hall", {"temperature": 35})],
                       [Step(ON_ROOT, 0, "x", 0.99)])

    engine, store, act, clock, _ = make(compiled=Compiled(decide=hot))
    store.states["climate.hall"] = "heat"
    engine.on_observation(motion(clock))
    assert act.actions[0].data["temperature"] == 26.0


def test_cache_answer_is_used_and_still_guarded() -> None:
    class Cache:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict]] = []

        def lookup(self, root: str, features: dict) -> Outcome | None:
            self.calls.append((root, features))
            return Outcome(root, [ResolvedAction("light.turn_on", LIGHT, {"brightness_pct": 40})],
                           [Step(root, 0, "turn_on", 0.8)])

    cache = Cache()
    compiled = Compiled()
    engine, store, act, clock, outcomes = make(cache=cache, compiled=compiled)
    recs = engine.on_observation(motion(clock))
    assert recs[0].status == "acted" and "from cache" in recs[0].reason
    assert act.actions[0].data["brightness_pct"] == 40 and compiled.seen == []
    assert cache.calls[0][1][OCC] == 1.0 and outcomes[0].metadata["source"] == "cache"


def test_cache_miss_or_error_falls_back_to_graph() -> None:
    class Broken:
        def lookup(self, root: str, features: dict) -> Outcome | None:
            raise RuntimeError("down")

    engine, store, act, clock, _ = make(cache=Broken())
    assert engine.on_observation(motion(clock))[0].status == "acted"


# ------------------------------------------------------------------ outcomes and breaker

def test_acted_then_confirmed_after_the_override_window() -> None:
    engine, store, act, clock, outcomes = make()
    engine.on_observation(motion(clock))
    store.states[LIGHT] = "on"
    clock.t += 91
    engine.on_tick()
    assert kinds(outcomes) == ["acted", "confirmed"] and outcomes[1].action == "light.turn_on"


def test_reversal_is_overridden_and_breaker_trips_after_three() -> None:
    engine, store, act, clock, outcomes = make(override_backoff_s=10, breaker_count=3)
    for _ in range(3):
        store.states[LIGHT] = "off"
        engine.on_observation(motion(clock))
        clock.t += 5
        engine.on_observation(light(clock, "off", "on"))
        clock.t += 20
    assert kinds(outcomes).count("overridden") == 3 and LIGHT in engine.breakers()
    recs = engine.on_observation(motion(clock))
    assert recs[0].status == "shadow" and "overrides" in recs[0].reason
    engine.clear_hold(LIGHT)
    assert engine.breakers() == {}


def test_person_change_without_engine_action_is_a_miss() -> None:
    engine, store, act, clock, outcomes = make()
    store.values[OCC] = 0.0  # engine decides noop
    engine.on_observation(light(clock, "on", "off"))
    assert kinds(outcomes) == ["missed"] and outcomes[0].person_state == "on"
    assert outcomes[0].root == ON_ROOT and outcomes[0].features[OCC] == 0.0


def test_automation_change_is_not_a_miss() -> None:
    engine, store, act, clock, outcomes = make()
    engine.on_observation(light(clock, "on", "off", parent_id="automation-ctx"))
    assert outcomes == []


# ------------------------------------------------------------------ adaptive vacancy

def _vacancy_off(engine: Engine, store: Store, clock: Clock) -> None:
    store.states[LIGHT] = "on"
    store.values.update({OCC: 0.0, VAC: 700.0})
    engine.on_tick()


def test_reon_after_vacancy_off_stretches_the_room_timeout() -> None:
    engine, store, act, clock, outcomes = make()
    _vacancy_off(engine, store, clock)
    assert act.actions[-1].service == "light.turn_off"
    store.states[LIGHT] = "off"
    clock.t += 100  # after the 90 s override window, within the 120 s re-on window
    engine.on_observation(light(clock, "on", "off"))
    assert "reon" in kinds(outcomes) and engine.vacancy_scales() == {"kitchen": 1.5}
    # 700 s of vacancy now reads as 466 s: below the 600 s threshold, so no turn-off
    engine.clear_hold(LIGHT)
    clock.t += 400
    store.states[LIGHT] = "on"
    n = len(act.actions)
    engine.on_tick()
    assert len(act.actions) == n


def test_quick_reversal_of_vacancy_off_also_stretches() -> None:
    engine, store, act, clock, outcomes = make()
    _vacancy_off(engine, store, clock)
    clock.t += 10
    engine.on_observation(light(clock, "on", "off"))
    assert kinds(outcomes)[-1] == "overridden" and engine.vacancy_scales() == {"kitchen": 1.5}


def test_adaptive_vacancy_can_be_disabled() -> None:
    engine, store, act, clock, outcomes = make(adaptive_vacancy=False)
    _vacancy_off(engine, store, clock)
    clock.t += 10
    engine.on_observation(light(clock, "on", "off"))
    assert engine.vacancy_scales() == {}


# ------------------------------------------------------------------ soft pre-off

def test_soft_off_dims_then_turns_off_when_due() -> None:
    engine, store, act, clock, _ = make(soft_off_s=20)
    store.attrs[LIGHT] = {"brightness": 255}
    _vacancy_off(engine, store, clock)
    assert act.actions[-1].service == "light.turn_on" and act.actions[-1].data["brightness_pct"] == 30
    assert engine.next_due() == clock.t + 20
    clock.t += 21
    recs = engine.on_tick()
    assert act.actions[-1].service == "light.turn_off"
    assert any("nobody came back" in r.reason for r in recs) and engine.next_due() is None


def test_soft_off_restores_when_someone_comes_back() -> None:
    engine, store, act, clock, _ = make(soft_off_s=20)
    store.attrs[LIGHT] = {"brightness": 200}
    _vacancy_off(engine, store, clock)
    clock.t += 5
    store.values.update({OCC: 1.0, VAC: 0.0})
    engine.on_observation(motion(clock))
    restore = [a for a in act.actions if a.data.get("brightness") == 200]
    assert restore and engine.next_due() is None and engine.vacancy_scales() == {"kitchen": 1.25}
    assert all(a.service != "light.turn_off" for a in act.actions)


def test_soft_off_cancelled_by_person_brightness_change() -> None:
    engine, store, act, clock, outcomes = make(soft_off_s=30)
    store.attrs[LIGHT] = {"brightness": 255}
    _vacancy_off(engine, store, clock)
    clock.t += 8
    recs = engine.on_observation(light(clock, "on", "on", {"brightness": 230}))
    assert recs and recs[0].status == "skipped:override" and engine.next_due() is None
    assert "reon" in kinds(outcomes)
    clock.t += 30
    engine.on_tick()
    assert all(a.service != "light.turn_off" for a in act.actions)


def test_already_dim_light_turns_off_directly() -> None:
    engine, store, act, clock, _ = make(soft_off_s=20)
    store.attrs[LIGHT] = {"brightness": 40}
    _vacancy_off(engine, store, clock)
    assert act.actions[-1].service == "light.turn_off"


# ------------------------------------------------------------------ brightness overrides

def test_transition_reports_toward_target_are_not_overrides() -> None:
    engine, store, act, clock, outcomes = make()
    engine.on_observation(motion(clock))  # turn_on at 80 %
    for pct in (20, 50, 75):
        clock.t += 1
        assert engine.on_observation(light(clock, "on", "on", {"brightness_pct": pct})) == []
    assert "overridden" not in kinds(outcomes)


def test_person_dimming_after_settle_is_an_override() -> None:
    engine, store, act, clock, outcomes = make()
    engine.on_observation(motion(clock))
    clock.t += 20
    recs = engine.on_observation(light(clock, "on", "on", {"brightness_pct": 30}))
    assert recs[0].status == "skipped:override" and "30%" in recs[0].reason
    assert kinds(outcomes)[-1] == "overridden" and outcomes[-1].person_state == "brightness:30"
    assert LIGHT in engine.holds()


# ------------------------------------------------------------------ persistence

def test_export_and_restore_state() -> None:
    engine, store, act, clock, _ = make(override_backoff_s=1000, breaker_count=1)
    engine.on_observation(motion(clock))
    clock.t += 5
    engine.on_observation(light(clock, "off", "on"))
    engine._grow_vacancy("kitchen", 2.0)
    state = engine.export_state()
    other, *_ = make()
    other._clock = clock
    other.restore_state(state)
    assert LIGHT in other.holds() and LIGHT in other.breakers()
    assert other.vacancy_scales() == {"kitchen": 2.0}
    other.restore_state({"holds": "junk", "vacancy_scale": {"x": 99}})  # ignored, no raise


def test_person_switching_off_during_soft_off_is_not_an_override() -> None:
    engine, store, act, clock, outcomes = make(soft_off_s=20)
    store.attrs[LIGHT] = {"brightness": 255}
    _vacancy_off(engine, store, clock)
    clock.t += 3
    recs = engine.on_observation(light(clock, "off", "on"))
    assert all(r.status != "skipped:override" for r in recs) and "overridden" not in kinds(outcomes)
    assert engine.next_due() is None


# ------------------------------------------------------------------ anti-flap

def test_engine_refuses_to_oscillate_a_light() -> None:
    state = {"on": True}

    def flip(x: dict) -> Outcome:
        svc = "light.turn_off" if state["on"] else "light.turn_on"
        return Outcome(ON_ROOT, [ResolvedAction(svc, LIGHT)], [Step(ON_ROOT, 0, svc, 0.99)])

    engine, store, act, clock, _ = make(compiled=Compiled(decide=flip), min_interval_s=1)
    statuses = []
    for _ in range(4):
        store.states[LIGHT] = "on" if state["on"] else "off"
        recs = engine.on_tick()
        statuses.append(recs[0].status if recs else None)
        if recs and recs[0].status == "acted":
            state["on"] = not state["on"]
        clock.t += 30
    assert statuses[:3] == ["acted", "acted", "skipped:flap"]
    assert LIGHT in engine.holds() and len(act.actions) == 2


def test_person_change_resets_flap_history_and_return_after_vacancy_is_allowed() -> None:
    engine, store, act, clock, _ = make()
    engine.on_observation(motion(clock))  # on
    store.states[LIGHT] = "on"
    clock.t += 60
    store.values.update({OCC: 0.0, VAC: 700.0})
    engine.on_tick()  # off
    store.states[LIGHT] = "off"
    clock.t += 30
    store.values.update({OCC: 1.0, VAC: 0.0})
    # without the room's area known, a third alternation inside 5 min is refused
    recs = engine.on_observation(motion(clock))
    assert recs[0].status == "skipped:flap"
    engine.clear_hold(LIGHT)
    engine.on_observation(light(clock, "on", "off"))  # a person acts: history reset
    store.states[LIGHT] = "off"
    clock.t += 400  # past the manual hold
    recs = engine.on_observation(motion(clock))
    assert recs[0].status == "acted"


def test_walking_back_in_after_vacancy_off_is_not_a_flap() -> None:
    engine, store, act, clock, _ = make(target_areas={LIGHT: "kitchen"})
    engine.on_observation(motion(clock))  # on
    store.states[LIGHT] = "on"
    clock.t += 60
    store.values.update({OCC: 0.0, VAC: 700.0})
    engine.on_tick()  # off
    store.states[LIGHT] = "off"
    clock.t += 30
    store.values.update({OCC: 1.0, VAC: 0.0})
    assert engine.on_observation(motion(clock))[0].status == "acted"  # someone is there: allowed


def test_hourly_action_cap_trips_breaker() -> None:
    from custom_components.automation_advisor.realtime.engine import MAX_ACTIONS_PER_HOUR

    engine, store, act, clock, _ = make(min_interval_s=0)
    for i in range(MAX_ACTIONS_PER_HOUR + 1):
        engine._record_engine_action(LIGHT, None, clock.t + i)
    assert LIGHT in engine.breakers()


def test_unknown_or_unavailable_target_is_never_acted_on() -> None:
    engine, store, act, clock, _ = make()
    for state in (None, "unknown", "unavailable"):
        store.states[LIGHT] = state
        recs = engine.on_observation(motion(clock))
        assert recs[0].status == "skipped:unknown_state" and act.actions == []
        clock.t += 61
    store.states[LIGHT] = "off"
    assert engine.on_observation(motion(clock))[0].status == "acted"

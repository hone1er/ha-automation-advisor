"""Real-time engine hot path and actuators, with a fake compiled graph and a fake context store."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from pytest_homeassistant_custom_component.common import async_mock_service
import pytest

from homeassistant.core import HomeAssistant

from custom_components.automation_advisor.realtime.actuator import HassActuator, RecordingActuator
from custom_components.automation_advisor.realtime.contract import (
    Decision,
    DecisionGraph,
    EngineSettings,
    Observation,
    Outcome,
    ResolvedAction,
    Step,
)
from custom_components.automation_advisor.realtime.engine import Engine

ROOT = "light:light.kitchen"
MOTION = "binary_sensor.kitchen_motion"
LIGHT = "light.kitchen"


class FakeStore:
    def __init__(self) -> None:
        self.states: dict[str, str | None] = {}
        self.updates: list[Observation] = []
        self.deps = {"area_occupied:kitchen": {MOTION}, "area_dark:kitchen": {"sensor.kitchen_lux"},
                     "time.hour": set()}

    def update(self, obs: Observation) -> None:
        self.updates.append(obs)
        self.states[obs.entity_id] = obs.state

    def features(self, names: Sequence[str], now: float) -> dict[str, float]:
        return {n: 1.0 for n in names}

    def entities_for(self, name: str) -> set[str]:
        return set(self.deps.get(name, set()))

    def state(self, entity_id: str) -> str | None:
        return self.states.get(entity_id)

    def attributes(self, entity_id: str) -> dict[str, Any]:
        return {}


def turn_on_outcome(root: str = ROOT) -> Outcome:
    return Outcome(root=root, actions=[ResolvedAction("light.turn_on", LIGHT, {"brightness_pct": 80})],
                   trace=[Step(root, 0, "turn_on", 0.9)])


class FakeCompiled:
    """The compiled-graph API the engine relies on."""

    def __init__(self, roots: dict[str, tuple[str | None, list[str]]],
                 decide: Callable[[str], Outcome] | None = None, version: int = 1) -> None:
        self.roots = list(roots)
        decisions = {r: Decision(id=r, kind="classifier", model={}, target=t) for r, (t, _) in roots.items()}
        self.graph = DecisionGraph(decisions=decisions, roots=self.roots, version=version, source="test")
        self._triggers = {r: trig for r, (_, trig) in roots.items()}
        self.decide = decide or turn_on_outcome
        self.calls: list[str] = []

    def triggers(self, root: str) -> list[str]:
        return self._triggers[root]

    def evaluate(self, root: str, features_fn) -> Outcome:
        self.calls.append(root)
        features_fn(self._triggers[root])
        return self.decide(root)


class Clock:
    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def make(decide=None, roots=None, clock=None, **settings):
    store, act, clock = FakeStore(), RecordingActuator(), clock or Clock()
    store.states[LIGHT] = "off"
    compiled = FakeCompiled(roots or {ROOT: (LIGHT, ["area_occupied:kitchen", "area_dark:kitchen"])}, decide)
    engine = Engine(store, act, EngineSettings(**{"enabled": True, **settings}), clock=clock,
                    compiler=lambda g: compiled)
    engine.load(compiled.graph)
    return engine, store, act, clock, compiled


def motion(clock: Clock, state: str = "on", **kw) -> Observation:
    return Observation(MOTION, state, {}, clock.t, old_state="off" if state == "on" else "on", **kw)


def light_obs(clock: Clock, state: str, old: str, **kw) -> Observation:
    return Observation(LIGHT, state, {}, clock.t, old_state=old, **kw)


def test_motion_in_dark_area_acts_once_with_latency() -> None:
    engine, store, act, clock, compiled = make()
    obs = motion(clock)
    clock.t += 0.004  # 4 ms between the event and the engine running
    recs = engine.on_observation(obs)
    assert [a.service for a in act.actions] == ["light.turn_on"]
    assert act.actions[0].entity_id == LIGHT and act.actions[0].data == {"brightness_pct": 80}
    assert len(recs) == 1 and recs[0].status == "acted" and recs[0].trigger == MOTION
    assert recs[0].latency_ms == pytest.approx(4.0)
    assert list(engine.records) == recs
    assert compiled.calls == [ROOT]
    assert engine.stats()["acted"] == 1


def test_disabled_keeps_store_current_without_calls() -> None:
    engine, store, act, clock, compiled = make(enabled=False)
    assert engine.on_observation(motion(clock)) == []
    assert store.states[MOTION] == "on" and act.actions == [] and compiled.calls == []


def test_own_context_change_is_not_reevaluated() -> None:
    engine, store, act, clock, compiled = make()
    engine.on_observation(motion(clock))
    ctx = act.ids[0]
    clock.t += 0.5
    assert engine.on_observation(light_obs(clock, "on", "off", context_id=ctx)) == []
    assert engine.on_observation(light_obs(clock, "on", "on", parent_id=ctx)) == []
    assert store.states[LIGHT] == "on" and compiled.calls == [ROOT]
    assert engine.holds() == {}


def test_own_context_expires_after_ten_minutes() -> None:
    engine, store, act, clock, compiled = make(manual_hold_s=60)
    engine.on_observation(motion(clock))
    clock.t += 601
    engine.on_observation(light_obs(clock, "off", "on", context_id=act.ids[0]))
    assert LIGHT in engine.holds()  # no longer recognised as the engine's own change


def test_reentrant_state_write_during_execute_is_own() -> None:
    """An eager service can write state before execute() returns its context id."""
    roots = {ROOT: (LIGHT, ["area_occupied:kitchen", "on:light.kitchen"])}
    engine, store, _, clock, compiled = make(roots=roots)
    store.deps["on:light.kitchen"] = {LIGHT}
    engine.reindex()

    class Reentrant(RecordingActuator):
        def execute(self, action):
            engine.on_observation(light_obs(clock, "on", "off", context_id="not-yet-known"))
            return super().execute(action)

    engine.actuator = Reentrant()
    recs = engine.on_observation(motion(clock))
    assert [r.status for r in recs] == ["acted"]
    assert compiled.calls == [ROOT] and engine.holds() == {}


def test_user_reversal_backs_off_until_expiry() -> None:
    engine, store, act, clock, _ = make(override_window_s=90, override_backoff_s=1800, min_interval_s=0)
    engine.on_observation(motion(clock))
    clock.t += 30
    recs = engine.on_observation(light_obs(clock, "off", "on"))  # wall switch, fresh context
    assert [r.status for r in recs] == ["skipped:override"]
    assert engine.holds() == {LIGHT: pytest.approx(clock.t + 1800)}
    clock.t += 60
    recs = engine.on_observation(motion(clock))
    assert [r.status for r in recs] == ["skipped:hold"] and len(act.actions) == 1
    clock.t += 1800
    recs = engine.on_observation(motion(clock))
    assert [r.status for r in recs] == ["acted"] and len(act.actions) == 2
    assert engine.stats()["skipped"]["override"] == 1


def test_quick_reversal_carrying_engine_context_is_an_override() -> None:
    """HA reuses the last service context on an entity for ~5 s, so a fast reversal looks 'own'."""
    engine, store, act, clock, _ = make()
    engine.on_observation(motion(clock))
    clock.t += 2
    recs = engine.on_observation(light_obs(clock, "off", "on", context_id=act.ids[0]))
    assert [r.status for r in recs] == ["skipped:override"] and LIGHT in engine.holds()


def test_cover_transitional_states_are_not_holds_but_reversal_is() -> None:
    cover = "cover.blind"

    def decide(root: str) -> Outcome:
        return Outcome(root, actions=[ResolvedAction("cover.open_cover", cover)], trace=[Step(root, 0, "open")])

    engine, store, act, clock, _ = make(decide=decide, roots={"c": (cover, ["area_occupied:kitchen"])})
    store.states[cover] = "closed"
    engine.on_observation(motion(clock))
    assert len(act.actions) == 1
    clock.t += 1
    assert engine.on_observation(Observation(cover, "opening", {}, clock.t, old_state="closed")) == []
    clock.t += 10
    assert engine.on_observation(Observation(cover, "open", {}, clock.t, old_state="opening")) == []
    assert engine.holds() == {}
    clock.t += 5
    recs = engine.on_observation(Observation(cover, "closing", {}, clock.t, old_state="open"))
    assert [r.status for r in recs] == ["skipped:override"]


def test_late_confirmation_with_fresh_context_is_not_a_hold() -> None:
    engine, store, act, clock, _ = make()
    engine.on_observation(motion(clock))
    clock.t += 3
    assert engine.on_observation(light_obs(clock, "on", "off")) == []
    assert engine.holds() == {}


def test_manual_change_holds_target() -> None:
    engine, store, act, clock, _ = make(manual_hold_s=300)
    store.states[LIGHT] = "on"
    engine.on_observation(light_obs(clock, "off", "on"))  # user turns it off by hand
    assert engine.holds() == {LIGHT: clock.t + 300}
    clock.t += 10
    assert [r.status for r in engine.on_observation(motion(clock))] == ["skipped:hold"]
    assert act.actions == []
    clock.t += 300
    assert [r.status for r in engine.on_observation(motion(clock))] == ["acted"]


def test_availability_and_attribute_changes_do_not_hold() -> None:
    engine, *_ = make()
    clock = engine._clock
    engine.on_observation(light_obs(clock, "unavailable", "off"))
    engine.on_observation(light_obs(clock, "off", "unavailable"))
    engine.on_observation(light_obs(clock, "off", "off"))
    engine.on_observation(Observation(LIGHT, "off", {}, clock.t, old_state=None))
    assert engine.holds() == {}


def test_clear_hold() -> None:
    engine, store, act, clock, _ = make()
    store.states[LIGHT] = "on"
    engine.on_observation(light_obs(clock, "off", "on"))
    engine.clear_hold(LIGHT)
    assert engine.holds() == {}
    assert [r.status for r in engine.on_observation(motion(clock))] == ["acted"]


def test_rate_limit_per_entity() -> None:
    engine, store, act, clock, _ = make(min_interval_s=5)
    engine.on_observation(motion(clock))
    store.states[LIGHT] = "off"  # pretend it was turned off by something the engine ignores
    clock.t += 2
    assert [r.status for r in engine.on_observation(motion(clock))] == ["skipped:rate"]
    clock.t += 4
    assert [r.status for r in engine.on_observation(motion(clock))] == ["acted"]
    assert len(act.actions) == 2


def test_already_in_state_is_dropped_and_not_logged() -> None:
    engine, store, act, clock, _ = make()
    store.states[LIGHT] = "on"
    assert engine.on_observation(motion(clock)) == []
    assert act.actions == [] and engine.stats()["skipped"]["in_state"] == 1


def test_shadow_mode_logs_without_calling() -> None:
    engine, store, act, clock, _ = make(shadow=True)
    recs = engine.on_observation(motion(clock))
    assert [r.status for r in recs] == ["shadow"] and recs[0].actions[0].service == "light.turn_on"
    assert act.actions == [] and engine.stats()["shadow"] == 1


@pytest.mark.parametrize("key", ["excluded", "blocked"])
def test_excluded_and_blocked_targets_are_skipped(key: str) -> None:
    engine, store, act, clock, compiled = make(**{key: frozenset({LIGHT})}, shadow_blocked=False)
    assert engine.on_observation(motion(clock)) == []
    assert act.actions == [] and compiled.calls == [] and engine.stats()["skipped"][key] == 1


def test_abstain_logging_rules() -> None:
    plain_noop = Outcome(ROOT, trace=[Step(ROOT, 0, "noop", 0.95)], abstained=True, reason="noop")
    deep_noop = Outcome(ROOT, trace=[Step(ROOT, 0, "dim", 0.9), Step("dim", 1, "noop", 0.8)],
                        abstained=True, reason="noop")
    low_conf = Outcome(ROOT, trace=[Step(ROOT, 0, "turn_on", 0.4)], abstained=True, reason="low_confidence")
    outcomes = iter([plain_noop, deep_noop, low_conf])
    engine, store, act, clock, _ = make(decide=lambda root: next(outcomes))
    assert engine.on_observation(motion(clock)) == []
    assert [r.status for r in engine.on_observation(motion(clock))] == ["abstained"]
    recs = engine.on_observation(motion(clock))
    assert recs[0].status == "abstained" and recs[0].reason == "low_confidence"
    assert len(engine.records) == 2 and engine.stats()["abstained"] == 3
    assert engine.stats()["evaluations"] == 3


def test_tick_evaluates_time_dependent_roots_only() -> None:
    roots = {ROOT: (LIGHT, ["area_occupied:kitchen"]), "light:light.porch": ("light.porch", ["time.hour"])}

    def decide(root: str) -> Outcome:
        return Outcome(root, actions=[ResolvedAction("light.turn_on", "light.porch")], trace=[Step(root, 0, "on")])

    engine, store, act, clock, compiled = make(decide=decide, roots=roots)
    store.states["light.porch"] = "off"
    recs = engine.on_tick()
    assert compiled.calls == ["light:light.porch"]
    assert [(r.status, r.trigger) for r in recs] == [("acted", "tick")]
    assert act.actions[0].entity_id == "light.porch"


def test_evaluate_error_is_recorded_not_raised() -> None:
    def boom(root: str) -> Outcome:
        raise RuntimeError("bad model")

    engine, store, act, clock, _ = make(decide=boom)
    recs = engine.on_observation(motion(clock))
    assert recs[0].status == "skipped:error" and "bad model" in recs[0].reason


def test_load_keeps_old_graph_on_compile_error_and_dedupes_roots() -> None:
    engine, store, act, clock, compiled = make()

    def failing(graph):
        raise ValueError("invalid graph")

    engine._compiler = failing
    with pytest.raises(ValueError):
        engine.load(DecisionGraph(decisions={}, roots=[]))
    assert engine.graph is compiled.graph
    # the root reads two features that both map to the motion sensor: evaluated once
    store.deps["area_dark:kitchen"] = {MOTION}
    engine.reindex()
    engine.on_observation(motion(clock))
    assert compiled.calls == [ROOT]


def test_reindex_picks_up_new_area_entities() -> None:
    engine, store, act, clock, compiled = make()
    store.deps["area_occupied:kitchen"] = {MOTION, "binary_sensor.kitchen_presence"}
    engine.on_observation(Observation("binary_sensor.kitchen_presence", "on", {}, clock.t, old_state="off"))
    assert compiled.calls == []
    engine.reindex()
    engine.on_observation(Observation("binary_sensor.kitchen_presence", "on", {}, clock.t, old_state="off"))
    assert compiled.calls == [ROOT]


def test_stats_percentiles(monkeypatch: pytest.MonkeyPatch) -> None:
    from custom_components.automation_advisor.realtime import engine as engine_mod

    engine, store, act, clock, _ = make(decide=lambda r: Outcome(r, abstained=True, reason="noop"))
    ticks = iter(x for i in range(1, 101) for x in (0.0, i / 1000))  # durations 1..100 ms
    monkeypatch.setattr(engine_mod.time, "perf_counter", lambda: next(ticks))
    for _ in range(100):
        engine.on_observation(motion(clock))
    stats = engine.stats()
    assert stats["evaluations"] == 100
    assert stats["p50_ms"] == pytest.approx(51.0, abs=1)
    assert stats["p95_ms"] == pytest.approx(95.0, abs=1)
    assert stats["max_ms"] == pytest.approx(100.0)
    assert stats["graph_version"] == 1 and stats["graph_source"] == "test" and stats["roots"] == 1


def test_set_settings_resizes_log() -> None:
    engine, store, act, clock, _ = make(min_interval_s=0)
    for _ in range(5):
        store.states[LIGHT] = "off"
        engine.on_observation(motion(clock))
    engine.set_settings(EngineSettings(enabled=True, log_size=2, min_interval_s=0))
    assert len(engine.records) == 2


async def test_hass_actuator_calls_service_with_context(hass: HomeAssistant) -> None:
    calls = async_mock_service(hass, "light", "turn_on")
    actuator = HassActuator(hass)
    ctx_id = actuator.execute(ResolvedAction("light.turn_on", LIGHT, {"brightness_pct": 40}))
    await hass.async_block_till_done()
    assert len(calls) == 1
    assert calls[0].context.id == ctx_id
    assert calls[0].data == {"entity_id": LIGHT, "brightness_pct": 40}


async def test_hass_actuator_logs_failures(hass: HomeAssistant, caplog: pytest.LogCaptureFixture) -> None:
    errors = []
    actuator = HassActuator(hass, on_error=lambda action, err: errors.append(action.entity_id))
    actuator.execute(ResolvedAction("light.turn_on", LIGHT))  # no such service registered
    await hass.async_block_till_done()
    assert errors == [LIGHT] and "failed" in caplog.text


async def test_hass_actuator_eager_state_write_is_recognised_as_own(hass: HomeAssistant) -> None:
    """input_boolean writes state eagerly; the engine must not mistake that for a manual change."""
    from homeassistant.core import Event, callback
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(hass, "input_boolean", {"input_boolean": {"flag": {}}})
    entity = "input_boolean.flag"
    store = FakeStore()
    store.deps = {"on:binary_sensor.kitchen_motion": {MOTION}}
    store.states[entity] = "off"
    compiled = FakeCompiled({"b": (entity, ["on:binary_sensor.kitchen_motion"])},
                            lambda r: Outcome(r, actions=[ResolvedAction("input_boolean.turn_on", entity)]))
    engine = Engine(store, HassActuator(hass), EngineSettings(enabled=True), compiler=lambda g: compiled)
    engine.load(compiled.graph)

    @callback
    def _on_change(event: Event) -> None:
        new, old = event.data["new_state"], event.data["old_state"]
        engine.on_observation(Observation(
            new.entity_id, new.state, dict(new.attributes), new.last_changed_timestamp,
            new.context.id, new.context.parent_id, new.context.user_id, old.state if old else None))

    hass.bus.async_listen("state_changed", _on_change)
    hass.states.async_set(MOTION, "on")
    await hass.async_block_till_done()
    assert hass.states.get(entity).state == "on"
    assert [r.status for r in engine.records] == ["acted"]
    assert engine.holds() == {} and compiled.calls == ["b"]

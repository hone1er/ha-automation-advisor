"""Tests for realtime/training.py: replay of recorded history, labels, holdout and promotion."""

from __future__ import annotations

import copy
from datetime import UTC, date, datetime
import json
import math
import random

from custom_components.automation_advisor import analysis as A
from custom_components.automation_advisor.realtime import training as T
from custom_components.automation_advisor.realtime.bootstrap import build_default_graph
from custom_components.automation_advisor.realtime.context import LiveContext
from custom_components.automation_advisor.realtime.rdm import compile_graph, graph_to_dict

TZ = UTC
DAY0 = datetime(2026, 11, 1, tzinfo=TZ).timestamp()
ROOT = "light:light.kitchen"
LIGHT = "light.kitchen"
MOTION = "binary_sensor.kitchen_motion"
LUX = "sensor.kitchen_lux"


def catalog(rooms=("kitchen",)) -> dict:
    ents: dict[str, dict] = {}
    for room in rooms:
        ents[f"binary_sensor.{room}_motion"] = {"area_id": room, "device_class": "motion", "name": room}
        ents[f"sensor.{room}_lux"] = {"area_id": room, "device_class": "illuminance", "name": room}
        ents[f"light.{room}"] = {"area_id": room, "device_class": None, "name": room}
    return {"entities": ents, "areas": [{"id": r, "name": r.title()} for r in rooms]}


def weakened_base(cat: dict):
    """Bootstrap graph whose light priors never act (always a confident no-op)."""
    graph, _ = build_default_graph(cat)
    for rid in graph.roots:
        graph.decisions[rid].model["rules"] = []
    return graph


def lux_at(ts: float, rng: random.Random) -> float:
    hour = ((ts - DAY0) % 86400) / 3600
    return round(rng.uniform(150, 600) if 7 <= hour < 17 else rng.uniform(1, 12), 1)


def simulate(days: int = 14, room: str = "kitchen", visits: int = 10, seed: int = 1,
             light_cause: str = A.CAUSE_MANUAL) -> list[A.Event]:
    """A person turns the light on 3-30 s after motion only when lux < 20, stays 1-25 min and turns
    it off when leaving, 45 s before the motion sensor clears (so "off" is not predictable from
    presence). The lux sensor reports every ~30 min, never during a visit."""
    rng = random.Random(seed)
    motion, lux, light = f"binary_sensor.{room}_motion", f"sensor.{room}_lux", f"light.{room}"
    out: list[A.Event] = []
    cur_lux = 5.0
    t = DAY0 + 60
    end = DAY0 + days * 86400
    lux_times = []
    while t < end:
        lux_times.append(t)
        t += 1800 + rng.uniform(-120, 120)
    visit_times = sorted(DAY0 + d * 86400 + rng.uniform(0, 86400 - 600)
                         for d in range(days) for _ in range(visits))
    visits_kept: list[tuple[float, float]] = []
    last_end = 0.0
    for vt in visit_times:
        if vt >= last_end + 60:
            dur = rng.uniform(60, 1500)
            visits_kept.append((vt, dur))
            last_end = vt + dur + 45
    # the lux sensor does not report during a visit (the person decided on arrival)
    lux_series: list[tuple[float, float]] = []
    for lt in lux_times:
        if any(vt <= lt <= vt + dur + 45 for vt, dur in visits_kept):
            continue
        new = lux_at(lt, rng)
        out.append(A.Event(lt, lux, str(cur_lux), str(new), A.CAUSE_OTHER))
        lux_series.append((lt, new))
        cur_lux = new
    light_on = False
    for vt, dur in visits_kept:
        reports = [v for ts, v in lux_series if ts <= vt]
        cur_lux = reports[-1] if reports else 5.0
        out.append(A.Event(vt, motion, "off", "on", A.CAUSE_OTHER))
        if cur_lux < 20 and not light_on:
            on_t = vt + rng.uniform(3, 30)
            out.append(A.Event(on_t, light, "off", "on", light_cause))
            out.append(A.Event(vt + dur, light, "on", "off", light_cause))
        out.append(A.Event(vt + dur + 45, motion, "on", "off", A.CAUSE_OTHER))
    out.sort(key=lambda e: e.ts)
    return out


def train(events, cat=None, base=None, **kw):
    cat = cat or catalog()
    base = base if base is not None else weakened_base(cat)
    now = max(e.ts for e in events) + 60 if events else DAY0
    return T.train_graph(events, base, cat, TZ, now, **kw)


def features_fn(values: dict[str, float], hour: float):
    def fn(keys):
        out = {}
        for k in keys:
            if k in values:
                out[k] = values[k]
            elif k == "time.hour":
                out[k] = hour
            elif k == "time.sin_day":
                out[k] = math.sin(2 * math.pi * hour / 24)
            elif k == "time.cos_day":
                out[k] = math.cos(2 * math.pi * hour / 24)
        return out
    return fn


# ------------------------------------------------------------------------------- promotion


def test_trained_model_promoted_and_turns_on_in_the_dark():
    events = simulate()
    graph, report = train(events)
    json.dumps(report)  # JSON-serialisable
    rep = report["roots"][ROOT]
    assert graph is not None, report
    assert report["ok"] and report["promoted"] == [ROOT]
    assert rep["promoted"] is True
    assert graph.source == "trained"
    model = graph.decisions[ROOT].model
    assert model["type"] == "blend" and model["k"] == 50.0
    assert model["prior"]["type"] == "prior"
    assert set(model["learned"]["labels"]) == {"turn_on", "turn_off", "noop"}
    trained, prior = rep["holdout"]["trained"], rep["holdout"]["prior"]
    assert trained["per_label"]["turn_on"]["f1"] >= 0.8
    assert trained["action_f1"] > prior["action_f1"]
    assert trained["false_actions"] <= prior["false_actions"]
    assert rep["positives"]["turn_on"] >= 50
    # brightness regressor untouched
    assert graph.decisions["brightness:light.kitchen"].model["type"] == "prior"

    compiled = compile_graph(graph)
    dark = {"area_occupied:kitchen": 1.0, "area_dark:kitchen": 1.0, f"on:{LIGHT}": 0.0,
            "area_vacant_s:kitchen": 0.0, f"num:{LUX}": 4.0}
    out = compiled.evaluate(ROOT, features_fn(dark, 21.0))
    assert [a.service for a in out.actions] == ["light.turn_on"], out
    bright = {**dark, "area_dark:kitchen": 0.0, f"num:{LUX}": 400.0}
    assert compiled.evaluate(ROOT, features_fn(bright, 12.0)).actions == []
    vacant = {**dark, "area_occupied:kitchen": 0.0, "area_vacant_s:kitchen": 900.0}
    assert compiled.evaluate(ROOT, features_fn(vacant, 21.0)).actions == []
    # someone is in the lit room: never switch it off on them (the engine's own turn-on sets no hold)
    lit = {**dark, f"on:{LIGHT}": 1.0}
    for hour in (19.0, 21.0, 23.5, 3.0):
        assert compiled.evaluate(ROOT, features_fn(lit, hour)).actions == []
    assert trained["per_label"]["turn_off"]["predicted"] == 0


def test_retraining_does_not_nest_blends():
    cat = catalog()
    base = weakened_base(cat)
    prior = base.decisions[ROOT].model
    useless = {"type": "logistic", "inputs": ["time.hour"], "labels": ["turn_on", "turn_off", "noop"],
               "weights": {"turn_on": [0.0], "turn_off": [0.0], "noop": [0.0]},
               "bias": {"turn_on": 0.0, "turn_off": 0.0, "noop": 3.0}}
    base.decisions[ROOT].model = {"type": "blend", "kind": "classifier", "prior": prior,
                                  "learned": useless, "n": 100.0, "k": 50.0}
    graph, report = train(simulate(), cat=cat, base=base)
    rep = report["roots"][ROOT]
    assert rep["current_model"] == "blend"
    assert graph is not None, rep
    model = graph.decisions[ROOT].model
    assert model["prior"] == prior  # the rule prior, not the previous blend
    assert model["learned"]["type"] == "logistic" and model["learned"] != useless


def test_good_prior_is_kept_when_training_does_not_beat_it():
    events = simulate()
    cat = catalog()
    base, _ = build_default_graph(cat)  # the real bootstrap prior already does this
    graph, report = train(events, cat=cat, base=base)
    rep = report["roots"][ROOT]
    prior = rep["holdout"]["prior"]
    assert prior["per_label"]["turn_on"]["f1"] > 0.8
    trained = rep["holdout"]["trained"]
    beats = trained["action_f1"] > prior["action_f1"] and trained["false_actions"] <= prior["false_actions"]
    assert (graph is not None) == beats == rep["promoted"], rep["reason"]


def test_worse_model_is_not_promoted(monkeypatch):
    """A learned model that gets people's actions wrong loses to a good prior."""
    cat = catalog()
    base, _ = build_default_graph(cat)
    real = T.train_logistic

    def flipped(X, y, *args, **kw):  # learn the opposite of what people did
        swap = {"turn_on": "turn_off", "turn_off": "turn_on"}
        return real(X, [swap.get(v, v) for v in y], *args, **kw)

    monkeypatch.setattr(T, "train_logistic", flipped)
    graph, report = train(simulate(), cat=cat, base=base)
    rep = report["roots"][ROOT]
    assert graph is None and rep["promoted"] is False
    # the flipped actions all hit "already in that state", so it never acts: F1 0 < the prior's
    assert rep["holdout"]["trained"]["action_f1"] < rep["holdout"]["prior"]["action_f1"]
    assert "not better" in rep["reason"]


# ------------------------------------------------------------------------------- labels


def test_automation_caused_changes_produce_no_labels():
    events = simulate(light_cause=A.CAUSE_AUTOMATION)
    events += [A.Event(e.ts + 0.5, "automation.kitchen_light", None, "triggered", A.CAUSE_OTHER)
               for e in events if e.entity_id == LIGHT]
    graph, report = train(events)
    rep = report["roots"][ROOT]
    assert graph is None
    assert sum(rep["positives"].values()) == 0
    assert rep["censored"] > 0
    assert "too few person actions" in rep["reason"]


def _replay(events, cat=None, base=None):
    cat = cat or catalog()
    base = base if base is not None else weakened_base(cat)
    ents = cat["entities"]
    area_of = {e: i["area_id"] for e, i in ents.items()}
    classes = {e: i.get("device_class") for e, i in ents.items()}
    lux = {"kitchen": [LUX]}
    compiled = compile_graph(base)
    roots = [T._root_spec(r, base.decisions[r], compiled, lux, area_of) for r in base.roots]
    obs, manual = T._stream(events, [], max(e.ts for e in events) + 1)
    T._replay(obs, manual, roots, LiveContext(TZ, area_of, classes), TZ, 120.0)
    return roots[0]


def test_no_label_leakage_features_before_the_action_see_the_light_off():
    events = simulate(days=3)
    root = _replay(events)
    on_times = {e.ts for e in events if e.entity_id == LIGHT and e.new == "on"}
    pre = [s for s in root.samples if s[0] in on_times]
    assert pre and len(pre) == len(on_times)
    for _, x, label, *_ in pre:
        assert label == "turn_on"
        assert x[f"on:{LIGHT}"] == 0.0
        assert x["area_occupied:kitchen"] == 1.0
    off_times = {e.ts for e in events if e.entity_id == LIGHT and e.new == "off"}
    for ts, x, label, *_ in root.samples:
        if ts in off_times:
            assert label == "turn_off" and x[f"on:{LIGHT}"] == 1.0


def test_motion_moment_labelled_by_the_following_manual_action():
    t0 = DAY0 + 20 * 3600
    events = [
        A.Event(t0, LUX, "8", "5", A.CAUSE_OTHER),
        A.Event(t0 + 100, MOTION, "off", "on", A.CAUSE_OTHER),
        A.Event(t0 + 110, LIGHT, "off", "on", A.CAUSE_USER),
        A.Event(t0 + 2000, MOTION, "on", "off", A.CAUSE_OTHER),
        A.Event(t0 + 9000, MOTION, "off", "on", A.CAUSE_OTHER),  # nobody acts: noop
        A.Event(t0 + 9500, LIGHT, "on", "off", A.CAUSE_AUTOMATION),  # outside the window
    ]
    root = _replay(events)
    by_ts = {s[0]: s[2] for s in root.samples}
    assert by_ts[t0 + 100] == "turn_on"
    assert by_ts[t0 + 110] == "turn_on"
    assert by_ts[t0 + 9000] == "noop"
    assert t0 + 9500 not in by_ts  # automation change: censored, not a label
    # the motion moment saw the room occupied, the light off (seeded from the first event's old)
    x = next(s[1] for s in root.samples if s[0] == t0 + 100)
    assert x["area_occupied:kitchen"] == 1.0 and x[f"on:{LIGHT}"] == 0.0 and x["area_dark:kitchen"] == 1.0 and f"num:{LUX}" not in x


def test_moment_censored_when_an_automation_acts_first():
    t0 = DAY0 + 20 * 3600
    events = [
        A.Event(t0 + 100, MOTION, "off", "on", A.CAUSE_OTHER),
        A.Event(t0 + 105, LIGHT, "off", "on", A.CAUSE_AUTOMATION),
        A.Event(t0 + 150, LIGHT, "on", "off", A.CAUSE_MANUAL),  # reversal by a person
    ]
    root = _replay(events)
    by_ts = {s[0]: s[2] for s in root.samples}
    assert t0 + 100 not in by_ts and t0 + 105 not in by_ts
    assert by_ts[t0 + 150] == "turn_off"


# ------------------------------------------------------------------------------- not enough data


def test_too_little_data_returns_none_with_reason():
    events = simulate(days=2, visits=2)
    graph, report = train(events)
    assert graph is None
    assert report["ok"] is False and report["promoted"] == []
    reason = report["roots"][ROOT]["reason"]
    assert any(s in reason for s in ("too few", "day(s)", "holdout")), reason


def test_empty_and_odd_data_never_raise():
    cat = catalog()
    base = weakened_base(cat)
    graph, report = T.train_graph([], base, cat, TZ, DAY0)
    assert graph is None and report["reason"]
    odd = [A.Event(DAY0 + 1, LIGHT, None, "unavailable", A.CAUSE_MANUAL),
           A.Event(DAY0 + 2, LUX, "x", "not-a-number", A.CAUSE_OTHER),
           A.Event(float("nan"), MOTION, "off", "on", A.CAUSE_OTHER),
           A.Event(DAY0 + 3, "sensor.unknown_thing", None, "12", A.CAUSE_OTHER)]
    graph, report = T.train_graph(odd, base, cat, TZ, DAY0 + 10)
    assert graph is None
    json.dumps(report)
    graph, report = T.train_graph(simulate(days=1), base, {}, TZ, DAY0 + 86400)
    assert graph is None
    json.dumps(report)


def test_untrainable_roots_are_reported():
    cat = catalog()
    base = weakened_base(cat)
    base.decisions[ROOT].choices[0].action.service = "light.toggle"
    graph, report = train(simulate(days=4), cat=cat, base=base)
    assert graph is None
    assert report["roots"][ROOT]["reason"].startswith("not trainable")


# ------------------------------------------------------------------------------- determinism, sun, speed


def test_deterministic():
    events = simulate()
    g1, r1 = train(events)
    g2, r2 = train(list(reversed(events)))
    r1.pop("duration_s")
    r2.pop("duration_s")
    assert r1 == r2
    assert graph_to_dict(g1) == graph_to_dict(g2)


def test_synthetic_sun_observations():
    d = date(2026, 11, 1)
    rise = datetime(2026, 11, 1, 6, 30, tzinfo=TZ).timestamp()
    set_ = datetime(2026, 11, 1, 17, 0, tzinfo=TZ).timestamp()
    obs = T.synthetic_sun_observations({d: (rise, set_)}, DAY0, DAY0 + 86399, TZ)
    assert all(o.entity_id == "sun.sun" for o in obs)
    by_ts = {o.ts: o for o in obs}
    assert by_ts[rise].state == "above_horizon" and by_ts[rise].attributes["elevation"] == 0.0
    assert by_ts[set_].state == "below_horizon"
    noon = max(obs, key=lambda o: o.attributes["elevation"])
    assert 44.0 <= noon.attributes["elevation"] <= 45.0
    assert by_ts[DAY0].attributes["elevation"] == -10.0
    assert [o.ts for o in obs] == sorted(o.ts for o in obs)


def test_sun_drives_dark_in_rooms_without_lux_sensor():
    cat = catalog()
    del cat["entities"][LUX]
    events = [e for e in simulate() if e.entity_id != LUX]
    days = {DAY0 + i * 86400 for i in range(15)}
    sun = {datetime.fromtimestamp(d, TZ).date(): (d + 7 * 3600, d + 17 * 3600) for d in days}
    graph, report = train(events, cat=cat, base=weakened_base(cat), sun=sun)
    assert report["sun"] == "synthetic"
    rep = report["roots"][ROOT]
    assert rep["positives"]["turn_on"] > 0
    assert graph is not None, rep


def test_busy_home_trains_in_seconds():
    rooms = tuple(f"room{i}" for i in range(8))
    cat = catalog(rooms)
    events: list[A.Event] = []
    for i, room in enumerate(rooms):
        events += simulate(room=room, visits=40, seed=10 + i)
    rng = random.Random(5)
    noise = 50_000 - len(events)
    for j in range(max(noise, 0)):
        eid = f"sensor.temp_{j % 20}"
        cat["entities"].setdefault(eid, {"area_id": rooms[j % 8], "device_class": "temperature"})
        events.append(A.Event(DAY0 + rng.uniform(0, 14 * 86400), eid, "20.0", f"{rng.uniform(18, 24):.1f}",
                              A.CAUSE_OTHER))
    assert len(events) >= 50_000
    events.sort(key=lambda e: e.ts)
    graph, report = train(events, cat=cat, base=weakened_base(cat))
    assert report["duration_s"] < 30.0, report["duration_s"]  # ~3 s on a laptop; CI runners are slower
    assert len(report["roots"]) == 8
    assert graph is not None and len(report["promoted"]) == 8, report["promoted"]


def test_base_graph_is_not_mutated():
    cat = catalog()
    base = weakened_base(cat)
    before = copy.deepcopy(graph_to_dict(base))
    train(simulate(), cat=cat, base=base)
    assert graph_to_dict(base) == before


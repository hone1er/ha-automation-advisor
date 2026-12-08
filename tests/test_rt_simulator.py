"""Tests for realtime/simulator.py: fake-clock real-Engine simulation and graph comparison."""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path
import pytest

from custom_components.automation_advisor.analysis import CAUSE_AUTOMATION, CAUSE_MANUAL, Event
from custom_components.automation_advisor.archive import Archive
from custom_components.automation_advisor.realtime.bootstrap import build_default_graph
from custom_components.automation_advisor.realtime.contract import (
    ActionSpec,
    Choice,
    Decision,
    DecisionGraph,
    EngineSettings,
)
from custom_components.automation_advisor.realtime.models import PosteriorClassifier, model_from_dict
from custom_components.automation_advisor.realtime.simulator import (
    compare_graphs,
    infer_catalog_from_events,
    simulate_graph,
)

UTC = timezone.utc


def _catalog():
    return {
        "areas": [{"id": "kitchen", "name": "Kitchen"}],
        "devices": [],
        "entities": {
            "binary_sensor.kitchen_motion": {
                "name": "Kitchen Motion",
                "area_id": "kitchen",
                "device_class": "motion",
            },
            "light.kitchen": {
                "name": "Kitchen Light",
                "area_id": "kitchen",
                "device_class": None,
            },
        },
    }


def _sun_for(days: list[date]) -> dict[date, tuple[float, float]]:
    out = {}
    for d in days:
        rise = datetime(d.year, d.month, d.day, 7, 0, tzinfo=UTC).timestamp()
        sset = datetime(d.year, d.month, d.day, 18, 0, tzinfo=UTC).timestamp()
        out[d] = (rise, sset)
    return out


def _evening_events(num_days: int = 4) -> tuple[list[Event], dict[date, tuple[float, float]]]:
    events: list[Event] = []
    days: list[date] = []
    for i in range(num_days):
        d = date(2026, 11, 1 + i)
        days.append(d)
        t_enter = datetime(d.year, d.month, d.day, 20, 0, tzinfo=UTC).timestamp()
        events.append(Event(t_enter, "binary_sensor.kitchen_motion", "off", "on", CAUSE_MANUAL))
        events.append(Event(t_enter + 5.0, "light.kitchen", "off", "on", CAUSE_MANUAL))
        events.append(Event(t_enter + 120.0, "binary_sensor.kitchen_motion", "on", "off", CAUSE_MANUAL))
        # Person leaves light on for 45 min after leaving -> helpful auto-off opportunity
        events.append(Event(t_enter + 2820.0, "light.kitchen", "on", "off", CAUSE_MANUAL))
    return events, _sun_for(days)


def test_simulate_graph_matches_person_and_finds_helpful_off():
    cat = _catalog()
    graph, _ = build_default_graph(cat, vacancy_off_min=10)
    events, sun = _evening_events(4)
    res = simulate_graph(events, graph, cat, UTC, sun=sun)
    assert res.agreed_person == 4
    assert res.helpful_off == 4
    assert res.false_actions == 0
    assert res.saved_min > 100.0
    assert res.missed_person == 4  # the 4 manual turn-offs 45m later were after engine already turned off
    assert res.p95_ms is not None and res.p95_ms < 50.0


def test_simulate_graph_detects_fast_override_and_learned_divergence():
    cat = _catalog()
    graph, _ = build_default_graph(cat, vacancy_off_min=10)
    d = date(2026, 11, 1)
    sun = _sun_for([d])
    t = datetime(d.year, d.month, d.day, 20, 0, tzinfo=UTC).timestamp()
    # Motion fires, light turns on via automation, person immediately turns it OFF within 10s
    events = [
        Event(t, "binary_sensor.kitchen_motion", "off", "on", CAUSE_MANUAL),
        Event(t + 1.0, "light.kitchen", "off", "on", CAUSE_AUTOMATION, "automation.k"),
        Event(t + 10.0, "light.kitchen", "on", "off", CAUSE_MANUAL),
    ]
    res = simulate_graph(events, graph, cat, UTC, sun=sun)
    assert res.overridden == 1
    assert len(res.examples) >= 1

    # Now wrap the root in a PosteriorClassifier that learned to noop in this bucket!
    root = graph.decisions["light:light.kitchen"]
    post = PosteriorClassifier(
        labels=["turn_on", "turn_off", "noop"],
        buckets=["area_occupied:kitchen", "area_dark:kitchen", "time.hour:4", "on:light.kitchen"],
        prior=model_from_dict(root.model),  # type: ignore[arg-type]
        prior_strength=2.0,
    )
    for _ in range(5):
        post.observe(
            {"area_occupied:kitchen": 1.0, "area_dark:kitchen": 1.0, "time.hour": 20.0, "on:light.kitchen": 0.0},
            "noop",
            weight=1.5,
        )
    cand_dec = Decision(
        id=root.id,
        kind=root.kind,
        target=root.target,
        model=post.to_dict(),
        choices=root.choices,
        min_confidence=root.min_confidence,
        triggers=root.triggers,
    )
    cand_graph = DecisionGraph(
        decisions={**graph.decisions, root.id: cand_dec},
        roots=list(graph.roots),
        source="trained",
    )
    diff = compare_graphs(events, graph, cand_graph, cat, UTC, sun=sun)
    assert diff.verdict == "improved"
    assert diff.delta_false_actions == -1


def test_simulate_against_real_mac_advisor_archive_if_present():
    db_path = Path(__file__).parents[1] / "mac_advisor/.storage/automation_advisor.db"
    if not db_path.exists():
        pytest.skip("local mac_advisor archive not present")
    arch = Archive(str(db_path))
    arch.open()
    try:
        events = arch.since(0.0)
    finally:
        arch.close()
    cat = infer_catalog_from_events(events)
    graph, _ = build_default_graph(cat, vacancy_off_min=10)
    days = {datetime.fromtimestamp(e.ts, UTC).date() for e in events}
    res = simulate_graph(events, graph, cat, UTC, sun=_sun_for(sorted(days)))
    assert res.events > 1000
    assert res.p95_ms is not None and res.p95_ms < 20.0
    # Physical ceiling invariant: saved_min can never exceed total span * number of targets!
    max_possible_min = res.days * 1440.0 * max(1, len(res.per_target))
    assert res.saved_min <= max_possible_min + 1.0


def test_simulator_cli_accepts_catalog_json(tmp_path):
    import json
    from custom_components.automation_advisor.realtime.simulator import main

    db = tmp_path / "arch.db"
    arch = Archive(str(db))
    arch.open()
    events, _ = _evening_events(2)
    arch.add(events)
    arch.close()

    cat_path = tmp_path / "catalog.json"
    cat_path.write_text(json.dumps(_catalog()), encoding="utf-8")
    assert main(["--db", str(db), "--catalog", str(cat_path), "--json"]) == 0

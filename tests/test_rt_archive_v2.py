"""Archive v2 (attr_events, decision_outcomes) and the collector's attribute capture."""

from __future__ import annotations

from pathlib import Path

from homeassistant.core import Context, HomeAssistant

from custom_components.automation_advisor import analysis as A
from custom_components.automation_advisor.archive import Archive
from custom_components.automation_advisor.collector import Collector, _LastAttrs
from custom_components.automation_advisor.realtime.contract import DecisionOutcome


def _archive(tmp_path: Path) -> Archive:
    arc = Archive(str(tmp_path / "a.db"))
    arc.open()
    return arc


def test_attr_events_roundtrip_and_filter(tmp_path: Path) -> None:
    arc = _archive(tmp_path)
    assert arc.add_attrs([(10.0, "light.a", {"brightness": 128}, "manual"),
                          (20.0, "light.b", {"color_temp_kelvin": 2700}, "user")]) == 2
    assert arc.attrs_since(0) == [(10.0, "light.a", {"brightness": 128}, "manual"),
                                  (20.0, "light.b", {"color_temp_kelvin": 2700}, "user")]
    assert [r[1] for r in arc.attrs_since(0, ["light.b"])] == ["light.b"]
    assert arc.attrs_since(0, []) == []
    assert arc.stats()["attr_events"] == 2


def test_outcomes_roundtrip_filters_and_purge(tmp_path: Path) -> None:
    arc = _archive(tmp_path)
    arc.add([A.Event(5.0, "light.a", "off", "on", "manual")])
    outs = [DecisionOutcome(ts=10.0, root="light:light.a", target="light.a", outcome="acted",
                            action="light.turn_on", features={"area_occupied:k": 1.0}, choice="turn_on",
                            shadow=True, metadata={"source": "cache"}),
            DecisionOutcome(ts=30.0, root=None, target="light.a", outcome="missed", person_state="on",
                            weight=0.5, source="replay", prior_choice="noop")]
    assert arc.add_outcomes(outs) == 2
    back = arc.outcomes_since(0)
    assert back[0] == outs[0] and back[1] == outs[1]
    assert [o.outcome for o in arc.outcomes_since(0, outcomes=["missed"])] == ["missed"]
    assert arc.outcomes_since(0, target="light.zzz") == []
    assert arc.purge(20.0) == 1
    assert [o.ts for o in arc.outcomes_since(0)] == [30.0] and arc.stats()["events"] == 0


def test_schema_upgrade_on_existing_v1_database(tmp_path: Path) -> None:
    import sqlite3

    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript("CREATE TABLE events (ts REAL NOT NULL, entity_id TEXT NOT NULL, old TEXT, "
                       "new TEXT NOT NULL, cause TEXT NOT NULL, cause_ref TEXT);"
                       "INSERT INTO events VALUES (1, 'light.a', 'off', 'on', 'manual', NULL);")
    conn.commit()
    conn.close()
    arc = Archive(str(path))
    arc.open()
    assert arc.stats()["events"] == 1 and arc.add_attrs([(2.0, "light.a", {"brightness": 1}, "m")]) == 1


def test_last_attrs_only_significant_changes() -> None:
    last = _LastAttrs()
    assert last.update("light.a", {"brightness": 100, "friendly_name": "A"}) == {"brightness": 100.0}
    assert last.update("light.a", {"brightness": 105}) is None  # < 13 steps
    assert last.update("light.a", {"brightness": 120}) == {"brightness": 120.0}
    assert last.update("light.a", {"brightness": None}) is None  # off: keep the last one
    assert last.update("climate.x", {"temperature": 21, "hvac_action": "heating"}) == {
        "temperature": 21.0, "hvac_action": "heating"}
    assert last.update("climate.x", {"temperature": 21.2, "hvac_action": "heating"}) is None
    assert last.update("binary_sensor.m", {"brightness": 1}) is None


async def test_collector_records_attributes_with_cause(hass: HomeAssistant, tmp_path: Path) -> None:
    arc = _archive(tmp_path)
    col = Collector(hass, arc, set())
    col.async_listen_local()
    hass.states.async_set("light.kitchen", "on", {"brightness": 50})
    await hass.async_block_till_done()
    hass.states.async_set("light.kitchen", "on", {"brightness": 200}, context=Context(user_id="u1"))
    hass.states.async_set("weather.home", "cloudy", {"cloud_coverage": 80, "temperature": 12})
    hass.states.async_set("weather.home", "rainy", {"cloud_coverage": 85, "temperature": 12})
    hass.states.async_set("weather.home", "rainy", {"cloud_coverage": 90, "temperature": 12.2})
    own = Context()
    col.mark_own(own.id)
    hass.states.async_set("light.kitchen", "on", {"brightness": 30}, context=own)
    await hass.async_block_till_done()
    col.record_outcome(DecisionOutcome(ts=1.0, root=None, target="light.kitchen", outcome="missed"))
    await col.async_flush()
    rows = arc.attrs_since(0)
    kitchen = [(r[2], r[3]) for r in rows if r[1] == "light.kitchen"]
    assert kitchen == [({"brightness": 200.0}, "user"), ({"brightness": 30.0}, "other")]
    weather = [r[2] for r in rows if r[1] == "weather.home"]
    # seeded from the previous state: only the condition changed, then cloud 80 -> 90 (+10)
    assert weather == [{"condition": "rainy"}, {"cloud_coverage": 90.0}]
    assert [o.outcome for o in arc.outcomes_since(0)] == ["missed"]
    await col.async_stop()

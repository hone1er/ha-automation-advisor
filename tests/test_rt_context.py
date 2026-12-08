"""Tests for realtime/context.py (LiveContext)."""

from __future__ import annotations

import math
import time
from datetime import datetime, timezone

from custom_components.automation_advisor.realtime.context import LiveContext
from custom_components.automation_advisor.realtime.contract import (
    FEATURE_CAP_S,
    ContextStore,
    Observation,
)

UTC = timezone.utc
T0 = datetime(2026, 11, 21, 14, 30, tzinfo=UTC).timestamp()  # Saturday 14:30 UTC

AREAS = {
    "binary_sensor.kitchen_motion": "kitchen",
    "binary_sensor.kitchen_occ": "kitchen",
    "sensor.kitchen_lux": "kitchen",
    "sensor.kitchen_lux2": "kitchen",
    "light.kitchen": "kitchen",
    "binary_sensor.bed_motion": "bedroom",
    "light.bedroom": "bedroom",
    "binary_sensor.hall_door": "hall",
}
CLASSES = {
    "binary_sensor.kitchen_motion": "motion",
    "binary_sensor.kitchen_occ": "occupancy",
    "sensor.kitchen_lux": "illuminance",
    "sensor.kitchen_lux2": "illuminance",
    "binary_sensor.bed_motion": "presence",
    "binary_sensor.hall_door": "door",
}


def obs(entity_id, state, ts=T0, **attrs):
    return Observation(entity_id=entity_id, state=state, attributes=attrs, ts=ts)


def ctx(**kw):
    return LiveContext(UTC, AREAS, CLASSES, **kw)


def test_protocol():
    assert isinstance(ctx(), ContextStore)


def test_time_features():
    c = ctx()
    f = c.features(["time.hour", "time.sin_day", "time.cos_day", "time.weekday", "time.is_weekend"],
                   T0)
    assert f["time.hour"] == 14.5
    assert math.isclose(f["time.sin_day"], math.sin(2 * math.pi * 14.5 / 24))
    assert math.isclose(f["time.cos_day"], math.cos(2 * math.pi * 14.5 / 24))
    assert f["time.weekday"] == 5.0 and f["time.is_weekend"] == 1.0
    monday = T0 + 2 * 86400
    assert c.features(["time.is_weekend", "time.weekday"], monday) == {
        "time.is_weekend": 0.0, "time.weekday": 0.0}


def test_time_respects_tz():
    from zoneinfo import ZoneInfo

    c = LiveContext(ZoneInfo("America/Los_Angeles"))
    assert c.features(["time.hour"], T0)["time.hour"] == 6.5  # PST = UTC-8


def test_unknown_key_absent():
    assert ctx().features(["bogus", "nope:x", "time.bogus"], T0) == {}


def test_sun():
    c = ctx()
    assert c.features(["sun.elevation", "sun.is_up"], T0) == {}
    c.update(obs("sun.sun", "above_horizon", elevation=22.5))
    assert c.features(["sun.elevation", "sun.is_up"], T0) == {"sun.elevation": 22.5, "sun.is_up": 1.0}
    c.update(obs("sun.sun", "below_horizon", elevation=-4))
    assert c.features(["sun.elevation", "sun.is_up"], T0) == {"sun.elevation": -4.0, "sun.is_up": 0.0}
    c.update(obs("sun.sun", "unavailable"))
    assert c.features(["sun.elevation", "sun.is_up"], T0) == {}


def test_weather_cloud_coverage_and_condition():
    c = ctx()
    c.update(obs("weather.home", "sunny", cloud_coverage=35, temperature=12.5))
    f = c.features(["weather.cloud", "weather.precip", "weather.temp"], T0)
    assert f == {"weather.cloud": 35.0, "weather.precip": 0.0, "weather.temp": 12.5}
    for cond, cloud, precip in [("sunny", 0, 0), ("clear-night", 0, 0), ("partlycloudy", 50, 0),
                                ("cloudy", 90, 0), ("fog", 90, 0), ("rainy", 100, 1),
                                ("pouring", 100, 1), ("snowy", 100, 1), ("lightning", 100, 0),
                                ("lightning-rainy", 100, 1), ("hail", 100, 1)]:
        c.update(obs("weather.home", cond))
        f = c.features(["weather.cloud", "weather.precip", "weather.temp"], T0)
        assert f == {"weather.cloud": cloud, "weather.precip": precip}, cond
    c.update(obs("weather.home", "exceptional"))
    assert "weather.cloud" not in c.features(["weather.cloud"], T0)
    c.update(obs("weather.home", "unavailable", cloud_coverage=10))
    assert c.features(["weather.cloud", "weather.precip", "weather.temp"], T0) == {}


def test_weather_first_seen_vs_configured():
    c = ctx()
    c.update(obs("weather.a", "sunny"))
    c.update(obs("weather.b", "rainy"))
    assert c.features(["weather.precip"], T0) == {"weather.precip": 0.0}
    assert c.entities_for("weather.cloud") == {"weather.a"}
    c2 = ctx(weather_entity="weather.b")
    assert c2.entities_for("weather.cloud") == {"weather.b"}
    c2.update(obs("weather.a", "sunny"))
    assert c2.features(["weather.precip"], T0) == {}
    c2.update(obs("weather.b", "rainy"))
    assert c2.features(["weather.precip"], T0) == {"weather.precip": 1.0}
    assert ctx().entities_for("weather.cloud") == set()


def test_on_like_states():
    c = ctx()
    on = ["on", "open", "opening", "home", "playing", "unlocked", "detected", "occupied", "active",
          "heat", "cool", "heat_cool", "auto", "dry", "fan_only"]
    off = ["off", "closed", "not_home", "idle", "paused", "locked", "standby", "clear"]
    for s in on + off:
        c.update(obs("x.e", s))
        assert c.features(["on:x.e"], T0) == {"on:x.e": 1.0 if s in on else 0.0}, s


def test_num_and_attr():
    c = ctx()
    c.update(obs("sensor.t", "21.5", unit="C"))
    c.update(obs("light.k", "on", brightness=128, color_mode="hs", flag=True, bad=float("nan")))
    f = c.features(["num:sensor.t", "num:light.k", "attr:light.k:brightness",
                    "attr:light.k:color_mode", "attr:light.k:flag", "attr:light.k:bad",
                    "attr:light.k:missing", "attr:nope.x:brightness"], T0)
    assert f == {"num:sensor.t": 21.5, "attr:light.k:brightness": 128.0, "attr:light.k:flag": 1.0}
    c.update(obs("sensor.t", "abc"))
    assert c.features(["num:sensor.t"], T0) == {}


def test_unavailable_forgets_values_but_keeps_since():
    c = ctx()
    c.update(obs("light.k", "on", ts=T0, brightness=200))
    c.update(obs("light.k", "unavailable", ts=T0 + 10, brightness=200))
    f = c.features(["on:light.k", "num:light.k", "attr:light.k:brightness", "since_on:light.k"],
                   T0 + 20)
    assert f == {"since_on:light.k": 20.0}
    assert c.state("light.k") == "unavailable"
    # back on without an off in between: not a new transition
    c.update(obs("light.k", "on", ts=T0 + 30))
    assert c.features(["since_on:light.k"], T0 + 40) == {"since_on:light.k": 40.0}
    for bad in ("unknown", None):
        c.update(obs("sensor.v", "5", ts=T0))
        c.update(obs("sensor.v", bad, ts=T0))
        assert c.features(["num:sensor.v", "on:sensor.v"], T0) == {}


def test_since_on_off():
    c = ctx()
    assert c.features(["since_on:light.k", "since_off:light.k"], T0) == {}
    c.update(obs("light.k", "off", ts=T0))
    assert c.features(["since_on:light.k", "since_off:light.k"], T0 + 5) == {"since_off:light.k": 5.0}
    c.update(obs("light.k", "on", ts=T0 + 100))
    c.update(obs("light.k", "on", ts=T0 + 150, brightness=3))  # attribute change only
    f = c.features(["since_on:light.k", "since_off:light.k"], T0 + 200)
    assert f == {"since_on:light.k": 100.0, "since_off:light.k": 200.0}
    c.update(obs("light.k", "off", ts=T0 + 300))
    f = c.features(["since_on:light.k", "since_off:light.k"], T0 + 310)
    assert f == {"since_on:light.k": 210.0, "since_off:light.k": 10.0}
    assert c.features(["since_off:light.k"], T0 + 10 * FEATURE_CAP_S) == {
        "since_off:light.k": FEATURE_CAP_S}
    assert c.features(["since_off:light.k"], T0) == {"since_off:light.k": 0.0}  # clock skew


def test_area_occupancy_and_vacancy():
    c = ctx()
    keys = ["area_occupied:kitchen", "area_vacant_s:kitchen"]
    assert c.features(keys, T0) == {}  # no presence state known yet
    c.update(obs("binary_sensor.kitchen_motion", "off", ts=T0))
    assert c.features(keys, T0 + 1) == {"area_occupied:kitchen": 0.0,
                                        "area_vacant_s:kitchen": FEATURE_CAP_S}
    c.update(obs("binary_sensor.kitchen_motion", "on", ts=T0 + 10))
    c.update(obs("binary_sensor.kitchen_occ", "on", ts=T0 + 20))
    assert c.features(keys, T0 + 30) == {"area_occupied:kitchen": 1.0, "area_vacant_s:kitchen": 0.0}
    c.update(obs("binary_sensor.kitchen_motion", "off", ts=T0 + 40))
    assert c.features(keys, T0 + 50)["area_occupied:kitchen"] == 1.0  # occ sensor still on
    c.update(obs("binary_sensor.kitchen_occ", "off", ts=T0 + 60))
    assert c.features(keys, T0 + 90) == {"area_occupied:kitchen": 0.0, "area_vacant_s:kitchen": 30.0}
    # a non-presence binary sensor never occupies an area
    c.update(obs("binary_sensor.hall_door", "on", ts=T0))
    assert c.features(["area_occupied:hall", "area_vacant_s:hall"], T0) == {}
    assert c.features(["area_occupied:nowhere"], T0) == {}


def test_area_presence_unavailable_vacates():
    c = ctx()
    c.update(obs("binary_sensor.bed_motion", "on", ts=T0))
    c.update(obs("binary_sensor.bed_motion", "unavailable", ts=T0 + 5))
    assert c.features(["area_occupied:bedroom", "area_vacant_s:bedroom"], T0 + 10) == {}
    c.update(obs("binary_sensor.bed_motion", "off", ts=T0 + 20))
    assert c.features(["area_vacant_s:bedroom"], T0 + 25) == {"area_vacant_s:bedroom": 20.0}


def test_device_class_from_attributes():
    c = LiveContext(UTC, {"binary_sensor.m": "den"}, {})
    c.update(obs("binary_sensor.m", "on", device_class="motion"))
    assert c.features(["area_occupied:den"], T0) == {"area_occupied:den": 1.0}
    assert c.entities_for("area_occupied:den") == {"binary_sensor.m"}


def test_area_dark_via_lux():
    c = ctx()
    c.update(obs("sun.sun", "above_horizon", elevation=40))
    c.update(obs("sensor.kitchen_lux", "200"))
    assert c.features(["area_dark:kitchen"], T0) == {"area_dark:kitchen": 0.0}
    c.update(obs("sensor.kitchen_lux2", "12"))  # darkest sensor wins
    assert c.features(["area_dark:kitchen"], T0) == {"area_dark:kitchen": 1.0}
    c.update(obs("sensor.kitchen_lux2", "unavailable"))
    assert c.features(["area_dark:kitchen"], T0) == {"area_dark:kitchen": 0.0}
    c.update(obs("sensor.kitchen_lux", "unavailable"))
    # no lux value known: falls back to the sun (high, so not dark)
    assert c.features(["area_dark:kitchen"], T0) == {"area_dark:kitchen": 0.0}


def test_area_dark_via_sun_and_clouds():
    c = ctx()
    assert c.features(["area_dark:bedroom"], T0) == {}  # nothing known
    c.update(obs("sun.sun", "above_horizon", elevation=5.0))
    assert c.features(["area_dark:bedroom"], T0) == {"area_dark:bedroom": 0.0}
    c.update(obs("weather.home", "cloudy"))  # 90 % -> threshold 3 + 5.4 = 8.4
    assert c.features(["area_dark:bedroom"], T0) == {"area_dark:bedroom": 1.0}
    c.update(obs("weather.home", "cloudy", cloud_coverage=20))  # threshold 4.2
    assert c.features(["area_dark:bedroom"], T0) == {"area_dark:bedroom": 0.0}
    c.update(obs("sun.sun", "below_horizon", elevation=2.0))
    assert c.features(["area_dark:bedroom"], T0) == {"area_dark:bedroom": 1.0}
    assert c.features(["area_dark:unknown_area"], T0) == {}


def test_entities_for():
    c = ctx()
    assert c.entities_for("on:light.k") == {"light.k"}
    assert c.entities_for("attr:light.k:brightness") == {"light.k"}
    assert c.entities_for("since_off:light.k") == {"light.k"}
    assert c.entities_for("sun.elevation") == {"sun.sun"}
    assert c.entities_for("time.hour") == set()
    assert c.entities_for("area_occupied:kitchen") == {"binary_sensor.kitchen_motion",
                                                       "binary_sensor.kitchen_occ"}
    assert c.entities_for("area_vacant_s:bedroom") == {"binary_sensor.bed_motion"}
    assert c.entities_for("area_dark:kitchen") == {"sensor.kitchen_lux", "sensor.kitchen_lux2", "sun.sun"}
    assert c.entities_for("area_dark:bedroom") == {"sun.sun"}
    c.update(obs("weather.home", "sunny"))
    assert c.entities_for("area_dark:bedroom") == {"sun.sun", "weather.home"}
    assert "weather.home" in c.entities_for("area_dark:kitchen")
    assert c.entities_for("area_dark:nowhere") == set()
    assert c.entities_for("area_occupied:hall") == set()


def test_set_registry_rebuilds_indexes():
    c = LiveContext(UTC)
    c.update(obs("binary_sensor.m", "on", ts=T0))
    assert c.features(["area_occupied:den"], T0) == {}
    c.set_registry({"binary_sensor.m": "den"}, {"binary_sensor.m": "motion"})
    assert c.features(["area_occupied:den"], T0) == {"area_occupied:den": 1.0}
    c.update(obs("binary_sensor.m", "off", ts=T0 + 10))
    assert c.features(["area_vacant_s:den"], T0 + 15) == {"area_vacant_s:den": 5.0}
    c.update(obs("binary_sensor.m", "on", ts=T0 + 20))
    c.set_registry({"binary_sensor.m": "office"}, {"binary_sensor.m": "motion"})
    assert c.features(["area_occupied:office", "area_occupied:den"], T0 + 30) == {
        "area_occupied:office": 1.0}
    assert c.entities_for("area_occupied:den") == set()


def test_seed_state_and_attributes():
    c = ctx()
    c.seed([obs("light.k", "on", ts=T0 - 50, brightness=10), obs("sun.sun", "above_horizon",
                                                                 elevation=10)])
    assert c.state("light.k") == "on" and c.attributes("light.k") == {"brightness": 10}
    assert c.state("nope.x") is None and c.attributes("nope.x") == {}
    assert c.features(["since_on:light.k", "on:light.k"], T0) == {"since_on:light.k": 50.0,
                                                                "on:light.k": 1.0}


def test_features_benchmark():
    c = ctx()
    c.seed([obs("sun.sun", "above_horizon", elevation=10), obs("weather.home", "cloudy"),
            obs("light.kitchen", "on", brightness=100), obs("binary_sensor.kitchen_motion", "on"),
            obs("sensor.kitchen_lux", "15")])
    keys = ["time.hour", "time.sin_day", "sun.elevation", "weather.cloud", "on:light.kitchen",
            "attr:light.kitchen:brightness", "since_on:light.kitchen", "area_occupied:kitchen",
            "area_dark:kitchen", "area_vacant_s:kitchen"]
    start = time.perf_counter()
    for i in range(10_000):
        f = c.features(keys, T0 + i)
    elapsed = time.perf_counter() - start
    assert len(f) == 10
    assert elapsed < 0.5, elapsed


def test_update_benchmark():
    c = ctx()
    start = time.perf_counter()
    for i in range(10_000):
        c.update(obs("binary_sensor.kitchen_motion", "on" if i % 2 else "off", ts=T0 + i))
    assert time.perf_counter() - start < 0.5


def test_seed_starts_vacancy_at_last_presence_off() -> None:
    """After a restart, a vacant room's timer runs from when its sensor went off (last_changed)."""
    from datetime import timezone

    from custom_components.automation_advisor.realtime.context import LiveContext
    from custom_components.automation_advisor.realtime.contract import Observation

    ctx = LiveContext(timezone.utc, {"binary_sensor.m": "kitchen"}, {"binary_sensor.m": "motion"})
    ctx.seed([Observation("binary_sensor.m", "off", {}, ts=1000.0)])
    assert ctx.features(["area_vacant_s:kitchen"], 1300.0) == {"area_vacant_s:kitchen": 300.0}

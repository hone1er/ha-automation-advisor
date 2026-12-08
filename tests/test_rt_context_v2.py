"""LiveContext v2 features: area temperature / humidity / media, home presence, mode, intents."""

from __future__ import annotations

from datetime import UTC

from custom_components.automation_advisor.realtime.context import LiveContext
from custom_components.automation_advisor.realtime.contract import (
    HOME_MODE_ENTITY,
    INTENT_ENTITY,
    Observation,
    feature_entities,
    is_time_dependent,
)

AREAS = {"sensor.bath_t": "bath", "sensor.bath_h": "bath", "sensor.hall_h": "hall",
         "sensor.kit_h": "kitchen", "media_player.tv": "living"}
CLASSES = {"sensor.bath_t": "temperature", "sensor.bath_h": "humidity", "sensor.hall_h": "humidity",
           "sensor.kit_h": "humidity"}


def ctx() -> LiveContext:
    return LiveContext(UTC, AREAS, CLASSES)


def obs(eid: str, state: str, ts: float = 100.0) -> Observation:
    return Observation(eid, state, {}, ts)


def test_area_temperature_humidity_and_rise() -> None:
    c = ctx()
    for eid, v in (("sensor.bath_t", "22.5"), ("sensor.bath_h", "85"), ("sensor.hall_h", "50"),
                   ("sensor.kit_h", "54")):
        c.update(obs(eid, v))
    f = c.features(["area_temp:bath", "area_humidity:bath", "area_humidity_rise:bath",
                    "area_humidity_rise:hall", "area_temp:hall"], 100.0)
    assert f == {"area_temp:bath": 22.5, "area_humidity:bath": 85.0, "area_humidity_rise:bath": 31.0,
                 "area_humidity_rise:hall": -4.0}
    assert c.entities_for("area_humidity_rise:bath") == {"sensor.bath_h", "sensor.hall_h", "sensor.kit_h"}
    assert c.entities_for("area_temp:bath") == {"sensor.bath_t"}


def test_humidity_rise_needs_two_areas() -> None:
    c = LiveContext(UTC, {"sensor.bath_h": "bath"}, {"sensor.bath_h": "humidity"})
    c.update(obs("sensor.bath_h", "80"))
    assert c.features(["area_humidity_rise:bath"], 100.0) == {}


def test_area_media() -> None:
    c = ctx()
    assert c.features(["area_media:living"], 0) == {}
    c.update(obs("media_player.tv", "playing"))
    assert c.features(["area_media:living"], 0) == {"area_media:living": 1.0}
    c.update(obs("media_player.tv", "paused"))
    assert c.features(["area_media:living"], 0) == {"area_media:living": 0.0}
    assert c.entities_for("area_media:living") == {"media_player.tv"}


def test_home_presence_and_away_timer() -> None:
    c = ctx()
    assert c.features(["home.anyone_home"], 0) == {}
    c.update(obs("person.a", "home", 10))
    c.update(obs("person.b", "not_home", 10))
    assert c.features(["home.people_home", "home.anyone_home", "home.away_s"], 20) == {
        "home.people_home": 1.0, "home.anyone_home": 1.0, "home.away_s": 0.0}
    c.update(obs("person.a", "work", 100))
    assert c.features(["home.away_s", "home.anyone_home"], 400) == {"home.away_s": 300.0,
                                                                    "home.anyone_home": 0.0}
    assert c.entities_for("home.away_s") == {"person.a", "person.b"}
    assert is_time_dependent("home.away_s")


def test_home_mode() -> None:
    c = ctx()
    assert c.features(["mode.sleep"], 0) == {}
    c.update(obs(HOME_MODE_ENTITY, "sleep"))
    assert c.features(["mode.sleep", "mode.awake"], 0) == {"mode.sleep": 1.0, "mode.awake": 0.0}
    assert c.entities_for("mode.sleep") == {HOME_MODE_ENTITY}


def test_intents_expire() -> None:
    c = ctx()
    assert c.features(["intent:keep_on:kitchen"], 0) == {"intent:keep_on:kitchen": 0.0}
    c.set_intent("keep_on:kitchen", 100.0)
    assert c.features(["intent:keep_on:kitchen"], 50) == {"intent:keep_on:kitchen": 1.0}
    assert c.features(["intent:keep_on:kitchen"], 150) == {"intent:keep_on:kitchen": 0.0}
    assert c.intents(150) == {}
    c.set_intent("quiet", 500.0)
    c.clear_intent("quiet")
    assert c.intents(0) == {}
    assert feature_entities("intent:quiet") == {INTENT_ENTITY} and is_time_dependent("intent:quiet")

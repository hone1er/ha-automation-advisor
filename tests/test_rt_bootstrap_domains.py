"""Multi-domain bootstrap: lights (modes / intents / appliance lights), covers, fans, climate,
media players; every graph validates, and each prior decides as described."""

from __future__ import annotations

from custom_components.automation_advisor.realtime.bootstrap import build_default_graph
from custom_components.automation_advisor.realtime.rdm import compile_graph, validate_graph


def _catalog() -> dict:
    e = {
        "binary_sensor.kitchen_motion": {"area_id": "kitchen", "device_class": "motion"},
        "binary_sensor.living_motion": {"area_id": "living", "device_class": "motion"},
        "light.kitchen": {"area_id": "kitchen"},
        "light.x1c_chamber_light": {"area_id": "kitchen", "name": "X1C chamber light"},
        "light.hall": {"area_id": "hall"},
        "light.nowhere": {},
        "sensor.bath_humidity": {"area_id": "bath", "device_class": "humidity"},
        "sensor.hall_humidity": {"area_id": "hall", "device_class": "humidity"},
        "sensor.living_temp": {"area_id": "living", "device_class": "temperature"},
        "fan.bath": {"area_id": "bath"},
        "fan.living": {"area_id": "living"},
        "fan.attic": {"area_id": "attic"},
        "cover.living_blinds": {"area_id": "living", "device_class": "blind"},
        "cover.garage_door": {"area_id": "garage", "device_class": "garage"},
        "cover.front_gate": {"area_id": "garden"},
        "climate.hall": {"area_id": "hall"},
        "media_player.living_tv": {"area_id": "living"},
        "media_player.office": {"area_id": "office"},
        "switch.kettle": {"area_id": "kitchen"},
    }
    return {"entities": e, "areas": [{"id": a, "name": a.title()} for a in
                                     ("kitchen", "living", "hall", "bath", "garage", "garden", "attic")]}


def _graph(**kw):
    cat = _catalog()
    graph, notes = build_default_graph(cat, **kw)
    assert validate_graph(graph, set(cat["entities"])) == []
    return graph, notes, compile_graph(graph)


def _choice(compiled, root: str, x: dict) -> str | None:
    out = compiled.evaluate(root, lambda names: {k: v for k, v in x.items() if k in names})
    return None if out.abstained else out.trace[0].output


def test_roots_and_notes() -> None:
    graph, notes, _ = _graph()
    assert sorted(graph.roots) == sorted([
        "light:light.kitchen", "cover:cover.living_blinds", "fan:fan.bath", "fan:fan.living",
        "climate:climate.hall", "media_player:media_player.living_tv"])
    text = "\n".join(notes)
    assert "light.x1c_chamber_light: not controlled, looks like an appliance" in text
    assert "cover.garage_door: never controlled" in text and "cover.front_gate: never controlled" in text
    assert "light.hall: not controlled, Hall has no motion" in text
    assert "light.nowhere: not controlled, not assigned" in text
    assert "fan.attic: not controlled" in text and "1 switch(es) not controlled" in text


def test_domains_filter_keeps_lights_only() -> None:
    graph, _, _ = _graph(domains=("light",))
    assert graph.roots == ["light:light.kitchen"]


def test_light_blocked_in_sleep_mode_and_by_intents() -> None:
    _, _, c = _graph()
    root = "light:light.kitchen"
    dark_occupied = {"area_occupied:kitchen": 1.0, "area_dark:kitchen": 1.0, "on:light.kitchen": 0.0}
    assert _choice(c, root, dark_occupied) == "turn_on"
    assert _choice(c, root, {**dark_occupied, "mode.sleep": 1.0}) == "noop"
    assert _choice(c, root, {**dark_occupied, "mode.awake": 1.0, "mode.sleep": 0.0}) == "turn_on"
    assert _choice(c, root, {**dark_occupied, "intent:pause:kitchen": 1.0}) == "noop"
    vacant_on = {"area_occupied:kitchen": 0.0, "area_vacant_s:kitchen": 900.0, "on:light.kitchen": 1.0}
    assert _choice(c, root, vacant_on) == "turn_off"
    assert _choice(c, root, {**vacant_on, "intent:keep_on:kitchen": 1.0}) == "noop"


def test_cover_closes_when_hot_and_sunny_and_opens_only_when_awake() -> None:
    _, _, c = _graph()
    root = "cover:cover.living_blinds"
    hot = {"on:cover.living_blinds": 1.0, "sun.elevation": 40.0, "weather.temp": 31.0, "weather.cloud": 10.0}
    assert _choice(c, root, hot) == "close_cover"
    assert _choice(c, root, {**hot, "weather.cloud": 90.0}) == "noop"
    morning = {"on:cover.living_blinds": 0.0, "sun.elevation": 10.0, "weather.temp": 15.0, "time.hour": 8.0}
    assert _choice(c, root, morning) == "noop"
    assert _choice(c, root, {**morning, "mode.awake": 1.0}) == "open_cover"


def test_bath_fan_follows_humidity_spike() -> None:
    _, _, c = _graph()
    root = "fan:fan.bath"
    assert _choice(c, root, {"on:fan.bath": 0.0, "area_humidity_rise:bath": 25.0}) == "turn_on"
    assert _choice(c, root, {"on:fan.bath": 0.0, "area_humidity_rise:bath": 5.0}) == "noop"
    assert _choice(c, root, {"on:fan.bath": 1.0, "area_humidity_rise:bath": 2.0,
                             "since_on:fan.bath": 900.0}) == "turn_off"
    assert _choice(c, root, {"on:fan.bath": 1.0, "area_humidity_rise:bath": 2.0,
                             "since_on:fan.bath": 60.0}) == "noop"


def test_living_fan_cools_when_hot_and_occupied() -> None:
    _, _, c = _graph()
    root = "fan:fan.living"
    assert _choice(c, root, {"on:fan.living": 0.0, "area_temp:living": 29.0,
                             "area_occupied:living": 1.0}) == "turn_on"
    assert _choice(c, root, {"on:fan.living": 0.0, "area_temp:living": 29.0,
                             "area_occupied:living": 0.0}) == "noop"


def test_climate_setback_and_comfort() -> None:
    _, _, c = _graph()
    root = "climate:climate.hall"
    away_cold = {"home.away_s": 3600.0, "home.anyone_home": 0.0, "weather.temp": 5.0,
                 "attr:climate.hall:temperature": 21.0}
    assert _choice(c, root, away_cold) == "set_17"
    back = {"home.away_s": 0.0, "home.anyone_home": 1.0, "weather.temp": 5.0,
            "attr:climate.hall:temperature": 17.0}
    assert _choice(c, root, back) == "set_20"
    assert _choice(c, root, {**away_cold, "home.away_s": 600.0}) == "noop"
    away_hot = {"home.away_s": 3600.0, "weather.temp": 32.0, "attr:climate.hall:temperature": 23.0}
    assert _choice(c, root, away_hot) == "set_27"
    # no person entities / no weather: nothing happens
    assert _choice(c, root, {"attr:climate.hall:temperature": 21.0}) == "noop"


def test_media_off_after_an_hour_without_anyone() -> None:
    _, _, c = _graph()
    root = "media_player:media_player.living_tv"
    idle = {"on:media_player.living_tv": 1.0, "area_occupied:living": 0.0, "area_vacant_s:living": 4000.0}
    assert _choice(c, root, idle) == "turn_off"
    assert _choice(c, root, {**idle, "area_vacant_s:living": 1200.0}) == "noop"
    assert _choice(c, root, {**idle, "intent:keep_on:living": 1.0}) == "noop"

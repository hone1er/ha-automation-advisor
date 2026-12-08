"""Default decision graph built from the catalog alone: real-time control with no LLM and no history.

Prior rules only (the learned posterior / System-1 model refines them; safety lives in the engine):

- **Lights** in an area with a motion/occupancy/presence sensor: on when occupied and dark
  (brightness by time of day), off after the area has been vacant for a while. Never switched on in
  sleep / away / vacation mode; ``intent:pause:<area>`` and ``intent:keep_on:<area>`` are honoured.
  Appliance and indicator lights (3D-printer chamber, oven, status LEDs) are skipped.
- **Covers** (blinds, shades, curtains, shutters, awnings; never garage doors or gates): close on hot
  sunny afternoons, open in the morning only when the home mode says "awake".
- **Fans** in an area with a humidity sensor: on at a humidity spike against the rest of the home,
  off once it has passed. Fans in an area with a temperature and a presence sensor: on when it is
  hot and occupied, off after a vacancy.
- **Climate**: heating / cooling setback after everyone has been away 30 min, back to a comfort
  setpoint when someone is home again. Setpoints are clamped by the engine (safety.py).
- **Media players** in an area with a presence sensor: off after an hour without anyone there.

Switches are not controlled (their purpose is unknown) and are listed in the notes.
"""

from __future__ import annotations

from .. import safety
from .contract import ActionSpec, Choice, Decision, DecisionGraph, NOOP

PRESENCE_CLASSES = frozenset({"motion", "occupancy", "presence"})
# Default-label score. With 3 labels, base 1.0 gives noop only 0.58 when no rule matches, so an idle
# light would abstain (low_confidence) on every evaluation; 2.0 gives a clean noop (0.79) while one
# matched weight-4 rule still wins with 0.87 (both above min_confidence 0.7).
NOOP_BASE = 2.0
BLOCK_WEIGHT = 8.0  # mode / intent rules that must beat any action rule (weight 4)
COVER_CLASSES = frozenset({None, "blind", "shade", "curtain", "shutter", "awning", "window"})
HOT_OUTSIDE_C = 27.0
HOT_INSIDE_C = 27.0
HUMIDITY_SPIKE = 15.0  # percentage points above the rest of the home
HUMIDITY_CLEAR = 5.0
AWAY_SETBACK_S = 1800.0
HEAT_ECO, HEAT_COMFORT = 17.0, 20.0
COOL_ECO, COOL_COMFORT = 27.0, 24.0
MEDIA_OFF_VACANT_S = 3600.0
# Five labels: base 3.2 keeps a clean noop (0.85) when nothing matches; a matched weight-6 rule wins
# with 0.94 (both above the 0.75 bar).
CLIMATE_BASE, CLIMATE_WEIGHT = 3.2, 6.0
ALL_DOMAINS = ("light", "cover", "fan", "climate", "media_player")


def _cond(feature: str, op: str, value: float) -> dict:
    return {"feature": feature, "op": op, "value": float(value)}


def _brightness_decision(eid: str) -> Decision:
    return Decision(
        id=f"brightness:{eid}", kind="regressor",
        model={"type": "prior", "kind": "regressor", "default": 100.0, "rules": [
            {"when": [_cond("time.hour", ">=", 23)], "value": 15.0},
            {"when": [_cond("time.hour", "<", 6)], "value": 15.0},
            {"when": [_cond("time.hour", ">=", 20)], "value": 60.0},
        ]},
        clamp=(1.0, 100.0), round_to=1.0,
        description="Brightness by time of day: dim late at night, softer in the evening.")


def _classifier(labels: list[str], rules: list[dict], base: float = NOOP_BASE) -> dict:
    return {"type": "prior", "kind": "classifier", "labels": labels, "default": NOOP,
            "base": base, "rules": rules}


def _light_decision(eid: str, area: str, vacancy_off_min: float) -> Decision:
    occ, dark, vac, on = f"area_occupied:{area}", f"area_dark:{area}", f"area_vacant_s:{area}", f"on:{eid}"
    # Conditions on absent features are False, so "not sleeping" is written as a noop rule that
    # fires in sleep mode (and does nothing in homes without the mode entity).
    blocks = [{"when": [_cond(f"mode.{m}", "==", 1), _cond(on, "==", 0)], "label": NOOP,
               "weight": BLOCK_WEIGHT} for m in ("sleep", "away", "vacation")]
    blocks += [
        {"when": [_cond(f"intent:pause:{area}", "==", 1)], "label": NOOP, "weight": BLOCK_WEIGHT},
        {"when": [_cond(f"intent:keep_on:{area}", "==", 1), _cond(on, "==", 1)], "label": NOOP,
         "weight": BLOCK_WEIGHT},
    ]
    return Decision(
        id=f"light:{eid}", kind="classifier", target=eid, min_confidence=0.7,
        model=_classifier(["turn_on", "turn_off", NOOP], [
            {"when": [_cond(occ, "==", 1), _cond(dark, "==", 1), _cond(on, "==", 0)],
             "label": "turn_on", "weight": 4.0},
            {"when": [_cond(occ, "==", 0), _cond(vac, ">=", vacancy_off_min * 60), _cond(on, "==", 1)],
             "label": "turn_off", "weight": 4.0},
            *blocks,
        ]),
        choices=[
            Choice("turn_on", action=ActionSpec("light.turn_on", eid,
                                                data_from={"brightness_pct": f"brightness:{eid}"})),
            Choice("turn_off", action=ActionSpec("light.turn_off", eid)),
            Choice(NOOP),
        ],
        triggers=[occ, dark, vac, on],
        description=(f"On when {area} is occupied and dark; off after {vacancy_off_min:g} min "
                     "without presence."))


def _cover_decision(eid: str, fahrenheit: bool = False) -> Decision:
    hot = _t(HOT_OUTSIDE_C, fahrenheit)
    on, elev, temp, cloud = f"on:{eid}", "sun.elevation", "weather.temp", "weather.cloud"
    return Decision(
        id=f"cover:{eid}", kind="classifier", target=eid, min_confidence=0.75,
        model=_classifier(["close_cover", "open_cover", NOOP], [
            {"when": [_cond(on, "==", 1), _cond(elev, ">=", 15), _cond(temp, ">=", hot),
                      _cond(cloud, "<=", 40)], "label": "close_cover", "weight": 4.0},
            {"when": [_cond(on, "==", 0), _cond("mode.awake", "==", 1), _cond(elev, ">=", 5),
                      _cond("time.hour", ">=", 7), _cond("time.hour", "<", 11),
                      _cond(temp, "<", hot)], "label": "open_cover", "weight": 4.0},
            {"when": [_cond("mode.sleep", "==", 1)], "label": NOOP, "weight": BLOCK_WEIGHT},
        ]),
        choices=[Choice("close_cover", action=ActionSpec("cover.close_cover", eid)),
                 Choice("open_cover", action=ActionSpec("cover.open_cover", eid)), Choice(NOOP)],
        triggers=[on, elev, temp, cloud, "mode.awake", "mode.sleep"],
        description=(f"Close when the sun is high and it is {hot:g}° or more outside; "
                     "open in the morning when the home is awake."))


def _fan_humidity_decision(eid: str, area: str) -> Decision:
    on, rise, since = f"on:{eid}", f"area_humidity_rise:{area}", f"since_on:{eid}"
    return Decision(
        id=f"fan:{eid}", kind="classifier", target=eid, min_confidence=0.7,
        model=_classifier(["turn_on", "turn_off", NOOP], [
            {"when": [_cond(on, "==", 0), _cond(rise, ">=", HUMIDITY_SPIKE)], "label": "turn_on",
             "weight": 4.0},
            {"when": [_cond(on, "==", 1), _cond(rise, "<=", HUMIDITY_CLEAR), _cond(since, ">=", 600)],
             "label": "turn_off", "weight": 4.0},
        ]),
        choices=[Choice("turn_on", action=ActionSpec("fan.turn_on", eid)),
                 Choice("turn_off", action=ActionSpec("fan.turn_off", eid)), Choice(NOOP)],
        triggers=[on, rise, since],
        description=(f"On when humidity is {HUMIDITY_SPIKE:g} points above the rest of the home "
                     "(shower, cooking); off once it has passed."))


def _fan_cooling_decision(eid: str, area: str, vacancy_off_min: float, fahrenheit: bool = False
                          ) -> Decision:
    hot = _t(HOT_INSIDE_C, fahrenheit)
    on, temp, occ, vac = f"on:{eid}", f"area_temp:{area}", f"area_occupied:{area}", f"area_vacant_s:{area}"
    return Decision(
        id=f"fan:{eid}", kind="classifier", target=eid, min_confidence=0.7,
        model=_classifier(["turn_on", "turn_off", NOOP], [
            {"when": [_cond(on, "==", 0), _cond(temp, ">=", hot), _cond(occ, "==", 1)],
             "label": "turn_on", "weight": 4.0},
            {"when": [_cond(on, "==", 1), _cond(occ, "==", 0), _cond(vac, ">=", vacancy_off_min * 60)],
             "label": "turn_off", "weight": 4.0},
            {"when": [_cond("mode.sleep", "==", 1), _cond(on, "==", 1)], "label": NOOP,
             "weight": BLOCK_WEIGHT},
        ]),
        choices=[Choice("turn_on", action=ActionSpec("fan.turn_on", eid)),
                 Choice("turn_off", action=ActionSpec("fan.turn_off", eid)), Choice(NOOP)],
        triggers=[on, temp, occ, vac],
        description=(f"On when it is {hot:g}° or more and someone is there; off after "
                     f"{vacancy_off_min:g} min without presence."))


def _t(celsius: float, fahrenheit: bool) -> float:
    """A temperature threshold / setpoint in the home's unit (rounded to whole °F)."""
    return float(round(celsius * 9 / 5 + 32)) if fahrenheit else celsius


def _set(temp: float) -> str:
    """Choice id for a setpoint (the same ids the rule DSL uses: set_<°C>)."""
    return f"set_{int(round(temp))}"


def _climate_decision(eid: str, fahrenheit: bool = False) -> Decision:
    heat_eco, heat_comfort = _t(HEAT_ECO, fahrenheit), _t(HEAT_COMFORT, fahrenheit)
    cool_eco, cool_comfort = _t(COOL_ECO, fahrenheit), _t(COOL_COMFORT, fahrenheit)
    cold_out, warm_out = _t(18.0, fahrenheit), _t(24.0, fahrenheit)
    slack = 0.7 if fahrenheit else 0.4
    sp, away, home, out = f"attr:{eid}:temperature", "home.away_s", "home.anyone_home", "weather.temp"
    return Decision(
        id=f"climate:{eid}", kind="classifier", target=eid, min_confidence=0.75,
        model=_classifier([_set(heat_eco), _set(heat_comfort), _set(cool_eco), _set(cool_comfort), NOOP], [
            {"when": [_cond(away, ">=", AWAY_SETBACK_S), _cond(out, "<", cold_out), _cond(sp, ">", heat_eco + slack)],
             "label": _set(heat_eco), "weight": CLIMATE_WEIGHT},
            {"when": [_cond(home, "==", 1), _cond(out, "<", cold_out), _cond(sp, "<=", heat_eco + slack)],
             "label": _set(heat_comfort), "weight": CLIMATE_WEIGHT},
            {"when": [_cond(away, ">=", AWAY_SETBACK_S), _cond(out, ">", warm_out), _cond(sp, "<", cool_eco - slack)],
             "label": _set(cool_eco), "weight": CLIMATE_WEIGHT},
            {"when": [_cond(home, "==", 1), _cond(out, ">", warm_out), _cond(sp, ">=", cool_eco - slack)],
             "label": _set(cool_comfort), "weight": CLIMATE_WEIGHT},
        ], base=CLIMATE_BASE),
        choices=[
            Choice(_set(heat_eco), action=ActionSpec("climate.set_temperature", eid, {"temperature": heat_eco})),
            Choice(_set(heat_comfort), action=ActionSpec("climate.set_temperature", eid,
                                                     {"temperature": heat_comfort})),
            Choice(_set(cool_eco), action=ActionSpec("climate.set_temperature", eid, {"temperature": cool_eco})),
            Choice(_set(cool_comfort), action=ActionSpec("climate.set_temperature", eid,
                                                     {"temperature": cool_comfort})),
            Choice(NOOP),
        ],
        triggers=[away, home, out, sp],
        description=(f"Set back to {heat_eco:g} ° (heating) or {cool_eco:g} ° (cooling) after everyone "
                     f"has been away {AWAY_SETBACK_S / 60:g} min; back to {heat_comfort:g} / "
                     f"{cool_comfort:g} ° when someone is home."))


def _media_decision(eid: str, area: str) -> Decision:
    on, vac, occ = f"on:{eid}", f"area_vacant_s:{area}", f"area_occupied:{area}"
    return Decision(
        id=f"media_player:{eid}", kind="classifier", target=eid, min_confidence=0.75,
        model=_classifier(["turn_off", NOOP], [
            {"when": [_cond(on, "==", 1), _cond(occ, "==", 0), _cond(vac, ">=", MEDIA_OFF_VACANT_S)],
             "label": "turn_off", "weight": 4.0},
            {"when": [_cond(f"intent:keep_on:{area}", "==", 1)], "label": NOOP, "weight": BLOCK_WEIGHT},
            # someone sitting still watching does not trip a motion sensor: never stop playback
            {"when": [_cond(f"area_media:{area}", "==", 1)], "label": NOOP, "weight": BLOCK_WEIGHT},
        ]),
        choices=[Choice("turn_off", action=ActionSpec("media_player.turn_off", eid)), Choice(NOOP)],
        triggers=[on, vac, occ, f"area_media:{area}"],
        description=(f"Off after {MEDIA_OFF_VACANT_S / 60:g} min without anyone there, unless it is "
                     "playing."))


def build_default_graph(catalog: dict, *, excluded: set[str] = frozenset(),
                        vacancy_off_min: float = 10,
                        domains: tuple[str, ...] | frozenset[str] = ALL_DOMAINS,
                        temp_unit: str = "°C") -> tuple[DecisionGraph, list[str]]:
    """Default graph from the catalog, plus notes on what is not covered and why. Temperatures
    are in ``temp_unit`` (the home's unit system)."""
    fahrenheit = "F" in (temp_unit or "").upper()
    entities: dict[str, dict] = catalog.get("entities") or {}
    area_names = {a["id"]: a.get("name") or a["id"] for a in catalog.get("areas") or []}
    sensed: set[str] = set()
    humid: set[str] = set()
    warm: set[str] = set()
    for eid, info in entities.items():
        area = info.get("area_id")
        if eid in excluded or not area:
            continue
        dc = info.get("device_class")
        if eid.startswith("binary_sensor.") and dc in PRESENCE_CLASSES:
            sensed.add(area)
        elif eid.startswith("sensor.") and dc == "humidity":
            humid.add(area)
        elif eid.startswith("sensor.") and dc == "temperature":
            warm.add(area)

    decisions: dict[str, Decision] = {}
    roots: list[str] = []
    no_area: list[str] = []
    no_sensor: dict[str, list[str]] = {}
    skipped: list[str] = []

    def add(dec: Decision, *extra: Decision) -> None:
        decisions[dec.id] = dec
        for d in extra:
            decisions[d.id] = d
        roots.append(dec.id)

    for eid in sorted(e for e in entities if e not in excluded):
        info = entities[eid]
        domain = eid.split(".", 1)[0]
        if domain not in domains:
            continue
        area, name = info.get("area_id"), info.get("name")
        if domain == "light":
            if safety.is_appliance_light(eid, name):
                skipped.append(f"{eid}: not controlled, looks like an appliance or indicator light")
            elif not area:
                no_area.append(eid)
            elif area not in sensed:
                no_sensor.setdefault(area, []).append(eid)
            else:
                add(_light_decision(eid, area, vacancy_off_min), _brightness_decision(eid))
        elif domain == "cover":
            if safety.is_gated(eid, info.get("device_class"), name):
                skipped.append(f"{eid}: never controlled, it is a garage door or gate")
            elif info.get("device_class") not in COVER_CLASSES:
                skipped.append(f"{eid}: not controlled, a {info.get('device_class')} cover")
            else:
                add(_cover_decision(eid, fahrenheit))
        elif domain == "fan":
            if area in humid:
                add(_fan_humidity_decision(eid, area))
            elif area in warm and area in sensed:
                add(_fan_cooling_decision(eid, area, vacancy_off_min, fahrenheit))
            else:
                skipped.append(f"{eid}: not controlled, its area has no humidity sensor (or no "
                               "temperature and presence sensor)")
        elif domain == "climate":
            add(_climate_decision(eid, fahrenheit))
        elif domain == "media_player":
            if area in sensed:
                add(_media_decision(eid, area))

    notes = [f"{', '.join(lights)}: not controlled, {area_names.get(area, area)} has no motion, "
             "occupancy or presence sensor" for area, lights in sorted(no_sensor.items())]
    if no_area:
        notes.append(f"{', '.join(no_area)}: not controlled, not assigned to an area")
    notes += skipped
    switches = sorted(e for e in entities if e.startswith("switch.") and e not in excluded)
    if switches:
        notes.append(f"{len(switches)} switch(es) not controlled by default (their purpose is unknown); "
                     "teach it what they are for")
    return DecisionGraph(decisions=decisions, roots=roots, source="bootstrap"), notes

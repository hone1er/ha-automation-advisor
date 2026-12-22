"""Live world state for real-time control, kept outside the decision models.

`LiveContext` implements contract.ContextStore. `update()` runs on every state change in the event
loop and `features()` on every evaluation, so both are O(1) per key: no I/O, no HA imports, and
area indexes are maintained incrementally.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, tzinfo
from typing import Any

from .contract import (
    DARK_ELEVATION,
    DARK_LUX,
    FEATURE_CAP_S,
    HOME_MODE_ENTITY,
    Features,
    Observation,
    feature_entities,
)

ON_STATES = frozenset({
    "on", "open", "opening", "home", "playing", "unlocked", "detected", "occupied", "active",
    "heat", "cool", "heat_cool", "auto", "dry", "fan_only",
})
UNKNOWN_STATES = frozenset({"unknown", "unavailable", "none", ""})
PRESENCE_CLASSES = frozenset({"motion", "occupancy", "presence"})
ILLUMINANCE_CLASS = "illuminance"
TEMPERATURE_CLASS = "temperature"
HUMIDITY_CLASS = "humidity"
CLOUD_BY_CONDITION = {
    "sunny": 0.0, "clear": 0.0, "clear-night": 0.0,
    "partlycloudy": 50.0,
    "cloudy": 90.0, "fog": 90.0, "windy-variant": 90.0,
    "rainy": 100.0, "pouring": 100.0, "snowy": 100.0, "snowy-rainy": 100.0, "hail": 100.0,
    "lightning": 100.0, "lightning-rainy": 100.0,
}
PRECIP_CONDITIONS = frozenset({"rainy", "pouring", "snowy", "snowy-rainy", "hail", "lightning-rainy"})
DARK_CLOUD_BONUS = 6.0  # extra degrees of "dark" elevation at 100 % cloud cover
_TWO_PI = 2.0 * math.pi


def _is_unknown(state: str | None) -> bool:
    return state is None or state.lower() in UNKNOWN_STATES


def _to_float(value: Any) -> float | None:
    """Finite float from a state / attribute value, else None (bools count as 1/0)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def lamp_groups(entities: dict[str, dict[str, Any]]) -> tuple[set[str], dict[str, str]]:
    """Groups that only repeat devices which have a room themselves (Hue makes one per room), and
    for each room with such a group whose devices are all in one other room: that other room.

    The devices are decided about, not the group as well: it would be the same lamp twice. The other
    room matters because the sensors next to the group are there for those lamps."""
    repeats: set[str] = set()
    seen_from: dict[str, str] = {}
    for eid, info in entities.items():
        members = info.get("members")
        if not isinstance(members, (list, tuple, set)):
            continue
        rooms = {(entities.get(m) or {}).get("area_id") for m in members if isinstance(m, str) and m != eid} - {None}
        if not rooms:
            continue
        repeats.add(eid)
        area = info.get("area_id")
        if area and len(rooms) == 1 and area not in rooms and eid.startswith("light."):
            seen_from[area] = rooms.pop()
    return repeats, seen_from


class LiveContext:
    """The live ContextStore: last states, on/off transition times and per-area indexes."""

    def __init__(self, tz: tzinfo, areas: dict[str, str] | None = None,
                 device_classes: dict[str, str | None] | None = None,
                 seen_from: dict[str, str] | None = None, weather_entity: str | None = None) -> None:
        self._tz = tz
        self._weather_id: str | None = weather_entity
        self._states: dict[str, str | None] = {}
        self._attrs: dict[str, dict[str, Any]] = {}
        self._on: dict[str, bool] = {}  # current on-ness, only while the state is known
        self._num: dict[str, float] = {}  # numeric state, only while known
        self._last_on: dict[str, bool] = {}  # last known on-ness, survives unavailable
        self._since_on: dict[str, float] = {}
        self._since_off: dict[str, float] = {}
        self._last_ts = 0.0
        self._occupied: dict[str, set[str]] = {}  # area -> presence sensors currently on
        self._parsed: dict[str, tuple[Callable[[str, float, list], float | None], str]] = {}
        # area indexes
        self._areas: dict[str, str] = {}
        self._classes: dict[str, str | None] = {}
        self._known_areas: set[str] = set()
        self._presence: dict[str, set[str]] = {}  # area -> presence binary_sensors
        self._lux: dict[str, set[str]] = {}  # area -> illuminance sensors
        self._vacant_since: dict[str, float] = {}  # area -> ts it last became unoccupied
        self._entity_kind: dict[str, str] = {}  # entity -> presence | lux | temp | humidity | media
        self._temp: dict[str, set[str]] = {}  # area -> temperature sensors
        self._hum: dict[str, set[str]] = {}  # area -> humidity sensors
        self._media: dict[str, set[str]] = {}  # area -> media players
        # whole home
        self._persons: dict[str, bool] = {}  # person entity -> home (known states only)
        self._away_since: float | None = None  # when the last person left
        self._intents: dict[str, float] = {}  # intent key -> until ts
        self.set_registry(areas or {}, device_classes or {}, seen_from)

    # ----------------------------------------------------------------------------- registry

    def set_registry(self, areas: dict[str, str], device_classes: dict[str, str | None],
                     seen_from: dict[str, str] | None = None) -> None:
        """Replace the entity->area and entity->device_class maps and rebuild the area indexes.
        ``seen_from``: area -> another area where its presence sensors count as well."""
        was_occupied = {a for a, occ in self._occupied.items() if occ}
        self._seen_from = dict(seen_from or {})
        self._areas = dict(areas)
        self._classes = dict(device_classes)
        self._known_areas = set(self._areas.values())
        self._presence = {}
        self._lux = {}
        self._temp = {}
        self._hum = {}
        self._media = {}
        self._occupied = {}
        self._entity_kind = {}
        for entity_id in self._areas:
            self._index(entity_id)
        for area in set(self._occupied) | was_occupied:
            if self._occupied.get(area):
                self._vacant_since.pop(area, None)
            elif area in was_occupied:
                self._vacant_since[area] = self._last_ts

    def _device_class(self, entity_id: str) -> str | None:
        dc = self._classes.get(entity_id)
        if dc is None:
            dc = self._attrs.get(entity_id, {}).get("device_class")
        return dc if isinstance(dc, str) else None

    def _presence_areas(self, entity_id: str) -> list[str]:
        area = self._areas[entity_id]
        return [area, self._seen_from[area]] if area in self._seen_from else [area]

    def _index(self, entity_id: str) -> None:
        """Place an entity with an area into the presence / lux index (idempotent)."""
        area = self._areas.get(entity_id)
        if area is None or entity_id in self._entity_kind:
            return
        dc = self._device_class(entity_id)
        if entity_id.startswith("binary_sensor.") and dc in PRESENCE_CLASSES:
            self._entity_kind[entity_id] = "presence"
            for a in self._presence_areas(entity_id):
                self._presence.setdefault(a, set()).add(entity_id)
                occ = self._occupied.setdefault(a, set())
                if self._on.get(entity_id):
                    occ.add(entity_id)
        elif dc == ILLUMINANCE_CLASS:
            self._entity_kind[entity_id] = "lux"
            self._lux.setdefault(area, set()).add(entity_id)
        elif entity_id.startswith("sensor.") and dc == TEMPERATURE_CLASS:
            self._entity_kind[entity_id] = "temp"
            self._temp.setdefault(area, set()).add(entity_id)
        elif entity_id.startswith("sensor.") and dc == HUMIDITY_CLASS:
            self._entity_kind[entity_id] = "humidity"
            self._hum.setdefault(area, set()).add(entity_id)
        elif entity_id.startswith("media_player."):
            self._entity_kind[entity_id] = "media"
            self._media.setdefault(area, set()).add(entity_id)

    # ----------------------------------------------------------------------------- updates

    def seed(self, observations: Iterable[Observation]) -> None:
        """Load the current state of all entities (start-up). Pass each state's last_changed as
        obs.ts: a vacant area's timer then starts when its last presence sensor went off, not
        "never occupied", so lights are not switched off the moment control starts."""
        for obs in observations:
            self.update(obs)
        for area, sensors in self._presence.items():
            if self._occupied.get(area) or area in self._vacant_since:
                continue
            offs = [self._since_off[e] for e in sensors if e in self._since_off]
            if offs:
                self._vacant_since[area] = max(offs)

    def update(self, obs: Observation) -> None:
        """Apply one state change. A first sighting stamps since_on/since_off with obs.ts."""
        eid, state, ts = obs.entity_id, obs.state, obs.ts
        if ts > self._last_ts:
            self._last_ts = ts
        self._states[eid] = state
        self._attrs[eid] = obs.attributes if obs.attributes is not None else {}
        if self._weather_id is None and eid.startswith("weather."):
            self._weather_id = eid
        if eid not in self._entity_kind and eid in self._areas:
            self._index(eid)
        if eid.startswith("person."):
            self._set_person(eid, state, ts)

        if _is_unknown(state):
            self._on.pop(eid, None)
            self._num.pop(eid, None)
            self._set_presence(eid, False, ts)
            return
        on = state in ON_STATES  # type: ignore[operator]
        self._on[eid] = on
        num = _to_float(state)
        if num is None:
            self._num.pop(eid, None)
        else:
            self._num[eid] = num
        prev = self._last_on.get(eid)
        if prev is None or prev != on:
            (self._since_on if on else self._since_off)[eid] = ts
            self._last_on[eid] = on
        self._set_presence(eid, on, ts)

    def _set_person(self, eid: str, state: str | None, ts: float) -> None:
        before = any(self._persons.values())
        if _is_unknown(state):
            self._persons.pop(eid, None)
        else:
            self._persons[eid] = state == "home"
        after = any(self._persons.values())
        if before and not after:
            self._away_since = ts
        elif after:
            self._away_since = None

    # ----------------------------------------------------------------------------- intents

    def set_intent(self, key: str, until: float) -> None:
        """A temporary intent (feature intent:<key> is 1.0 until ``until``). The caller should
        then feed the engine an Observation for contract.INTENT_ENTITY so dependent roots run."""
        self._intents[key] = until

    def clear_intent(self, key: str) -> None:
        self._intents.pop(key, None)

    def intents(self, now: float) -> dict[str, float]:
        self._intents = {k: u for k, u in self._intents.items() if u > now}
        return dict(self._intents)

    def _set_presence(self, eid: str, on: bool, ts: float) -> None:
        if self._entity_kind.get(eid) != "presence":
            return
        for area in self._presence_areas(eid):
            occ = self._occupied.setdefault(area, set())
            before = bool(occ)
            if on:
                occ.add(eid)
            else:
                occ.discard(eid)
            if before and not occ:
                self._vacant_since[area] = ts
            elif occ:
                self._vacant_since.pop(area, None)

    # ----------------------------------------------------------------------------- reads

    def state(self, entity_id: str) -> str | None:
        return self._states.get(entity_id)

    def attributes(self, entity_id: str) -> dict[str, Any]:
        return self._attrs.get(entity_id, {})

    def entities_for(self, name: str) -> set[str]:
        """Concrete entity ids a feature depends on ("area:" and "weather.*" expanded)."""
        out: set[str] = set()
        for ref in feature_entities(name):
            if ref == "weather.*":
                if self._weather_id:
                    out.add(self._weather_id)
            elif ref.startswith("area:"):
                area = ref[5:]
                if name.startswith("area_dark:"):
                    # lux sensors, plus sun/weather for the fallback used when no lux value is known
                    out |= self._lux.get(area, set())
                    if area in self._known_areas:
                        out.add("sun.sun")
                        if self._weather_id:
                            out.add(self._weather_id)
                elif name.startswith("area_temp:"):
                    out |= self._temp.get(area, set())
                elif name.startswith("area_humidity:"):
                    out |= self._hum.get(area, set())
                elif name.startswith("area_humidity_rise:"):
                    for sensors in self._hum.values():
                        out |= sensors
                elif name.startswith("area_media:"):
                    out |= self._media.get(area, set())
                else:
                    out |= self._presence.get(area, set())
            elif ref == "person.*":
                out |= {e for e in self._states if e.startswith("person.")}
            else:
                out.add(ref)
        return out

    def features(self, names: Sequence[str], now: float) -> Features:
        """Values for the requested keys; unknown or missing ones are absent."""
        out: Features = {}
        cache: list = [None]  # lazily computed local datetime, shared by time.* keys
        parsed = self._parsed
        for name in names:
            p = parsed.get(name)
            if p is None:
                p = parsed[name] = self._parse(name)
            value = p[0](p[1], now, cache)
            if value is not None:
                out[name] = value
        return out

    # ----------------------------------------------------------------------------- feature impl

    def _parse(self, name: str) -> tuple[Callable[[str, float, list], float | None], str]:
        prefix, sep, arg = name.partition(":")
        if sep:
            fn = self._by_prefix.get(prefix)
            if fn is not None:
                return fn.__get__(self), arg
        else:
            fn = self._by_name.get(name)
            if fn is not None:
                return fn.__get__(self), name
            if name.startswith("mode."):
                return self._f_mode, name[5:]
        return LiveContext._absent, name

    @staticmethod
    def _absent(_arg: str, _now: float, _cache: list) -> float | None:
        return None

    def _dt(self, now: float, cache: list) -> datetime:
        dt = cache[0]
        if dt is None:
            dt = cache[0] = datetime.fromtimestamp(now, self._tz)
        return dt

    def _hour(self, now: float, cache: list) -> float:
        dt = self._dt(now, cache)
        return dt.hour + dt.minute / 60.0 + dt.second / 3600.0

    def _f_hour(self, _a: str, now: float, cache: list) -> float:
        return self._hour(now, cache)

    def _f_sin_day(self, _a: str, now: float, cache: list) -> float:
        return math.sin(_TWO_PI * self._hour(now, cache) / 24.0)

    def _f_cos_day(self, _a: str, now: float, cache: list) -> float:
        return math.cos(_TWO_PI * self._hour(now, cache) / 24.0)

    def _f_weekday(self, _a: str, now: float, cache: list) -> float:
        return float(self._dt(now, cache).weekday())

    def _f_weekend(self, _a: str, now: float, cache: list) -> float:
        return 1.0 if self._dt(now, cache).weekday() >= 5 else 0.0

    def _sun_elevation(self) -> float | None:
        if _is_unknown(self._states.get("sun.sun")):
            return None
        return _to_float(self._attrs["sun.sun"].get("elevation"))

    def _f_sun_elevation(self, _a: str, _n: float, _c: list) -> float | None:
        return self._sun_elevation()

    def _f_sun_up(self, _a: str, _n: float, _c: list) -> float | None:
        state = self._states.get("sun.sun")
        if _is_unknown(state):
            return None
        return 1.0 if state == "above_horizon" else 0.0

    def _weather(self) -> tuple[str, dict[str, Any]] | None:
        wid = self._weather_id
        state = self._states.get(wid) if wid else None
        if _is_unknown(state):
            return None
        return state, self._attrs[wid]  # type: ignore[index, return-value]

    def _cloud(self) -> float | None:
        w = self._weather()
        if w is None:
            return None
        cov = _to_float(w[1].get("cloud_coverage"))
        return cov if cov is not None else CLOUD_BY_CONDITION.get(w[0])

    def _f_cloud(self, _a: str, _n: float, _c: list) -> float | None:
        return self._cloud()

    def weather_condition(self) -> str | None:
        w = self._weather()
        return w[0] if w else None

    def _f_precip(self, _a: str, _n: float, _c: list) -> float | None:
        w = self._weather()
        return None if w is None else (1.0 if w[0] in PRECIP_CONDITIONS else 0.0)

    def _f_temp(self, _a: str, _n: float, _c: list) -> float | None:
        w = self._weather()
        return None if w is None else _to_float(w[1].get("temperature"))

    def _f_on(self, eid: str, _n: float, _c: list) -> float | None:
        on = self._on.get(eid)
        return None if on is None else (1.0 if on else 0.0)

    def _f_num(self, eid: str, _n: float, _c: list) -> float | None:
        return self._num.get(eid)

    def _f_attr(self, arg: str, _n: float, _c: list) -> float | None:
        eid, _, attr = arg.partition(":")
        if eid not in self._on:  # unknown / unavailable / never seen
            return None
        return _to_float(self._attrs[eid].get(attr))

    def _f_since_on(self, eid: str, now: float, _c: list) -> float | None:
        ts = self._since_on.get(eid)
        return None if ts is None else min(max(now - ts, 0.0), FEATURE_CAP_S)

    def _f_since_off(self, eid: str, now: float, _c: list) -> float | None:
        ts = self._since_off.get(eid)
        return None if ts is None else min(max(now - ts, 0.0), FEATURE_CAP_S)

    def _presence_known(self, area: str) -> bool:
        on = self._on
        return any(e in on for e in self._presence.get(area, ()))

    def _f_area_occupied(self, area: str, _n: float, _c: list) -> float | None:
        if self._occupied.get(area):
            return 1.0
        return 0.0 if self._presence_known(area) else None

    def _f_area_vacant(self, area: str, now: float, _c: list) -> float | None:
        if self._occupied.get(area):
            return 0.0
        if not self._presence_known(area):
            return None
        ts = self._vacant_since.get(area)
        return FEATURE_CAP_S if ts is None else min(max(now - ts, 0.0), FEATURE_CAP_S)

    def _f_area_dark(self, area: str, _n: float, _c: list) -> float | None:
        if area not in self._known_areas:
            return None
        lux = self._lux.get(area)
        if lux:
            num = self._num
            values = [num[e] for e in lux if e in num]
            if values:
                return 1.0 if min(values) < DARK_LUX else 0.0
        elevation = self._sun_elevation()
        if elevation is None:
            return None
        cloud = self._cloud() or 0.0
        threshold = DARK_ELEVATION + DARK_CLOUD_BONUS * min(max(cloud, 0.0), 100.0) / 100.0
        return 1.0 if elevation < threshold else 0.0

    def _mean(self, sensors: Iterable[str]) -> float | None:
        num = self._num
        values = [num[e] for e in sensors if e in num]
        return sum(values) / len(values) if values else None

    def _f_area_temp(self, area: str, _n: float, _c: list) -> float | None:
        return self._mean(self._temp.get(area, ()))

    def _f_area_humidity(self, area: str, _n: float, _c: list) -> float | None:
        return self._mean(self._hum.get(area, ()))

    def _f_area_humidity_rise(self, area: str, _n: float, _c: list) -> float | None:
        mine = self._mean(self._hum.get(area, ()))
        if mine is None:
            return None
        means = sorted(m for m in (self._mean(s) for s in self._hum.values()) if m is not None)
        if len(means) < 2:
            return None
        mid = len(means) // 2
        median = means[mid] if len(means) % 2 else (means[mid - 1] + means[mid]) / 2.0
        return mine - median

    def _f_area_media(self, area: str, _n: float, _c: list) -> float | None:
        players = self._media.get(area)
        if not players:
            return None
        known = [e for e in players if not _is_unknown(self._states.get(e))]
        if not known:
            return None
        return 1.0 if any(self._states.get(e) == "playing" for e in known) else 0.0

    def _f_people_home(self, _a: str, _n: float, _c: list) -> float | None:
        if not self._persons:
            return None
        return float(sum(self._persons.values()))

    def _f_anyone_home(self, _a: str, _n: float, _c: list) -> float | None:
        if not self._persons:
            return None
        return 1.0 if any(self._persons.values()) else 0.0

    def _f_away_s(self, _a: str, now: float, _c: list) -> float | None:
        if not self._persons:
            return None
        if any(self._persons.values()):
            return 0.0
        ts = self._away_since
        return FEATURE_CAP_S if ts is None else min(max(now - ts, 0.0), FEATURE_CAP_S)

    def _f_mode(self, name: str, _n: float, _c: list) -> float | None:
        state = self._states.get(HOME_MODE_ENTITY)
        if _is_unknown(state):
            return None
        return 1.0 if state == name else 0.0

    def _f_intent(self, key: str, now: float, _c: list) -> float:
        until = self._intents.get(key)
        return 1.0 if until is not None and until > now else 0.0

    _by_name: dict[str, Callable] = {
        "time.hour": _f_hour, "time.sin_day": _f_sin_day, "time.cos_day": _f_cos_day,
        "time.weekday": _f_weekday, "time.is_weekend": _f_weekend,
        "sun.elevation": _f_sun_elevation, "sun.is_up": _f_sun_up,
        "weather.cloud": _f_cloud, "weather.precip": _f_precip, "weather.temp": _f_temp,
        "home.people_home": _f_people_home, "home.anyone_home": _f_anyone_home,
        "home.away_s": _f_away_s,
    }
    _by_prefix: dict[str, Callable] = {
        "on": _f_on, "num": _f_num, "attr": _f_attr, "since_on": _f_since_on,
        "since_off": _f_since_off, "area_occupied": _f_area_occupied,
        "area_dark": _f_area_dark, "area_vacant_s": _f_area_vacant,
        "area_temp": _f_area_temp, "area_humidity": _f_area_humidity,
        "area_humidity_rise": _f_area_humidity_rise, "area_media": _f_area_media,
        "intent": _f_intent,
    }

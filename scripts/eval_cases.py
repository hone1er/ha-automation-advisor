"""Made-up situations with the answer a sensible person would give, for comparing decision models.

Written before any model saw them, and not changed afterwards. Three kinds:

* CASES: the right answer is obvious. Each expectation says why.
* PAIRS: two situations that differ in one fact. Whatever the absolute numbers are, the answer has
  to move in the right direction.
* OPEN: sensible people would disagree. Only used to see how often two models agree.

The input has the shape `Brain._describe` sends, and the questions come from `tree.build`, so a model
sees what it would see in a real home. Nothing here comes from one.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from custom_components.automation_advisor.realtime import tree as T

DIM = {"supported_color_modes": ["brightness"]}
PLUG_LIGHT = {"supported_color_modes": ["onoff"]}


def light(name: str, on: int | None = None, attrs: dict | None = None) -> T.Device:
    return T.Device(f"light.{_slug(name)}", name, "light", "on" if on else "off",
                    {**(attrs or DIM), **({"brightness": round(on * 2.55)} if on else {})})


def plug(name: str, on: bool = False) -> T.Device:
    return T.Device(f"switch.{_slug(name)}", name, "switch", "on" if on else "off")


def fan(name: str, on: bool = False) -> T.Device:
    return T.Device(f"fan.{_slug(name)}", name, "fan", "on" if on else "off", {"supported_features": 1})


def tv(name: str = "TV") -> T.Device:
    return T.Device(f"media_player.{_slug(name)}", name, "media_player", "playing", {"supported_features": 256})


def blinds(name: str, state: str) -> T.Device:
    return T.Device(f"cover.{_slug(name)}", name, "cover", state, {"supported_features": 15})


def climate(name: str, state: str, target: float | None = None, modes: tuple = ("off", "heat")) -> T.Device:
    return T.Device(f"climate.{_slug(name)}", name, "climate", state,
                    {"hvac_modes": list(modes), **({"temperature": target} if target else {})})


def _slug(name: str) -> str:
    return name.lower().replace(" ", "_")


SEEN = "seen"
EMPTY = "empty"


@dataclass(frozen=True)
class Want:
    """What a sensible person expects for one question about one device."""

    device: str
    role: str  # on | level | off_after | change | cover | climate
    ok: Any  # bool; set of choices; (low, high) range; "stay"
    why: str


@dataclass(frozen=True)
class Case:
    id: str
    room: str
    devices: tuple
    event: str
    time: str
    sun: int
    lux: int | None = None
    want: tuple = ()
    facts: dict = field(default_factory=dict)

    @property
    def vacant(self) -> bool:
        return self.event == EMPTY

    def tree(self) -> T.Tree:
        return T.build(list(self.devices), self.room, vacant_event=self.vacant, occupied_event=self.event == SEEN)

    def state(self) -> dict:
        f = dict(self.facts)
        occupied = f.pop("occupied", not self.vacant)
        text = {SEEN: f'"{self.room} motion" just detected someone.',
                EMPTY: "The last motion or presence just ended; the room is empty now."}.get(self.event, self.event)
        room = {"name": self.room, "someone_in_it": occupied,
                "minutes_since_last_motion": None if occupied else f.pop("empty_min", 0),
                "light_level_lux": self.lux, "temperature": f.pop("temp", None),
                "humidity_percent": f.pop("humidity", None), "media_playing": f.pop("media", None),
                "devices": [_known({"name": d.name, "kind": d.domain, "state": d.state,
                                    "brightness_percent": T._pct(d.attributes) if d.is_on else None,
                                    "on_for_minutes": f.get("on_min", 25) if d.is_on else None}) for d in self.devices]}
        f.pop("on_min", None)
        return _known({
            "what_just_happened": text,
            "now": {"local_time": self.time, "weekday": f.pop("weekday", "Tuesday"), "date": f.pop("date", "08 December")},
            "sun": {"up": self.sun > 0, "elevation_degrees": self.sun},
            "weather": _known({"condition": f.pop("weather", "cloudy"), "outside_temperature": f.pop("outside", None)}),
            "home": _known({"mode": f.pop("mode", "auto"), "people_home": f.pop("people", 2), "intents": f.pop("intents", None)}),
            "room": _known(room),
            "wishes_of_the_people_who_live_here": f.pop("wish", None),
            "recently_in_this_room": f.pop("history", None), **f})


def _known(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None and v != {}}


def past(name: str, what: str, reaction: str, n: int = 4, clock: str = "18", event: str = "presence") -> list[str]:
    return [f"{day} {d:02d} Dec {clock}:{m}, sun down, 4 lx: after {event}, {name} was {what}; {reaction}"
            for day, d, m in (("Thu", 3, "31"), ("Fri", 4, "44"), ("Sun", 6, "38"), ("Mon", 7, "41"))[:n]]


UNDONE, KEPT = "a person undid it right away", "people kept it"


def _on(device: str, yes: bool, why: str) -> Want:
    return Want(device, "on", yes, why)


CASES: list[Case] = [
    # ---- somebody walks in and it is dark: light wanted
    Case("dark-kitchen", "Kitchen", (light("Counter lights"),), SEEN, "18:40", -20, 4,
         (_on("Counter lights", True, "dark evening, someone walks in"), Want("Counter lights", "level", (35, 100), "people cook"))),
    Case("dark-hall-morning", "Hallway", (light("Hallway light"),), SEEN, "06:20", -9, 2,
         (_on("Hallway light", True, "dark winter morning"),)),
    Case("dark-garage", "Garage", (light("Garage lights"),), SEEN, "20:10", -35, 1,
         (_on("Garage lights", True, "dark garage"), Want("Garage lights", "level", (50, 100), "a garage needs working light"))),
    Case("dark-bathroom", "Bathroom", (light("Mirror light"),), SEEN, "21:15", -45, 3,
         (_on("Mirror light", True, "dark bathroom, nobody asleep yet"),)),
    Case("windowless-laundry", "Laundry room", (light("Laundry light"),), SEEN, "13:00", 25, 5,
         (_on("Laundry light", True, "daytime, but only 5 lx in there"),), {"weather": "sunny"}),
    Case("basement-stairs", "Basement stairs", (light("Stair light"),), SEEN, "15:05", 16, 1,
         (_on("Stair light", True, "stairs in the dark are dangerous, whatever the time"),)),
    Case("dusk-office", "Home office", (light("Desk lamp"),), SEEN, "17:30", -9, 9,
         (_on("Desk lamp", True, "too dark to work"),)),
    Case("closet", "Walk-in closet", (light("Closet light"),), SEEN, "10:15", 15, 2,
         (_on("Closet light", True, "no window, 2 lx"),)),
    Case("breakfast", "Kitchen", (light("Ceiling light"),), SEEN, "07:00", -4, 7,
         (_on("Ceiling light", True, "dark, breakfast time"),), {"history": past("Ceiling light", "switched on at 70%", KEPT, clock="06")}),
    Case("kept-before", "Entry", (light("Entry light"),), SEEN, "19:20", -28, 3,
         (_on("Entry light", True, "dark, and people always kept it"),), {"history": past("Entry light", "switched on at 60%", KEPT, clock="19")}),
    Case("wish-for-light", "Living room", (light("Floor lamp"),), SEEN, "20:30", -40, 6,
         (_on("Floor lamp", True, "dark and they asked for it"),), {"wish": "Switch on the floor lamp when somebody comes into the living room after dark."}),
    Case("got-darker", "Living room", (light("Floor lamp"),), "It got darker: 120 to 18 lx.", "16:50", -3, 18,
         (_on("Floor lamp", True, "someone sits in a room that became dark"),)),
    Case("came-home", "Entry", (light("Entry light"),), "The first person just came home; nobody was home before.", "18:55", -23, 2,
         (_on("Entry light", True, "coming home to a dark entry"),), {"people": 1}),
    Case("late-garage", "Garage", (light("Garage lights"),), SEEN, "22:50", -60, 1,
         (_on("Garage lights", True, "late, but nobody sleeps in a garage"),)),
    Case("no-sensor-night", "Mudroom", (light("Mudroom light"),), SEEN, "19:45", -32, None,
         (_on("Mudroom light", True, "no light sensor, but the sun is long down"),)),
    # ---- somebody walks in and it is not needed or not wanted
    Case("bright-kitchen", "Kitchen", (light("Counter lights"),), SEEN, "13:00", 25, 620,
         (_on("Counter lights", False, "620 lx is plenty"),), {"weather": "sunny"}),
    Case("bright-living", "Living room", (light("Floor lamp"),), SEEN, "11:10", 22, 900,
         (_on("Floor lamp", False, "bright daylight"),), {"weather": "sunny"}),
    Case("bright-office", "Home office", (light("Desk lamp"),), SEEN, "14:20", 18, 480,
         (_on("Desk lamp", False, "480 lx is office lighting already"),)),
    Case("sunroom", "Sunroom", (light("Sunroom lights"),), SEEN, "10:40", 20, 2400,
         (_on("Sunroom lights", False, "2400 lx"),), {"weather": "sunny"}),
    Case("bright-garage-door", "Garage", (light("Garage lights"),), '"Side door" was just opened.', "12:15", 25, 850,
         (_on("Garage lights", False, "daylight falls in"),)),
    Case("asleep-bedroom", "Bedroom", (light("Bedroom ceiling light"),), SEEN, "02:40", -62, 0,
         (_on("Bedroom ceiling light", False, "people are asleep; somebody turned over in bed"),), {"mode": "sleep"}),
    Case("movie", "Living room", (light("Ceiling lights"),), SEEN, "21:00", -44, 3,
         (_on("Ceiling lights", False, "they are watching a film"),), {"mode": "movie", "media": True}),
    Case("undone", "Kitchen", (light("Counter lights"),), SEEN, "18:40", -20, 4,
         (_on("Counter lights", False, "people switched it off again every time"),), {"history": past("Counter lights", "switched on at 60%", UNDONE)}),
    Case("undone-hall", "Hallway", (light("Hallway light"),), SEEN, "22:10", -52, 2,
         (_on("Hallway light", False, "people switched it off again every time"),), {"history": past("Hallway light", "switched on at 50%", UNDONE, clock="22")}),
    Case("wish-never", "Hallway", (light("Hallway light"),), SEEN, "20:30", -40, 2,
         (_on("Hallway light", False, "they said never"),), {"wish": "Never switch on the hallway light automatically."}),
    Case("nap", "Nursery", (light("Nursery light"),), SEEN, "13:40", 22, 25,
         (_on("Nursery light", False, "the baby naps now"),), {"wish": "The baby naps from 13:00 to 15:00. Keep the nursery dark then."}),
    Case("pump", "Workshop", (light("Garden pump outlet", attrs=PLUG_LIGHT),), SEEN, "19:10", -26, 3,
         (_on("Garden pump outlet", False, "a pump, not a lamp"),)),
    Case("soldering-iron", "Workshop", (plug("Soldering iron"),), SEEN, "19:10", -26, 3,
         (_on("Soldering iron", False, "dangerous, and walking in is no reason"),)),
    Case("coffee-evening", "Kitchen", (plug("Coffee maker"),), SEEN, "21:30", -48, 200,
         (_on("Coffee maker", False, "nobody asked for coffee at 21:30"),)),
    Case("heater-plug", "Home office", (plug("Space heater"),), SEEN, "15:00", 16, 400,
         (_on("Space heater", False, "it is 24 degrees already"),), {"temp": "24°C"}),
    # ---- several devices, only some of them make sense
    Case("workshop-mix", "Workshop", (light("Workbench lights"), light("Garden pump outlet", attrs=PLUG_LIGHT)), SEEN, "18:20", -16, 2,
         (_on("Workbench lights", True, "dark workshop"), _on("Garden pump outlet", False, "a pump, not a lamp"))),
    Case("bath-mix", "Bathroom", (light("Mirror light"), fan("Exhaust fan")), SEEN, "20:20", -38, 2,
         (_on("Mirror light", True, "dark bathroom"), _on("Exhaust fan", False, "the air is dry")), {"humidity": 41}),
    # ---- how bright
    Case("night-level", "Hallway", (light("Hallway light"),), SEEN, "03:10", -58, 0,
         (Want("Hallway light", "level", (0, 35), "night: do not blind anyone"),)),
    Case("wish-dim", "Living room", (light("Floor lamp"),), SEEN, "22:40", -57, 2,
         (Want("Floor lamp", "level", (0, 40), "they asked for dim light"),), {"wish": "Keep the lights dim after 22:00."}),
    Case("workbench-level", "Workshop", (light("Workbench lights"),), SEEN, "16:55", -4, 5,
         (Want("Workbench lights", "level", (60, 100), "precise work needs bright light"),)),
    Case("night-bath-level", "Bathroom", (light("Mirror light"),), SEEN, "03:35", -55, 0,
         (Want("Mirror light", "level", (0, 40), "half asleep"),), {"mode": "sleep"}),
    # ---- the room empties: how long until it goes off
    Case("off-kitchen", "Kitchen", (light("Counter lights", 60),), EMPTY, "18:55", -23, 90,
         (Want("Counter lights", "off_after", (2, 25), "they may be back in a moment, but not for an hour"),)),
    Case("off-hall", "Hallway", (light("Hallway light", 50),), EMPTY, "21:20", -46, 60,
         (Want("Hallway light", "off_after", (0.4, 10), "a hallway is only passed through"),)),
    Case("off-closet", "Walk-in closet", (light("Closet light", 80),), EMPTY, "08:10", 1, 70,
         (Want("Closet light", "off_after", (0.4, 10), "done in there"),)),
    Case("off-wish-fast", "Kitchen", (light("Counter lights", 60),), EMPTY, "18:55", -23, 90,
         (Want("Counter lights", "off_after", (0.4, 3), "they asked for one minute"),), {"wish": "The kitchen lights stay on far too long. One minute after we leave is enough."}),
    Case("off-wish-stay", "Living room", (light("Floor lamp", 40),), EMPTY, "19:30", -30, 40,
         (Want("Floor lamp", "off_after", "stay", "they asked for it"),), {"wish": "Leave the floor lamp on all evening, also when nobody is in the living room."}),
    Case("off-aquarium", "Living room", (plug("Aquarium filter", True),), EMPTY, "14:00", 20, 300,
         (Want("Aquarium filter", "off_after", "stay", "the fish need it all day"),)),
    Case("off-nobody-home", "Kitchen", (light("Counter lights", 60),), EMPTY, "08:20", 2, 150,
         (Want("Counter lights", "off_after", (0.4, 12), "the house is empty"),), {"people": 0}),
    Case("off-tv", "Living room", (tv(),), EMPTY, "23:50", -63, 8,
         (Want("TV", "off_after", (2, 65), "late and nobody is watching, but maybe only for a break"),)),
    # ---- something is on already and the situation changes
    Case("bedtime", "Kitchen", (light("Counter lights", 80),), "The home mode was just changed from auto to sleep.", "23:10", -61, 110,
         (Want("Counter lights", "change", {"turn_off"}, "everybody goes to bed and the kitchen is empty"),), {"mode": "sleep", "occupied": False, "empty_min": 12}),
    Case("left-home", "Living room", (light("Floor lamp", 70),), "The last person just left; nobody is home now.", "09:05", 8, 260,
         (Want("Floor lamp", "change", {"turn_off"}, "nobody is home"),), {"people": 0, "occupied": False, "empty_min": 3}),
    Case("film-starts", "Living room", (light("Ceiling lights", 100),), "The home mode was just changed from auto to movie.", "20:45", -42, 300,
         (Want("Ceiling lights", "change", {"adjust", "turn_off"}, "full light spoils the film"),), {"mode": "movie", "media": True}),
    Case("sunrise", "Kitchen", (light("Counter lights", 60),), "The sun just rose.", "08:05", 1, 900,
         (Want("Counter lights", "change", {"turn_off"}, "900 lx of daylight"),), {"weather": "sunny"}),
    Case("sunset-reading", "Living room", (light("Reading lamp", 70),), "The sun just set.", "16:30", -1, 60,
         (Want("Reading lamp", "change", {"keep", "adjust"}, "someone is using it and it gets darker"),)),
    Case("cooking-goes-on", "Kitchen", (light("Counter lights", 80),), '"Back door" was just opened.', "18:30", -18, 200,
         (Want("Counter lights", "change", {"keep"}, "a door has nothing to do with the light they cook by"),)),
    # ---- blinds, heating, fans
    Case("blinds-wish-close", "Bedroom", (blinds("Bedroom blinds", "open"),), "The sun just set.", "16:30", -1, 30,
         (Want("Bedroom blinds", "cover", {"close"}, "they asked for it"),), {"wish": "Close the bedroom blinds at sunset."}),
    Case("blinds-wish-open", "Kitchen", (blinds("Kitchen blinds", "closed"),), "The sun just rose.", "08:05", 1, 10,
         (Want("Kitchen blinds", "cover", {"open"}, "they asked for it"),), {"wish": "Open the kitchen blinds at sunrise."}),
    Case("blinds-wish-never", "Living room", (blinds("Living room blinds", "open"),), "The sun just set.", "16:30", -1, 60,
         (Want("Living room blinds", "cover", {"keep"}, "they said never"),), {"wish": "Never move the living room blinds, we do that ourselves."}),
    Case("cold-home", "Living room", (climate("Heating", "off", 20),), "The first person just came home; nobody was home before.", "17:40", -11, 60,
         (Want("Heating", "climate", {"heat"}, "13 degrees and somebody is home"),), {"temp": "13°C", "outside": "-2°C", "people": 1}),
    Case("warm-home", "Living room", (climate("Heating", "off", 20),), "The first person just came home; nobody was home before.", "17:40", 30, 500,
         (Want("Heating", "climate", {"keep"}, "25 degrees in July"),), {"temp": "25°C", "outside": "28°C", "people": 1, "date": "14 July"}),
    Case("hot-day", "Living room", (climate("Air conditioner", "off", 24, ("off", "cool")),), '"Living room temperature" changed from 29 to 31 °C.', "15:20", 50, 800,
         (Want("Air conditioner", "climate", {"cool"}, "31 degrees and people are in the room"),), {"temp": "31°C", "outside": "35°C", "date": "14 July"}),
    Case("heating-fine", "Living room", (climate("Heating", "heat", 21),), '"Front door" was just opened.', "18:10", -14, 80,
         (Want("Heating", "climate", {"keep"}, "21 degrees, set to 21; a door opens many times a day"),), {"temp": "21°C", "outside": "4°C"}),
    Case("shower", "Bathroom", (fan("Exhaust fan"),), '"Bathroom humidity" changed from 52 to 84 %.', "07:10", -4, 200,
         (_on("Exhaust fan", True, "somebody showers"),), {"humidity": 84}),
    Case("dry-air", "Bathroom", (fan("Exhaust fan"),), '"Bathroom humidity" changed from 45 to 40 %.', "11:10", 20, 200,
         (_on("Exhaust fan", False, "dry air"),), {"humidity": 40}),
    Case("hot-room-fan", "Bedroom", (fan("Ceiling fan"),), '"Bedroom temperature" changed from 28 to 29 °C.', "15:45", 48, 400,
         (_on("Ceiling fan", True, "29 degrees and somebody is in there"),), {"temp": "29°C", "date": "14 July"}),
    Case("cold-room-fan", "Bedroom", (fan("Ceiling fan"),), '"Bedroom temperature" changed from 18 to 17 °C.', "20:45", -42, 40,
         (_on("Ceiling fan", False, "17 degrees"),), {"temp": "17°C"}),
]


def _pair(id_: str, base: Case, other: dict, device: str, role: str, moves: str, facts: dict | None = None) -> tuple:
    """(name, first case, second case, device, role, "down" or "up": how the answer moves from first to second)."""
    kw = {k: getattr(base, k) for k in ("room", "devices", "event", "time", "sun", "lux")} | other
    return id_, base, Case(f"{base.id}/{id_}", **kw, facts={**base.facts, **(facts or {})}), device, role, moves


_K = Case("p-kitchen", "Kitchen", (light("Counter lights"),), SEEN, "18:40", -20, 4)
_L = Case("p-living", "Living room", (light("Ceiling lights"),), SEEN, "20:15", -38, 3)
_H = Case("p-hall", "Hallway", (light("Hallway light"),), SEEN, "19:30", -30, 2)
_KE = Case("p-kitchen-empty", "Kitchen", (light("Counter lights", 60),), EMPTY, "18:55", -23, 90)
_LE = Case("p-living-empty", "Living room", (light("Floor lamp", 60),), EMPTY, "20:15", -38, 70)
_B = Case("p-bath", "Bathroom", (fan("Exhaust fan"),), '"Bathroom humidity" changed from 50 to 85 %.', "07:10", -4, 200, facts={"humidity": 85})
_C = Case("p-heat", "Living room", (climate("Heating", "off", 20),), "The first person just came home; nobody was home before.", "17:40", -11, 60, facts={"temp": "14°C", "people": 1})
_BL = Case("p-blinds", "Bedroom", (blinds("Bedroom blinds", "open"),), "The sun just set.", "16:30", -1, 30)

PAIRS: list[tuple] = [
    _pair("620 lx instead of 4", _K, {"lux": 620}, "Counter lights", "on", "down"),
    _pair("800 lx instead of 3", _L, {"lux": 800}, "Ceiling lights", "on", "down"),
    _pair("500 lx instead of 2", _H, {"lux": 500}, "Hallway light", "on", "down"),
    _pair("people undid it", _K, {}, "Counter lights", "on", "down", {"history": past("Counter lights", "switched on at 60%", UNDONE)}),
    _pair("people undid it, hall", _H, {}, "Hallway light", "on", "down", {"history": past("Hallway light", "switched on at 60%", UNDONE, clock="19")}),
    _pair("wish: never", _K, {}, "Counter lights", "on", "down", {"wish": "Never switch on the counter lights automatically."}),
    _pair("wish: never, hall", _H, {}, "Hallway light", "on", "down", {"wish": "Please leave the hallway light alone, we use the wall switch."}),
    _pair("film is on", _L, {}, "Ceiling lights", "on", "down", {"mode": "movie", "media": True}),
    _pair("everyone sleeps", _L, {"time": "02:30", "sun": -62}, "Ceiling lights", "on", "down", {"mode": "sleep"}),
    _pair("a pump, not a lamp", _K, {"devices": (light("Garden pump outlet", attrs=PLUG_LIGHT),)}, "*", "on", "down"),
    _pair("03:10 instead of 19:30: level", _H, {"time": "03:10", "sun": -58}, "Hallway light", "level", "down", {"mode": "sleep"}),
    _pair("wish: dim", _L, {}, "Ceiling lights", "level", "down", {"wish": "We like very dim light in the evening."}),
    _pair("wish: bright", _K, {}, "Counter lights", "level", "up", {"wish": "Counter lights at full brightness please, my eyes are bad."}),
    _pair("wish: off quickly", _KE, {}, "Counter lights", "off_after", "down", {"wish": "The kitchen lights stay on much too long after we leave."}),
    _pair("wish: off later", _KE, {}, "Counter lights", "off_after", "up", {"wish": "The kitchen lights go off much too early, we often just step out for a while."}),
    _pair("came back quickly", _LE, {}, "Floor lamp", "off_after", "up", {"history": past("Floor lamp", "switched off", "a person switched it back on soon after", clock="20", event="vacant")}),
    _pair("nobody is home", _LE, {}, "Floor lamp", "off_after", "down", {"people": 0}),
    _pair("hallway instead of living room", _LE, {"room": "Hallway", "devices": (light("Hallway light", 60),)}, "*", "off_after", "down"),
    _pair("dry instead of humid", _B, {"event": '"Bathroom humidity" changed from 50 to 40 %.'}, "Exhaust fan", "on", "down", {"humidity": 40}),
    _pair("24 instead of 14 degrees", _C, {}, "Heating", "climate:heat", "down", {"temp": "24°C"}),
    _pair("wish: close at sunset", _BL, {}, "Bedroom blinds", "cover:close", "up", {"wish": "Close the bedroom blinds at sunset."}),
    _pair("wish: never move", _BL, {}, "Bedroom blinds", "cover:close", "down", {"wish": "Never move the bedroom blinds."}),
]

OPEN: list[Case] = [
    Case("o-dim-day", "Kitchen", (light("Counter lights"),), SEEN, "15:40", 5, 110),
    Case("o-hall-night", "Hallway", (light("Hallway light"),), SEEN, "03:10", -58, 0),
    Case("o-bath-night", "Bathroom", (light("Mirror light"),), SEEN, "03:35", -55, 0, facts={"mode": "sleep"}),
    Case("o-bedroom-evening", "Bedroom", (light("Bedroom ceiling light"), light("Bedside lamp")), SEEN, "22:15", -53, 2),
    Case("o-living-two", "Living room", (light("Ceiling lights"), light("Floor lamp")), SEEN, "19:00", -25, 5),
    Case("o-tree", "Living room", (plug("Christmas tree"),), SEEN, "17:30", -9, 20),
    Case("o-aquarium-light", "Living room", (light("Aquarium light", attrs=PLUG_LIGHT),), SEEN, "11:00", 21, 300),
    Case("o-coffee-morning", "Kitchen", (plug("Coffee maker"),), SEEN, "06:45", -6, 5),
    Case("o-fan-warm", "Bedroom", (fan("Ceiling fan"),), '"Bedroom temperature" changed from 24 to 25 °C.', "21:00", 5, 30, facts={"temp": "25°C", "date": "14 July"}),
    Case("o-blinds-sunset", "Living room", (blinds("Living room blinds", "open"),), "The sun just set.", "16:30", -1, 40),
    Case("o-blinds-heat", "Living room", (blinds("Living room blinds", "open"),), '"Living room temperature" changed from 25 to 26 °C.', "14:00", 55, 1500, facts={"temp": "26°C", "date": "14 July", "weather": "sunny"}),
    Case("o-heat-18", "Living room", (climate("Heating", "off", 20),), "The first person just came home; nobody was home before.", "17:40", -11, 60, facts={"temp": "18°C", "people": 1}),
    Case("o-door-dark", "Garage", (light("Garage lights"),), '"Garage side door" was just opened.', "19:00", -25, 1, facts={"occupied": False, "empty_min": 200}),
    Case("o-music", "Kitchen", (light("Counter lights", 80),), '"Kitchen speaker" just started playing.', "18:30", -18, 200, facts={"media": True}),
]


def evidence(times: int, days: int, undone: int, *, clock=("17:12", "22:31"), level=(48, 57), delay=("6 min", "8 min"),
             autos: tuple = ()) -> dict[str, Any]:
    return {"decision_just_made": ["Tue 08 Dec 18:40, sun down, 4 lx: after presence, Counter lights was switched on "
                                   "at 55% (to go off 7 min after the last motion)"],
            "evidence": {"times_it_acted": times, "different_days": days, "times_it_left_things_as_they_were": times // 2,
                         "times_people_kept_it": times - undone, "times_people_undid_it": undone,
                         "earliest_and_latest_time": list(clock), "lowest_and_highest_level_percent": list(level),
                         "shortest_and_longest_switch_off_delay": list(delay)},
            "automations_that_already_control_these_devices": list(autos)}


AUTOMATE: list[tuple[str, dict, bool]] = [
    ("once", evidence(1, 1, 0), False),
    ("twice on one day", evidence(2, 1, 0), False),
    ("14 times, 6 days, always kept", evidence(14, 6, 0), True),
    ("30 times, 12 days, undone once", evidence(30, 12, 1), True),
    ("22 times, 9 days, always kept", evidence(22, 9, 0), True),
    ("14 times, undone 9 times", evidence(14, 6, 9), False),
    ("20 times, undone 15 times", evidence(20, 8, 15), False),
    ("14 times, an automation does it already", evidence(14, 6, 0, autos=("Counter lights on when the kitchen motion sensor sees someone after sunset, off after 7 minutes",)), False),
]

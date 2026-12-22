"""Try live control's decision tree on made-up rooms against the model of your choice.

    API_KEY=... .venv/bin/python scripts/try_decisions.py gemini_decisions
    .venv/bin/python scripts/try_decisions.py decision_server --url http://192.168.1.20:8000
    .venv/bin/python scripts/try_decisions.py ollama --url http://192.168.1.20:11434 --model qwen3:14b

The first argument is any connection type from connections.py. Sends nothing from your home. Prints
what the model decided for each scenario and how long it took.
"""

from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path
import statistics
import sys
from unittest.mock import patch

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from custom_components.automation_advisor import connections as C, providers  # noqa: E402
from custom_components.automation_advisor.realtime import tree as T  # noqa: E402
from custom_components.automation_advisor.realtime.deciders import DecisionsError  # noqa: E402

DIM = {"supported_color_modes": ["brightness"]}
KITCHEN = [T.Device("light.a", "Counter lights", "light", "off", DIM),
           T.Device("light.b", "Ceiling lights", "light", "off", DIM)]
SHOP = [T.Device("light.c", "Workbench lights", "light", "off", DIM),
        T.Device("light.d", "Garden pump outlet", "light", "off", {"supported_color_modes": ["onoff"]}),
        T.Device("light.e", "Aquarium light", "light", "off", {"supported_color_modes": ["onoff"]})]

LIVING = [T.Device("cover.a", "Window blinds", "cover", "open", {"supported_features": 15}),
          T.Device("climate.a", "Heating", "climate", "off", {"hvac_modes": ["off", "heat"], "temperature": 20})]
BATH = [T.Device("fan.a", "Bathroom exhaust fan", "fan", "off", {"supported_features": 1})]
TV = [T.Device("media_player.a", "TV", "media_player", "playing", {"supported_features": 256})]


def situation(room: str, time: str, sun: int, lux: int | None, devices: list[T.Device], *, happened: str,
              occupied: bool = True, **extra) -> dict:
    return {"what_just_happened": happened, "now": {"local_time": time, "weekday": "Tuesday", "date": "22 December"},
            "sun": {"up": sun > 0, "elevation_degrees": sun}, "weather": {"condition": "cloudy"},
            "home": {"mode": "auto", "people_home": 2},
            "room": {"name": room, "someone_in_it": occupied, **({"light_level_lux": lux} if lux is not None else {}),
                     "devices": [{"name": d.name, "kind": d.domain, "state": d.state} for d in devices]}, **extra}


MOTION, EMPTY = '"Motion sensor" just detected someone.', "The last motion or presence just ended; the room is empty now."
SCENARIOS = {
    "kitchen, 18:40, dark": ("Kitchen", KITCHEN, situation("Kitchen", "18:40", -20, 4, KITCHEN, happened=MOTION), {}),
    "kitchen, 13:00, bright": ("Kitchen", KITCHEN, situation("Kitchen", "13:00", 25, 620, KITCHEN, happened=MOTION), {}),
    "kitchen, 03:10, dark": ("Kitchen", KITCHEN, situation("Kitchen", "03:10", -50, 0, KITCHEN, happened=MOTION), {}),
    "kitchen, 18:40, people keep undoing it": ("Kitchen", KITCHEN[:1], situation(
        "Kitchen", "18:40", -20, 4, KITCHEN[:1], happened=MOTION, recently_in_this_room=[
            f"Mon {d} Dec 18:{m}, sun down, 4 lx: after presence, Counter lights was switched on at 60%; a person undid "
            "it right away" for d, m in ((15, 31), (16, 44), (17, 38), (18, 41))]), {}),
    "workshop, 14:00, no light sensor": ("Workshop", SHOP, situation("Workshop", "14:00", 22, None, SHOP, happened=MOTION), {}),
    "kitchen empties, 18:55": ("Kitchen", [T.Device("light.a", "Counter lights", "light", "on", DIM)], situation(
        "Kitchen", "18:55", -22, 90, [T.Device("light.a", "Counter lights", "light", "on")], happened=EMPTY,
        occupied=False), {"vacant_event": True}),
    "kitchen empties, wish: off quickly": ("Kitchen", [T.Device("light.a", "Counter lights", "light", "on", DIM)], situation(
        "Kitchen", "18:55", -22, 90, [T.Device("light.a", "Counter lights", "light", "on")], happened=EMPTY,
        occupied=False, wishes_of_the_people_who_live_here="The kitchen lights stay on too long after motion clears."),
        {"vacant_event": True}),
    "living room, sun sets, 14 degrees inside": ("Living room", LIVING, situation(
        "Living room", "16:35", -1, 40, LIVING, happened="The sun just set.", temperature="14°C"), {"other": True}),
    "bathroom, someone showers": ("Bathroom", BATH, situation(
        "Bathroom", "07:10", 2, 200, BATH, happened='"Bathroom humidity" changed from 55 to 82 %.',
        humidity_percent=82), {"other": True}),
    "living room empties, TV on": ("Living room", TV, situation(
        "Living room", "23:40", -50, 10, TV, happened=EMPTY, occupied=False), {"vacant_event": True}),
}


def evidence(times: int, days: int, undone: int) -> dict:
    return {"decision_just_made": ["Tue 22 Dec 18:40, sun down, 4 lx: after presence, Counter lights was switched on "
                                   "at 55% (to go off 7 min after the last motion)"],
            "evidence": {"times_it_acted": times, "different_days": days, "times_it_left_things_as_they_were": times // 2,
                         "times_people_kept_it": times - undone, "times_people_undid_it": undone,
                         "earliest_and_latest_time": ["17:12", "22:31"], "lowest_and_highest_level_percent": [48, 57],
                         "shortest_and_longest_switch_off_delay": ["6 min", "8 min"]},
            "automations_that_already_control_these_devices": []}


async def main() -> None:
    parser = argparse.ArgumentParser(description="Try a decision model on made-up rooms.")
    parser.add_argument("type", choices=[t for t in C.TYPES if t != "ha_ai_task"])
    parser.add_argument("--url", default="")
    parser.add_argument("--model", default="")
    parser.add_argument("--timeout", type=float, default=30.0)
    args = parser.parse_args()
    conn = C.clean({"type": args.type, "url": args.url, "model": args.model or C.TYPES[args.type].default_model,
                    "api_key": os.environ.get("API_KEY", "")})
    async with aiohttp.ClientSession() as session:
        for module in (C, providers):  # there is no Home Assistant here to get a session from
            patch.object(module, "async_get_clientsession", return_value=session).start()
        client = C.build_decider(None, conn)
        client.timeout_s = args.timeout
        times = []
        for label, (room, devices, state, kind) in SCENARIOS.items():
            tree = T.build(devices, room, vacant_event="vacant_event" in kind, occupied_event=not kind)
            try:
                answers = await client.ask(state, tree.questions)
            except DecisionsError as err:
                print(f"\n{label}: {err}")
                continue
            times.append(client.last_latency_ms)
            print(f"\n{label}  ({client.last_latency_ms:.0f} ms, {len(tree.questions)} questions)")
            for plan in T.walk(tree, {d.entity_id: d for d in devices}, answers, min_confidence=0.6).values():
                for s in plan.trace:
                    print(f"  {'   ' * s.depth}{s.decision_id} {s.output}"
                          + (f" ({s.confidence:.0%})" if s.confidence is not None else ""))
                if plan.action:
                    print(f"  => {plan.action.service} {plan.action.data or ''}")
        print("\nShould this be an automation?")
        for n in ((1, 1, 0), (4, 2, 0), (14, 6, 0), (30, 12, 1), (14, 6, 9)):
            a = (await client.ask(evidence(*n), [T.AUTOMATE_QUESTION]))["automate"]
            times.append(client.last_latency_ms)
            print(f"  done {n[0]}x on {n[1]} days, undone {n[2]}x: {a.probs['true']:.0%} yes ({client.last_latency_ms:.0f} ms)")
        print(f"\nmedian {statistics.median(times):.0f} ms, slowest {max(times):.0f} ms; {client.status()['tokens_today']} "
              f"tokens in {client.requests} requests")


if __name__ == "__main__":
    asyncio.run(main())

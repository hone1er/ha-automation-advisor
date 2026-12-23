"""When the decision model does not answer: what it decided before, then its backup, and nobody waits
for a slow computer at home. Only the HTTP calls are faked."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import patch

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar, entity_registry as er

from custom_components.automation_advisor.connections import DECISION, DECISION_BACKUP, LOCAL
from custom_components.automation_advisor.realtime import brain as B, tree as T
from custom_components.automation_advisor.realtime.deciders import LATER, DecisionsError, base
from custom_components.automation_advisor.realtime.deciders.server import ServerDecisions
from custom_components.automation_advisor.realtime.moments import minutes_apart, one_per_moment

from .test_rt_brain import (  # noqa: F401 - gemini is a fixture
    FakeGemini,
    _done,
    _later,
    _light,
    _motion,
    _registry,
    _see,
    _start,
    gemini,
)
from .test_rt_integration import LIGHT, LUX, MOTION

SERVER = {"type": "decision_server", "name": "Mac", "url": "http://192.168.1.20:8000"}
DOWN = DecisionsError("HTTP 503", 503)


class FakeServer(FakeGemini):
    @property
    def rooms(self) -> list[dict]:
        return [p["state"] for p in self.requests if "automate" not in p["questions"]]


@pytest.fixture
def server():
    fake = FakeServer()

    async def post(self, *a):
        return await fake.post(self, *a)

    with patch.object(ServerDecisions, "_post", post), patch.object(B, "BACKUP_AFTER_S", 0.02), patch.object(
            base, "RETRY_DELAY_S", 0):
        yield fake


async def _with_backup(hass: HomeAssistant, job: str = DECISION_BACKUP):
    entry, rt, on, off = await _start(hass)
    await entry.runtime_data.connections.async_add(SERVER, (job,))
    return entry, rt, on, off


def _reason(rt) -> str:
    return rt.engine.records[-1].reason


# ------------------------------------------------------------------- who decides


async def test_the_backup_decides_while_the_first_one_fails(hass: HomeAssistant, config_dir, gemini, server) -> None:
    _, rt, on, _ = await _with_backup(hass)
    gemini.error = DOWN
    server.answers["level"] = 9
    await _motion(hass, "on")
    assert len(on) == 1 and on[0].data["brightness_pct"] == 100
    assert _reason(rt) == "Mac decided: Gemini did not answer"
    assert rt.brain._down_since is not None and rt.status()["decider"]["backup"]["name"] == "Mac"

    gemini.error = None  # back again: it is asked first, and decides again
    _later(rt)
    await _motion(hass, "off")
    n = len(server.requests)
    await _motion(hass, "on")
    assert len(on) == 2 and on[1].data["brightness_pct"] == 50 and len(server.requests) == n
    assert rt.brain._down_since is None


async def test_the_backup_is_not_asked_when_all_is_well(hass: HomeAssistant, config_dir, gemini, server) -> None:
    await _with_backup(hass)
    await _motion(hass, "on")
    await _motion(hass, "off")
    assert gemini.requests and not server.requests


async def test_a_slow_answer_is_not_waited_for_but_remembered(hass: HomeAssistant, config_dir, gemini, server) -> None:
    _, rt, on, _ = await _with_backup(hass)
    gemini.gate = asyncio.Event()
    hass.states.async_set(MOTION, "on", {"device_class": "motion"})
    for _ in range(100):
        await asyncio.sleep(0.01)
        if on:
            break
    assert len(on) == 1 and "Mac decided" in _reason(rt)
    gemini.gate.set()
    await _done(hass)
    assert len(on) == 1 and rt.brain._down_since is None  # late, but it works

    asked = len(gemini.rooms), len(server.rooms)
    _later(rt)
    await _motion(hass, "off")
    await _motion(hass, "on")
    assert len(on) == 2 and "answer reused" in _reason(rt)
    assert (len(gemini.rooms), len(server.rooms)) == asked


async def test_a_model_that_is_always_slow_gets_the_time_it_needs(
        hass: HomeAssistant, config_dir, gemini, server) -> None:
    _, rt, on, _ = await _with_backup(hass)
    rt.brain.client._latencies.extend([400.0] * 5)

    async def slow(*a, _post=gemini.post):
        await asyncio.sleep(0.1)
        return await _post(*a)

    gemini.post = slow
    await _motion(hass, "on")
    assert len(on) == 1 and not server.requests


async def test_nobody_answers(hass: HomeAssistant, config_dir, gemini, server) -> None:
    """Nothing is switched on, the log says why, and what is on still goes off."""
    _, rt, on, off = await _with_backup(hass)
    await _motion(hass, "on")
    _light(hass, "on", on[0])
    gemini.error, server.error = DOWN, DecisionsError("HTTP 500", 500)
    await _motion(hass, "off")
    assert rt.brain._due[LIGHT].after_s == 480
    rt.brain._due[LIGHT].due = time.time() - 1
    _later(rt)
    rt.brain.tick(time.time())
    await _done(hass)
    assert len(off) == 1

    _light(hass, "off", off[0])
    rt.brain._walk_ins.clear()
    rt.brain._memo.clear()
    _later(rt)
    await _motion(hass, "on")
    assert len(on) == 1
    assert "Gemini did not decide" in _reason(rt) and "Nor did Mac: HTTP 500" in _reason(rt)


async def test_a_backup_in_the_cloud_for_a_model_at_home(hass: HomeAssistant, config_dir, gemini, server) -> None:
    """It gets nothing as long as the one at home answers, however long that takes."""
    entry, rt, on, _ = await _with_backup(hass, DECISION)
    conns = entry.runtime_data.connections
    await conns.async_use(DECISION_BACKUP, next(i for i, c in conns._items.items() if c["type"] == "gemini_decisions"))
    server.gate = asyncio.Event()
    hass.states.async_set(MOTION, "on", {"device_class": "motion"})
    await asyncio.sleep(0.1)
    assert server.requests and not gemini.requests
    server.gate.set()
    await _done(hass)
    assert len(on) == 1 and not gemini.rooms
    server.error = DOWN
    rt.brain._memo.clear()
    rt.brain._walk_ins.clear()
    _later(rt)
    await _motion(hass, "off")
    await _motion(hass, "on")
    assert len(on) == 2 and "Gemini decided: Mac did not answer" in _reason(rt)


# ------------------------------------------------------------------- as it decided before


async def _outage_later(hass: HomeAssistant, rt, gemini) -> None:
    """The room was used, and now, too long ago to reuse that answer, the model does not answer."""
    await _motion(hass, "on")
    await _motion(hass, "off")
    rt.brain._memo.clear()
    rt.brain._due.clear()
    _later(rt)
    gemini.error = DOWN


@pytest.mark.parametrize("yes", [0.9, 0.1])
async def test_what_it_decided_before_comes_first(hass: HomeAssistant, config_dir, gemini, server, yes) -> None:
    _, rt, on, _ = await _with_backup(hass)
    gemini.answers.update(on=yes, level=6)
    server.answers["on"] = 1 - yes
    await _outage_later(hass, rt, gemini)
    n = len(on)
    await _motion(hass, "on")
    assert not server.requests and _reason(rt).startswith("as Gemini decided on ")
    assert len(on) == (n + 1 if yes > 0.5 else n)
    if yes > 0.5:
        assert on[-1].data["brightness_pct"] == 70 and rt.brain._after[LIGHT][0] == 480


@pytest.mark.parametrize("change", ["undone", "light", "wish", "mode", "hour"])
async def test_but_not_in_another_situation(hass: HomeAssistant, config_dir, gemini, server, change) -> None:
    _, rt, on, _ = await _with_backup(hass)
    await _outage_later(hass, rt, gemini)
    if change == "undone":
        rt.brain.react(LIGHT, "undone")
        rt.brain._memo.clear()
    elif change == "light":
        hass.states.async_set(LUX, "300", {"device_class": "illuminance", "unit_of_measurement": "lx"})
    elif change == "wish":
        await rt.async_configure_decider(notes="Always 100%")
    else:
        for row in rt.brain._walk_ins[LIGHT]:
            hour = (int(row["facts"]["time"][:2]) + 5) % 24
            row["facts"] = {**row["facts"], **({"mode": "movie"} if change == "mode" else {"time": f"{hour:02}:00"})}
    await _motion(hass, "on")
    if change == "undone":
        assert len(on) == 1 and not server.requests  # people did not want it then
    else:
        assert len(on) == 2 and len(server.rooms) == 1 and "Mac decided" in _reason(rt)


async def test_what_the_backup_decided_is_not_what_the_model_decided(
        hass: HomeAssistant, config_dir, gemini, server) -> None:
    _, rt, _, _ = await _with_backup(hass)
    gemini.error = DOWN
    for _ in range(2):
        await _motion(hass, "on")
        await _motion(hass, "off")
        rt.brain._memo.clear()
        _later(rt)
    assert len([p for p in server.requests if "d0_on" in p["questions"]]) == 2


async def test_an_empty_room_gets_the_delay_of_last_time(hass: HomeAssistant, config_dir, gemini, server) -> None:
    _, rt, on, _ = await _with_backup(hass)
    await _motion(hass, "on")
    _light(hass, "on", on[0])
    rt.brain._after.clear()  # long ago
    gemini.error = DOWN
    await _motion(hass, "off")
    assert not server.requests and rt.brain._due[LIGHT].after_s == 480 and "as Gemini decided" in _reason(rt)

    rt.brain._due.clear()
    rt.brain._after.clear()
    rt.brain._rows.clear()  # nothing known about this room
    server.answers["off_after"] = 6
    rt.brain.tick(time.time())
    await _done(hass)
    assert rt.brain._due[LIGHT].after_s == 1800 and len(server.rooms) == 1


def _facts(**kw) -> dict:
    return {"time": "20:00", "lux": 5, "sun_up": False, "weather": "cloudy", "mode": "auto", "people_home": 2, **kw}


@pytest.mark.parametrize(("then", "now", "apart"), [
    ({}, {}, 0), ({"time": "23:30"}, {"time": "00:15"}, 45), ({"time": "12:00"}, {}, None),
    ({"lux": 8}, {}, 0), ({"lux": 60}, {}, None), ({"lux": None}, {}, None),
    ({"lux": None}, {"lux": None}, 0), ({"lux": None, "sun_up": True}, {"lux": None}, None),
    ({"lux": None, "sun_up": True}, {"lux": None, "sun_up": True, "weather": "sunny"}, None),
    ({"weather": "sunny"}, {}, 0), ({"mode": "movie"}, {}, None), ({"people_home": 1}, {}, 0),
    ({"people_home": 0}, {}, None),
])
def test_how_alike_two_moments_are(then, now, apart) -> None:
    assert minutes_apart(_facts(**then), _facts(**now)) == apart


# ------------------------------------------------------------------- worked out in advance


async def test_during_an_outage_the_answer_is_there_before_anyone_walks_in(
        hass: HomeAssistant, config_dir, gemini, server) -> None:
    _, rt, on, _ = await _with_backup(hass)
    rt.brain.tick(time.time())
    await _done(hass)
    server.requests.clear()
    rt.brain.tick(time.time())
    await _done(hass)
    assert not server.requests and not on  # all is well: nothing is worked out in advance

    gemini.error = DOWN
    await _motion(hass, "on")
    await _motion(hass, "off")
    rt.brain._memo.clear()
    _later(rt)
    server.requests.clear()
    rt.brain.tick(time.time())
    await _done(hass)
    assert len(server.rooms) == 1 and server.rooms[0]["room"]["someone_in_it"] is True
    assert len(on) == 1  # nobody there: nothing is switched
    server.error = DecisionsError("not asked")
    await _motion(hass, "on")
    assert len(on) == 2 and len(server.rooms) == 1 and "Mac decided" in _reason(rt)


async def test_a_no_that_was_worked_out_in_advance_is_told_once(
        hass: HomeAssistant, config_dir, gemini, server) -> None:
    _, rt, on, _ = await _with_backup(hass)
    gemini.error, server.answers["on"] = DOWN, 0.1
    rt.brain._down_since = time.time()
    rt.brain.tick(time.time())
    await _done(hass)

    def told() -> int:
        return len([r for r in rt.engine.records if r.status == "abstained" and "Mac decided" in r.reason])

    assert len(server.rooms) == 1 and told() == 0
    for _ in range(3):
        await _motion(hass, "on")
        await _motion(hass, "off")
        assert told() == 1
    assert not on and len(server.rooms) == 1


async def test_looking_ahead_notices_that_it_is_back(hass: HomeAssistant, config_dir, gemini, server) -> None:
    _, rt, _, _ = await _with_backup(hass)
    gemini.error = DOWN
    await _motion(hass, "on")
    await _motion(hass, "off")
    assert rt.brain._down_since is not None
    assert not any("automate" in p["questions"] for p in gemini.requests)  # not the time for that
    gemini.error = None
    _later(rt)
    n = len(server.requests)
    rt.brain.tick(time.time())
    await _done(hass)
    assert rt.brain._down_since is None and len(server.requests) == n


async def test_a_broken_backup_is_noticed_before_it_is_needed(hass: HomeAssistant, config_dir, gemini, server) -> None:
    entry, rt, on, _ = await _with_backup(hass)

    def sensor() -> tuple:
        attrs = hass.states.get("binary_sensor.automation_advisor_decision_model_online").attributes
        return attrs.get("backup"), attrs.get("backup_error")

    assert sensor() == ("Mac", None)
    server.error = DecisionsError("HTTP 500: no such model", 500)
    rt.brain.tick(time.time())
    await _done(hass)
    assert "no such model" in rt.status()["decider"]["backup"]["last_error"] and "no such model" in sensor()[1]
    assert rt.brain._down_since is None and not on and rt.brain._check_at - time.time() < 900
    server.error = None
    rt.brain.tick(time.time() + 900)
    await _done(hass)
    assert rt.status()["decider"]["backup"]["last_error"] is None and sensor() == ("Mac", None)
    assert rt.brain._check_at - time.time() > 3600
    await entry.runtime_data.connections.async_use(DECISION_BACKUP, None)
    await _done(hass)
    assert sensor() == (None, None)


async def test_someone_walking_in_goes_before_the_sunset(hass: HomeAssistant, config_dir, gemini, server) -> None:
    """The sun sets in every room at once; the computer at home answers one question at a time."""
    _, rt, on, _ = await _with_backup(hass)
    reg = er.async_get(hass)
    for name in ("Attic", "Bedroom", "Hall", "Office"):
        area = ar.async_get(hass).async_create(name)
        for domain, attrs in (("light", {}), ("binary_sensor", {"device_class": "motion"})):
            eid = reg.async_get_or_create(domain, "test", name, suggested_object_id=name.lower()).entity_id
            reg.async_update_entity(eid, area_id=area.id)
            hass.states.async_set(eid, "off", {"friendly_name": name, **attrs})
    await _registry(rt)
    await _done(hass)
    gemini.error = DOWN
    rt.brain.client._consecutive = 1  # known to fail: the backup is asked at once
    server.gate = asyncio.Event()
    rt.brain._house("The sun just set.", time.time())
    await asyncio.sleep(0.05)
    first = len(server.requests)
    assert first == 1  # not five at once
    hass.states.async_set(MOTION, "on", {"device_class": "motion"})
    await asyncio.sleep(0.05)
    assert len(server.requests) == 2  # the first one made way
    assert server.rooms[-1]["what_just_happened"].endswith("detected someone.")
    assert server.rooms[-1]["room"]["name"] == "Kitchen"
    server.gate.set()
    await _done(hass)
    assert [r["room"]["name"] for r in server.rooms].count("Kitchen") <= 2
    assert {r["room"]["name"] for r in server.rooms[2:]} >= {"Attic", "Bedroom", "Hall", "Office"}
    assert on[0].data["entity_id"] == LIGHT


async def test_switching_control_off_ends_every_request(hass: HomeAssistant, config_dir, gemini, server) -> None:
    _, rt, on, _ = await _with_backup(hass)
    gemini.gate, server.gate = asyncio.Event(), asyncio.Event()
    hass.states.async_set(MOTION, "on", {"device_class": "motion"})
    await asyncio.sleep(0.1)
    assert len(rt.brain._tasks) == 2
    brain = rt.brain
    await rt.async_set(enabled=False)
    gemini.gate.set()
    server.gate.set()
    await _done(hass)
    await asyncio.sleep(0.01)
    assert not on and not brain._tasks


# ------------------------------------------------------------------- a model at home is asked briefly

DIM, PLAIN = {"supported_color_modes": ["brightness"]}, {"supported_color_modes": ["onoff"]}


def _lamp(name: str, state: str = "off", attrs: dict = DIM) -> T.Device:
    return T.Device(f"light.{name.lower()}", name, "light", state, attrs)


def test_lamps_that_are_alike_are_one_question() -> None:
    lamps = [_lamp("A"), _lamp("B"), _lamp("C"), _lamp("Plug", attrs=PLAIN)]
    tree = T.build(lamps, "Cellar", occupied_event=True, brief=True)
    assert [q.id for q in tree.questions] == ["d0_on", "d0_level", "d1_on"]  # and nothing about switching off
    assert tree.nodes["light.a"] == tree.nodes["light.c"] and 'the lights "A", "B" and "C" in Cellar' in (
        tree.questions[0].instructions)
    apart = T.build(lamps, "Cellar", occupied_event=True, brief=True, own_delay=["light.b"])
    assert apart.nodes["light.b"] != apart.nodes["light.a"] == apart.nodes["light.c"]

    empty = T.build([_lamp("A", "on"), _lamp("B", "on"), _lamp("C")], "Cellar", vacant_event=True, brief=True)
    assert [q.id for q in empty.questions] == ["d0_off_after"] and set(empty.nodes) == {"light.a", "light.b"}
    assert len(T.build(lamps, "Cellar", occupied_event=True).questions) == 9  # one in the cloud gets it all


async def test_a_model_at_home_gets_a_short_story(hass: HomeAssistant, config_dir, gemini, server) -> None:
    entry, rt, on, _ = await _with_backup(hass, DECISION)
    reg = er.async_get(hass)
    for name in ("strip", "spots"):
        reg.async_get_or_create("light", "test", name, suggested_object_id=name)
        reg.async_update_entity(f"light.{name}", area_id="kitchen")
        hass.states.async_set(f"light.{name}", "off", {"friendly_name": name})
    await _registry(rt)
    for _ in range(8):
        await _motion(hass, "on")
        await _motion(hass, "off")
        rt.brain._memo.clear()
        _later(rt)
    room = server.rooms[-1]
    assert "other_rooms" not in room and len(room["room"]["devices"]) == 1
    assert len(room["recently_in_this_room"]) <= B.BRIEF_HISTORY
    assert not server.requests[0]["questions"].keys() & {"room_off_after", "d1_on"}
    assert len(on) >= 3

    automate = [p["state"] for p in server.requests if "automate" in p["questions"]]
    assert automate and len(automate[0]["decision_just_made"]) == 1  # three lamps, one line


def test_rows_of_one_moment_are_one_line() -> None:
    row = {"ts": 600.0, "event": "presence", "action": "light.turn_on", "status": "acted", "reaction": None}
    rows = [row, {**row, "ts": 601.0}, {**row, "ts": 602.0, "action": None}, {**row, "ts": 700.0}]
    assert [len(m) for m in one_per_moment(rows)] == [2, 1, 1]


# ------------------------------------------------------------------- one request at a time


async def test_the_most_urgent_goes_first_and_the_rest_waits() -> None:
    line, order, gate = base.Line(), [], asyncio.Event()

    def work(name):
        async def run():
            order.append(name)
            await gate.wait()
            return name
        return run

    tasks = [asyncio.create_task(line.run(LATER, work("later")))]
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    for urgency, name in ((2, "house"), (1, "empty"), (0, "someone")):
        tasks.append(asyncio.create_task(line.run(urgency, work(name))))
        await asyncio.sleep(0.001)
    assert order[0] == "later" and order[-1] == "someone"  # everything else made way
    gate.set()
    assert await asyncio.gather(*tasks) == ["later", "house", "empty", "someone"]
    assert order[-3:] == ["empty", "house", "later"]  # and got its answer afterwards
    assert not line._busy and not line._waiting


async def test_a_request_nobody_waits_for_any_more_frees_the_line() -> None:
    line, forever = base.Line(), asyncio.Event()

    async def fails():
        raise DecisionsError("no")

    async def fine():
        return 1

    running = asyncio.create_task(line.run(0, forever.wait))
    await asyncio.sleep(0.001)
    waiting = [asyncio.create_task(line.run(0, fine)) for _ in range(3)]
    await asyncio.sleep(0.001)
    waiting[0].cancel()
    running.cancel()
    assert await asyncio.gather(*waiting[1:]) == [1, 1]
    assert running.cancelled() or (await asyncio.gather(running, return_exceptions=True))
    with pytest.raises(DecisionsError):
        await line.run(0, fails)
    assert await line.run(0, fine) == 1 and not line._busy


# ------------------------------------------------------------------- the job


async def test_who_can_be_the_backup(hass: HomeAssistant, config_dir, gemini, server) -> None:
    entry, rt, _, _ = await _with_backup(hass)
    conns = entry.runtime_data.connections
    assert rt.brain.backup.name == "Mac" and not rt.brain.fallback_local
    await conns.async_use(DECISION_BACKUP, LOCAL)
    assert rt.brain.backup is None and rt.brain.fallback_local
    assert rt.status()["decider"]["backup"] == {"name": "The built-in local model", "available": True}
    await conns.async_use(DECISION_BACKUP, None)
    assert conns.public()["active"][DECISION_BACKUP] is None and rt.status()["decider"]["backup"] is None
    await conns.async_use(DECISION_BACKUP, conns._active[DECISION])  # its own backup: that is none
    assert rt.brain.backup is None

    mac = next(i for i, c in conns._items.items() if c["type"] == "decision_server")
    await conns.async_use(DECISION_BACKUP, mac)
    await conns.async_delete(mac)  # unlike the one that decides, the backup can go
    assert conns.public()["active"][DECISION_BACKUP] is None and rt.brain.backup is None

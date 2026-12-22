"""The decision models and the decision tree (no Home Assistant needed)."""

from __future__ import annotations

import pytest

from custom_components.automation_advisor.realtime import tree as T
from custom_components.automation_advisor.realtime.contract import System1Answer, System1Question
from custom_components.automation_advisor.realtime.deciders import DecisionsError
from custom_components.automation_advisor.realtime.deciders.gemini import URL, GeminiDecisions
from custom_components.automation_advisor.realtime.deciders.llm import LLMDecisions
from custom_components.automation_advisor.realtime.deciders.server import ServerDecisions, endpoint
from custom_components.automation_advisor.realtime.deciders.wire import parse_answer

KEY = "AIzaTestKey1234567890"
LIGHT = T.Device("light.kitchen", "Counter lights", "light", "off", {"supported_color_modes": ["brightness"]})


def _noul(qid: str, p: float) -> System1Answer:
    return System1Answer(qid, "noul", probs={"true": p, "false": 1 - p}, confidence=max(p, 1 - p))


def _score(qid: str, pos: float) -> System1Answer:
    return System1Answer(qid, "score", score=pos, confidence=0.8)


def _client(responses, make=None, **kw):
    sent = []

    async def post(url, payload, headers, timeout_s):
        sent.append((url, payload, headers))
        item = responses.pop(0) if len(responses) > 1 else responses[0]
        if isinstance(item, Exception):
            raise item
        return item

    make = make or (lambda **k: GeminiDecisions("Gemini", api_key=KEY, **k))
    return make(http_post=post, **kw), sent


OK = {"answers": {"a": {"type": "noul", "noul": 0.9, "confidence": 0.9}}, "usage": {"total_input_tokens": 1200}}
Q = [System1Question("a", "noul", "Is it?", {"true": "yes it is", "false": "no"})]


async def test_request_matches_the_documented_format_and_counts_tokens() -> None:
    client, sent = _client([OK])
    answers = await client.ask({"room": "é"}, [
        *Q, System1Question("b", "score", "How much?", ["low", "high"]),
        System1Question("c", "choice", "Which?", {"x": "X", "y": "Y"})])
    url, payload, headers = sent[0]
    assert url == URL and headers["x-goog-api-key"] == KEY
    assert payload["model"] == "gemini-decision-2" and payload["input"] == '{"room": "é"}'
    assert payload["questions"] == {
        "a": {"type": "noul", "instructions": "Is it?",
              "criteria": {"true_description": "yes it is", "false_description": "no"}},
        "b": {"type": "score", "instructions": "How much?", "criteria": ["low", "high"]},
        "c": {"type": "choice", "instructions": "Which?", "criteria": {"x": "X", "y": "Y"}}}
    assert answers["a"].probs["true"] == 0.9 and "b" not in answers
    assert client.status()["tokens_today"] == 1200 and client.status()["cost_today_usd"] == 0.0001


async def test_one_retry_then_breaker_and_no_key_in_errors() -> None:
    client, sent = _client([DecisionsError("HTTP 503", 503), OK])
    assert await client.ask({}, Q)
    assert len(sent) == 2 and client.available

    client, sent = _client([DecisionsError(f"bad key {KEY}", 403)])
    with pytest.raises(DecisionsError) as err:
        await client.ask({}, Q)
    assert KEY not in str(err.value) and KEY not in str(client.status())
    assert len(sent) == 1 and not client.available  # a refused key is not retried
    with pytest.raises(DecisionsError):
        await client.ask({}, Q)
    assert len(sent) == 1

    client, sent = _client([TimeoutError()])
    with pytest.raises(DecisionsError, match="no answer within"):
        await client.ask({}, Q)
    assert len(sent) == 1  # a light switch cannot wait for a second timeout


async def test_an_empty_or_odd_answer_is_an_error_not_a_decision() -> None:
    for raw in ({}, {"answers": {}}, {"answers": {"other": {"type": "noul", "noul": 1}}}, []):
        client, _ = _client([raw])
        with pytest.raises(DecisionsError):
            await client.ask({}, Q)


async def test_a_decision_server_gets_the_same_questions() -> None:
    client, sent = _client([OK], lambda **k: ServerDecisions("Mac", "tiny", url="http://192.168.1.20:8000",
                                                             api_key="k1", **k))
    answers = await client.ask({"room": 1}, Q)
    url, payload, headers = sent[0]
    assert url == "http://192.168.1.20:8000/v1/systemone" and headers["Authorization"] == "Bearer k1"
    assert payload == {"model": "tiny", "state": {"room": 1}, "questions": {
        "a": {"type": "noul", "instructions": "Is it?", "criteria": {"true": "yes it is", "false": "no"}}}}
    assert answers["a"].probs["true"] == 0.9 and client.is_local and client.status()["cost_today_usd"] is None
    assert endpoint("https://x.example.com/v1") == "https://x.example.com/v1/systemone"
    with pytest.raises(ValueError):  # who is in which room does not travel in the open
        ServerDecisions("Cloud", url="http://decisions.example.com")


async def test_any_llm_can_decide() -> None:
    from types import SimpleNamespace

    asked = []

    class Provider:
        cfg = SimpleNamespace(model="qwen3:14b", ai_task_entity=None, api_key=None)
        is_local = True
        reply = 'Sure: {"a": 0.85, "b": "1", "c": {"x": 0.2, "y": 0.8}, "d": {"z": 1}}'

        async def async_generate(self, prompt, **kw):
            asked.append(prompt)
            return SimpleNamespace(data=self.reply, usage={"input_tokens": 5, "output_tokens": 2})

    questions = [*Q, System1Question("b", "score", "How much?", ["low", "high"]),
                 System1Question("c", "choice", "Which?", {"x": "X", "y": "Y"}),
                 System1Question("d", "choice", "Which?", {"x": "X", "y": "Y"})]
    client = LLMDecisions("Ollama", Provider())
    out = await client.ask({"room": 1}, questions)
    assert out["a"].probs["true"] == 0.85 and out["b"].score == 1 and out["c"].choice == "y"
    assert "d" not in out  # it named an option that was not offered
    assert '"room": 1' in asked[0] and client.status()["tokens_today"] == 7 and client.is_local
    Provider.reply = "I would rather not say"
    with pytest.raises(DecisionsError):
        await client.ask({}, questions)


@pytest.mark.parametrize(("question", "item"), [
    (Q[0], {"noul": float("nan")}), (Q[0], {"noul": 1.4}), (Q[0], {"noul": True}), (Q[0], {"noul": "0.9"}),
    (Q[0], {"type": "score", "score": 1}), (Q[0], None),
    (System1Question("b", "score", "?", ["low", "high"]), {"score": 7}),
    (System1Question("b", "score", "?", ["low", "high"]), {"score": float("inf")}),
    (System1Question("b", "score", "?", ["low", "high"]), {}),
    (System1Question("c", "choice", "?", {"x": ""}), {"choice": "unlock"}),
    (System1Question("c", "choice", "?", {"x": ""}), {"choice": ["x"]}),
])
def test_an_answer_that_does_not_fit_is_no_answer(question, item) -> None:
    assert parse_answer(question, item) is None


def test_off_light_asks_the_whole_tree_in_one_request() -> None:
    tree = T.build([LIGHT], "Kitchen", occupied_event=True)
    assert [(q.id, q.kind) for q in tree.questions] == [
        ("d0_on", "noul"), ("d0_level", "score"), ("d0_off_after", "score")]
    assert tree.questions[2].criteria[-1] == T.STAY_ON
    assert "Counter lights" in tree.questions[0].instructions and "Kitchen" in tree.questions[0].instructions


def test_walk_follows_only_the_branches_taken() -> None:
    tree = T.build([LIGHT], "Kitchen", occupied_event=True)
    devices = {LIGHT.entity_id: LIGHT}
    answers = {"d0_on": _noul("d0_on", 0.9), "d0_level": _score("d0_level", 4.5),
               "d0_off_after": _score("d0_off_after", 4)}
    plan = T.walk(tree, devices, answers, min_confidence=0.6)[LIGHT.entity_id]
    assert plan.action.service == "light.turn_on" and plan.action.data == {"brightness_pct": 55}
    assert plan.off_after_s == 8 * 60
    assert [(s.depth, s.output) for s in plan.trace] == [(0, "yes"), (1, "55%"), (1, "8 min")]

    # not sure enough, no, and no answer at all: nothing happens and nothing further is read
    for first in (_noul("d0_on", 0.55), _noul("d0_on", 0.1), None):
        plan = T.walk(tree, devices, {**answers, "d0_on": first}, min_confidence=0.6)[LIGHT.entity_id]
        assert plan.action is None and plan.off_after_s is None and len(plan.trace) == 1

    # it goes on, but stays on until someone switches it off
    def after(**probs) -> T.DevicePlan:
        ans = System1Answer("d0_off_after", "score", score=6, probs={k[1:]: p for k, p in probs.items()})
        return T.walk(tree, devices, {**answers, "d0_off_after": ans}, min_confidence=0.6)[LIGHT.entity_id]

    plan = after(_9=0.7, _8=0.3)
    assert plan.action is not None and plan.auto_off is False and plan.off_after_s is None
    # "stay on" is not a very long time: it does not stretch the delay
    assert after(_9=0.3, _4=0.7).off_after_s == 8 * 60


def test_which_questions_a_device_gets() -> None:
    on = T.Device("light.a", "A", "light", "on", {"supported_color_modes": ["onoff"]})
    kw = {"vacant_event": False, "occupied_event": False, "has_presence": True}
    assert T.roles_for(on, **{**kw, "occupied_event": True}) == []  # walking in never changes a lit lamp
    assert T.roles_for(on, **{**kw, "vacant_event": True}) == ["off_after"]
    assert T.roles_for(LIGHT, **{**kw, "vacant_event": True}) == []
    assert T.roles_for(LIGHT, **{**kw, "has_presence": False}) == ["on", "level"]
    tree = T.build([on], "Kitchen")
    assert [q.id for q in tree.questions] == ["d0_change"]  # cannot be dimmed
    assert set(tree.questions[0].criteria) == {"keep", "turn_off"}


def test_no_question_has_more_than_ten_steps() -> None:
    """llama.cpp, the usual way to run a decision model at home, refuses more."""
    climate = T.Device("climate.h", "Heating", "climate", "heat", {"temperature": 21})
    for kw in ({"vacant_event": True}, {"occupied_event": True}, {}):
        for dev in (LIGHT, T.Device("light.on", "On", "light", "on"), climate):
            for q in T.build([dev], "Room", **kw).questions:
                assert q.kind != "score" or 2 <= len(q.criteria) <= 10


def test_the_lamps_of_a_room_share_one_switch_off_question() -> None:
    lamps = [T.Device(f"light.{n}", n.title(), "light", "on") for n in ("one", "two", "three")]
    plug = T.Device("light.plug", "Pump", "light", "on", {"supported_color_modes": ["onoff"]})
    fan = T.Device("fan.f", "Fan", "fan", "on")
    tree = T.build([*lamps, plug, fan], "Basement", vacant_event=True)
    assert [q.id for q in tree.questions] == ["d3_off_after", "d4_off_after", T.ROOM_OFF]
    assert '("One", "Two", "Three") are on' in tree.questions[-1].instructions
    plans = T.walk(tree, {d.entity_id: d for d in (*lamps, plug, fan)}, {
        T.ROOM_OFF: _score(T.ROOM_OFF, 3), "d3_off_after": _score("d3_off_after", 9)}, min_confidence=0.6)
    assert [plans[d.entity_id].off_after_s for d in lamps] == [240, 240, 240]
    assert plans["light.plug"].auto_off is False and plans["fan.f"].auto_off is None

    # a lamp the people here wrote about is asked about by itself, and then one lamp is left
    tree = T.build(lamps[:2], "Basement", vacant_event=True, own_delay=["light.two"])
    assert [q.id for q in tree.questions] == ["d0_off_after", "d1_off_after"]
    # walking in: which lamps and how bright per lamp, but one switch-off time
    dark = [T.Device(d.entity_id, d.name, "light", "off") for d in lamps[:2]]
    tree = T.build(dark, "Basement", occupied_event=True)
    assert [q.id for q in tree.questions] == ["d0_on", "d0_level", "d1_on", "d1_level", T.ROOM_OFF]


def test_a_choice_is_judged_by_its_probability() -> None:
    """Some servers send a "confidence" that is scaled: 0.42 for a choice they give 61%."""
    lamp = T.Device("light.a", "A", "light", "on")
    tree = T.build([lamp], "Kitchen")
    ans = System1Answer("d0_change", "choice", "turn_off", {"turn_off": 0.61, "keep": 0.3}, confidence=0.42)
    assert T.walk(tree, {"light.a": lamp}, {"d0_change": ans}, min_confidence=0.6)["light.a"].action is not None


def test_answers_between_two_steps_are_interpolated() -> None:
    assert T.interpolate(_score("x", 0.5), T.PERCENT_STEPS) == 15
    assert T.interpolate(_score("x", 99), T.PERCENT_STEPS) == 100
    assert T.interpolate(_score("x", 2.5), T.OFF_AFTER_MIN, geometric=True) == pytest.approx(2.83, abs=0.01)
    assert T.interpolate(System1Answer("x", "score", probs={"0": 0.5, "2": 0.5}), T.PERCENT_STEPS) == 20
    assert T.interpolate(None, T.PERCENT_STEPS) is None


def test_a_clear_step_is_not_averaged_away() -> None:
    top = str(len(T.PERCENT_STEPS) - 1)
    probs = {top: 0.6, "7": 0.4}  # "100%", with a history at 80%
    assert T.interpolate(System1Answer("x", "score", score=8.2, probs=probs), T.PERCENT_STEPS) == 100
    assert T.interpolate(System1Answer("x", "score", probs={"3": 0.45, "4": 0.55}), T.PERCENT_STEPS) == T.PERCENT_STEPS[4]


def test_other_domains() -> None:
    cover = T.Device("cover.blind", "Blind", "cover", "open")
    climate = T.Device("climate.h", "Heating", "climate", "heat", {"temperature": 21})
    tree = T.build([cover, climate], "Living room")
    answers = {"d0_cover": System1Answer("d0_cover", "choice", "close", {"close": 0.8, "keep": 0.2}, confidence=0.8),
               "d1_climate": System1Answer("d1_climate", "choice", "change", {"change": 0.9}, confidence=0.9),
               "d1_setpoint": _score("d1_setpoint", 2)}
    plans = T.walk(tree, {d.entity_id: d for d in (cover, climate)}, answers, min_confidence=0.6)
    assert plans["cover.blind"].action.service == "cover.close_cover"
    assert plans["climate.h"].action.data == {"temperature": 19.0}
    unsure = {**answers, "d0_cover": System1Answer("d0_cover", "choice", "close", {"close": 0.5}, confidence=0.5)}
    assert T.walk(tree, {d.entity_id: d for d in (cover, climate)}, unsure, min_confidence=0.6)[
        "cover.blind"].action is None


def _choice(key: str, choice: str) -> dict:
    return {key: System1Answer(key, "choice", choice, {choice: 0.9}, confidence=0.9)}


@pytest.mark.parametrize(("device", "event", "answers", "service", "data"), [
    (T.Device("switch.lamp", "Lamp plug", "switch", "off"), "in", {"d0_on": _noul("d0_on", 0.9)},
     "switch.turn_on", {}),
    (T.Device("switch.lamp", "Lamp plug", "switch", "on"), None, _choice("d0_change", "turn_off"),
     "switch.turn_off", {}),
    (T.Device("fan.a", "Fan", "fan", "off", {"supported_features": 1}), "in",
     {"d0_on": _noul("d0_on", 0.9), "d0_level": _score("d0_level", 3)}, "fan.turn_on", {"percentage": 40}),
    (T.Device("fan.a", "Fan", "fan", "off", {"supported_features": 48}), "in", {"d0_on": _noul("d0_on", 0.9)},
     "fan.turn_on", {}),
    (T.Device("cover.a", "Blind", "cover", "closed"), None, _choice("d0_cover", "open"), "cover.open_cover", {}),
    (T.Device("cover.a", "Blind", "cover", "closed", {"supported_features": 15}), None,
     _choice("d0_cover", "half"), "cover.set_cover_position", {"position": 50}),
    (T.Device("climate.a", "Heating", "climate", "off", {"hvac_modes": ["off", "heat", "dry"]}), None,
     _choice("d0_climate", "heat"), "climate.set_hvac_mode", {"hvac_mode": "heat"}),
    (T.Device("climate.a", "Heating", "climate", "heat", {"hvac_modes": ["off", "heat"]}), None,
     _choice("d0_climate", "off"), "climate.set_hvac_mode", {"hvac_mode": "off"}),
])
def test_every_kind_of_device_can_be_operated(device, event, answers, service, data) -> None:
    from custom_components.automation_advisor.safety import realtime_action_problem

    tree = T.build([device], "Room", occupied_event=event == "in")
    assert set(answers) <= {q.id for q in tree.questions}
    action = T.walk(tree, {device.entity_id: device}, answers, min_confidence=0.6)[device.entity_id].action
    assert (action.service, action.data) == (service, data)
    assert realtime_action_problem(action.service, action.entity_id, action.data) is None


def test_only_what_the_device_can_do_is_offered() -> None:
    def criteria(domain, state, **attrs):
        return set(T.build([T.Device(f"{domain}.a", "A", domain, state, attrs)], "Room").questions[0].criteria)

    assert criteria("cover", "open", supported_features=3) == {"keep", "open", "close"}
    assert criteria("climate", "off", hvac_modes=["off", "cool", "dry"]) == {"keep", "cool"}
    assert criteria("climate", "heat", hvac_modes=["heat"], temperature=20) == {"keep", "change"}
    tv = T.Device("media_player.tv", "TV", "media_player", "playing", {"supported_features": 256})
    speaker = T.Device("media_player.s", "Speaker", "media_player", "playing", {"supported_features": 1})
    assert T.off_action(tv).service == "media_player.turn_off"
    assert T.off_action(speaker).service == "media_player.media_pause"


@pytest.mark.parametrize(("service", "data", "state", "attrs", "ok"), [
    ("light.turn_on", {}, "on", {}, True), ("light.turn_on", {}, "off", {}, False),
    ("light.turn_on", {}, "unavailable", {}, False), ("media_player.turn_off", {}, "standby", {}, True),
    ("media_player.turn_off", {}, "unavailable", {}, True), ("cover.close_cover", {}, "unavailable", {}, False),
    ("cover.close_cover", {}, "closing", {}, True), ("cover.close_cover", {}, "open", {}, False),
    ("cover.set_cover_position", {"position": 50}, "open", {"current_position": 100}, False),
    ("cover.set_cover_position", {"position": 50}, "open", {"current_position": 47}, True),
    ("climate.set_temperature", {"temperature": 20}, "heat", {"temperature": 20}, True),
    ("climate.set_temperature", {"temperature": 20}, "heat", {"temperature": 17}, False),
    ("climate.set_hvac_mode", {"hvac_mode": "heat"}, "off", {}, False),
])
def test_whether_a_device_did_what_it_was_told(service, data, state, attrs, ok) -> None:
    from custom_components.automation_advisor.realtime.contract import ResolvedAction

    assert T.took_effect(ResolvedAction(service, "x.y", data), state, attrs) is ok

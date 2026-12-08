"""Offline 3-decider audit (rules / posterior / Kev) over synthetic history."""

from __future__ import annotations

from datetime import UTC, date, datetime

from custom_components.automation_advisor.analysis import CAUSE_MANUAL, Event
from custom_components.automation_advisor.realtime.audit import LEARN_FROM, format_report, run_audit
from custom_components.automation_advisor.realtime.contract import System1Answer, System1Question

CAT = {"areas": [{"id": "kitchen", "name": "Kitchen"}], "entities": {
    "binary_sensor.kitchen_motion": {"area_id": "kitchen", "device_class": "motion"},
    "light.kitchen": {"area_id": "kitchen"}}}


def _history(days: int = 4):
    events, sun = [], {}
    for i in range(days):
        d = date(2026, 11, 1 + i)
        sun[d] = (datetime(d.year, d.month, d.day, 7, tzinfo=UTC).timestamp(),
                  datetime(d.year, d.month, d.day, 17, tzinfo=UTC).timestamp())
        t = datetime(d.year, d.month, d.day, 20, tzinfo=UTC).timestamp()
        events += [Event(t, "binary_sensor.kitchen_motion", "off", "on", CAUSE_MANUAL),
                   Event(t + 5, "light.kitchen", "off", "on", CAUSE_MANUAL),
                   Event(t + 120, "binary_sensor.kitchen_motion", "on", "off", CAUSE_MANUAL),
                   Event(t + 2820, "light.kitchen", "on", "off", CAUSE_MANUAL)]
    return events, sun


class _Kev:
    name = "kev:fake"
    available = True

    def __init__(self) -> None:
        self.calls = 0

    async def ask(self, state: dict, questions: list[System1Question]) -> dict[str, System1Answer]:
        self.calls += 1
        return {q.id: (System1Answer(id=q.id, kind="score", score=2.0, probs={"2": 1.0}, confidence=1.0)
                       if q.kind == "score" else
                       System1Answer(id=q.id, kind="choice", choice="turn_on",
                                     probs={"turn_on": 0.95, "turn_off": 0.01, "noop": 0.04}, confidence=0.95))
                for q in questions}


def test_rules_and_posterior_without_kev() -> None:
    events, sun = _history()
    rep = run_audit(events, CAT, UTC, sun=sun)
    assert set(rep["deciders"]) == {"prior", "posterior"} and rep["days"] == 4
    prior = rep["deciders"]["prior"]
    assert prior["helpful_off"] >= 3 and prior["person_actions"] == 8  # on + off per evening
    assert "posterior" in format_report(rep)
    assert "confirmed" not in LEARN_FROM and "acted" not in LEARN_FROM


def test_kev_decider_asks_once_per_context_and_is_scored() -> None:
    events, sun = _history()
    kev = _Kev()
    rep = run_audit(events, CAT, UTC, sun=sun, provider=kev)
    k, full = rep["deciders"]["kev"], rep["deciders"]["kev_full_ai"]
    assert k["days"] == 4 and full["days"] == 4 and k["kev_requests"] >= 1
    # both Kev deciders share one memo: the server is asked once per distinct request
    assert kev.calls == k["kev_requests"] + full["kev_requests"] and full["kev_requests"] == 0
    assert k["kev_requests"] <= 8
    assert k["kev_hits"] >= 1 and full["kev_hits"] >= 1


def test_unreachable_kev_falls_back_and_is_noted() -> None:
    class Down(_Kev):
        async def ask(self, state, questions):
            raise ConnectionError("down")

    events, sun = _history(2)
    rep = run_audit(events, CAT, UTC, sun=sun, provider=Down())
    k = rep["deciders"]["kev"]
    assert k["notes"] and k["actions"] == rep["deciders"]["posterior"]["actions"]
    assert set(rep["deciders"]) == {"prior", "posterior", "kev", "kev_full_ai"}

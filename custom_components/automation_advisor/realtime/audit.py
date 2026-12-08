"""Offline audit: three deciders replayed over the same recorded history with the real Engine.

1. **prior**      the bootstrap rules alone (what v1 shipped).
2. **posterior**  the rules as a prior plus online counts, evaluated *prequentially*: day d is
                  decided by a posterior that has only seen the outcomes of days before d.
3. **kev**        the posterior at stage 2 with a System-1 server (Kev) answering through the real
                  ``SpeculativeCache``; low-confidence answers fall back to the posterior.
4. **kev_full_ai** stage 3: Kev with no rule prior (the posterior's counts only). Decisions Kev is
                  not asked about (vacancy turn-offs are timer-owned) stay with the local graph.

Both Kev deciders get their own copy of the day's graph and share one memo of Kev's answers, so
the server is asked once per distinct (state, questions).

Every decider is scored by ``simulator.simulate_graph`` against what people and automations
actually did. Use the real registry catalog (``--catalog``, from the panel's "Export catalog") or
areas are guessed and the numbers mean little.

Blocking and slow by design (one HTTP request per distinct context for Kev): run it from the CLI
(``scripts/audit_kev.py``) or an executor, never in Home Assistant's event loop.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, tzinfo
from typing import Any

from .. import analysis as A
from .bootstrap import build_default_graph
from .contract import DecisionGraph, DecisionOutcome, EngineSettings, Features, Outcome
from .simulator import SimulationResult, simulate_graph

WARMUP_S = 2 * 3600.0  # history before each day replayed to settle the context (not scored twice)
LEARN_FROM = frozenset({"missed", "reon", "overridden"})
METRICS = ("actions", "agreed_person", "agreed_automation", "helpful_off", "false_actions",
           "overridden", "missed_person", "person_actions", "automation_actions")


@dataclass(slots=True)
class DeciderReport:
    name: str
    days: int = 0
    totals: dict[str, float] = field(default_factory=lambda: {m: 0 for m in METRICS})
    saved_min: float = 0.0
    kev_requests: int = 0
    kev_hits: int = 0
    notes: list[str] = field(default_factory=list)

    def add(self, res: SimulationResult) -> None:
        self.days += 1
        for m in METRICS:
            self.totals[m] += getattr(res, m)
        self.saved_min += res.saved_min

    @property
    def person_coverage(self) -> float:
        p = self.totals["person_actions"]
        return 0.0 if not p else 1.0 - self.totals["missed_person"] / p

    @property
    def false_rate(self) -> float:
        a = self.totals["actions"]
        return 0.0 if not a else (self.totals["false_actions"] + self.totals["overridden"]) / a

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "days": self.days, **{k: int(v) for k, v in self.totals.items()},
                "saved_h": round(self.saved_min / 60.0, 1), "person_coverage": round(self.person_coverage, 3),
                "false_rate": round(self.false_rate, 3), "kev_requests": self.kev_requests,
                "kev_hits": self.kev_hits, "notes": self.notes}


class MemoProvider:
    """Wraps a System1Provider and answers repeated (state, questions) from memory."""

    def __init__(self, provider: Any) -> None:
        self.provider = provider
        self.name = getattr(provider, "name", "kev")
        self.calls = 0
        self._memo: dict[str, Any] = {}

    @property
    def available(self) -> bool:
        return bool(getattr(self.provider, "available", True))

    async def ask(self, state: Any, questions: list) -> Any:
        import json

        key = json.dumps([state, [(q.id, q.kind, q.instructions, q.criteria) for q in questions]],
                         sort_keys=True, default=str)
        if key not in self._memo:
            self.calls += 1
            self._memo[key] = await self.provider.ask(state, questions)
        return self._memo[key]


class SyncKevCache:
    """``DecisionCache`` for offline replays: on a lookup whose context Kev has not answered yet,
    ask it synchronously (one request per distinct quantised context), then answer from the real
    ``SpeculativeCache``. Never use inside Home Assistant."""

    def __init__(self, cache: Any, loop: asyncio.AbstractEventLoop) -> None:
        self.cache = cache
        self.loop = loop
        self.requests = 0
        self.failures = 0
        self._asked: set[tuple] = set()

    def lookup(self, root: str, features: Features) -> Outcome | None:
        out = self.cache.lookup(root, features)
        if out is not None or self.cache._scenario_for(root, features) is None:
            return out
        key = (root, self.cache._context_sig(root, features))
        if key in self._asked:
            return None
        self._asked.add(key)
        self.requests += 1
        try:
            self.loop.run_until_complete(self.cache.async_refresh(features, roots=[root], force=True))
        except Exception:  # noqa: BLE001 - an unreachable server = the posterior decides
            self.failures += 1
            return None
        return self.cache.lookup(root, features)


def _days(events: list[A.Event], tz: tzinfo) -> list[date]:
    return sorted({datetime.fromtimestamp(e.ts, tz).date() for e in events})


def _day_bounds(d: date, tz: tzinfo) -> tuple[float, float]:
    start = datetime(d.year, d.month, d.day, tzinfo=tz)
    return start.timestamp(), (start + timedelta(days=1)).timestamp()


def _day_events(events: list[A.Event], d: date, tz: tzinfo) -> list[A.Event]:
    lo, hi = _day_bounds(d, tz)
    return [e for e in events if lo - WARMUP_S <= e.ts < hi]


def run_audit(
    events: list[A.Event],
    catalog: dict,
    tz: tzinfo,
    *,
    sun: dict[date, tuple[float, float]] | None = None,
    provider: Any = None,
    vacancy_off_min: float = 10.0,
    domains: tuple[str, ...] = ("light",),
    clock: Callable[[], float] | None = None,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run the three deciders day by day; ``provider`` (a ``System1Provider``) enables the kev decider."""
    from .cache import STAGE_BLENDED, STAGE_FULL_AI, SpeculativeCache
    from .rdm import graph_from_dict, graph_to_dict
    from .training import apply_outcomes_to_graph, wrap_with_posterior

    base, notes = build_default_graph(catalog, vacancy_off_min=vacancy_off_min, domains=domains)
    settings = EngineSettings(enabled=True, shadow=False, log_size=5000, soft_off_s=0.0)
    days = _days(events, tz)
    reports = {"prior": DeciderReport("prior"), "posterior": DeciderReport("posterior")}
    kev_stages = {"kev": STAGE_BLENDED, "kev_full_ai": STAGE_FULL_AI}
    memo = MemoProvider(provider) if provider is not None else None
    if provider is not None:
        for name in kev_stages:
            reports[name] = DeciderReport(name)
    posterior = wrap_with_posterior(base, catalog)
    learned: list[DecisionOutcome] = []
    loop = asyncio.new_event_loop() if provider is not None else None
    sync_cache: SyncKevCache | None = None
    try:
        for i, d in enumerate(days):
            day_events = _day_events(events, d, tz)
            if not day_events:
                continue
            if progress:
                progress(f"day {i + 1}/{len(days)} {d.isoformat()}: {len(day_events)} events")
            reports["prior"].add(simulate_graph(day_events, base, catalog, tz, sun=sun, settings=settings))

            today: list[DecisionOutcome] = []
            graph_d = apply_outcomes_to_graph(posterior, learned, catalog)[0] if learned else posterior
            reports["posterior"].add(simulate_graph(day_events, graph_d, catalog, tz, sun=sun,
                                                    settings=settings, on_outcome=today.append))

            if memo is not None and loop is not None:
                for name, stage in kev_stages.items():
                    own = graph_from_dict(graph_to_dict(graph_d))  # never share the posterior's graph
                    cache = SpeculativeCache(memo, own, catalog, default_stage=stage,
                                             ttl_s=10 * 365 * 86400.0, clock=clock or (lambda: 0.0))
                    before = memo.calls
                    sync_cache = SyncKevCache(cache, loop)
                    reports[name].add(simulate_graph(day_events, own, catalog, tz, sun=sun,
                                                     settings=replace(settings), cache=sync_cache))
                    reports[name].kev_requests += memo.calls - before
                    reports[name].kev_hits += int(cache.stats().get("hits", 0))
                    if sync_cache.failures:
                        reports[name].notes.append(
                            f"{d.isoformat()}: {sync_cache.failures} Kev request(s) failed")
            # Prequential: only what people did. In a replay nobody can react to the engine, so its
            # actions always come back "confirmed"; learning from those would reinforce itself.
            learned.extend(o for o in today if o.outcome in LEARN_FROM)
    finally:
        if loop is not None:
            loop.close()
    return {"days": len(days), "notes": notes, "deciders": {k: r.as_dict() for k, r in reports.items()}}


def format_report(report: dict[str, Any]) -> str:
    rows = list(report["deciders"].values())
    cols = ("actions", "agreed_person", "agreed_automation", "helpful_off", "false_actions", "overridden",
            "missed_person", "person_actions", "person_coverage", "false_rate", "saved_h", "kev_requests")
    width = max(len(c) for c in cols) + 2
    lines = [f"Audit over {report['days']} day(s)", "".ljust(width) + "".join(r["name"].rjust(12) for r in rows)]
    for c in cols:
        lines.append(c.ljust(width) + "".join(str(r.get(c, "")).rjust(12) for r in rows))
    for r in rows:
        lines.extend(f"note ({r['name']}): {n}" for n in r.get("notes", []))
    return "\n".join(lines)


__all__ = ["DeciderReport", "MemoProvider", "SyncKevCache", "format_report", "run_audit"]

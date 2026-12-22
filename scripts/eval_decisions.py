"""Compare decision models on the made-up situations in eval_cases.py.

    API_KEY=... .venv/bin/python scripts/eval_decisions.py run gemini_decisions --out gemini.json
    .venv/bin/python scripts/eval_decisions.py run decision_server --url http://192.168.1.20:8009 --out server.json
    .venv/bin/python scripts/eval_decisions.py report gemini.json server.json

`run` asks one model everything, in the way live control does, and keeps the raw answers. `report`
scores one or more of those files; it needs no model. Sends nothing from your home.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import statistics
import sys
import time
from unittest.mock import patch

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import eval_cases as E  # noqa: E402

from custom_components.automation_advisor import connections as C, providers  # noqa: E402
from custom_components.automation_advisor.realtime import tree as T  # noqa: E402
from custom_components.automation_advisor.realtime.contract import System1Answer  # noqa: E402

BAR = 0.6  # what live control uses


def requests() -> list[tuple[str, dict, list]]:
    """(id, input, questions) of everything that is asked, each situation once."""
    out: dict[str, tuple] = {}
    cases = [*E.CASES, *E.OPEN, *(c for p in E.PAIRS for c in p[1:3])]
    for case in cases:
        out.setdefault(case.id, (case.id, case.state(), case.tree().questions))
    for name, state, _ in E.AUTOMATE:
        out[f"automate:{name}"] = (f"automate:{name}", state, [T.AUTOMATE_QUESTION])
    return list(out.values())


async def run(args: argparse.Namespace) -> None:
    conn = C.clean({"type": args.type, "url": args.url, "model": args.model or C.TYPES[args.type].default_model,
                    "api_key": os.environ.get("API_KEY", "")})
    rows, failed = [], []
    async with aiohttp.ClientSession() as session:
        for module in (C, providers):  # there is no Home Assistant here to get a session from
            patch.object(module, "async_get_clientsession", return_value=session).start()
        client = C.build_decider(None, conn)
        client.timeout_s = args.timeout
        client._max_per_min = 10**6  # the limit that protects a home would stop the test
        for turn in range(args.repeat):
            for id_, state, questions in requests():
                start = time.perf_counter()
                try:
                    got = await client.ask(state, questions)
                except Exception as err:  # noqa: BLE001 - a failure is a result here
                    failed.append(f"{id_}: {type(err).__name__} {err}")
                    continue
                ms = (time.perf_counter() - start) * 1000
                rows.append({"id": id_, "turn": turn, "ms": round(ms, 1), "asked": len(questions), "answers": {
                    q: {"kind": a.kind, "choice": a.choice, "probs": a.probs, "score": a.score,
                        "confidence": a.confidence} for q, a in got.items()}})
    status = client.status()
    Path(args.out).write_text(json.dumps({"name": args.name or args.model or args.type, "rows": rows, "failed": failed,
                                          "tokens": status["tokens_today"], "requests": len(rows)}))
    print(f"{args.out}: {len(rows)} answers, {len(failed)} failures {failed[:3]}")


# ------------------------------------------------------------------------------------ scoring


class Result:
    def __init__(self, path: str) -> None:
        raw = json.loads(Path(path).read_text())
        self.name, self.rows, self.failed = raw["name"], raw["rows"], raw["failed"]
        self.tokens, self.requests = raw["tokens"], raw["requests"]
        self.by = {(r["id"], r["turn"]): r for r in self.rows}
        self.turns = 1 + max(r["turn"] for r in self.rows)

    def answers(self, id_: str, turn: int = 0) -> dict[str, System1Answer]:
        row = self.by.get((id_, turn)) or {"answers": {}}
        return {q: System1Answer(q, a["kind"], choice=a["choice"], probs=a["probs"], score=a["score"],
                                 confidence=a["confidence"]) for q, a in row["answers"].items()}

    def value(self, case: E.Case, device: str, role: str, turn: int = 0):
        """The number or choice behind one answer: P(yes), percent, minutes, or a choice."""
        role, _, option = role.partition(":")
        i = next(i for i, d in enumerate(case.devices) if device in ("*", d.name))
        a = self.answers(case.id, turn).get(f"d{i}_{role}")
        if a is None:
            return None
        if role == "on":
            return a.probs.get("true")
        if role == "level":
            return T.interpolate(a, T.PERCENT_STEPS)
        if role == "off_after":
            stay, minutes = T._off_after(a)
            return "stay" if stay else minutes
        return a.probs.get(option, 0.0) if option else a


def judge(want: E.Want, value, bar: float = BAR, plain: bool = True) -> bool:
    """Whether the answer leads to what was expected, by the rules live control applies.
    ``plain=False`` compares the server's own confidence in a choice with the bar, not its probability."""
    if value is None:
        return False
    if want.role == "on":
        return (value >= bar) == want.ok
    if want.role in ("change", "cover", "climate"):
        sure = value.probs.get(value.choice, 0.0) if plain else (value.confidence or 0.0)
        return (value.choice if value.choice == "keep" or sure >= bar else "keep") in want.ok
    if want.ok == "stay" or value == "stay":
        return want.ok == value
    return want.ok[0] <= value <= want.ok[1]


GROUPS = {"on": "Switch it on?", "level": "How bright?", "off_after": "Off after how long?",
          "choice": "Change, blinds, heating", "automate": "Make it an automation?"}


def score(r: Result, bar: float = BAR, plain: bool = True, turn: int = 0) -> dict[str, list]:
    out: dict[str, list] = {g: [] for g in GROUPS}
    for case in E.CASES:
        for want in case.want:
            group = want.role if want.role in GROUPS else "choice"
            value = r.value(case, want.device, want.role, turn)
            out[group].append((f"{case.id} / {want.device}", judge(want, value, bar, plain), value, want))
    for name, _, ok in E.AUTOMATE:
        a = r.answers(f"automate:{name}", turn).get("automate")
        p = a.probs.get("true") if a else None
        out["automate"].append((name, p is not None and (p >= bar) == ok, p, E.Want("", "on", ok, name)))
    return out


def auc(pairs: list[tuple[float, bool]]) -> float:
    """How often a case that should be yes got a higher probability than one that should be no."""
    yes, no = [p for p, ok in pairs if ok], [p for p, ok in pairs if not ok]
    return sum((a > b) + (a == b) / 2 for a in yes for b in no) / (len(yes) * len(no))


def order(value) -> float:
    return float("inf") if value == "stay" else value


def paired(r: Result) -> list[tuple[str, bool, object, object, str]]:
    out = []
    for name, first, second, device, role, moves in E.PAIRS:
        a, b = r.value(first, device, role), r.value(second, device, role)
        ok = a is not None and b is not None
        if ok:
            x, y = order(a), order(b)
            least = 0.0 if x == y else 5.0 if role == "level" else 0.1 * min(x, y) if role == "off_after" else 0.05
            ok = (x - y if moves == "down" else y - x) > least
        out.append((name, ok, a, b, moves))
    return out


def fmt(v) -> str:
    if v is None:
        return "none"
    if isinstance(v, System1Answer):
        return f"{v.choice} {v.probs.get(v.choice, 0):.2f}"
    return v if isinstance(v, str) else f"{v:.2f}" if v <= 1 else f"{v:.0f}"


def p95(xs: list[float]) -> float:
    return sorted(xs)[min(len(xs) - 1, round(0.95 * (len(xs) - 1)))]


def report(paths: list[str], details: bool) -> None:
    results = [Result(p) for p in paths]
    for r in results:
        s = score(r)
        total = [x for g in s.values() for x in g]
        print(f"\n=== {r.name}: {sum(ok for _, ok, *_ in total)}/{len(total)} right at a {BAR:.0%} bar "
              f"({r.requests} answers, {len(r.failed)} failed)")
        for g, items in s.items():
            print(f"  {GROUPS[g]:26} {sum(ok for _, ok, *_ in items)}/{len(items)}")
        on = [(v, w.ok) for _, _, v, w in s["on"] if v is not None]
        wrong_on = sum(1 for p, ok in on if p >= BAR and not ok)
        missed = sum(1 for p, ok in on if p < BAR and ok)
        print(f"  switched on wrongly {wrong_on}/{sum(not ok for _, ok in on)}, light missed {missed}/{sum(ok for _, ok in on)}, "
              f"yes above no {auc(on):.2f}, squared error {statistics.mean((p - ok) ** 2 for p, ok in on):.3f}")
        print("  right answers to 'switch it on?' by bar:", "  ".join(
            f"{b:.0%} {sum((p >= b) == ok for p, ok in on)}" for b in (.2, .3, .4, .5, .6, .7, .8)), f"of {len(on)}")
        print(f"  choices by the server's confidence instead of the probability: "
              f"{sum(ok for _, ok, *_ in score(r, plain=False)['choice'])}/{len(s['choice'])}, "
              f"top choice whatever the bar: {sum(ok for _, ok, *_ in score(r, 0.0)['choice'])}/{len(s['choice'])}")
        moved = paired(r)
        print(f"  one fact changed, answer moved the right way: {sum(ok for _, ok, *_ in moved)}/{len(moved)}")
        ms = [x["ms"] for x in r.rows]
        print(f"  time: median {statistics.median(ms):.0f} ms, 95% within {p95(ms):.0f} ms, slowest {max(ms):.0f} ms, "
              f"first {ms[0]:.0f} ms; {r.tokens / max(1, r.requests):.0f} tokens per question set")
        if r.turns > 1:
            flips = [n for g in GROUPS for n in {
                a[0] for t in range(1, r.turns) for a, b in zip(score(r)[g], score(r, turn=t)[g], strict=True) if a[1] != b[1]}]
            print(f"  different result when asked again: {len(flips)} {flips}")
        if details:
            for g, items in s.items():
                for n, ok, v, w in items:
                    if not ok:
                        print(f"    WRONG {GROUPS[g]:24} {n}: {fmt(v)}, expected {w.ok} ({w.why})")
            for n, ok, a, b, moves in moved:
                if not ok:
                    print(f"    PAIR  {n}: {fmt(a)} -> {fmt(b)}, expected {moves}")
    if len(results) > 1:
        first = results[0]
        for r in results[1:]:
            same = total = 0
            for case in E.OPEN:
                tree = case.tree()
                devices = {d.entity_id: d for d in case.devices}
                x, y = (T.walk(tree, devices, q.answers(case.id), min_confidence=BAR) for q in (first, r))
                for eid in tree.nodes:
                    total += 1
                    same += (x[eid].action and x[eid].action.service) == (y[eid].action and y[eid].action.service)
            print(f"\nmatters of taste: {r.name} does the same as {first.name} in {same}/{total}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare decision models on made-up rooms.")
    sub = parser.add_subparsers(dest="what", required=True)
    go = sub.add_parser("run")
    go.add_argument("type", choices=[t for t in C.TYPES if t != "ha_ai_task"])
    go.add_argument("--url", default="")
    go.add_argument("--model", default="")
    go.add_argument("--name", default="")
    go.add_argument("--timeout", type=float, default=30.0)
    go.add_argument("--repeat", type=int, default=1)
    go.add_argument("--out", required=True)
    rep = sub.add_parser("report")
    rep.add_argument("files", nargs="+")
    rep.add_argument("--details", action="store_true")
    args = parser.parse_args()
    if args.what == "run":
        asyncio.run(run(args))
    else:
        report(args.files, args.details)


if __name__ == "__main__":
    main()

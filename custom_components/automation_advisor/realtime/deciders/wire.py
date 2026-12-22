"""Typed questions and their answers as JSON: the format decision APIs share.

An answer comes from another machine and ends up moving things in the home, so parsing is strict:
a choice that was not offered, a level outside the scale or a number that is not finite is no
answer at all.
"""

from __future__ import annotations

import math
from typing import Any

from ..contract import System1Answer, System1Question


def serialize_question(q: System1Question, *, noul_keys: tuple[str, str] = ("true", "false")) -> dict[str, Any]:
    out: dict[str, Any] = {"type": q.kind, "instructions": q.instructions}
    if q.kind == "choice":
        out["criteria"] = dict(q.criteria) if isinstance(q.criteria, dict) else {str(k): "" for k in q.criteria}
    elif q.kind == "score":
        out["criteria"] = list(q.criteria)
    elif q.kind == "noul":
        if q.criteria:
            out["criteria"] = {noul_keys[0]: q.criteria.get("true", ""), noul_keys[1]: q.criteria.get("false", "")}
    else:
        raise ValueError(f"Unsupported question kind: {q.kind!r}")
    return out


def number(value: Any) -> float | None:
    """A finite number, or None. Booleans and text are not numbers here."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _probs(raw: Any, allowed: set[str]) -> dict[str, float]:
    if not isinstance(raw, dict):
        return {}
    return {str(k): min(v, 1.0) for k, p in raw.items()
            if str(k) in allowed and (v := number(p)) is not None and v >= 0}


def _confidence(value: Any, fallback: float | None) -> float | None:
    v = number(value)
    return min(max(v, 0.0), 1.0) if v is not None else fallback


def parse_answer(q: System1Question, item: Any) -> System1Answer | None:
    """One answer, or None when it does not fit the question."""
    if not isinstance(item, dict) or str(item.get("type") or q.kind) != q.kind:
        return None
    if q.kind == "noul":
        p = number(item.get("noul"))
        if p is None or not 0.0 <= p <= 1.0:
            return None
        return System1Answer(q.id, "noul", choice="true" if p >= 0.5 else "false",
                             probs={"true": p, "false": 1.0 - p}, confidence=max(p, 1.0 - p))
    if q.kind == "score":
        top = len(q.criteria) - 1
        probs = _probs(item.get("probabilities"), {str(i) for i in range(top + 1)})
        score = number(item.get("score"))
        if score is not None and not 0.0 <= score <= top:
            return None
        if score is None and not sum(probs.values()):
            return None
        return System1Answer(q.id, "score", probs=probs, score=score,
                             confidence=_confidence(item.get("confidence"), max(probs.values(), default=None)))
    options = {str(k) for k in q.criteria}
    probs = _probs(item.get("probabilities"), options)
    choice = item.get("choice")
    if choice is None and probs:
        choice = max(probs, key=probs.__getitem__)
    if not isinstance(choice, str) or choice not in options:
        return None
    return System1Answer(q.id, "choice", choice=choice, probs=probs,
                         confidence=_confidence(item.get("confidence"), probs.get(choice)))


def parse_answers(raw: Any, questions: list[System1Question]) -> dict[str, System1Answer]:
    """The usable answers of a response; whatever is missing or malformed is left out."""
    answers = (raw.get("answers") or raw.get("results")) if isinstance(raw, dict) else None
    if not isinstance(answers, dict):
        raise ValueError("the response has no answers")
    return {q.id: a for q in questions if (a := parse_answer(q, answers.get(q.id))) is not None}

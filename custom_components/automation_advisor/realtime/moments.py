"""Comparing what happened in a room at different times. Pure functions on rows of the history."""

from __future__ import annotations

from typing import Any

ALIKE_MIN = 180  # what was decided at about this time of day says something about now


def one_per_moment(rows: list[dict]) -> list[list[dict]]:
    """The rows about the same thing at the same moment together: a room with four lamps has four of each."""
    moments: dict[tuple, list[dict]] = {}
    for r in rows:
        moments.setdefault((r["ts"] // 60, *(r.get(k) for k in ("event", "action", "state", "status", "reaction"))),
                           []).append(r)
    return list(moments.values())


def same_light(then: int | None, now: int | None) -> bool:
    """Whether two light levels are close enough for the same answer: 5 and 8 lx are, 5 and 40 are not."""
    if then is None or now is None:
        return then is now
    return abs(then - now) < 5 or max(then, now) < 2 * min(then, now)


def minutes_apart(then: dict[str, Any], now: dict[str, Any]) -> int | None:
    """How far apart two moments are on the clock; None when the situation was another one."""
    lux, up = now.get("lux"), now.get("sun_up")
    if not (same_light(then.get("lux"), lux) and then.get("mode") == now.get("mode")
            and bool(then.get("people_home")) == bool(now.get("people_home"))
            and (lux is not None or then.get("sun_up") == up and (
                not up or then.get("weather") == now.get("weather")))):
        return None
    a, b = (int(t[:2]) * 60 + int(t[3:]) for t in (then["time"], now["time"]))
    apart = min(abs(a - b), 1440 - abs(a - b))
    return apart if apart <= ALIKE_MIN else None

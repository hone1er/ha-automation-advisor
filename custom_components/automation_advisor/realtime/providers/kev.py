"""Kev (and TypeSafe /v1/systemone-compatible) System-1 decision model provider.

Architecture (jaredpalmer/kev):
- Single forward pass over ONE deterministic quantised whole-house ``state`` JSON object plus
  N typed questions (``choice``, ``noul``, ``score``).
- Hypothetical triggers live in the **questions**, NOT the state, so Kev's built-in KV + DeltaNet
  ``PrefixCache`` computes the home state prefix ONCE and answers all room/device questions
  cheaply (~149->28 ms on Kev-0.8B MLX; ~721->136 ms on Kev-4B MLX).
- Never called on the hot path: runs asynchronously in the slow path to populate
  ``SpeculativeCache``, with strict timeouts and a transport circuit breaker so a sleeping Mac or
  offline server never blocks or spams Home Assistant.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from ipaddress import ip_address
import logging
import math
import time
from typing import Any
from urllib.parse import urlparse

from ..contract import (
    HOME_MODES,
    DecisionGraph,
    Features,
    System1Answer,
    System1Question,
)

_LOGGER = logging.getLogger(__name__)

# Ordered discrete levels for Kev `score` questions -> continuous numeric targets.
DEFAULT_BRIGHTNESS_LEVELS: tuple[tuple[str, int], ...] = (
    ("Very dim nightlight (15%)", 15),
    ("Soft ambient evening (40%)", 40),
    ("Comfortable everyday (70%)", 70),
    ("Full bright task lighting (100%)", 100),
)
DEFAULT_COVER_LEVELS: tuple[tuple[str, int], ...] = (
    ("Fully closed (0%)", 0),
    ("Mostly closed for glare/privacy (25%)", 25),
    ("Half open (50%)", 50),
    ("Mostly open (75%)", 75),
    ("Fully open (100%)", 100),
)
DEFAULT_FAN_LEVELS: tuple[tuple[str, int], ...] = (
    ("Low whisper (25%)", 25),
    ("Medium airflow (50%)", 50),
    ("High airflow (75%)", 75),
    ("Maximum boost (100%)", 100),
)

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})

HttpPostFn = Callable[[str, dict[str, Any], dict[str, str], float], Awaitable[dict[str, Any]]]


def is_lan_url(url: str) -> bool:
    """True when ``url`` points to loopback, .local mDNS, or RFC1918/ULA private network."""
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    if not host:
        return False
    if host in _LOCAL_HOSTS or host.endswith(".local") or host.endswith(".lan") or host.endswith(".home"):
        return True
    try:
        ip = ip_address(host)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local


def score_to_value(answer: System1Answer, levels: tuple[tuple[str, int], ...]) -> float:
    """Convert a Kev ``score`` answer (expected index or probability distribution) into a number."""
    if not levels:
        return 0.0
    if answer.probs:
        total_w = 0.0
        weighted = 0.0
        for idx, (_, val) in enumerate(levels):
            p = float(answer.probs.get(str(idx), 0.0))
            if p > 0.0:
                weighted += p * val
                total_w += p
        if total_w > 0.0:
            return round(weighted / total_w, 2)
    if answer.score is not None and math.isfinite(answer.score):
        pos = min(max(float(answer.score), 0.0), float(len(levels) - 1))
        lo = int(math.floor(pos))
        hi = min(len(levels) - 1, int(math.ceil(pos)))
        frac = pos - lo
        return round(levels[lo][1] * (1.0 - frac) + levels[hi][1] * frac, 2)
    return float(levels[-1][1])


def _hour_bucket_label(hour: float | None) -> str:
    if hour is None:
        return "unknown"
    h = int(hour) % 24
    if 0 <= h < 5:
        return "late_night (00:00-05:00)"
    if 5 <= h < 9:
        return "morning (05:00-09:00)"
    if 9 <= h < 12:
        return "late_morning (09:00-12:00)"
    if 12 <= h < 17:
        return "afternoon (12:00-17:00)"
    if 17 <= h < 21:
        return "evening (17:00-21:00)"
    return "night (21:00-24:00)"


def _quantise(v: float | None, step: float = 1.0) -> int | float | None:
    if v is None or not math.isfinite(v):
        return None
    q = round(v / step) * step
    return int(round(q)) if float(step).is_integer() else round(q, 2)


def build_house_state(
    features: Features,
    catalog: dict[str, Any],
    *,
    active_intents: list[str] | None = None,
    room_modes: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Build ONE deterministic, quantised JSON dict describing the whole house.

    Deterministic key ordering and quantisation maximise Kev's ``PrefixCache`` reuse across
    requests while keeping the state compact (~150-350 tokens).
    """
    hour = features.get("time.hour")
    sun_up = features.get("sun.is_up")
    sun_elev = _quantise(features.get("sun.elevation"), 5.0)
    cloud = _quantise(features.get("weather.cloud"), 20.0)
    temp = _quantise(features.get("weather.temp"), 2.0)
    precip = features.get("weather.precip")

    home_mode = "auto"
    for m in HOME_MODES:
        if features.get(f"mode.{m}", 0.0) >= 0.5:
            home_mode = m
            break

    people = features.get("home.people_home")
    anyone = features.get("home.anyone_home")
    away_s = features.get("home.away_s")

    area_names = {a["id"]: a.get("name") or a["id"] for a in (catalog.get("areas") or [])}
    entities: dict[str, dict] = catalog.get("entities") or {}
    by_area: dict[str, list[str]] = {}
    for eid in sorted(entities):
        aid = entities[eid].get("area_id")
        if aid:
            by_area.setdefault(aid, []).append(eid)

    rooms: dict[str, dict[str, Any]] = {}
    for aid in sorted(set(area_names) | set(by_area)):
        r: dict[str, Any] = {"name": area_names.get(aid, aid)}
        if room_modes and aid in room_modes:
            r["control_mode"] = room_modes[aid]
        occ = features.get(f"area_occupied:{aid}")
        if occ is not None:
            r["occupied"] = bool(occ >= 0.5)
        dark = features.get(f"area_dark:{aid}")
        if dark is not None:
            r["dark"] = bool(dark >= 0.5)
        atemp = _quantise(features.get(f"area_temp:{aid}"), 1.0)
        if atemp is not None:
            r["temp"] = atemp
        ahum = _quantise(features.get(f"area_humidity:{aid}"), 5.0)
        if ahum is not None:
            r["humidity_pct"] = ahum
        hrise = _quantise(features.get(f"area_humidity_rise:{aid}"), 5.0)
        if hrise is not None:
            r["humidity_spike_pct"] = hrise
        media = features.get(f"area_media:{aid}")
        if media is not None:
            r["media_playing"] = bool(media >= 0.5)

        devs: dict[str, str] = {}
        for eid in by_area.get(aid, ()):
            dom = eid.split(".", 1)[0]
            if dom not in ("light", "cover", "climate", "fan", "switch", "media_player"):
                continue
            on_v = features.get(f"on:{eid}")
            if on_v is not None:
                devs[eid] = "on" if on_v >= 0.5 else "off"
        if devs:
            r["devices"] = devs
        if len(r) > 1:
            rooms[aid] = r

    state: dict[str, Any] = {
        "time_of_day": _hour_bucket_label(hour),
        "weekend": bool(features.get("time.is_weekend", 0.0) >= 0.5),
        "home_mode": home_mode,
        "sun": {
            "up": bool(sun_up >= 0.5) if sun_up is not None else None,
            "elevation_deg": sun_elev,
        },
        "weather": {
            "cloud_pct": cloud,
            "temp": temp,
            "precipitating": bool(precip >= 0.5) if precip is not None else None,
        },
        "occupancy": {
            "anyone_home": bool(anyone >= 0.5) if anyone is not None else None,
            "people_home": int(round(people)) if people is not None else None,
            "away_30m_plus": bool(away_s is not None and away_s >= 1800.0),
        },
        "active_intents": sorted(set(active_intents or ())),
        "rooms": rooms,
    }
    return state


@dataclass(frozen=True, slots=True)
class QuestionBinding:
    """Maps a Kev question id back to a root decision, hypothetical trigger key, and role."""

    qid: str
    root: str
    target: str
    scenario: str  # e.g. "occupied_dark_off" | "current" | "humidity_spike" | "away"
    role: str  # "action" | "brightness" | "cover_position" | "fan_speed"
    choice_labels: tuple[str, ...] = ()


def build_speculative_questions(
    graph: DecisionGraph,
    catalog: dict[str, Any],
    *,
    roots: list[str] | None = None,
) -> tuple[list[System1Question], dict[str, QuestionBinding]]:
    """Build typed Kev questions (putting hypothetical triggers IN the questions) for one pass.

    By putting the hypothetical trigger inside each question instead of mutating ``state``, all
    rooms and domains share ONE cached house state prefix in Kev's ``PrefixCache``.
    """
    entities: dict[str, dict] = catalog.get("entities") or {}
    area_names = {a["id"]: a.get("name") or a["id"] for a in (catalog.get("areas") or [])}
    questions: list[System1Question] = []
    bindings: dict[str, QuestionBinding] = {}

    for rid in (roots if roots is not None else graph.roots):
        dec = graph.decisions.get(rid)
        if dec is None or dec.kind != "classifier" or not dec.target:
            continue
        target = dec.target
        domain = target.split(".", 1)[0]
        info = entities.get(target) or {}
        name = info.get("name") or target
        area_id = info.get("area_id") or ""
        area_label = area_names.get(area_id, area_id or "the home")
        choice_ids = tuple(c.id for c in dec.choices)

        if domain == "light":
            criteria = {
                cid: _describe_choice(cid, name, domain) for cid in choice_ids
            }
            # Scenario A: person enters / room becomes occupied while light is currently off.
            qid_on = f"{rid}@enter_off"
            questions.append(
                System1Question(
                    id=qid_on,
                    kind="choice",
                    instructions=(
                        f"Suppose someone is present or just walked into {area_label} right now "
                        f"while {name} ({target}) is currently OFF. Considering the time of day, "
                        f"darkness, home mode, and active intents, what should {name} do?"
                    ),
                    criteria=criteria,
                )
            )
            bindings[qid_on] = QuestionBinding(
                qid=qid_on, root=rid, target=target, scenario="occ=1,on=0", role="action",
                choice_labels=choice_ids,
            )

            # Brightness follow-up (if any turn_on choice uses brightness_pct)
            has_bright = any(
                c.action and ("brightness_pct" in c.action.data_from or "brightness_pct" in c.action.data)
                for c in dec.choices
            )
            if has_bright:
                qid_br = f"{rid}@brightness"
                questions.append(
                    System1Question(
                        id=qid_br,
                        kind="score",
                        instructions=(
                            f"If {name} in {area_label} turns on right now for an occupant, "
                            f"what brightness level is most comfortable?"
                        ),
                        criteria=[label for label, _ in DEFAULT_BRIGHTNESS_LEVELS],
                    )
                )
                bindings[qid_br] = QuestionBinding(
                    qid=qid_br, root=rid, target=target, scenario="occ=1,on=0", role="brightness",
                )

        elif domain == "cover":
            criteria = {cid: _describe_choice(cid, name, domain) for cid in choice_ids}
            qid = f"{rid}@current"
            questions.append(
                System1Question(
                    id=qid,
                    kind="choice",
                    instructions=(
                        f"Considering sun elevation, weather, temperature, darkness, occupancy, and "
                        f"home mode in {area_label}, what should blinds/cover {name} ({target}) do right now?"
                    ),
                    criteria=criteria,
                )
            )
            bindings[qid] = QuestionBinding(
                qid=qid, root=rid, target=target, scenario="current", role="action",
                choice_labels=choice_ids,
            )

        elif domain == "fan":
            criteria = {cid: _describe_choice(cid, name, domain) for cid in choice_ids}
            qid_cur = f"{rid}@current"
            questions.append(
                System1Question(
                    id=qid_cur,
                    kind="choice",
                    instructions=(
                        f"Considering humidity spike, temperature, occupancy, and home mode in "
                        f"{area_label}, what should fan {name} ({target}) do right now?"
                    ),
                    criteria=criteria,
                )
            )
            bindings[qid_cur] = QuestionBinding(
                qid=qid_cur, root=rid, target=target, scenario="current", role="action",
                choice_labels=choice_ids,
            )

        elif domain == "climate":
            criteria = {cid: _describe_choice(cid, name, domain) for cid in choice_ids}
            qid_cur = f"{rid}@current"
            questions.append(
                System1Question(
                    id=qid_cur,
                    kind="choice",
                    instructions=(
                        f"Considering whether anyone is home, home mode (awake/sleep/away), indoor "
                        f"and outdoor temperature in {area_label}, what should climate {name} ({target}) do?"
                    ),
                    criteria=criteria,
                )
            )
            bindings[qid_cur] = QuestionBinding(
                qid=qid_cur, root=rid, target=target, scenario="current", role="action",
                choice_labels=choice_ids,
            )

        else:
            # Switches / media_player / input_boolean / custom LLM roots
            criteria = {cid: _describe_choice(cid, name, domain) for cid in choice_ids}
            qid_cur = f"{rid}@current"
            questions.append(
                System1Question(
                    id=qid_cur,
                    kind="choice",
                    instructions=(
                        f"Given the current house state and {area_label} context, what should "
                        f"{name} ({target}) do right now?"
                    ),
                    criteria=criteria,
                )
            )
            bindings[qid_cur] = QuestionBinding(
                qid=qid_cur, root=rid, target=target, scenario="current", role="action",
                choice_labels=choice_ids,
            )

    return questions, bindings


def _describe_choice(choice_id: str, entity_name: str, domain: str) -> str:
    low = choice_id.lower()
    if low == "noop":
        return f"Do nothing; leave {entity_name} unchanged"
    if low in ("turn_on", "on"):
        return f"Turn ON {entity_name}"
    if low in ("turn_off", "off"):
        return f"Turn OFF {entity_name}"
    if low in ("open", "open_cover"):
        return f"Open {entity_name}"
    if low in ("close", "close_cover"):
        return f"Close {entity_name}"
    if low in ("media_pause", "pause"):
        return f"Pause playback on {entity_name}"
    return f"{choice_id.replace('_', ' ')} on {entity_name} ({domain})"


def _serialize_question(q: System1Question) -> dict[str, Any]:
    if q.kind == "choice":
        crit = q.criteria if isinstance(q.criteria, dict) else {str(k): "" for k in q.criteria}
        return {"type": "choice", "instructions": q.instructions, "criteria": crit}
    if q.kind == "score":
        crit_l = list(q.criteria) if isinstance(q.criteria, list) else list(q.criteria.values())
        return {"type": "score", "instructions": q.instructions, "criteria": crit_l}
    if q.kind == "noul":
        payload: dict[str, Any] = {"type": "noul", "instructions": q.instructions}
        if isinstance(q.criteria, dict) and q.criteria:
            payload["criteria"] = q.criteria
        return payload
    raise ValueError(f"Unsupported System1Question kind: {q.kind!r}")


def parse_systemone_response(
    raw: dict[str, Any],
    questions: list[System1Question],
) -> dict[str, System1Answer]:
    """Parse a TypeSafe / Kev ``POST /v1/systemone`` JSON payload into ``System1Answer`` objects."""
    answers_raw = raw.get("answers") or raw.get("results") or {}
    if not isinstance(answers_raw, dict):
        raise ValueError("Invalid /v1/systemone response: missing 'answers' object")
    out: dict[str, System1Answer] = {}
    q_by_id = {q.id: q for q in questions}
    for qid, q in q_by_id.items():
        item = answers_raw.get(qid)
        if not isinstance(item, dict):
            continue
        qtype = str(item.get("type") or q.kind)
        if qtype == "noul":
            p_true = float(item.get("noul", 0.5))
            p_true = min(max(p_true, 0.0), 1.0)
            out[qid] = System1Answer(
                id=qid,
                kind="noul",
                choice="true" if p_true >= 0.5 else "false",
                probs={"true": p_true, "false": 1.0 - p_true},
                confidence=max(p_true, 1.0 - p_true),
            )
        elif qtype == "score":
            raw_probs = item.get("probabilities") or {}
            probs = {str(k): float(v) for k, v in raw_probs.items()} if isinstance(raw_probs, dict) else {}
            score_val = item.get("score")
            conf = item.get("confidence")
            out[qid] = System1Answer(
                id=qid,
                kind="score",
                probs=probs,
                score=float(score_val) if score_val is not None else None,
                confidence=float(conf) if conf is not None else (max(probs.values()) if probs else None),
            )
        else:
            raw_probs = item.get("probabilities") or {}
            probs = {str(k): float(v) for k, v in raw_probs.items()} if isinstance(raw_probs, dict) else {}
            choice = item.get("choice")
            if choice is None and probs:
                choice = max(probs, key=probs.__getitem__)
            conf = item.get("confidence")
            if conf is None and probs and choice in probs:
                conf = probs[str(choice)]
            out[qid] = System1Answer(
                id=qid,
                kind="choice",
                choice=str(choice) if choice is not None else None,
                probs=probs,
                confidence=float(conf) if conf is not None else None,
            )
    return out


class KevProvider:
    """Async HTTP client for Kev / Laya / TypeSafe ``/v1/systemone`` servers.

    Features:
    - Transport circuit breaker: after ``max_failures`` consecutive errors, marks ``available``
      False for ``cooldown_s`` so offline servers (e.g. sleeping Mac) fail fast with zero spam.
    - Pluggable ``http_post`` transport for deterministic offline testing.
    - Tracks latency telemetry (``last_latency_ms``, ``requests``, ``failures``).
    """

    def __init__(
        self,
        base_url: str,
        *,
        model: str = "kev-latest",
        api_key: str | None = None,
        timeout_s: float = 10.0,
        max_failures: int = 3,
        cooldown_s: float = 60.0,
        session: Any = None,
        http_post: HttpPostFn | None = None,
        clock: Callable[[], float] = time.monotonic,
        allow_remote: bool = False,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout_s = float(timeout_s)
        self.max_failures = max(1, int(max_failures))
        self.cooldown_s = float(cooldown_s)
        self._session = session
        self._http_post = http_post
        self._clock = clock
        self.is_lan = is_lan_url(self.base_url)
        if not self.is_lan and not allow_remote:
            raise ValueError(
                f"Refusing non-LAN System-1 endpoint {self.base_url!r} without allow_remote=True "
                "(live home occupancy would be sent off-network)"
            )
        self.name = f"kev:{model}"
        self._consecutive_failures = 0
        self._open_until = 0.0
        self.requests = 0
        self.failures = 0
        self.last_latency_ms: float | None = None
        self.last_error: str | None = None

    @property
    def available(self) -> bool:
        if self._consecutive_failures >= self.max_failures:
            if self._clock() < self._open_until:
                return False
        return True

    def reset_breaker(self) -> None:
        self._consecutive_failures = 0
        self._open_until = 0.0

    async def ask(
        self,
        state: dict[str, Any],
        questions: list[System1Question],
    ) -> dict[str, System1Answer]:
        if not questions:
            return {}
        if not self.available:
            raise RuntimeError(f"KevProvider circuit breaker open until cooldown expires ({self.last_error})")
        payload = {
            "model": self.model,
            "state": state,
            "questions": {q.id: _serialize_question(q) for q in questions},
        }
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        url = f"{self.base_url}/v1/systemone"
        t0 = self._clock()
        self.requests += 1
        try:
            raw = await self._post(url, payload, headers, self.timeout_s)
            parsed = parse_systemone_response(raw, questions)
        except Exception as err:
            self.failures += 1
            self._consecutive_failures += 1
            self.last_error = f"{type(err).__name__}: {err}"
            if self._consecutive_failures >= self.max_failures:
                self._open_until = self._clock() + self.cooldown_s
                _LOGGER.warning(
                    "Kev server %s failed %d times (%s); pausing calls for %.0fs",
                    self.base_url, self._consecutive_failures, self.last_error, self.cooldown_s,
                )
            raise
        self._consecutive_failures = 0
        self._open_until = 0.0
        self.last_error = None
        self.last_latency_ms = round((self._clock() - t0) * 1000.0, 2)
        return parsed

    async def _post(
        self,
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        timeout_s: float,
    ) -> dict[str, Any]:
        if self._http_post is not None:
            return await self._http_post(url, payload, headers, timeout_s)
        import aiohttp

        timeout = aiohttp.ClientTimeout(total=timeout_s)
        if self._session is not None:
            async with self._session.post(url, json=payload, headers=headers, timeout=timeout) as resp:
                if resp.status != 200:
                    text = await resp.text()
                    raise RuntimeError(f"HTTP {resp.status}: {text[:200]}")
                return await resp.json()
        async with aiohttp.ClientSession(timeout=timeout) as sess:
            async with sess.post(url, json=payload, headers=headers) as resp:
                if resp.status != 200:
                    text = await resp.text()
                    raise RuntimeError(f"HTTP {resp.status}: {text[:200]}")
                return await resp.json()

    def status(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "base_url": self.base_url,
            "model": self.model,
            "is_lan": self.is_lan,
            "available": self.available,
            "requests": self.requests,
            "failures": self.failures,
            "last_latency_ms": self.last_latency_ms,
            "last_error": self.last_error,
        }

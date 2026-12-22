"""Gemini Decisions API client (``gemini-decision-2``).

One request carries one input text and up to 1,000 typed questions (``noul``, ``choice``,
``score``) and returns probabilities, never text. The questions do not see each other's answers,
so ``tree.py`` asks a decision and its follow-ups together and walks the answers afterwards.

The home's live state leaves the network with every request, so nothing here runs until the user
switches Gemini on.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
import logging
import re
import time
from typing import Any

from ...security import redact_secrets
from ..contract import System1Answer, System1Question
from .kev import HttpPostFn, _serialize_question, parse_systemone_response

_LOGGER = logging.getLogger(__name__)

GEMINI_DECISIONS_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
DEFAULT_DECISION_MODEL = "gemini-decision-2"
PRICE_PER_M_TOKENS = 0.10  # USD, paid tier, input only (output is always 0 tokens)
MAX_QUESTIONS = 1000
MAX_REQUESTS_PER_MIN = 100  # half the free tier's limit; a sensor gone wild must not drain the quota
RETRY_DELAY_S = 0.25
_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_RETRYABLE = frozenset({500, 502, 503, 504})


class DecisionsError(Exception):
    """A failed Decisions request. ``status`` is the HTTP status, or None for transport errors."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def serialize_question(q: System1Question) -> dict[str, Any]:
    if not _KEY_RE.match(q.id):
        raise ValueError(f"Invalid question key {q.id!r}")
    out = _serialize_question(q)
    if q.kind == "noul" and isinstance(q.criteria, dict) and q.criteria:
        out["criteria"] = {"true_description": q.criteria.get("true", ""),
                           "false_description": q.criteria.get("false", "")}
    return out


class GeminiDecisions:
    """Async client with one quick retry, a circuit breaker and usage counters."""

    def __init__(self, api_key: str, *, model: str = DEFAULT_DECISION_MODEL, session: Any = None,
                 http_post: HttpPostFn | None = None, timeout_s: float = 4.0, max_failures: int = 3,
                 cooldown_s: float = 60.0, auth_cooldown_s: float = 900.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if not api_key:
            raise ValueError("A Gemini API key is needed")
        self.model = model or DEFAULT_DECISION_MODEL
        self.timeout_s = float(timeout_s)
        self._api_key = api_key
        self._session = session
        self._http_post = http_post
        self._clock = clock
        self._max_failures = max(1, int(max_failures))
        self._cooldown_s = float(cooldown_s)
        self._auth_cooldown_s = float(auth_cooldown_s)
        self._consecutive = 0
        self._open_until = 0.0
        self._recent: deque[float] = deque()
        self._latencies: deque[float] = deque(maxlen=200)
        self._day: str | None = None
        self.requests_today = 0
        self.tokens_today = 0
        self.requests = 0
        self.failures = 0
        self.last_latency_ms: float | None = None
        self.last_error: str | None = None

    @property
    def available(self) -> bool:
        return self._clock() >= self._open_until

    async def ask(self, text: str, questions: list[System1Question]) -> dict[str, System1Answer]:
        """Ask everything in one request; raises DecisionsError when there is no usable answer."""
        if not questions:
            return {}
        if len(questions) > MAX_QUESTIONS:
            raise ValueError(f"At most {MAX_QUESTIONS} questions fit in one request")
        if not self.available:
            raise DecisionsError(self.last_error or "Gemini is paused after repeated errors")
        payload = {"model": self.model, "input": text,
                   "questions": {q.id: serialize_question(q) for q in questions}}
        t0 = self._clock()
        try:
            raw = await self._request(payload)
            self._count_tokens(raw)
            answers = parse_systemone_response(raw, questions)
            if not answers:
                raise DecisionsError("Gemini answered without any decision")
        except asyncio.CancelledError:
            raise
        except Exception as err:
            self._failed(err)
            raise DecisionsError(self.last_error or "failed", getattr(err, "status", None)) from None
        self._consecutive = 0
        self.last_error = None
        self.last_latency_ms = round((self._clock() - t0) * 1000.0, 1)
        self._latencies.append(self.last_latency_ms)
        return answers

    async def _request(self, payload: dict[str, Any]) -> dict[str, Any]:
        headers = {"x-goog-api-key": self._api_key, "Content-Type": "application/json"}
        for attempt in (0, 1):
            self._throttle()
            try:
                raw = await self._post(GEMINI_DECISIONS_URL, payload, headers, self.timeout_s)
            except DecisionsError as err:
                if attempt or err.status not in _RETRYABLE:
                    raise
            except TimeoutError as err:  # already waited long enough for a light switch
                raise DecisionsError(f"no answer within {self.timeout_s:.0f} s") from err
            except Exception as err:  # noqa: BLE001 - connection trouble
                if attempt:
                    raise DecisionsError(f"{type(err).__name__}: {err}") from err
            else:
                if not isinstance(raw, dict):
                    raise DecisionsError("Gemini's answer was not a JSON object")
                return raw
            await asyncio.sleep(RETRY_DELAY_S)
        raise DecisionsError("unreachable")  # pragma: no cover

    def _throttle(self) -> None:
        now = self._clock()
        while self._recent and now - self._recent[0] > 60.0:
            self._recent.popleft()
        if len(self._recent) >= MAX_REQUESTS_PER_MIN:
            raise DecisionsError(f"more than {MAX_REQUESTS_PER_MIN} decisions in a minute; slowing down")
        self._recent.append(now)
        day = time.strftime("%Y-%m-%d")
        if day != self._day:
            self._day, self.requests_today, self.tokens_today = day, 0, 0
        self.requests += 1
        self.requests_today += 1

    async def _post(self, url: str, payload: dict, headers: dict[str, str], timeout_s: float) -> dict:
        if self._http_post is not None:
            return await self._http_post(url, payload, headers, timeout_s)
        import aiohttp

        async with self._session.post(url, json=payload, headers=headers, allow_redirects=False,
                                      timeout=aiohttp.ClientTimeout(total=timeout_s)) as resp:
            if resp.status == 200:
                return await resp.json()
            raise DecisionsError(_error_text(resp.status, await resp.text()), resp.status)

    def _count_tokens(self, raw: dict[str, Any]) -> None:
        usage = raw.get("usage")
        tokens = usage.get("total_input_tokens") if isinstance(usage, dict) else None
        if isinstance(tokens, (int, float)):
            self.tokens_today += int(tokens)

    def _failed(self, err: Exception) -> None:
        self.failures += 1
        self._consecutive += 1
        self.last_error = redact_secrets(str(err) or type(err).__name__, (self._api_key,))[:300]
        status = getattr(err, "status", None)
        if status in (401, 403):
            pause = self._auth_cooldown_s  # a bad key does not fix itself
        elif status == 429 or self._consecutive >= self._max_failures:
            pause = self._cooldown_s
        else:
            return
        self._open_until = self._clock() + pause
        _LOGGER.warning("Gemini decisions failed (%s); pausing for %.0f s", self.last_error, pause)

    def status(self) -> dict[str, Any]:
        lat = sorted(self._latencies)
        return {
            "model": self.model, "available": self.available, "requests": self.requests,
            "failures": self.failures, "last_error": self.last_error,
            "last_latency_ms": self.last_latency_ms,
            "median_latency_ms": lat[len(lat) // 2] if lat else None,
            "requests_today": self.requests_today, "tokens_today": self.tokens_today,
            "cost_today_usd": round(self.tokens_today * PRICE_PER_M_TOKENS / 1e6, 4),
        }


def _error_text(status: int, body: str) -> str:
    import json

    message = body
    try:
        err = json.loads(body).get("error")
        message = err.get("message") or err.get("code") if isinstance(err, dict) else body
    except (ValueError, AttributeError):
        pass
    if status in (401, 403):
        return f"Gemini refused the API key (HTTP {status}): {str(message)[:150]}"
    if status == 429:
        return f"Gemini's rate or spend limit was reached (HTTP 429): {str(message)[:150]}"
    return f"HTTP {status}: {str(message)[:200]}"

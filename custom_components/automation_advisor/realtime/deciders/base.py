"""What every decision model has in common: one call that answers typed questions, and the manners
around it (time limit, one quick retry, a pause after repeated errors, a rate cap, counters)."""

from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine
import heapq
import itertools
import json
import logging
import re
import time
from typing import Any

from ...security import redact_secrets
from ..contract import System1Answer, System1Question

_LOGGER = logging.getLogger(__name__)

HttpPostFn = Callable[[str, dict[str, Any], dict[str, str], float], Awaitable[dict[str, Any]]]

MAX_QUESTIONS = 1000
MAX_RESPONSE_BYTES = 2_000_000
RETRY_DELAY_S = 0.25
LATER = 9  # the urgency of what nobody is waiting for
_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_RETRYABLE = frozenset({500, 502, 503, 504})


class DecisionsError(Exception):
    """No usable answer. ``status`` is the HTTP status, or None for transport errors; ``slow`` when it
    did not come in time."""

    def __init__(self, message: str, status: int | None = None, slow: bool = False) -> None:
        super().__init__(message)
        self.status = status
        self.slow = slow


class Line:
    """One request at a time, the most urgent first (0 is the most urgent). Something less urgent makes
    way and is asked again afterwards. A computer at home that gets several at once is late with all."""

    def __init__(self) -> None:
        self._busy = False
        self._current: tuple[int, asyncio.Task] | None = None
        self._waiting: list[tuple[int, int, asyncio.Future[None]]] = []
        self._count = itertools.count()

    async def run(self, urgency: int, work: Callable[[], Coroutine[Any, Any, Any]]) -> Any:
        while True:
            await self._turn(urgency)
            task = asyncio.create_task(work())
            self._current = urgency, task
            try:
                return await task
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise  # nobody wants the answer any more; otherwise: had to make way
            finally:
                self._current = None
                self._next()

    async def _turn(self, urgency: int) -> None:
        if not self._busy:
            self._busy = True
            return
        if self._current is not None and urgency < self._current[0]:
            self._current[1].cancel()
        called = asyncio.get_running_loop().create_future()
        heapq.heappush(self._waiting, (urgency, next(self._count), called))
        try:
            await called
        except asyncio.CancelledError:
            if not called.cancelled():  # it was its turn already
                self._next()
            raise

    def _next(self) -> None:
        while self._waiting:
            called = heapq.heappop(self._waiting)[2]
            if not called.done():
                called.set_result(None)  # stays busy: nobody gets in between
                return
        self._busy = False


class DecisionClient(ABC):
    """Base of all decision models. Subclasses only implement ``_answer``."""

    is_local = False
    price_per_m_tokens: float | None = None  # USD, when known

    def __init__(self, name: str, model: str, *, api_key: str = "", session: Any = None,
                 http_post: HttpPostFn | None = None, timeout_s: float = 4.0, max_per_min: int = 100,
                 max_failures: int = 3, cooldown_s: float = 60.0, auth_cooldown_s: float = 900.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.name = name
        self.model = model
        self.timeout_s = float(timeout_s)
        self._api_key = api_key
        self._session = session
        self._http_post = http_post
        self._clock = clock
        self._max_per_min = max_per_min  # a sensor gone wild must not drain a quota
        self._max_failures = max(1, int(max_failures))
        self._cooldown_s = float(cooldown_s)
        self._auth_cooldown_s = float(auth_cooldown_s)
        self._consecutive = 0
        self._open_until = 0.0
        self._recent: deque[float] = deque()
        self._line = Line()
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

    @property
    def failing(self) -> bool:
        """The latest request went wrong."""
        return self._consecutive > 0

    @property
    def usual_ms(self) -> float | None:
        """How long an answer takes as a rule."""
        lat = sorted(self._latencies)
        return lat[len(lat) // 2] if lat else None

    @abstractmethod
    async def _answer(self, state: dict[str, Any], questions: list[System1Question]
                      ) -> tuple[dict[str, System1Answer], int]:
        """One request: (the usable answers, tokens used)."""

    async def ask(self, state: dict[str, Any], questions: list[System1Question], urgency: int = 0
                  ) -> dict[str, System1Answer]:
        """Ask everything in one request; raises DecisionsError when there is no usable answer.
        ``urgency`` counts for a model at home, see ``Line``."""
        if not questions:
            return {}
        if len(questions) > MAX_QUESTIONS:
            raise ValueError(f"At most {MAX_QUESTIONS} questions fit in one request")
        if bad := next((q.id for q in questions if not _KEY_RE.match(q.id)), None):
            raise ValueError(f"Invalid question key {bad!r}")
        if self.is_local:
            return await self._line.run(urgency, lambda: self._ask(state, questions))
        return await self._ask(state, questions)

    async def _ask(self, state: dict[str, Any], questions: list[System1Question]) -> dict[str, System1Answer]:
        if not self.available:
            raise DecisionsError(self.last_error or f"{self.name} is paused after repeated errors")
        t0 = self._clock()
        try:
            answers = await self._with_retry(state, questions)
            if not answers:
                raise DecisionsError(f"{self.name} answered without any usable decision")
        except asyncio.CancelledError:
            raise
        except Exception as err:
            self._failed(err)
            raise DecisionsError(self.last_error or "failed", getattr(err, "status", None),
                                 getattr(err, "slow", False)) from None
        self._consecutive = 0
        self.last_error = None
        self.last_latency_ms = round((self._clock() - t0) * 1000.0, 1)
        self._latencies.append(self.last_latency_ms)
        return answers

    async def _with_retry(self, state: dict[str, Any], questions: list[System1Question]
                          ) -> dict[str, System1Answer]:
        for attempt in (0, 1):
            self._throttle()
            try:
                answers, tokens = await self._answer(state, questions)
            except DecisionsError as err:
                if attempt or err.status not in _RETRYABLE:
                    raise
            except TimeoutError as err:  # already waited long enough for a light switch
                raise DecisionsError(f"no answer within {self.timeout_s:.0f} s", slow=True) from err
            except ValueError as err:
                raise DecisionsError(f"not a valid answer: {err}") from err
            except Exception as err:  # noqa: BLE001 - connection trouble
                if attempt:
                    raise DecisionsError(f"{type(err).__name__}: {err}") from err
            else:
                self.tokens_today += tokens
                return answers
            await asyncio.sleep(RETRY_DELAY_S)
        raise DecisionsError("unreachable")  # pragma: no cover

    def _throttle(self) -> None:
        now = self._clock()
        while self._recent and now - self._recent[0] > 60.0:
            self._recent.popleft()
        if len(self._recent) >= self._max_per_min:
            raise DecisionsError(f"more than {self._max_per_min} decisions in a minute; slowing down")
        self._recent.append(now)
        day = time.strftime("%Y-%m-%d")
        if day != self._day:
            self._day, self.requests_today, self.tokens_today = day, 0, 0
        self.requests += 1
        self.requests_today += 1

    async def _post(self, url: str, payload: dict, headers: dict[str, str]) -> Any:
        """POST JSON. Redirects are refused: they could carry the home's state somewhere else."""
        if self._http_post is not None:
            return await self._http_post(url, payload, headers, self.timeout_s)
        import aiohttp

        async with self._session.post(url, json=payload, headers=headers, allow_redirects=False,
                                      timeout=aiohttp.ClientTimeout(total=self.timeout_s)) as resp:
            body = bytearray()
            async for chunk in resp.content.iter_chunked(65536):
                body += chunk
                if len(body) > MAX_RESPONSE_BYTES:
                    raise DecisionsError("the response is too large")
            text = body.decode("utf-8", errors="replace")
            if resp.status != 200:
                raise DecisionsError(error_text(self.name, resp.status, text), resp.status)
            return json.loads(text)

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
        _LOGGER.warning("%s failed (%s); pausing for %.0f s", self.name, self.last_error, pause)

    def status(self) -> dict[str, Any]:
        price = self.price_per_m_tokens
        return {
            "model": self.model, "is_local": self.is_local, "available": self.available,
            "requests": self.requests, "failures": self.failures, "last_error": self.last_error,
            "last_latency_ms": self.last_latency_ms,
            "median_latency_ms": self.usual_ms,
            "requests_today": self.requests_today, "tokens_today": self.tokens_today,
            "cost_today_usd": None if price is None else round(self.tokens_today * price / 1e6, 4),
        }


def error_text(name: str, status: int, body: str) -> str:
    message: Any = body
    try:
        err = json.loads(body).get("error")
        message = err.get("message") or err.get("code") if isinstance(err, dict) else err or body
    except (ValueError, AttributeError):
        pass
    message = str(message)[:150]
    if status in (401, 403):
        return f"{name} refused the API key (HTTP {status}): {message}"
    if status == 429:
        return f"{name}: the rate or spend limit was reached (HTTP 429): {message}"
    if 300 <= status < 400:
        return f"{name} answered with a redirect (HTTP {status}), which is not followed"
    return f"HTTP {status}: {message}"

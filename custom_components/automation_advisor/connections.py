"""Saved AI connections, and which one does which job.

A connection is one provider with its address, key and model. Several can be saved; a job points to
one of them, so switching is changing a pointer: nothing else is lost and nothing is reloaded.

Jobs: ``llm`` designs and writes automations, ``backup`` writes when the first one fails,
``decision`` runs live control and ``decision_backup`` runs it while the first one does not answer
(either can be ``LOCAL``: the built-in model, which needs no connection). Every LLM can also decide.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
import re
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit
import uuid

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store

from .const import (
    CONF_AI_API_KEY,
    CONF_AI_MODEL,
    CONF_AI_NUM_CTX,
    CONF_AI_PROVIDER,
    CONF_AI_TASK_ENTITY,
    CONF_AI_THINK,
    CONF_AI_URL,
    DOMAIN,
)
from .providers import (
    DEFAULT_ANTHROPIC_URL,
    DEFAULT_GOOGLE_URL,
    DEFAULT_OLLAMA_URL,
    DEFAULT_OPENAI_URL,
    PROVIDER_ANTHROPIC,
    PROVIDER_GOOGLE,
    PROVIDER_HA_AI_TASK,
    PROVIDER_LABELS,
    PROVIDER_NONE,
    PROVIDER_OLLAMA,
    PROVIDER_OPENAI,
    PROVIDER_OPENAI_COMPATIBLE,
    OllamaProvider,
    ProviderConfig,
    ProviderError,
    build_provider,
    discover_ha_ai_entities,
    suggest_model,
)
from .security import is_lan_url, redact_secrets, require_safe_transport, validate_endpoint_url

if TYPE_CHECKING:
    from .realtime.deciders import DecisionClient

STORE_KEY = f"{DOMAIN}.connections"
AI_OPTIONS = (CONF_AI_PROVIDER, CONF_AI_TASK_ENTITY, CONF_AI_MODEL, CONF_AI_URL, CONF_AI_API_KEY,
              CONF_AI_NUM_CTX, CONF_AI_THINK)

LLM, DECISION, BACKUP, DECISION_BACKUP = "llm", "decision", "backup", "decision_backup"
DECIDES = (DECISION, DECISION_BACKUP)
JOBS = (LLM, DECISION, BACKUP, DECISION_BACKUP)
LOCAL = "local"  # the built-in decision model
TYPE_GEMINI_DECISIONS = "gemini_decisions"
TYPE_DECISION_SERVER = "decision_server"
MAX_CONNECTIONS = 30
SLOW_DECISION_S = 3.0  # people are standing in the dark by then
_MODEL_RE = re.compile(r"^[\w.:/@+ -]{0,160}$")


@dataclass(frozen=True, slots=True)
class ConnectionType:
    label: str
    jobs: tuple[str, ...]
    url: str = "optional"  # "no" | "optional" | "required"
    key: str = "optional"
    model: str = "required"  # "optional": the server has one
    default_url: str = ""
    default_model: str = ""
    hint: str = ""


TYPES: dict[str, ConnectionType] = {
    TYPE_GEMINI_DECISIONS: ConnectionType(
        "Gemini Decisions", DECIDES, url="no", key="required", default_model="gemini-decision-2",
        hint="Google's decision model: fast, cheap, in the cloud."),
    TYPE_DECISION_SERVER: ConnectionType(
        "Decision server", DECIDES, url="required", model="optional",
        hint="Any server that answers POST /v1/systemone, at home or in the cloud. Ollama is one, "
             "with a decision model."),
    PROVIDER_OLLAMA: ConnectionType(
        PROVIDER_LABELS[PROVIDER_OLLAMA], JOBS, default_url=DEFAULT_OLLAMA_URL,
        hint="Runs on your own computer."),
    PROVIDER_OPENAI: ConnectionType(PROVIDER_LABELS[PROVIDER_OPENAI], JOBS, key="required",
                                    default_url=DEFAULT_OPENAI_URL),
    PROVIDER_ANTHROPIC: ConnectionType(PROVIDER_LABELS[PROVIDER_ANTHROPIC], JOBS, key="required",
                                       default_url=DEFAULT_ANTHROPIC_URL),
    PROVIDER_GOOGLE: ConnectionType(PROVIDER_LABELS[PROVIDER_GOOGLE], JOBS, key="required",
                                    default_url=DEFAULT_GOOGLE_URL),
    PROVIDER_OPENAI_COMPATIBLE: ConnectionType(
        PROVIDER_LABELS[PROVIDER_OPENAI_COMPATIBLE], JOBS, url="required",
        hint="LM Studio, vLLM, llama.cpp, OpenRouter, Groq and others."),
    PROVIDER_HA_AI_TASK: ConnectionType(
        PROVIDER_LABELS[PROVIDER_HA_AI_TASK], JOBS, url="no", key="no", model="optional",
        hint="An AI that is already set up in Home Assistant."),
}


def _origin(conn: Mapping[str, Any]) -> tuple:
    """Where the key goes. A key is never sent to another place than it was entered for."""
    url = conn.get("url") or TYPES[conn["type"]].default_url
    parts = urlsplit(url)
    return conn["type"], parts.scheme, parts.hostname, parts.port


def clean(raw: Mapping[str, Any], old: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """A checked connection. Fields left out of ``raw`` keep their old value; raises ValueError."""
    merged = {**(old or {}), **{k: v for k, v in raw.items() if v is not None}}
    spec = TYPES.get(str(merged.get("type")))
    if spec is None:
        raise ValueError("Unknown kind of connection")
    if old and merged["type"] != old["type"]:
        merged = {**{k: v for k, v in raw.items() if v is not None}, "id": old["id"]}  # nothing carries over
    conn: dict[str, Any] = {"id": merged.get("id") or uuid.uuid4().hex[:12], "type": merged["type"]}
    url = str(merged.get("url") or "").strip()
    if spec.url == "no":
        url = ""
    elif url:
        url = validate_endpoint_url(url)
        url = "" if url == spec.default_url and spec.key == "required" else url
    elif spec.url == "required":
        raise ValueError(f"{spec.label} needs an address, for example http://192.168.1.20:8000")
    conn["url"] = url
    model = str(merged.get("model") or "").strip()
    if not _MODEL_RE.fullmatch(model) or ".." in model:
        raise ValueError("That is not a model name")
    conn["model"] = model or spec.default_model
    entity = str(merged.get("ai_task_entity") or "").strip()
    if conn["type"] == PROVIDER_HA_AI_TASK:
        if not re.fullmatch(r"ai_task\.[a-z0-9_]+", entity):
            raise ValueError("Pick an AI Task entity")
        conn["ai_task_entity"], conn["model"] = entity, ""
    key = "" if spec.key == "no" else str(merged.get("api_key") or "").strip()
    if key and old and not raw.get("api_key") and _origin(conn) != _origin(old):
        raise ValueError("Enter the API key again: the address changed")
    if re.search(r"[\x00-\x20\x7f]", key):
        raise ValueError("The API key contains spaces or line breaks")
    if spec.key == "required" and not key:
        raise ValueError(f"{spec.label} needs an API key")
    if url:
        # what a decision server gets is who is in which room: never in the open over the internet
        require_safe_transport(url, bool(key) or conn["type"] == TYPE_DECISION_SERVER)
    conn["api_key"] = key
    if conn["type"] == PROVIDER_OLLAMA:
        conn["num_ctx"] = min(max(int(merged.get("num_ctx") or 16384), 2048), 131072)
    if BACKUP in spec.jobs and conn["type"] != PROVIDER_HA_AI_TASK:
        conn["think"] = bool(merged.get("think"))
    name = " ".join(str(merged.get("name") or "").split())[:60]
    conn["name"] = name or default_name(conn)
    return conn


def default_name(conn: Mapping[str, Any]) -> str:
    label = TYPES[conn["type"]].label
    if conn["type"] == PROVIDER_HA_AI_TASK:
        return conn["ai_task_entity"].split(".", 1)[1].replace("_", " ").capitalize()
    if conn["type"] in (TYPE_DECISION_SERVER, PROVIDER_OPENAI_COMPATIBLE):
        return f"{label} ({urlsplit(conn['url']).hostname})"
    return label


def provider_config(conn: Mapping[str, Any] | None) -> ProviderConfig:
    """A connection as the settings of an LLM provider."""
    if conn is None or LLM not in TYPES[conn["type"]].jobs:
        return ProviderConfig(PROVIDER_NONE)
    return ProviderConfig(
        provider_type=conn["type"], model=conn.get("model") or None, url=conn.get("url") or None,
        api_key=conn.get("api_key") or None, ai_task_entity=conn.get("ai_task_entity"),
        num_ctx=conn.get("num_ctx") or 16384, think=bool(conn.get("think")))


def from_options(options: Mapping[str, Any]) -> dict[str, Any] | None:
    """The provider of the set-up form (and of versions before 0.9) as a connection."""
    kind = options.get(CONF_AI_PROVIDER)
    if options.get(CONF_AI_TASK_ENTITY) and (not kind or kind == PROVIDER_NONE):
        kind = PROVIDER_HA_AI_TASK
    if kind not in TYPES:
        return None
    return {"type": kind, "url": options.get(CONF_AI_URL), "model": options.get(CONF_AI_MODEL),
            "api_key": options.get(CONF_AI_API_KEY), "num_ctx": options.get(CONF_AI_NUM_CTX),
            "think": options.get(CONF_AI_THINK),
            "ai_task_entity": options.get(CONF_AI_TASK_ENTITY) if kind == PROVIDER_HA_AI_TASK else None}


class Connections:
    def __init__(self, hass: HomeAssistant, on_change: Callable[[set[str]], Awaitable[None]]) -> None:
        self.hass = hass
        self._on_change = on_change  # called with the jobs whose connection changed
        self._store: Store[dict[str, Any]] = Store(hass, 1, STORE_KEY, private=True)
        self._items: dict[str, dict[str, Any]] = {}
        self._active: dict[str, str | None] = {LLM: None, DECISION: LOCAL, BACKUP: None, DECISION_BACKUP: None}

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self._items = {i: c for i, c in (data.get("items") or {}).items() if c.get("type") in TYPES}
        self._active.update({j: i for j, i in (data.get("active") or {}).items()
                             if j in JOBS and (i in self._items or i in (None, LOCAL))})

    async def _save(self) -> None:
        await self._store.async_save({"items": self._items, "active": self._active})

    # ------------------------------------------------------------------- reading

    def active(self, job: str) -> dict[str, Any] | None:
        return self._items.get(self._active.get(job) or "")

    def built_in(self, job: str) -> bool:
        """Whether the built-in decision model does this job."""
        return self._active[job] == LOCAL

    def llm_config(self, job: str = LLM) -> ProviderConfig:
        return provider_config(self.active(job))

    def secrets(self) -> tuple[str, ...]:
        return tuple(c["api_key"] for c in self._items.values() if c.get("api_key"))

    def is_local(self, conn: Mapping[str, Any]) -> bool:
        """Whether what is sent stays in the home."""
        if conn["type"] == TYPE_GEMINI_DECISIONS:
            return False
        if conn["type"] == TYPE_DECISION_SERVER:
            return is_lan_url(conn["url"])
        return build_provider(self.hass, provider_config(conn)).is_local

    def public(self) -> dict[str, Any]:
        """Everything the panel may see: named fields only, and never a key."""
        found = discover_ha_ai_entities(self.hass)
        urls = {PROVIDER_OLLAMA: e["url"] for e in found if e["kind"] == "ollama_entry"}
        return {
            "connections": [{
                **{k: c.get(k) for k in ("id", "name", "type", "url", "model", "ai_task_entity", "num_ctx", "think")},
                "label": TYPES[c["type"]].label, "jobs": list(TYPES[c["type"]].jobs),
                "has_key": bool(c.get("api_key")), "is_local": self.is_local(c),
            } for c in self._items.values()],
            "active": dict(self._active),
            "types": [{"type": t, "label": s.label, "jobs": list(s.jobs), "url": s.url, "key": s.key,
                       "model": s.model, "default_url": urls.get(t) or s.default_url, "default_model": s.default_model,
                       "hint": s.hint} for t, s in TYPES.items()],
            "ai_tasks": [{"id": e["entity_id"], "name": e["name"]} for e in found
                         if e["kind"] == "ai_task"],
        }

    # ------------------------------------------------------------------- changing

    def _get(self, conn_id: str | None) -> dict[str, Any]:
        if conn_id not in self._items:
            raise ValueError("That connection no longer exists")
        return self._items[conn_id]

    def _jobs_of(self, conn_id: str) -> set[str]:
        return {j for j, i in self._active.items() if i == conn_id}

    async def async_add(self, raw: Mapping[str, Any], use: tuple[str, ...] = ()) -> str:
        """Create or change a connection. The same connection added twice stays one."""
        old = self._get(raw["id"]) if raw.get("id") else None
        if old is None and len(self._items) >= MAX_CONNECTIONS:
            raise ValueError(f"At most {MAX_CONNECTIONS} connections can be saved")
        conn = clean({k: v for k, v in raw.items() if k != "id"}, old)
        if old is None:
            same = next((c for c in self._items.values() if all(
                c.get(k) == conn.get(k) for k in ("type", "url", "model", "api_key", "ai_task_entity"))), None)
            if same is not None:
                conn = same
        for job in use:
            self._check_job(conn, job)
        changed = self._jobs_of(conn["id"]) if old is not None and old != conn else set()
        self._items[conn["id"]] = conn
        for job in use:
            if self._active[job] != conn["id"]:
                self._active[job] = conn["id"]
                changed.add(job)
        await self._save()
        await self._on_change(changed)
        return conn["id"]

    @staticmethod
    def _check_job(conn: Mapping[str, Any], job: str) -> None:
        if job not in TYPES[conn["type"]].jobs:
            raise ValueError(f"{conn['name']} cannot do that job")

    async def async_use(self, job: str, conn_id: str | None) -> None:
        """Switch a job to another connection (None: nobody; LOCAL: the built-in decision model)."""
        if job not in JOBS:
            raise ValueError("Unknown job")
        if conn_id in (None, "", LOCAL):
            conn_id = LOCAL if job == DECISION or conn_id == LOCAL and job in DECIDES else None
        else:
            self._check_job(self._get(conn_id), job)
        if self._active[job] != conn_id:
            self._active[job] = conn_id
            await self._save()
            await self._on_change({job})

    async def async_delete(self, conn_id: str) -> None:
        conn, jobs = self._get(conn_id), self._jobs_of(conn_id)
        if DECISION in jobs:  # deleting must not hand the devices to another model unnoticed
            raise ValueError(f"{conn['name']} runs live control: pick another model for that first")
        for job in jobs:
            self._active[job] = None
        del self._items[conn_id]
        await self._save()
        await self._on_change(jobs)

    # ------------------------------------------------------------------- trying

    def _draft(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        """A saved connection, or one still being typed (its saved key only for the same address)."""
        old = self._get(raw["id"]) if raw.get("id") else None
        return clean({k: v for k, v in raw.items() if k != "id"}, old)

    async def async_models(self, raw: Mapping[str, Any]) -> list[str]:
        conn = self._draft(raw)
        if conn["type"] == TYPE_DECISION_SERVER:
            return await self._deciding_models(conn)
        if conn["type"] == TYPE_GEMINI_DECISIONS:
            from .providers import GoogleProvider

            cfg = ProviderConfig(PROVIDER_GOOGLE, api_key=conn["api_key"])
            return await GoogleProvider(self.hass, cfg).async_list_models("createDecision")
        return await build_provider(self.hass, provider_config(conn)).async_list_models()

    async def _deciding_models(self, conn: Mapping[str, Any]) -> list[str]:
        """The models of a decision server. Ollama lists them, most others have just one."""
        root = re.sub(r"/v1(/systemone)?/?$", "", conn["url"])
        ollama = OllamaProvider(self.hass, ProviderConfig(PROVIDER_OLLAMA, url=root, api_key=conn["api_key"]))
        ollama.label = conn["name"]
        try:
            return await ollama.async_list_models("decision")
        except ProviderError as err:
            if err.retryable:
                raise  # cannot be reached
            return []

    async def async_test(self, raw: Mapping[str, Any], job: str | None = None) -> dict[str, Any]:
        """Try it for real: a decision model decides about a made-up room, an LLM is asked for its models."""
        conn, t0 = self._draft(raw), time.monotonic()
        out: dict[str, Any] = {"ok": False, "type": conn["type"], "model": conn["model"],
                               "is_local": self.is_local(conn)}
        try:
            if conn["type"] in (TYPE_GEMINI_DECISIONS, TYPE_DECISION_SERVER) or job in DECIDES:
                from .realtime.deciders import DecisionsError

                client = build_decider(self.hass, conn)
                try:
                    for _ in range(2 if client.is_local else 1):  # it may have to load the model first
                        t0 = time.monotonic()
                        answers = await client.ask(*_test_room(client.is_local))
                        if time.monotonic() - t0 <= SLOW_DECISION_S:
                            break
                except DecisionsError as err:
                    if err.status == 400 and not conn["model"] and (models := await self.async_models(raw)):
                        out["models"], out["suggested"] = models[:500], models[0]
                        raise ValueError("Pick a model") from err
                    if err.slow:
                        raise ValueError(f"It is too slow for live control: {err} for a room with three lamps") from err
                    raise
                if "d0_on" not in answers:
                    raise ValueError("It left out answers")
                out["answer"] = round(answers["d0_on"].probs["true"], 2)
                if (took := time.monotonic() - t0) > SLOW_DECISION_S:
                    out["note"] = f"{took:.1f} s for a room with three lamps: slow for a light switch"
            else:
                result = await build_provider(self.hass, provider_config(conn)).async_test()
                models = [str(m) for m in result.get("models") or ()]
                out["models"] = models[:500]
                wanted = conn["model"]
                if not wanted and conn["type"] != PROVIDER_HA_AI_TASK:
                    out["suggested"] = suggest_model(conn["type"], models)
                    raise ValueError("Pick a model")
                if wanted and models and wanted not in models and f"{wanted}:latest" not in models:
                    raise ValueError(f"There is no chat model called {wanted} there")
        except Exception as err:  # noqa: BLE001 - the panel shows why
            out["error"] = redact_secrets(str(err) or type(err).__name__, (*self.secrets(), conn["api_key"]))[:300]
            return out
        return {**out, "ok": True, "latency_ms": round((time.monotonic() - t0) * 1000)}


def _test_room(brief: bool) -> tuple[dict[str, Any], list]:
    """About as much as a real event in a room with three lamps: a server that is quick with one short
    question can still be far too slow for this."""
    from .realtime import tree as T

    names = ("Ceiling light", "Counter lights", "Floor lamp")
    lamps = [T.Device(f"light.{n}", n, "light", "off") for n in names]
    tree = T.build(lamps, "Test room", occupied_event=True, brief=brief)
    history = ("Ceiling light, Counter lights and Floor lamp were",) if brief else [f"{n} was" for n in names]
    return {
        "what_just_happened": '"Test room motion" just detected someone.',
        "now": {"local_time": "19:30", "weekday": "Tuesday", "date": "08 December"},
        "sun": {"up": False, "elevation_degrees": -30}, "weather": {"condition": "cloudy"},
        "home": {"mode": "auto", "people_home": 2},
        "room": {"name": "Test room", "someone_in_it": True, "light_level_lux": 2,
                 "devices": [{"name": d.name, "kind": "light", "state": "off"} for d in lamps]},
        "recently_in_this_room": [
            f"{day} 0{i} Dec 19:3{i}, sun down, 2 lx: after presence, {what} switched on at 70% (to go off "
            "8 min after the last motion); people kept it" for i, day in enumerate(("Fri", "Sat", "Sun", "Mon"), 4)
            for what in history]}, tree.questions


def build_decider(hass: HomeAssistant, conn: Mapping[str, Any]) -> DecisionClient:
    """The client that answers live control's questions over this connection."""
    from .realtime.deciders.gemini import GeminiDecisions
    from .realtime.deciders.llm import LLMDecisions
    from .realtime.deciders.server import ServerDecisions

    session = async_get_clientsession(hass)
    name, model = conn["name"], conn.get("model") or ""
    if conn["type"] == TYPE_GEMINI_DECISIONS:
        return GeminiDecisions(name, model, api_key=conn["api_key"], session=session)
    if conn["type"] == TYPE_DECISION_SERVER:
        return ServerDecisions(name, model, url=conn["url"], api_key=conn.get("api_key") or "",
                               session=session)
    return LLMDecisions(name, build_provider(hass, provider_config(conn)))

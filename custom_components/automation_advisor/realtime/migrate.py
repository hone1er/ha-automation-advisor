"""Takes over what versions before 0.9 saved: one Gemini key and one Kev server become ordinary
connections. This is the only place that still knows those names."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from ..connections import BACKUP, DECISION, LLM, TYPE_DECISION_SERVER, TYPE_GEMINI_DECISIONS
from ..const import PROVIDER_GOOGLE

if TYPE_CHECKING:
    from ..connections import Connections

_LOGGER = logging.getLogger(__name__)

OLD_KEYS = ("brain", "gemini", "gemini_live_domains", "kev", "stages")


async def async_migrate(data: dict[str, Any], connections: Connections) -> bool:
    """Change ``data`` in place; True when there was something to do. The connections are saved
    first and the old values removed last, so an interrupted run simply happens again."""
    if not any(k in data for k in OLD_KEYS):
        return False
    old = data.get("gemini") or {}
    deciding = data.get("brain") == "gemini"
    key = old.get("api_key")
    if not key and deciding and (llm := connections.active(LLM)) and llm["type"] == PROVIDER_GOOGLE:
        key = llm.get("api_key")  # live control borrowed the key of the Google provider
    if key:
        await _add(connections, {"type": TYPE_GEMINI_DECISIONS, "api_key": key}, (DECISION,) if deciding else ())
        if deciding and old.get("write_fallback") is not False:
            await _add(connections, {"type": PROVIDER_GOOGLE, "name": "Gemini Helium", "model": "gemini-helium",
                                     "api_key": key}, (BACKUP,))
    if (kev := data.get("kev") or {}).get("url"):
        await _add(connections, {"type": TYPE_DECISION_SERVER, "name": "Kev", "url": kev["url"],
                                 "model": kev.get("model") or ""})
    data["decider"] = {**{k: old[k] for k in ("notes", "min_confidence", "fallback_local") if k in old},
                       **(data.get("decider") or {})}
    if data.get("decider_live_domains") is None:
        data["decider_live_domains"] = data.get("gemini_live_domains")
    for k in OLD_KEYS:
        data.pop(k, None)
    return True


async def _add(connections: Connections, raw: dict[str, Any], use: tuple[str, ...] = ()) -> None:
    try:
        await connections.async_add(raw, use)
    except ValueError as err:
        _LOGGER.warning("A connection from the old settings could not be taken over: %s", err)

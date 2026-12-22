"""Diagnostics support for Jarvis (Automation Advisor)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import CONF_AI_API_KEY, CONF_TOKEN
from .security import redact_secrets

TO_REDACT = {CONF_TOKEN, CONF_AI_API_KEY, "api_key", "token", "authorization"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry with all secrets redacted."""
    redacted_data = async_redact_data(dict(entry.data), TO_REDACT)
    redacted_options = async_redact_data(dict(entry.options), TO_REDACT)
    manager = getattr(entry, "runtime_data", None)

    if manager is None:
        return {
            "entry": {
                "entry_id": entry.entry_id,
                "title": entry.title,
                "data": redacted_data,
                "options": redacted_options,
            },
            "loaded": False,
        }

    snap = manager.snapshot()
    archive_stats = await hass.async_add_executor_job(manager.archive.stats)
    secrets = tuple(
        s
        for s in (
            *manager._secrets(),
            entry.data.get(CONF_TOKEN),
        )
        if isinstance(s, str) and s
    )

    def clean(node: Any) -> Any:
        if isinstance(node, str):
            return redact_secrets(node, secrets)
        if isinstance(node, dict):
            return {k: clean(v) for k, v in node.items()}
        return [clean(v) for v in node] if isinstance(node, (list, tuple)) else node

    return {
        "entry": {
            "entry_id": entry.entry_id,
            "title": entry.title,
            "data": redacted_data,
            "options": redacted_options,
        },
        "loaded": True,
        "provider": snap.get("provider"),
        "privacy_mode": snap.get("privacy_mode"),
        "source": clean(snap.get("source") or {}),
        "archive": archive_stats,
        "learning_summary": snap.get("learning_summary"),
        "counts": {
            "pending": len(manager.pending()),
            "total": len(manager.data.get("suggestions") or {}),
        },
        "last_run": snap.get("last_run"),
        "last_error": clean(snap.get("last_error")),
        "last_stats": snap.get("last_stats"),
        "last_report": clean(snap.get("last_report")),
    }

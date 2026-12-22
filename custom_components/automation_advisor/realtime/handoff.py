"""The second decision: should what was just decided become a permanent automation?

After an action is complete, Gemini gets the evidence (the same event's earlier decisions, their
inputs, and how people reacted) and answers yes or no. On yes, the advisor's own AI (the LLM set
up in the integration, for example Ollama at home) gets that evidence and writes the automation; if
it is not set up or fails, Gemini Helium does it (can be switched off). It goes through the same
checks as every other suggestion and waits on the Suggestions tab for one click.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime
from functools import partial
import json
import logging
import time
from typing import TYPE_CHECKING, Any

from homeassistant.core import callback

from ..const import CONF_NOTIFY, PROVIDER_GOOGLE, STATUS_ACCEPTED, STATUS_DISMISSED, STATUS_PENDING
from ..llm import check_from_decisions
from ..providers import ProviderConfig
from ..security import sanitize_prompt_text
from .context import PRESENCE_CLASSES
from .contract import DecisionRecord, Step
from .providers.gemini import DecisionsError
from .tree import AUTOMATE_QUESTION, fmt_duration

if TYPE_CHECKING:
    from .brain import Event, GeminiBrain

_LOGGER = logging.getLogger(__name__)

EVIDENCE_DAYS = 14
MAX_EVIDENCE_ROWS = 80
MAX_KEPT = 40
FAILED_COOLDOWN_S = 6 * 3600.0  # the LLM could not write it: not again right away
WRITER_MODEL = "gemini-helium"  # when the integration's own AI cannot write it
DISMISSED_COOLDOWN_S = 14 * 86400.0  # a person said no
UNDONE = ("undone", "back_on", "came_back", "wrong")


class Handoff:
    def __init__(self, brain: GeminiBrain) -> None:
        self.brain = brain
        self.rt = brain.rt
        self._task = None

    @property
    def _data(self) -> dict[str, dict]:
        return self.rt.data.setdefault("handoffs", {})

    @callback
    def cancel(self) -> None:
        if self._task is not None:
            self._task.cancel()

    @callback
    def consider(self, area: str, event: Event, rows: list[dict], records: list[DecisionRecord]) -> None:
        """Off the live path: the light is already on when this is asked."""
        if self._task is not None and not self._task.done():
            return
        targets = sorted({r["target"] for r in rows})
        if self._settled(event.kind, targets):
            return
        self._task = self.rt.hass.async_create_background_task(
            self._consider(area, event, targets, rows, records), "automation_advisor gemini automate?",
            eager_start=False)

    def _settled(self, kind: str, targets: list[str]) -> bool:
        """An automation for this is already waiting, exists, was turned down, or just failed."""
        now = time.time()
        for h in self._data.values():
            if h.get("event") != kind or not set(targets) & set(h.get("targets") or ()):
                continue
            if h.get("status") == "failed" and now - h["ts"] < FAILED_COOLDOWN_S:
                return True
            for sid in h.get("suggestions") or ():
                rec = self.rt.manager.data["suggestions"].get(sid)
                if rec is None:
                    continue
                if rec["status"] in (STATUS_PENDING, STATUS_ACCEPTED):
                    return True
                if (rec["status"] == STATUS_DISMISSED
                        and now - float(rec.get("dismissed_at") or 0) < DISMISSED_COOLDOWN_S):
                    return True
        return False

    async def _consider(self, area: str, event: Event, targets: list[str], rows: list[dict],
                        records: list[DecisionRecord]) -> None:
        brain, rt = self.brain, self.rt
        try:
            await brain.async_flush()
            history = await rt.hass.async_add_executor_job(
                rt.manager.archive.live_decisions, time.time() - EVIDENCE_DAYS * 86400, area)
            autos = [a for a in await rt.manager.source.async_automations()
                     if a.enabled and set(a.action_entities) & set(targets)]
            question = self._input(event, targets, rows, history, autos)
            answer = (await brain.client.ask(json.dumps(question, ensure_ascii=False),
                                             [AUTOMATE_QUESTION])).get("automate")
        except DecisionsError as err:
            _LOGGER.debug("Automation question not answered: %s", err)
            return
        except Exception:
            _LOGGER.exception("Could not ask whether %s should be automated", area)
            return
        if answer is None:
            return
        p = answer.probs.get("true", 0.0)
        yes = p >= brain.min_confidence
        step = Step("Should this be an automation?", 0, "yes" if yes else "no", max(p, 1 - p),
                    {"yes": round(p, 3), "no": round(1 - p, 3)})
        for rec in records:
            rec.trace.append(step)
        entry = {"ts": time.time(), "area": area, "area_name": brain.area_name(area), "event": event.kind,
                 "targets": targets, "p": round(p, 3), "status": "building" if yes else "no",
                 "evidence": question["evidence"]}
        self._put(f"{area}|{event.kind}|{','.join(targets)}", entry)
        if yes:
            await self._build(area, event, targets, history, question["evidence"], entry)

    def _put(self, key: str, entry: dict) -> None:
        data = self._data
        data.pop(key, None)
        data[key] = entry
        while len(data) > MAX_KEPT:
            del data[next(iter(data))]
        self.rt.async_brain_acted()

    # ------------------------------------------------------------------- evidence

    def _input(self, event: Event, targets: list[str], rows: list[dict], history: list[dict],
               autos: list) -> dict[str, Any]:
        same = [r for r in history if r["kind"] == "decision" and r["event"] == event.kind
                and r["target"] in targets]
        people = [r for r in history if r["kind"] == "person" and r["target"] in targets]
        return {
            "decision_just_made": [self.brain.describe_row(r) for r in rows],
            "evidence": self._stats(same, people),
            "earlier_decisions_for_the_same_event": [self.brain.describe_row(r) for r in same[-40:]],
            "changes_people_made_by_hand": [self.brain.describe_row(r) for r in people[-15:]],
            "automations_that_already_control_these_devices":
                [sanitize_prompt_text(a.alias or "unnamed automation", 100) for a in autos],
        }

    def _stats(self, same: list[dict], people: list[dict]) -> dict[str, Any]:
        tz = self.rt.manager.source.tz
        did = [r for r in same if r.get("status") == "acted"]
        times = sorted((r.get("facts") or {}).get("time", "") for r in did)
        levels = [v for r in did for k, v in (r.get("data") or {}).items() if k in ("brightness_pct", "percentage")]
        offs = [r["off_after_s"] for r in did if r.get("off_after_s") is not None]
        days = Counter(datetime.fromtimestamp(r["ts"], tz).date() for r in did)
        out = {
            "times_it_acted": len(did), "different_days": len(days),
            "times_it_left_things_as_they_were": sum(r.get("status") == "none" for r in same),
            "times_people_kept_it": sum(r.get("reaction") == "kept" for r in did),
            "times_people_undid_it": sum(r.get("reaction") in UNDONE for r in did),
            "times_people_switched_by_hand": len(people),
        }
        if times:
            out["earliest_and_latest_time"] = [times[0], times[-1]]
        if levels:
            out["lowest_and_highest_level_percent"] = [min(levels), max(levels)]
        if offs:
            out["shortest_and_longest_switch_off_delay"] = [fmt_duration(min(offs)), fmt_duration(max(offs))]
        return out

    def _evidence_text(self, area: str, event: Event, targets: list[str], history: list[dict],
                       stats: dict) -> str:
        """The evidence for the LLM, with entity ids: it has to write the automation."""
        ents = self.rt.catalog.get("entities") or {}
        sensors = [e for e, i in ents.items() if i.get("area_id") == area
                   and i.get("device_class") in ("motion", "occupancy", "presence", "illuminance")]
        lines = []
        # every decision about these devices, whatever event caused it, so that the conditions can
        # also be read from the times nothing was switched on
        for r in [r for r in history if r["target"] in targets][-MAX_EVIDENCE_ROWS:]:
            facts = r.get("facts") or {}
            when = datetime.fromtimestamp(r["ts"], self.rt.manager.source.tz).strftime("%a %Y-%m-%d %H:%M")
            if r["kind"] == "person":
                did = f"PERSON set it to {sanitize_prompt_text(str(r.get('state')), 30)}"
            elif r.get("action"):
                did = r["action"] + (f" {json.dumps(r['data'])}" if r.get("data") else "")
            else:
                did = {"planned": "switch-off planned"}.get(r.get("status") or "", "left as it was")
            off = f"{r['off_after_s'] / 60:.1f}" if r.get("off_after_s") is not None else "-"
            lines.append(" | ".join(str(x) for x in (
                when, r["event"], facts.get("sensor") or "-", facts.get("sun_elevation", "-"),
                facts.get("lux", "-"), facts.get("mode", "-"), r["target"], did, off,
                r.get("status") or "-", r.get("reaction") or "-")))
        return (
            f"Room: {sanitize_prompt_text(self.brain.area_name(area), 80)} (area_id {area}).\n"
            f"Event that starts it: {event.kind} (sensor {event.sensor or 'none: whole-home event'}).\n"
            f"Devices to control: {', '.join(targets)}.\n"
            f"Presence and light sensors in the room: {', '.join(sorted(sensors)) or 'none'}.\n"
            f"Summary: {json.dumps(stats)}\n"
            "Decisions, oldest first: time | event | sensor | sun elevation | lux | home mode | device | "
            "what was done | switch-off delay in minutes after the last motion | status | reaction\n"
            + "\n".join(lines))

    # ------------------------------------------------------------------- the LLM writes it

    async def _build(self, area: str, event: Event, targets: list[str], history: list[dict], stats: dict,
                     entry: dict) -> None:
        manager = self.rt.manager
        room = self.brain.area_name(area)
        names = ", ".join(self.brain._name(t) for t in targets)
        if manager.running:  # busy with an analysis: asked again after the next decision
            entry.update(status="no", error="an analysis was running")
            return
        try:
            made = await self._write(f"Make what live control keeps deciding for {names} in {room} permanent",
                                     self._evidence_text(area, event, targets, history, stats), entry,
                                     self._checker(area, event, targets, history))
            entry.update(status="suggested", suggestions=[r["id"] for r in made],
                         title=made[0]["suggestion"]["title"])
            if manager.options[CONF_NOTIFY]:
                manager._notify_new([r["id"] for r in made])
        except Exception as err:  # noqa: BLE001 - shown in the panel; tried again later
            entry.update(status="failed", error=manager._redact(str(err))[:300])
            _LOGGER.warning("Gemini wanted an automation for %s, but writing it failed: %s", room, entry["error"])
        entry["ts"] = time.time()
        self.rt.async_brain_acted()

    def _checker(self, area: str, event: Event, targets: list[str], history: list[dict]):
        ents = self.rt.catalog.get("entities") or {}
        sensors = {e for e, i in ents.items() if i.get("area_id") == area
                   and i.get("device_class") in PRESENCE_CLASSES}
        did = [r for r in history if r["kind"] == "decision" and r["event"] == event.kind
               and r["target"] in targets and (r.get("action") or "").endswith("turn_on")]
        goes_off = sum(r.get("off_after_s") is not None for r in did) * 2 > len(did)
        return partial(check_from_decisions, sensors=sensors, presence=event.kind == "presence", goes_off=goes_off)

    async def _write(self, request: str, evidence: str, entry: dict, check) -> list[dict]:
        """The integration's own AI first, then Gemini Helium with the live control key."""
        manager = self.rt.manager
        writers: list[ProviderConfig | None] = [None] if manager._is_ai_configured() else []
        if self.brain.write_fallback:
            writers.append(ProviderConfig(PROVIDER_GOOGLE, model=WRITER_MODEL, api_key=self.rt._gemini_key()))
        if not writers:
            raise ValueError("no AI is set up to write it (integration options, AI provider)")
        errors = []
        for writer in writers:
            cfg = writer or manager._provider_config()
            try:
                result = await manager.async_build(request, evidence=evidence, provider=writer, check=check)
            except Exception as err:  # noqa: BLE001 - the next one gets a try
                errors.append(f"{cfg.model or cfg.provider_type}: {manager._redact(str(err))[:200]}")
                _LOGGER.info("Writing the automation failed: %s", errors[-1])
                continue
            entry["written_by"] = cfg.model or cfg.ai_task_entity or cfg.provider_type
            return result["suggestions"]
        raise ValueError("; ".join(errors))

    def status(self) -> list[dict]:
        out = []
        for h in reversed(list(self._data.values())):
            recs = [self.rt.manager.data["suggestions"].get(s) for s in h.get("suggestions") or ()]
            out.append({**h, "suggestion_status": next((r["status"] for r in recs if r), None)})
        return out[:10]

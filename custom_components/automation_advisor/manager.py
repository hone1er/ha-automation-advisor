"""Runs the analysis on a schedule and keeps the suggestion list.

Suggestion record (stored in .storage/automation_advisor.suggestions):
    id, status (pending | accepted | dismissed), created, last_seen, decided_at, dismissed_at,
    suggestion (analysis.Suggestion.as_dict()), result (what was done), previous_config (undo),
    outcome (post-accept health), feedback (latest user feedback)
"""

from __future__ import annotations

import asyncio
import functools
import logging
import re
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util.yaml import dump

from . import analysis as A
from . import automations as autos
from . import learning
from .archive import Archive
from .collector import Collector
from .connections import AI_OPTIONS, DECIDES, LLM, Connections, from_options
from .const import (
    ACTION_ACCEPT,
    ACTION_DELETE,
    ACTION_DISABLE,
    ACTION_DISMISS,
    ACTION_MODIFY,
    ACTION_RESTORE,
    ACTION_ROLLBACK,
    ARCHIVE_FILE,
    CONF_ALLOW_REMOTE_WRITE,
    CONF_EXCLUDED,
    CONF_IGNORE_EXISTING,
    CONF_INTERVAL_HOURS,
    CONF_LOOKBACK_DAYS,
    CONF_MIN_CONFIDENCE,
    CONF_MIN_OCCURRENCES,
    CONF_MODE,
    CONF_NOTIFY,
    CONF_OVERRIDE_WINDOW,
    CONF_PRIVACY_MODE,
    CONF_RETENTION_DAYS,
    CONF_SHOW_STATISTICAL,
    CONF_TOKEN,
    CONF_URL,
    CONF_VERIFY_SSL,
    DEFAULTS,
    FEEDBACK_REASONS,
    FIRST_RUN_DELAY_S,
    MODE_REMOTE,
    NOTIFICATION_ID,
    PANEL_URL,
    PENDING_GRACE_DAYS,
    PRIVACY_ANONYMIZED,
    PRIVACY_STANDARD,
    PROVIDER_LABELS,
    PROVIDER_NONE,
    SIGNAL_LIVE,
    SIGNAL_UPDATED,
    STATUS_ACCEPTED,
    STATUS_DISMISSED,
    STATUS_PENDING,
    STORE_KEY,
    STORE_VERSION,
    TITLE,
)
from .describe import describe
from .providers import (
    ProviderConfig,
    build_provider,
)
from .security import escape_markdown, redact_secrets, sanitize_prompt_text
from .sources import LocalSource, RemoteSource, Source

_LOGGER = logging.getLogger(__name__)
DAY = 86400
AI_RETRY_S = 3600


def _replay_all(found: list[A.Suggestion], ctx: A.Context) -> None:
    """Attach a backtest to every suggestion that carries an automation (blocking). Leads with
    a time window first get the window fitted to the history."""
    from .backtest import backtest, tune_delay, tune_window

    for sg in found:
        if sg.automation and sg.category == "auto_off":
            tuned = tune_delay(sg.automation, ctx.events, ctx.tz, ctx.sun, ctx.entities)
            if tuned is not None:
                cfg, minutes, result = tuned
                old = sg.evidence.get("delay_min")
                sg.automation = cfg
                sg.evidence.update(
                    delay_min=minutes,
                    delay_before_tuning=old,
                    backtest=result.as_dict(),
                )
                sg.title = re.sub(r"after \d+ min", f"after {minutes} min", sg.title)
                sg.automation["alias"] = sg.title
                sg.description += f" Fitted to your history: {minutes} min."
        if sg.automation and sg.evidence.get("window") and sg.automation.get("conditions"):
            tuned = tune_window(
                sg.automation, sg.evidence["window"], ctx.events, ctx.tz, ctx.sun, ctx.entities
            )
            if tuned is not None:
                cfg, window, result = tuned
                sg.automation = cfg
                sg.evidence["window_before_tuning"] = sg.evidence["window"]
                sg.evidence["window"] = window
                sg.evidence["backtest"] = result.as_dict()
                sg.description += f" Fitted to your history: {window['text']}."
        if sg.automation and "backtest" not in sg.evidence:
            sg.evidence["backtest"] = backtest(
                sg.automation, ctx.events, ctx.tz, ctx.sun, ctx.entities
            ).as_dict()


class AdvisorManager:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.options = {**DEFAULTS, **entry.options}
        self.store: Store[dict[str, Any]] = Store(hass, STORE_VERSION, STORE_KEY, private=True)
        self.data: dict[str, Any] = {
            "suggestions": {},
            "last_run": None,
            "last_error": None,
            "learning": learning.default_learning_state(),
        }
        self.archive = Archive(hass.config.path(ARCHIVE_FILE))
        excluded = set(self.options[CONF_EXCLUDED])
        self.collector = Collector(hass, self.archive, excluded)
        if entry.data.get(CONF_MODE) == MODE_REMOTE:
            self.source: Source = RemoteSource(
                hass,
                entry.data[CONF_URL],
                entry.data[CONF_TOKEN],
                entry.data.get(CONF_VERIFY_SSL, True),
                excluded,
                bool(self.options.get(CONF_ALLOW_REMOTE_WRITE)),
                int(self.options[CONF_LOOKBACK_DAYS]),
            )
        else:
            self.source = LocalSource(hass, excluded)
        self.running = False
        self.live: dict[str, Any] | None = None
        self._live_sent = 0.0
        self.next_run: float | None = None
        self._unsubs: list[Callable[[], None]] = []
        self._retry_unsub: Callable[[], None] | None = None
        self._active_task: asyncio.Task | None = None
        self._run_lock = asyncio.Lock()
        self.connections = Connections(hass, self._connections_changed)
        from .realtime.controller import RealtimeController

        self.realtime = RealtimeController(hass, self)

    # ---------------------------------------------------------------- helpers

    def _secrets(self) -> tuple[str, ...]:
        return tuple(
            s
            for s in (
                self.entry.data.get(CONF_TOKEN),
                *self.connections.secrets(),
            )
            if isinstance(s, str) and s
        )

    def _redact(self, text: str) -> str:
        return redact_secrets(text, self._secrets())

    def _provider_config(self) -> ProviderConfig:
        return self.connections.llm_config()

    def _is_ai_configured(self, cfg: ProviderConfig | None = None) -> bool:
        p = cfg or self._provider_config()
        return p.provider_type != PROVIDER_NONE and bool(p.model or p.ai_task_entity)

    def _entity_names(self, ctx: A.Context, catalog: dict | None = None) -> dict[str, str]:
        names = {e: i.name for e, i in ctx.entities.items()}
        if catalog:
            for e, info in (catalog.get("entities") or {}).items():
                if e not in names and isinstance(info, dict) and info.get("name"):
                    names[e] = info["name"]
            for d in catalog.get("devices") or ():
                if isinstance(d, dict) and d.get("id") and d.get("name"):
                    names[d["id"]] = d["name"]
            for a in catalog.get("areas") or ():
                if isinstance(a, dict) and a.get("id") and a.get("name"):
                    names[a["id"]] = a["name"]
        return {k: sanitize_prompt_text(v, 100) for k, v in names.items()}  # they end up in prompts

    def _mask(self, ctx: A.Context) -> Any:
        from .llm import Mask

        return Mask(ctx if self.options.get(CONF_PRIVACY_MODE) == PRIVACY_ANONYMIZED else None)

    def _learning_state(self) -> dict[str, Any]:
        ls = self.data.get("learning")
        if not isinstance(ls, dict):
            ls = learning.default_learning_state()
            self.data["learning"] = ls
        return ls

    def _learning_summary(self) -> dict[str, Any]:
        ls = self._learning_state()
        feedback = ls.get("feedback") if isinstance(ls.get("feedback"), list) else []
        suppressed = ls.get("suppressed") if isinstance(ls.get("suppressed"), dict) else {}
        outcomes = ls.get("outcomes") if isinstance(ls.get("outcomes"), dict) else {}
        now = time.time()
        active_suppressed = sum(
            1
            for v in suppressed.values()
            if isinstance(v, dict) and float(v.get("until") or 0) > now
        )
        healthy = sum(
            1
            for o in outcomes.values()
            if isinstance(o, dict) and o.get("health") == "healthy"
        )
        attention = sum(
            1
            for o in outcomes.values()
            if isinstance(o, dict)
            and o.get("health") in ("needs_attention", "disabled", "removed")
        )
        return {
            "feedback_count": len(feedback),
            "positive_count": sum(
                1 for f in feedback if isinstance(f, dict) and f.get("rating") == "positive"
            ),
            "negative_count": sum(
                1 for f in feedback if isinstance(f, dict) and f.get("rating") == "negative"
            ),
            "suppressed_count": active_suppressed,
            "outcomes_healthy": healthy,
            "outcomes_attention": attention,
        }

    # ---------------------------------------------------------------- lifecycle

    async def async_start(self) -> None:
        self.data = await self.store.async_load() or self.data
        self.data.setdefault("suggestions", {})
        self.data.setdefault("learning", learning.default_learning_state())
        await self.connections.async_load()
        await self._import_ai_options()
        await self.hass.async_add_executor_job(self.archive.open)
        self.collector.async_start()
        await self.source.async_start(
            self.collector, self.archive, int(self.options[CONF_LOOKBACK_DAYS]) * DAY
        )

        if not self.manual_only:
            interval = timedelta(hours=self.options[CONF_INTERVAL_HOURS])
            self._unsubs.append(async_track_time_interval(self.hass, self._scheduled, interval))
            last = self.data.get("last_run") or 0
            due = last + interval.total_seconds() - time.time()
            delay = max(FIRST_RUN_DELAY_S, due)
            self.next_run = time.time() + delay
            self._unsubs.append(async_call_later(self.hass, delay, self._scheduled))
        try:
            await self.realtime.async_start()
        except Exception:  # real-time control must never stop the advisor from loading
            _LOGGER.exception("Real-time AI control could not start")

    async def _import_ai_options(self) -> None:
        """The AI picked in the set-up form becomes a saved connection; its options then go, so that
        there is one place for it (and for its key)."""
        options = dict(self.entry.options)
        if not any(k in options for k in AI_OPTIONS):
            return
        if raw := from_options({**self.entry.data, **options}):
            try:
                await self.connections.async_add(raw, (LLM,))
            except ValueError as err:
                _LOGGER.warning("The AI provider from the set-up form could not be saved: %s. Add it "
                                "in Jarvis, AI models", err)
                return
        self.hass.config_entries.async_update_entry(
            self.entry, options={k: v for k, v in options.items() if k not in AI_OPTIONS})

    async def _connections_changed(self, jobs: set[str]) -> None:
        if jobs & {*DECIDES}:
            await self.realtime.async_decider_changed()
        self._notify_listeners()

    @property
    def manual_only(self) -> bool:
        """'Analyse every 0 h': only when someone presses Analyse now (or calls the service)."""
        return not self.options.get(CONF_INTERVAL_HOURS)

    def _cancel_retry(self) -> None:
        if self._retry_unsub is not None:
            self._retry_unsub()
            self._retry_unsub = None

    def _schedule_retry(self, delay_s: float) -> None:
        self._cancel_retry()
        self._retry_unsub = async_call_later(self.hass, delay_s, self._retry)

    async def async_cancel_run(self) -> bool:
        task = self._active_task
        if task is None or task.done():
            return False
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return True

    async def async_stop(self) -> None:
        await self.realtime.async_stop()
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        self._cancel_retry()
        await self.async_cancel_run()
        await self.source.async_stop()
        await self.collector.async_stop()
        await self.hass.async_add_executor_job(self.archive.close)

    async def _retry(self, *_: Any) -> None:
        self._retry_unsub = None
        if not self._run_lock.locked():
            await self.async_run()

    async def _scheduled(self, *_: Any) -> None:
        self.next_run = time.time() + self.options[CONF_INTERVAL_HOURS] * 3600
        await self.async_run()

    # ---------------------------------------------------------------- analysis

    def settings(self) -> A.Settings:
        return A.Settings(
            min_occurrences=int(self.options[CONF_MIN_OCCURRENCES]),
            min_confidence=float(self.options[CONF_MIN_CONFIDENCE]),
            override_window_s=float(self.options[CONF_OVERRIDE_WINDOW]),
            ignore_existing=bool(self.options.get(CONF_IGNORE_EXISTING)),
        )

    async def async_run(self) -> dict:
        """Collect, analyse, merge into the suggestion list. Returns a small summary."""
        if self._run_lock.locked():
            return {"skipped": "already running"}
        async with self._run_lock:
            self._active_task = asyncio.create_task(self._run())
            try:
                return await self._active_task
            except asyncio.CancelledError:
                self.running = False
                if self.live is not None:
                    self.live = None
                    async_dispatcher_send(self.hass, SIGNAL_LIVE)
                self.data["last_report"] = {
                    **(self.data.get("last_report") or {}),
                    "cancelled": True,
                    "headline": "Analysis was cancelled.",
                }
                await self.store.async_save(self.data)
                self._notify_listeners()
                return {"cancelled": True}
            except Exception as err:
                _LOGGER.exception("Jarvis analysis failed")
                self.data["last_error"] = self._redact(str(err))
                await self.store.async_save(self.data)
                raise
            finally:
                self._active_task = None

    # ---------------------------------------------------------------- live progress

    def _progress(self, step: str | None = None, delta: tuple[str, str] | None = None) -> None:
        """Live state for the panel: finished steps, the current step, streamed AI text."""
        live = self.live
        if live is None:
            return
        if step is not None:
            if live["step"]:
                live["done"].append(
                    {"step": live["step"], "seconds": round(time.time() - live["step_started"])}
                )
            live.update(step=step, step_started=time.time(), thinking="", answer="")
        if delta is not None:
            kind, text = delta
            if kind in ("thinking", "answer"):
                live[kind] = (live[kind] + text)[-6000:]
                live[f"{kind}_chars"] = live.get(f"{kind}_chars", 0) + len(text)
        if step is not None or time.time() - self._live_sent > 0.4 or (delta and delta[0] == "done"):
            self._live_sent = time.time()
            async_dispatcher_send(self.hass, SIGNAL_LIVE)

    @asynccontextmanager
    async def _live_session(self, now: float, *, kind: str = "run"):
        self.running = True
        self.live = {
            "kind": kind,
            "started": now,
            "step": None,
            "step_started": now,
            "done": [],
            "thinking": "",
            "answer": "",
        }
        self._notify_listeners()
        try:
            yield
        finally:
            if self.live is not None:
                self._progress(step="Finished")
                self.live = None
                async_dispatcher_send(self.hass, SIGNAL_LIVE)
            self.running = False
            self._notify_listeners()

    async def _run(self) -> dict:
        now = time.time()
        async with self._live_session(now, kind="run"):
            return await self._run_inner(now)

    async def _context(self, now: float, blank: bool | None = None) -> A.Context:
        """Everything the statistics, the replay and the AI look at."""
        since = now - int(self.options[CONF_LOOKBACK_DAYS]) * DAY
        events = await self.hass.async_add_executor_job(self.archive.since, since)
        tz = self.source.tz
        ctx = A.Context(
            events=events,
            entities=self.source.entity_info({e.entity_id for e in events}),
            automations=await self.source.async_automations(),
            tz=tz,
            sun=self.source.sun_table({datetime.fromtimestamp(e.ts, tz).date() for e in events}),
            settings=self.settings(),
            now=now,
        )
        if ctx.settings.ignore_existing if blank is None else blank:
            # Test mode: a blank slate. The statistics, the replay and the AI all see the home as
            # if it had no automations: what they did counts as done by hand, and the AI gets no
            # automation list, no automation labels and no leads about existing automations.
            ctx = A.blank_slate(ctx)
        return ctx

    async def _run_inner(self, now: float) -> dict:
        lookback = int(self.options[CONF_LOOKBACK_DAYS])
        since = now - lookback * DAY
        self._progress(step=f"Reading the activity log ({self.source.label})")
        await self.source.async_prepare(since)
        await self.collector.async_flush()
        await self.hass.async_add_executor_job(self.archive.purge, now - (lookback + 1) * DAY)
        ctx = await self._context(now)
        events = ctx.events
        test_mode = bool(self.options.get(CONF_IGNORE_EXISTING))

        learning_state = self._learning_state()
        if not test_mode:
            outcomes = learning.evaluate_accepted_outcomes(
                self.data["suggestions"], ctx, learning_state, now=now
            )
            for sid, outcome in outcomes.items():
                if sid in self.data["suggestions"]:
                    self.data["suggestions"][sid]["outcome"] = outcome

        self._progress(step=f"Finding patterns in {len(events)} events")
        found = await self.hass.async_add_executor_job(A.analyze, ctx)
        found += self._broken_automations(ctx.automations)
        self._progress(step=f"Replaying {len(found)} suggestion(s) on your history")
        await self.hass.async_add_executor_job(_replay_all, found, ctx)

        # The statistics are the AI's analyst: their findings are leads for the model and are
        # only shown to the user directly when CONF_SHOW_STATISTICAL is set (tests, debugging).
        leads = found
        shown: list[A.Suggestion] = list(found) if self.options.get(CONF_SHOW_STATISTICAL) else []
        ai_report = None

        provider_cfg = self._provider_config()
        ai_configured = self._is_ai_configured(provider_cfg)
        privacy_mode = str(self.options.get(CONF_PRIVACY_MODE, PRIVACY_STANDARD))

        if ai_configured:
            from .llm import async_ai_suggestions

            learning_context = learning.build_learning_context(
                learning_state, self.data["suggestions"]
            )
            calibrator = functools.partial(
                learning.calibrate_confidence, learning_state=learning_state
            )
            try:
                ai_items, ai_report = await async_ai_suggestions(
                    self.hass,
                    provider_cfg.ai_task_entity,
                    leads,
                    ctx,
                    self.source.entity_ids(),
                    self._progress,
                    blank_slate=test_mode,
                    learning_context=learning_context,
                    privacy_mode=privacy_mode,
                    confidence_calibrator=calibrator,
                    provider_config=provider_cfg,
                )
                if isinstance(ai_report, dict) and ai_report.get("revise_error"):
                    ai_report["revise_error"] = self._redact(str(ai_report["revise_error"]))
                kept_ai: list[A.Suggestion] = []
                for sg in ai_items:
                    if learning.is_semantically_suppressed(sg, learning_state, now):
                        if isinstance(ai_report, dict):
                            ai_report.setdefault("suppressed", []).append(sg.title)
                        continue
                    kept_ai.append(sg)
                shown += kept_ai
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - AI error must not abort statistical report
                err_msg = self._redact(f"{type(err).__name__}: {err}")
                _LOGGER.warning("AI step failed: %s", err_msg)
                label = provider_cfg.model or provider_cfg.ai_task_entity or provider_cfg.provider_type
                ai_report = {"entity": label, "error": err_msg}

        report = await self.hass.async_add_executor_job(A.diagnose, ctx, shown)
        report["leads"] = len(leads)
        report["test_mode"] = test_mode
        if ai_report is not None:
            report["ai"] = ai_report
        if not ai_configured and not self.options.get(CONF_SHOW_STATISTICAL):
            report["headline"] = (
                "Connect an AI to get suggestions: AI models tab. "
                "The activity log keeps being collected."
            )
        elif ai_report and ai_report.get("error"):
            report["headline"] = "The AI step failed, so there are no new suggestions this time."
        elif ai_configured:
            n = len(ai_report.get("accepted", [])) if ai_report else 0
            report["headline"] = (
                f"The AI proposed {ai_report.get('proposed', 0)} item(s); {n} held up "
                "on your history."
                if n
                else "The AI found nothing that held up on your history this time."
            )
        found = shown
        names = self._entity_names(ctx)
        for sg in found:
            if sg.automation:
                sg.evidence["exactly"] = describe(sg.automation, names)
        new = self._merge(found, now)
        self._purge_dismissed(now)
        self.data["last_run"] = now
        self.data["last_error"] = None
        self.data["last_stats"] = {"events": len(events), "found": len(found), "new": new}
        report["new"] = len(new)
        report["pending"] = len(self.pending())
        report["finished"] = now
        self.data["last_report"] = report
        await self.store.async_save(self.data)
        if new and self.options[CONF_NOTIFY]:
            self._notify_new(new)
        if ai_report and ai_report.get("error") and not self.manual_only:
            # The AI may be on a computer that is asleep or off: try again in an hour instead of
            # waiting for the next scheduled run.
            report["retry_at"] = time.time() + AI_RETRY_S
            self.next_run = min(self.next_run or report["retry_at"], report["retry_at"])
            self._schedule_retry(AI_RETRY_S)
        return self.data["last_stats"]

    def _broken_automations(self, automations: list[A.ExistingAutomation]) -> list[A.Suggestion]:
        """Automations that point at entities which no longer exist."""
        out = []
        for auto in automations:
            refs = auto.trigger_entities | auto.action_entities
            missing = sorted(
                r
                for r in refs
                if "." in r and "{" not in r and not self.source.entity_exists(r)
            )
            if not missing:
                continue
            options = ([ACTION_DELETE] if auto.editable else []) + (
                [ACTION_DISABLE] if auto.enabled else []
            )
            if not options:
                continue
            out.append(
                A.Suggestion(
                    kind=A.KIND_REVIEW,
                    category="broken",
                    fingerprint=A.fingerprint("broken", auto.entity_id, A.config_hash(auto.config)),
                    title=f'"{auto.alias}" refers to devices that no longer exist',
                    description=(
                        "These entities are gone: "
                        + ", ".join(missing)
                        + ". The automation cannot work as intended; delete it, disable it, "
                        "or fix it in the automation editor."
                    ),
                    confidence=1.0,
                    evidence={
                        "automation": auto.entity_id,
                        "missing": missing,
                        "config_hash": A.config_hash(auto.config),
                    },
                    target_automation=auto.entity_id,
                    options=options,
                )
            )
        return out

    # ---------------------------------------------------------------- suggestion list

    def _merge(self, found: list[A.Suggestion], now: float) -> list[str]:
        records: dict[str, dict] = self.data["suggestions"]
        if not self.options.get(CONF_SHOW_STATISTICAL):
            # AI-only: statistics-only suggestions from older versions are dropped
            for fid, rec in list(records.items()):
                if rec["status"] == STATUS_PENDING and rec["suggestion"].get("category") != "ai":
                    del records[fid]
        seen = set()
        new_ids = []
        for sg in found:
            seen.add(sg.fingerprint)
            rec = records.get(sg.fingerprint)
            if rec is None:
                records[sg.fingerprint] = {
                    "id": sg.fingerprint,
                    "status": STATUS_PENDING,
                    "created": now,
                    "last_seen": now,
                    "suggestion": sg.as_dict(),
                }
                new_ids.append(sg.fingerprint)
            elif rec["status"] == STATUS_PENDING:
                rec["suggestion"] = sg.as_dict()
                rec["last_seen"] = now
            else:
                rec["last_seen"] = now  # accepted / dismissed: remember, do not re-propose
        for fid, rec in list(records.items()):
            if (
                rec["status"] == STATUS_PENDING
                and fid not in seen
                and not rec.get("asked")
                and now - rec["last_seen"] > PENDING_GRACE_DAYS * DAY
            ):
                del records[fid]  # the pattern went away
        return new_ids

    def _purge_dismissed(self, now: float) -> None:
        keep = int(self.options[CONF_RETENTION_DAYS]) * DAY
        records = self.data["suggestions"]
        for fid, rec in list(records.items()):
            if rec["status"] == STATUS_DISMISSED and now - (rec.get("dismissed_at") or now) > keep:
                del records[fid]

    def snapshot(self) -> dict:
        now = time.time()
        keep = int(self.options[CONF_RETENTION_DAYS]) * DAY
        ls = self._learning_state()
        outcomes = ls.get("outcomes") if isinstance(ls.get("outcomes"), dict) else {}
        items = []
        for rec in self.data["suggestions"].values():
            item = dict(rec)
            if cfg := rec["suggestion"].get("automation"):
                item["yaml"] = dump({k: v for k, v in cfg.items() if k != "id"})
            if rec["status"] == STATUS_DISMISSED:
                item["expires"] = (rec.get("dismissed_at") or now) + keep
            if rec["status"] == STATUS_ACCEPTED:
                item["outcome"] = rec.get("outcome") or outcomes.get(rec["id"])
            items.append(item)
        items.sort(key=lambda r: (-(r.get("decided_at") or r["created"])))

        cfg = self._provider_config()
        configured = self._is_ai_configured(cfg)
        is_local = cfg.provider_type != PROVIDER_NONE and build_provider(self.hass, cfg).is_local
        provider_info = {
            "type": cfg.provider_type,
            "label": (self.connections.active(LLM) or {}).get("name") or PROVIDER_LABELS[PROVIDER_NONE],
            "model": cfg.model or cfg.ai_task_entity or "",
            "is_local": is_local,
            "configured": configured,
        }
        last_err = self.data.get("last_error")
        return {
            "suggestions": items,
            "last_run": self.data.get("last_run"),
            "last_error": self._redact(str(last_err)) if last_err else None,
            "last_stats": self.data.get("last_stats"),
            "last_report": self.data.get("last_report"),
            "next_run": self.next_run,
            "running": self.running,
            "provider": provider_info,
            "privacy_mode": str(self.options.get(CONF_PRIVACY_MODE, PRIVACY_STANDARD)),
            "learning_summary": self._learning_summary(),
            "retention_days": int(self.options[CONF_RETENTION_DAYS]),
            "interval_hours": self.options[CONF_INTERVAL_HOURS],
            "manual_only": self.manual_only,
            "lookback_days": self.options[CONF_LOOKBACK_DAYS],
            "source": self.source.status(),
            "test_mode": bool(self.options.get(CONF_IGNORE_EXISTING)),
        }

    def pending(self) -> list[dict]:
        return [r for r in self.data["suggestions"].values() if r["status"] == STATUS_PENDING]

    async def async_clear(self) -> int:
        """Forget every suggestion (pending, dismissed and applied), e.g. for a clean run.
        Automations already created are not touched."""
        n = len(self.data["suggestions"])
        self.data["suggestions"] = {}
        self.data["last_report"] = None
        ls = self._learning_state()
        if isinstance(ls.get("suppressed"), dict):
            ls["suppressed"].clear()
        await self.store.async_save(self.data)
        persistent_notification.async_dismiss(self.hass, NOTIFICATION_ID)
        self._notify_listeners()
        return n

    async def async_edit(
        self,
        suggestion_id: str,
        *,
        yaml_text: str | None = None,
        instruction: str | None = None,
    ) -> dict:
        """Change one suggestion's automation, by hand (YAML) or by asking the AI (instruction).
        The result is checked (devices, safety, Home Assistant's validator) and replayed on the
        history; the card then shows the new numbers."""
        from .llm import async_refine_one, verify

        rec = self.data["suggestions"].get(suggestion_id)
        if rec is None:
            raise autos.AdvisorError("Unknown suggestion (it may have expired).")
        if rec["status"] == STATUS_ACCEPTED:
            raise autos.AdvisorError("This suggestion was already applied.")
        sg = rec["suggestion"]
        if not sg.get("automation"):
            raise autos.AdvisorError("This suggestion has no automation to edit.")
        if self.running or self._run_lock.locked():
            raise autos.AdvisorError("An analysis is running; try again when it finishes.")
        ctx = await self._context(time.time())
        names = self._entity_names(ctx)
        known = self.source.entity_ids() | {"sun.sun"}
        keep_id = sg["automation"].get("id")
        edit: dict[str, Any] = {"at": time.time()}
        said: dict[str, str] = {}  # the AI's new wording: used only if its automation passes the checks
        if yaml_text is not None:
            config = autos.parse_config(yaml_text)
            if not isinstance(config, dict):
                raise autos.AdvisorError("The YAML must be one automation (a mapping).")
            edit["how"] = "yaml"
        elif instruction and instruction.strip():
            provider_cfg = self._provider_config()
            if not self._is_ai_configured(provider_cfg):
                raise autos.AdvisorError("Connect an AI first (AI models tab).")
            item = await async_refine_one(
                self.hass,
                provider_cfg.ai_task_entity,
                sg,
                instruction.strip(),
                ctx,
                names,
                provider_config=provider_cfg,
                mask=self._mask(ctx),
            )
            config = item["automation"]
            said = {k: item[k].strip() for k in ("title", "does", "why")
                    if isinstance(item.get(k), str) and item[k].strip()}
            edit.update(how="prompt", instruction=instruction.strip())
        else:
            raise autos.AdvisorError("Nothing to change.")
        config = {k: v for k, v in config.items() if k != "id"}
        config.setdefault("alias", said.get("title", sg["title"])[:80])
        config.setdefault("mode", "single")
        result, error = await verify(
            self.hass, config, known, ctx, await self.source.async_catalog()
        )
        if error:
            raise autos.AdvisorError(error)
        if keep_id:
            config = {"id": keep_id, **config}
        if edit["how"] == "yaml":
            # The AI's wording described the previous version; the generated "Exactly" text is
            # always right, and the title follows the alias the person wrote.
            sg["evidence"].pop("does", None)
            sg["title"] = str(config.get("alias") or sg["title"])[:80]
        if "title" in said:
            sg["title"] = said["title"][:80]
        if "does" in said:
            sg["evidence"]["does"] = said["does"]
        if "why" in said:
            sg["description"] = said["why"]
        sg["automation"] = config
        sg["evidence"]["backtest"] = result.as_dict()
        sg["evidence"]["exactly"] = describe(config, names)
        sg["evidence"].setdefault("edits", []).append(edit)
        learning.record_edit_preference(
            self._learning_state(), sg, {**edit, "automation": config}
        )
        if rec["status"] == STATUS_DISMISSED:
            rec.update(status=STATUS_PENDING, dismissed_at=None)
        await self.store.async_save(self.data)
        self._notify_listeners()
        return rec

    async def async_device_list(self) -> list[dict]:
        """Devices, newest first, for the "set something up" picker."""
        catalog = await self.source.async_catalog()
        return [
            {k: d[k] for k in ("id", "name", "area", "manufacturer", "model", "created")}
            for d in catalog["devices"]
        ]

    async def async_build(
        self, request: str, device_id: str | None = None, *, evidence: str | None = None,
        provider: ProviderConfig | None = None, check: Callable[[dict], str | None] | None = None,
    ) -> dict:
        """'Set this up for me' -> verified automation suggestion(s) from the AI. With ``evidence``,
        live control asks (realtime/handoff.py) instead of a person. ``provider``: another AI than
        the one set up in the integration. ``check``: a further test for what it wrote."""
        from .llm import async_build, async_build_fix, async_buttons_fix

        provider_cfg = provider or self._provider_config()
        if not self._is_ai_configured(provider_cfg):
            raise autos.AdvisorError("Connect an AI first (AI models tab).")
        if not request or not request.strip():
            raise autos.AdvisorError("Describe what you want first.")
        if self.running or self._run_lock.locked():
            raise autos.AdvisorError("An analysis is running; try again when it finishes.")
        now = time.time()
        catalog = await self.source.async_catalog()
        device = next((d for d in catalog["devices"] if d["id"] == device_id), None) if device_id else None
        if device_id and device is None:
            raise autos.AdvisorError("That device does not exist (any more).")
        triggers = await self.source.async_device_triggers(device_id) if device else []
        ctx = await self._context(now, blank=False)
        names = self._entity_names(ctx, catalog)
        mask = self._mask(ctx)
        made: list[dict] = []
        problems: list[str] = []
        answer: dict[str, Any] = {}
        async with self._run_lock, self._live_session(now, kind="build"):
            answer = await async_build(
                self.hass,
                provider_cfg.ai_task_entity,
                request.strip(),
                catalog,
                device,
                triggers,
                self._progress,
                provider_config=provider_cfg,
                mask=mask,
                **({"evidence": evidence} if evidence else {}),
            )
            self._progress(step="Checking what the AI wrote")
            failures = await self._take_built(
                answer["items"][:4],
                request,
                device,
                catalog,
                ctx,
                names,
                now,
                made,
                problems,
                retry_ok=True,
                from_live=bool(evidence),
                check=check,
            )
            if failures:
                if answer.get("_buttons"):
                    repaired = await async_buttons_fix(
                        self.hass,
                        provider_cfg.ai_task_entity,
                        answer["_prompt"],
                        failures[0][1],
                        triggers,
                        self._progress,
                        provider_config=provider_cfg,
                        mask=mask,
                    )
                else:
                    repaired = await async_build_fix(
                        self.hass,
                        provider_cfg.ai_task_entity,
                        answer["_prompt"],
                        failures,
                        self._progress,
                        provider_config=provider_cfg,
                        mask=mask,
                    )
                self._progress(step="Checking the repaired automation(s)")
                problems[:] = [
                    p
                    for p in problems
                    if not p.startswith(
                        tuple(f"{str(f[0].get('title') or 'AI set-up')[:80]}:" for f in failures)
                    )
                ]
                await self._take_built(
                    repaired["items"][: len(failures)],
                    request,
                    device,
                    catalog,
                    ctx,
                    names,
                    now + 0.001,
                    made,
                    problems,
                    retry_ok=False,
                    from_live=bool(evidence),
                check=check,
                )
                if repaired.get("notes"):
                    answer["notes"] = (
                        str(answer.get("notes") or "") + " " + repaired["notes"]
                    ).strip()
        await self.store.async_save(self.data)
        self._notify_listeners()
        notes = str(answer.get("notes") or "").strip()
        if not made:
            raise autos.AdvisorError(
                "The AI could not set this up. "
                + (f"It said: {notes} " if notes else "")
                + (f"Problems: {'; '.join(problems)}" if problems else "")
            )
        return {"suggestions": made, "notes": notes, "problems": problems}

    async def _take_built(
        self,
        items,
        request,
        device,
        catalog,
        ctx,
        names,
        now,
        made,
        problems,
        retry_ok: bool,
        from_live: bool = False,
        check: Callable[[dict], str | None] | None = None,
    ) -> list[tuple[dict, str]]:
        """Check the AI's set-up items; good ones become pending suggestions. Returns the ones
        that failed (with the reason) when a repair round is still allowed."""
        from .backtest import backtest
        from .llm import check_build

        failures = []
        for i, item in enumerate(items):
            config = item.get("automation") if isinstance(item, dict) else None
            title = str((item or {}).get("title") or "AI set-up")[:80]
            err = item.get("_error") if isinstance(item, dict) else None
            err = err or check_build(config, catalog) or (check(config) if check else None)
            if err is None:
                config = {
                    "alias": title,
                    "mode": config.get("mode", "restart"),
                    **{
                        k: v
                        for k, v in config.items()
                        if k in ("triggers", "trigger", "conditions", "condition", "actions", "action")
                    },
                }
                config["description"] = (
                    "Written by Jarvis (AI) from what live control kept deciding"
                    if from_live
                    else f"Set up by Jarvis (AI) on request: {request.strip()}"
                )
                try:
                    await autos.validate(self.hass, config)
                except autos.AdvisorError as exc:
                    err = str(exc)
            if err is None:
                try:
                    exactly = describe(config, names)
                except Exception as exc:  # noqa: BLE001 - an odd shape: let the AI repair it
                    err = f"it is not written the usual way ({exc}); use plain triggers, conditions and actions"
            if err is not None:
                problems.append(f"{title}: {err}")
                if retry_ok and isinstance(item, dict):
                    failures.append((item, err))
                continue
            result = await self.hass.async_add_executor_job(
                backtest, config, ctx.events, ctx.tz, ctx.sun, ctx.entities
            )
            bt = result.as_dict()
            if not result.supported and any(w in (result.reason or "") for w in ("'device'", "'event'")):
                bt["summary"] = (
                    "New set-up: button presses and other device events have no "
                    "history to replay, so try it after accepting."
                )
            sg = A.Suggestion(
                kind=A.KIND_CREATE,
                category="ai",
                fingerprint=A.fingerprint("ai-build", request.strip(), device and device["id"], now, i),
                title=title,
                description=str(item.get("why") or "").strip(),
                confidence=0.8,
                evidence={
                    "source": "ai",
                    "ai_kind": "create",
                    "asked": None if from_live else request.strip(),
                    "built": True,
                    "from_live": from_live,
                    "device": device["name"] if device else None,
                    "does": str(item.get("does") or "").strip() or None,
                    "exactly": exactly,
                    "backtest": bt,
                },
                automation=config,
                options=["accept"],
            )
            rec = {
                "id": sg.fingerprint,
                "status": STATUS_PENDING,
                "created": now,
                "last_seen": now,
                "suggestion": sg.as_dict(),
                "asked": True,
            }
            self.data["suggestions"][sg.fingerprint] = rec
            made.append(rec)
        return failures

    async def async_automation_list(self) -> list[dict]:
        """Every automation, for the panel's "ask the AI about an automation" picker."""
        autos_ = await self.source.async_automations()
        return sorted(
            (
                {
                    "entity_id": a.entity_id,
                    "alias": a.alias,
                    "editable": a.editable,
                    "enabled": a.enabled,
                }
                for a in autos_
            ),
            key=lambda x: x["alias"].lower(),
        )

    async def async_fix(self, automation_entity_id: str, problem: str) -> dict:
        """'This automation does not work: <problem>' -> a verified fix suggestion (pending), which
        the person applies like any other. Uses the automation's traces, its replay and the recent
        activity of its devices as evidence."""
        from .llm import (
            _body,
            async_build,
            async_buttons_fix,
            async_fix_automation,
            device_of,
            verify,
        )

        provider_cfg = self._provider_config()
        if not self._is_ai_configured(provider_cfg):
            raise autos.AdvisorError("Connect an AI first (AI models tab).")
        if not problem or not problem.strip():
            raise autos.AdvisorError("Describe what is wrong first.")
        if self.running or self._run_lock.locked():
            raise autos.AdvisorError("An analysis is running; try again when it finishes.")
        now = time.time()
        ctx = await self._context(now, blank=False)  # a fix always looks at the real automations
        auto = next((a for a in ctx.automations if a.entity_id == automation_entity_id), None)
        if auto is None:
            raise autos.AdvisorError(f"{automation_entity_id} does not exist (any more).")
        catalog = await self.source.async_catalog()
        names = self._entity_names(ctx, catalog)
        traces = await self.source.async_traces(auto)
        device_id = device_of(auto.config)
        device = next((d for d in catalog["devices"] if d["id"] == device_id), None)
        device_triggers = await self.source.async_device_triggers(device_id) if device else []
        mask = self._mask(ctx)
        async with self._run_lock, self._live_session(now, kind="fix"):
            if device and device_triggers:
                request = (
                    f"This {device['name']} is currently set up like this: "
                    f'{describe(auto.config, names)} The person now says: "{problem.strip()}". '
                    "Map the buttons again: keep everything that works and change what they ask."
                )
                answer = await async_build(
                    self.hass,
                    provider_cfg.ai_task_entity,
                    request,
                    catalog,
                    device,
                    device_triggers,
                    self._progress,
                    provider_config=provider_cfg,
                    mask=mask,
                )
                item = answer["items"][0]
                if item.get("_error"):
                    repaired = await async_buttons_fix(
                        self.hass,
                        provider_cfg.ai_task_entity,
                        answer["_prompt"],
                        item["_error"],
                        device_triggers,
                        self._progress,
                        provider_config=provider_cfg,
                        mask=mask,
                    )
                    item = repaired["items"][0]
                if item.get("_error") or not item.get("automation"):
                    raise autos.AdvisorError(
                        f"The AI's button mapping did not work: {item.get('_error')}"
                    )
                item["why"] = (
                    f"Re-mapped the buttons as you asked. {answer.get('notes') or ''}"
                ).strip()
            else:
                item = await async_fix_automation(
                    self.hass,
                    provider_cfg.ai_task_entity,
                    auto,
                    problem.strip(),
                    ctx,
                    traces,
                    names,
                    self._progress,
                    provider_config=provider_cfg,
                    mask=mask,
                )
            self._progress(step="Checking the fix: validator and replay on your history")
            config = {k: v for k, v in item["automation"].items() if k != "id"}
            config.setdefault("alias", auto.alias)
            config.setdefault("mode", "single")
            if _body(config) == _body(auto.config or {}):
                raise autos.AdvisorError(
                    "The AI did not change anything: it found no cause for this in the "
                    f"automation's runs and your history. Its explanation: {item.get('why') or '-'} "
                    'Try describing when it happens and what you expected, e.g. "around 7 pm, '
                    'while I\'m at the stove, the light goes off after 5 minutes".'
                )
            result, error = await verify(
                self.hass, config, self.source.entity_ids() | {"sun.sun"}, ctx, catalog
            )
            if error:
                raise autos.AdvisorError(f"The AI's fix did not pass the checks: {error}")
        before = item.get("_before")
        title = str(item.get("title") or f'Fix "{auto.alias}"')[:80]
        evidence = {
            "source": "ai",
            "ai_kind": "modify",
            "asked": problem.strip(),
            "backtest": result.as_dict(),
            "backtest_before": before.as_dict() if before else None,
            "config_hash": A.config_hash(auto.config),
            "exactly": describe(config, names),
            "traces_used": len(traces),
        }
        if item.get("does"):
            evidence["does"] = str(item["does"]).strip()
        if auto.editable and auto.config_id:
            sg = A.Suggestion(
                kind=A.KIND_REVIEW,
                category="ai",
                fingerprint=A.fingerprint("ai-fix", auto.entity_id, problem.strip(), now),
                title=title,
                description=str(item.get("why") or "").strip(),
                confidence=0.8,
                evidence=evidence,
                automation={"id": auto.config_id, **config},
                target_automation=auto.entity_id,
                options=["modify"],
            )
        else:  # YAML automation: offer the fixed version as a new one
            config["alias"] = f"{auto.alias} (fixed)"
            sg = A.Suggestion(
                kind=A.KIND_CREATE,
                category="ai",
                fingerprint=A.fingerprint("ai-fix", auto.entity_id, problem.strip(), now),
                title=title,
                description=(
                    str(item.get("why") or "").strip()
                    + f' "{auto.alias}" is defined in YAML, so this is added as a new automation; '
                    "turn the old one off afterwards."
                ),
                confidence=0.8,
                evidence=evidence,
                automation=config,
                options=["accept"],
            )
        rec = {
            "id": sg.fingerprint,
            "status": STATUS_PENDING,
            "created": now,
            "last_seen": now,
            "suggestion": sg.as_dict(),
            "asked": True,
        }
        self.data["suggestions"][sg.fingerprint] = rec
        await self.store.async_save(self.data)
        self._notify_listeners()
        return rec

    async def async_feedback(
        self,
        suggestion_id: str,
        rating: str,
        reason: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Record explicit user feedback on a suggestion and update learning state."""
        rec = self.data["suggestions"].get(suggestion_id)
        if rec is None:
            raise autos.AdvisorError("Unknown suggestion (it may have expired).")
        if rating not in ("positive", "negative"):
            raise autos.AdvisorError("Feedback rating must be 'positive' or 'negative'.")
        if reason is not None and reason not in FEEDBACK_REASONS:
            raise autos.AdvisorError(f"Unknown feedback reason: {reason}")
        entry = learning.record_feedback(
            self._learning_state(),
            rec,
            rating=rating,
            reason=reason,
            note=note,
            action_context="explicit",
        )
        rec["feedback"] = {
            "rating": entry["rating"],
            "reason": entry["reason"],
            "note": entry["note"],
            "at": entry["at"],
        }
        await self.store.async_save(self.data)
        self._notify_listeners()
        return {"record": rec, "learning_summary": self._learning_summary()}

    async def async_decide(self, suggestion_id: str, action: str) -> dict:
        rec = self.data["suggestions"].get(suggestion_id)
        if rec is None:
            raise autos.AdvisorError("Unknown suggestion (it may have expired).")
        sg = rec["suggestion"]
        now = time.time()

        if action == ACTION_ROLLBACK:
            rec = await self._rollback(rec, now)
        elif action == ACTION_DISMISS:
            rec.update(status=STATUS_DISMISSED, dismissed_at=now, decided_at=now)
            learning.record_feedback(
                self._learning_state(),
                rec,
                rating="dismiss",
                action_context="dismiss",
                now=now,
            )
        elif action == ACTION_RESTORE:
            if rec["status"] != STATUS_DISMISSED:
                raise autos.AdvisorError("Only dismissed suggestions can be restored.")
            rec.update(status=STATUS_PENDING, dismissed_at=None, decided_at=None)
            suppressed = self._learning_state().get("suppressed")
            if isinstance(suppressed, dict):
                suppressed.pop(learning.intent_key_for_suggestion(sg), None)
        else:
            if rec["status"] == STATUS_ACCEPTED:
                raise autos.AdvisorError("This suggestion was already applied.")
            if action not in sg["options"]:
                raise autos.AdvisorError(f"'{action}' is not possible for this suggestion.")
            result = await self._apply(sg, action, rec)
            rec.update(
                status=STATUS_ACCEPTED,
                decided_at=now,
                action=action,
                result=result,
                dismissed_at=None,
            )
            rec = self._merge_applied(rec)
        await self.store.async_save(self.data)
        self._notify_listeners()
        if not self.pending():
            persistent_notification.async_dismiss(self.hass, NOTIFICATION_ID)
        return rec

    async def _rollback(self, rec: dict, now: float) -> dict:
        if rec.get("status") != STATUS_ACCEPTED:
            raise autos.AdvisorError("Only applied suggestions can be rolled back.")
        result = rec.get("result") or {}
        if result.get("manual"):
            raise autos.AdvisorError(
                "Read-only connection: nothing was changed on the remote Home Assistant to roll back."
            )
        src = self.source
        if not src.can_write:
            raise autos.AdvisorError(
                f"Read-only connection: nothing can be rolled back on {src.label}."
            )
        sg = rec["suggestion"]
        orig_action = rec.get("action")
        new_result = dict(result)

        if orig_action == ACTION_ACCEPT:
            entity_id = result.get("entity_id")
            if not entity_id:
                raise autos.AdvisorError("Cannot roll back: created entity_id is unknown.")
            auto = next((a for a in await src.async_automations() if a.entity_id == entity_id), None)
            if auto is None:
                raise autos.AdvisorError(f"{entity_id} no longer exists.")
            if auto.editable and auto.config_id:
                await src.async_delete(auto.config_id)
            elif auto.enabled:
                await src.async_disable(auto.entity_id)
            else:
                raise autos.AdvisorError(
                    f"{auto.entity_id} is not editable and is already disabled."
                )
        elif orig_action == ACTION_MODIFY:
            prev = rec.get("previous_config")
            if not isinstance(prev, dict):
                raise autos.AdvisorError("No previous configuration was saved to restore.")
            target = result.get("entity_id") or sg.get("target_automation")
            auto = next((a for a in await src.async_automations() if a.entity_id == target), None)
            if auto is None:
                raise autos.AdvisorError(f"{target} no longer exists.")
            config_id = auto.config_id or str(prev.get("id") or "")
            if not config_id:
                raise autos.AdvisorError("Only automations made in the UI can be restored here.")
            await src.async_update(config_id, prev)
        elif orig_action == ACTION_DELETE:
            prev = rec.get("previous_config")
            if not isinstance(prev, dict):
                raise autos.AdvisorError("No previous configuration was saved to restore.")
            restored_cfg = {k: v for k, v in prev.items() if k != "id"}
            new_result["restored_entity_id"] = await src.async_create(restored_cfg)
        elif orig_action == ACTION_DISABLE:
            target = result.get("entity_id") or sg.get("target_automation")
            if not target:
                raise autos.AdvisorError("Cannot roll back: target automation is unknown.")
            await src.async_enable(target)
        else:
            raise autos.AdvisorError(f"Cannot roll back action '{orig_action}'.")

        learning.record_feedback(
            self._learning_state(),
            rec,
            rating="rollback",
            action_context="rollback",
            now=now,
        )
        new_result["rolled_back"] = True
        rec.update(
            status=STATUS_DISMISSED,
            dismissed_at=now,
            rolled_back_at=now,
            result=new_result,
        )
        return rec

    def _merge_applied(self, rec: dict) -> dict:
        """One Applied card per automation: when a change was applied to an automation that
        already has an Applied card (it was created or fixed here before), update that card
        instead of adding another, and keep the earlier versions in its history."""
        entity_id = (rec.get("result") or {}).get("entity_id")
        if not entity_id or (rec.get("result") or {}).get("manual"):
            return rec
        older = [
            r
            for r in self.data["suggestions"].values()
            if r is not rec
            and r["status"] == STATUS_ACCEPTED
            and (r.get("result") or {}).get("entity_id") == entity_id
            and not (r.get("result") or {}).get("manual")
        ]
        if not older:
            return rec
        keep = min(older, key=lambda r: r.get("created", 0))
        for other in older:  # earlier merges may have left more than one; fold them all
            if other is not keep:
                keep.setdefault("history", []).extend(other.get("history", []))
                self.data["suggestions"].pop(other["id"], None)
        hist_entry: dict[str, Any] = {
            "at": rec.get("decided_at"),
            "action": rec.get("action"),
            "asked": rec["suggestion"].get("evidence", {}).get("asked"),
            "previous": keep["suggestion"],
        }
        if "previous_config" in rec:
            hist_entry["previous_config"] = rec["previous_config"]
        keep.setdefault("history", []).append(hist_entry)
        if (rec.get("result") or {}).get("deleted"):
            keep["result"] = rec["result"]
        else:
            keep["result"] = {**(keep.get("result") or {}), **rec["result"]}
        if "previous_config" in rec:
            keep["previous_config"] = rec["previous_config"]
        elif rec.get("action") == ACTION_ACCEPT:
            keep.pop("previous_config", None)
        keep["suggestion"] = rec["suggestion"]
        keep["decided_at"] = rec.get("decided_at")
        keep["action"] = rec.get("action")
        self.data["suggestions"].pop(rec["id"], None)
        return keep

    async def _apply(self, sg: dict, action: str, rec: dict) -> dict:
        src = self.source
        if action in (ACTION_ACCEPT, ACTION_MODIFY):  # a card can be older than today's safety rules
            from .llm import check_build

            if why := check_build(sg["automation"], await src.async_catalog()):
                raise autos.AdvisorError(f"This automation cannot be applied: {why}.")
        if not src.can_write:
            return self._manual_result(sg, action)
        if action == ACTION_ACCEPT:
            return {"entity_id": await src.async_create(sg["automation"])}
        target = sg["target_automation"]
        auto = next((a for a in await src.async_automations() if a.entity_id == target), None)
        if auto is None:
            raise autos.AdvisorError(f"{target} no longer exists.")
        if action == ACTION_DISABLE:
            await src.async_disable(target)
            return {"entity_id": target, "disabled": True}
        if not (auto.editable and auto.config_id):
            raise autos.AdvisorError("Only automations made in the UI can be changed here.")
        base = sg.get("evidence", {}).get("config_hash")
        if base and base != A.config_hash(auto.config):
            raise autos.AdvisorError(
                "This automation was edited after the suggestion was made. Run the analysis "
                "again for an up-to-date suggestion."
            )
        if action == ACTION_MODIFY:
            rec["previous_config"] = await src.async_update(auto.config_id, sg["automation"])
            return {"entity_id": target, "modified": True}
        if action == ACTION_DELETE:
            rec["previous_config"] = await src.async_delete(auto.config_id)
            return {"entity_id": target, "deleted": True}
        raise autos.AdvisorError(f"Unknown action {action}")

    def _manual_result(self, sg: dict, action: str) -> dict:
        """Read-only connection: hand the change to the user instead of making it."""
        where = self.source.label
        target = sg.get("target_automation")
        if action in (ACTION_ACCEPT, ACTION_MODIFY):
            how = (
                "Settings → Automations & scenes → Create automation → ⋮ → Edit in YAML, "
                "paste, Save."
                if action == ACTION_ACCEPT
                else f"Settings → Automations & scenes → open {target} → ⋮ → Edit in YAML, "
                "replace with this, Save."
            )
            return {
                "manual": True,
                "yaml": dump(sg["automation"]),
                "instructions": f"Nothing was changed on {where}. To use it: {how}",
            }
        verb = "Delete" if action == ACTION_DELETE else "Turn off"
        return {
            "manual": True,
            "instructions": f"Nothing was changed on {where}. {verb} {target} in "
            "Settings → Automations & scenes.",
        }

    # ---------------------------------------------------------------- notifications

    @callback
    def _notify_listeners(self) -> None:
        async_dispatcher_send(self.hass, SIGNAL_UPDATED)

    @callback
    def _notify_new(self, new_ids: list[str]) -> None:
        pending = self.pending()
        titles = [self.data["suggestions"][i]["suggestion"]["title"] for i in new_ids][:5]
        lines = "\n".join(f"- {escape_markdown(t)}" for t in titles)
        more = f"\n- … and {len(new_ids) - 5} more" if len(new_ids) > 5 else ""
        persistent_notification.async_create(
            self.hass,
            f"{len(new_ids)} new idea(s) from your daily activity:\n{lines}{more}\n\n"
            f"[Review {len(pending)} suggestion(s)](/{PANEL_URL})",
            title=TITLE,
            notification_id=NOTIFICATION_ID,
        )

"""Home Assistant wiring for real-time AI control.

Two deciders, chosen in the panel (``data["brain"]``):
- "gemini": brain.py asks the Gemini Decisions API what to do when something happens in a room.
- "local": the decision graph below (rules, learned posterior, optional Kev server).
Both act through the same Engine, so the safety guards are identical.

Hot path of the local decider: state_changed (@callback) -> Observation -> Engine.on_observation -> HassActuator.
Everything else here (catalog, bootstrap, training, the LLM) is slow path and only ever swaps
in a new DecisionGraph.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timedelta
from functools import partial
import logging
import time
from typing import TYPE_CHECKING, Any

from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event as HAEvent, HomeAssistant, State, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.storage import Store

from ..const import (
    CONF_AI_API_KEY,
    CONF_EXCLUDED,
    CONF_MODE,
    CONF_OVERRIDE_WINDOW,
    CONF_PRIVACY_MODE,
    CONF_RT_DEFER_AUTOMATIONS,
    CONF_RT_VACANCY_MIN,
    DOMAIN,
    MODE_REMOTE,
    PRIVACY_ANONYMIZED,
    PROVIDER_GOOGLE,
    SIGNAL_REALTIME,
)
from .contract import (
    HOME_MODES,
    INTENT_ENTITY,
    DecisionGraph,
    DecisionOutcome,
    EngineSettings,
    Observation,
)
from .engine import EXTERNAL_SOURCE, external_root, is_external

if TYPE_CHECKING:
    from ..manager import AdvisorManager

_LOGGER = logging.getLogger(__name__)

STORE_KEY = f"{DOMAIN}.realtime"
TICK_S = 30
TRAIN_EVERY_S = 24 * 3600
REGISTRY_DEBOUNCE_S = 10
REGISTRY_EVENTS = ("entity_registry_updated", "device_registry_updated", "area_registry_updated")
AUTOMATION_EVENTS = ("automation_reloaded",)
HISTORY_SIZE = 5  # graph snapshots kept for one-click rollback
POSTERIOR_EVERY_S = 15 * 60  # fold new outcomes into the live posterior models
STATE_SAVE_DELAY_S = 60  # engine state (holds, breakers, vacancy scales) is saved debounced
ROOM_MODES = ("auto", "shadow", "paused")
DEFAULT_SOFT_OFF_S = 20.0
DEFAULT_INTENT_MIN = 60.0
# Bootstrapped domains real-time control acts on by default. The others (covers, fans, climate,
# media) are decided and logged in shadow until they are switched on. Switches and helpers only
# ever come from rules people teach, so they are always live.
DEFAULT_LIVE_DOMAINS = ("light",)
CONTROLLED_DOMAINS = ("light", "cover", "fan", "climate", "media_player")
KEV_OFFLINE_NOTIFY_S = 300.0  # tell the user once Kev has been unreachable this long
KEV_NOTIFICATION_ID = "automation_advisor_kev_offline"
SCOREBOARD_WINDOW_S = 14 * 86400
# With Gemini deciding, everything it decides about is carried out, except smart plugs: what is
# plugged into them is unknown, so they are logged only until they are switched on in the panel.
GEMINI_DOMAINS = (*CONTROLLED_DOMAINS, "switch")
GEMINI_LIVE_DOMAINS = CONTROLLED_DOMAINS
BRAIN_LOCAL, BRAIN_GEMINI = "local", "gemini"
MAX_NOTES = 4000


def observation(state: State | None, entity_id: str, ts: float, ctx=None,
                old: State | None = None) -> Observation:
    return Observation(
        entity_id=entity_id,
        state=state.state if state is not None else None,
        attributes=dict(state.attributes) if state is not None else {},
        ts=ts,
        context_id=ctx.id if ctx is not None else None,
        parent_id=ctx.parent_id if ctx is not None else None,
        user_id=ctx.user_id if ctx is not None else None,
        old_state=old.state if old is not None else None,
    )


class RealtimeController:
    def __init__(self, hass: HomeAssistant, manager: AdvisorManager) -> None:
        self.hass = hass
        self.manager = manager
        self.options = manager.options
        self.store: Store[dict[str, Any]] = Store(hass, 1, STORE_KEY)
        self.data: dict[str, Any] = {"enabled": False, "shadow": False, "graph": None,
                                     "proposal": None, "last_train": None, "train_report": None,
                                     "history": [], "room_modes": {}, "home_mode": "auto",
                                     "intents": {}, "takeovers": [], "stages": {}, "kev": None,
                                     "engine_state": None, "posterior_ts": None,
                                     "soft_off_s": DEFAULT_SOFT_OFF_S,
                                     "live_domains": list(DEFAULT_LIVE_DOMAINS),
                                     "brain": BRAIN_LOCAL, "gemini": {}, "handoffs": {}}
        self.supported = manager.entry.data.get(CONF_MODE) != MODE_REMOTE
        self.context = None
        self.engine = None
        self.notes: list[str] = []
        self.catalog: dict = {}
        self.busy: str | None = None
        self._unsubs: list = []
        self._stopped = False
        self._registry_timer = None
        self._soft_timer = None
        self._state_timer = None
        self._settings_timer = None
        self.cache = None  # realtime.cache.SpeculativeCache when a System-1 server is configured
        self.kev = None  # realtime.providers.kev.KevProvider
        self._refreshing = False
        self._outcome_listeners: list = []
        self._archive_stats: dict[str, Any] = {}
        self._scoreboard: dict[str, Any] | None = None
        self.kev_online: bool = False
        self._kev_offline_since: float | None = None
        self._kev_notified = False
        self.brain = None  # realtime.brain.GeminiBrain while Gemini decides

    # ------------------------------------------------------------------- lifecycle

    async def async_start(self) -> None:
        self.data.update(await self.store.async_load() or {})
        if not self.supported:
            return
        # Other integrations' entities may not exist yet during boot: build the catalog, the
        # context and the graph once Home Assistant has started (immediately if it already has).
        from homeassistant.helpers.start import async_at_started

        self._unsubs.append(async_at_started(self.hass, self._async_started))

    async def _async_started(self, _hass: HomeAssistant | None = None) -> None:
        from .actuator import HassActuator
        from .context import LiveContext
        from .engine import Engine

        await self._refresh_catalog()
        weather = sorted(self.hass.states.async_entity_ids("weather"))
        self.context = LiveContext(self.manager.source.tz, *self._registry_maps(),
                                   weather_entity=weather[0] if weather else None)
        self.context.seed(observation(st, st.entity_id, st.last_changed.timestamp())
                          for st in self.hass.states.async_all())
        # The collector learns which contexts are ours before each call is scheduled, so our
        # effects are recorded as "other" and never learned as someone's habit.
        actuator = HassActuator(self.hass, on_context=self.manager.collector.mark_own)
        self.engine = Engine(self.context, actuator, await self._settings(), on_outcome=self._on_outcome)
        self.engine.restore_state(self.data.get("engine_state"))
        now = time.time()
        for key, until in (self.data.get("intents") or {}).items():
            if isinstance(until, (int, float)) and until > now:
                self.context.set_intent(key, float(until))
        await self._load_initial_graph()
        await self._setup_kev()
        await self._setup_brain()
        if self._stopped:  # unloaded while starting: nothing would ever remove these listeners
            return
        self.hass.async_create_background_task(self._safe_scoreboard(), "automation_advisor_scoreboard")

        bus = self.hass.bus
        self._unsubs.append(bus.async_listen(EVENT_STATE_CHANGED, self._on_state))
        for ev in REGISTRY_EVENTS:
            self._unsubs.append(bus.async_listen(ev, self._on_registry))
        for ev in AUTOMATION_EVENTS:
            self._unsubs.append(bus.async_listen(ev, self._on_automations))
        self._unsubs.append(async_track_time_interval(self.hass, self._tick, timedelta(seconds=TICK_S)))
        self._unsubs.append(async_track_time_interval(
            self.hass, self._scheduled_train, timedelta(seconds=TRAIN_EVERY_S)))
        self._unsubs.append(async_track_time_interval(
            self.hass, self._scheduled_posterior, timedelta(seconds=POSTERIOR_EVERY_S)))

    async def async_stop(self) -> None:
        self._stopped = True
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        for name in ("_registry_timer", "_soft_timer", "_state_timer", "_settings_timer"):
            if timer := getattr(self, name):
                timer()
                setattr(self, name, None)
        if self.brain is not None:
            await self.brain.async_stop()
        if self.engine is not None:
            self.data["engine_state"] = self.engine.export_state()
            await self.store.async_save(self.data)

    # ------------------------------------------------------------------- hot path

    @callback
    def _on_state(self, event: HAEvent) -> None:
        new: State | None = event.data.get("new_state")
        eid = event.data["entity_id"]
        if eid.startswith("automation."):
            old_st: State | None = event.data.get("old_state")
            if (old_st.state if old_st else None) != (new.state if new else None):
                # an automation switched on/off in the UI: which lights are blocked changes
                self._schedule_settings_refresh()
        obs = observation(new, event.data["entity_id"], event.time_fired_timestamp, event.context,
                          event.data.get("old_state"))
        try:
            records = self.engine.on_observation(obs)
        except Exception:  # never break the event bus
            _LOGGER.exception("Real-time AI control failed on %s", obs.entity_id)
            return
        if records:
            self._after_records(records)
        if self.brain is not None:
            try:
                self.brain.on_records(records)
                self.brain.on_state(obs)
            except Exception:  # never break the event bus
                _LOGGER.exception("Gemini live control failed on %s", obs.entity_id)

    @callback
    def _tick(self, *_: Any) -> None:
        try:
            records = self.engine.on_tick(time.time())
        except Exception:
            _LOGGER.exception("Real-time AI control tick failed")
            return
        if records:
            self._after_records(records)
        if self.brain is not None:
            try:
                self.brain.on_records(records)
                self.brain.tick(time.time())
            except Exception:
                _LOGGER.exception("Gemini live control tick failed")
            return
        self._maybe_refresh_cache()
        if self.kev is not None and not self.kev.available:
            self._kev_seen(False)

    @callback
    def _after_records(self, records: list) -> None:
        async_dispatcher_send(self.hass, SIGNAL_REALTIME)
        self._schedule_soft_tick()
        self._schedule_state_save()
        if self.cache is not None:
            for rec in records:
                if rec.status == "acted" and "from cache" in (rec.reason or "") and rec.actions:
                    self.hass.async_create_task(self._reconfirm(rec.root, rec.actions[0]))

    @callback
    def _schedule_soft_tick(self) -> None:
        """Soft turn-offs finish between 30 s ticks: wake exactly when the next one is due."""
        due = self.engine.next_due() if self.engine is not None else None
        if self._soft_timer:
            self._soft_timer()
            self._soft_timer = None
        if due is not None:
            self._soft_timer = async_call_later(self.hass, max(0.0, due - time.time()) + 0.05,
                                                self._soft_tick)

    @callback
    def _soft_tick(self, *_: Any) -> None:
        self._soft_timer = None
        self._tick()

    @callback
    def _schedule_state_save(self) -> None:
        if self._state_timer is None:
            self._state_timer = async_call_later(self.hass, STATE_SAVE_DELAY_S, self._save_state)

    async def _save_state(self, *_: Any) -> None:
        self._state_timer = None
        if self.engine is not None:
            self.data["engine_state"] = self.engine.export_state()
            await self.store.async_save(self.data)

    @callback
    def _on_outcome(self, outcome: DecisionOutcome) -> None:
        """Engine feedback: persisted (archive), and handed to live listeners (learners, UI)."""
        if outcome.source == EXTERNAL_SOURCE:
            # Gemini's decisions have their own history; they must not train the local model.
            if self.brain is not None:
                self.brain.on_outcome(outcome)
            return
        self.manager.collector.record_outcome(outcome)
        for listener in list(self._outcome_listeners):
            try:
                listener(outcome)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Outcome listener failed")

    # ------------------------------------------------------------------- settings / graph

    async def _settings(self) -> EngineSettings:
        blocked: set[str] = set()
        if self.options.get(CONF_RT_DEFER_AUTOMATIONS, True):
            try:
                for auto in await self.manager.source.async_automations():
                    if auto.enabled:
                        blocked |= set(auto.action_entities)
            except Exception as err:  # automations unreadable: block nothing, say why
                _LOGGER.warning("Could not read automations for real-time control: %s", err)
        # A taken-over automation is turned off, so it no longer blocks its targets; a target that
        # another enabled automation still drives stays blocked.
        ents = self.catalog.get("entities", {})
        return EngineSettings(
            enabled=bool(self.data.get("enabled")),
            shadow=bool(self.data.get("shadow")),
            override_window_s=float(self.options.get(CONF_OVERRIDE_WINDOW, 90)),
            excluded=frozenset(self.options.get(CONF_EXCLUDED) or ()),
            blocked=frozenset(blocked),
            soft_off_s=float(self.data.get("soft_off_s", DEFAULT_SOFT_OFF_S) or 0.0),
            room_modes=dict(self.data.get("room_modes") or {}),
            target_areas={eid: e["area_id"] for eid, e in ents.items() if e.get("area_id")},
            shadow_domains=frozenset(self._controlled_domains()) - set(self._live_domains()),
            temp_unit=self._temp_unit(),
        )

    def _live_domains(self) -> list[str]:
        if self._gemini_decides():
            live, default = self.data.get("gemini_live_domains"), GEMINI_LIVE_DOMAINS
        else:
            live, default = self.data.get("live_domains"), DEFAULT_LIVE_DOMAINS
        return list(default) if live is None else [d for d in live if d in self._controlled_domains()]

    def _controlled_domains(self) -> tuple[str, ...]:
        return GEMINI_DOMAINS if self._gemini_decides() else CONTROLLED_DOMAINS

    def _gemini_decides(self) -> bool:
        return self.data.get("brain") == BRAIN_GEMINI and bool(self._gemini_key())

    def _temp_unit(self) -> str:
        try:
            return str(self.hass.config.units.temperature_unit)
        except Exception:  # noqa: BLE001
            return "°C"

    async def async_set_live_domains(self, domains: list[str]) -> None:
        """Domains real-time control may act on; the others are decided in shadow only."""
        bad = [d for d in domains if d not in self._controlled_domains()]
        if bad:
            raise ValueError(f"Unknown domain(s): {', '.join(bad)}")
        key = "gemini_live_domains" if self._gemini_decides() else "live_domains"
        self.data[key] = sorted(set(domains))
        await self.store.async_save(self.data)
        await self._apply_settings()
        async_dispatcher_send(self.hass, SIGNAL_REALTIME)

    async def _apply_settings(self) -> None:
        if self.engine is not None:
            was_enabled = self.engine.settings.enabled
            self.engine.set_settings(await self._settings())
            if self.brain is not None:
                if was_enabled and not self.engine.settings.enabled:
                    self.brain.pause()
                self.brain.refresh()

    async def _refresh_catalog(self) -> None:
        self.catalog = await self.manager.source.async_catalog()

    def _registry_maps(self) -> tuple[dict[str, str], dict[str, str | None]]:
        ents = self.catalog.get("entities", {})
        areas = {eid: e["area_id"] for eid, e in ents.items() if e.get("area_id")}
        classes = {eid: e.get("device_class") for eid, e in ents.items()}
        return areas, classes

    def _bootstrap(self) -> DecisionGraph:
        from .bootstrap import build_default_graph

        graph, self.notes = build_default_graph(
            self.catalog, excluded=set(self.options.get(CONF_EXCLUDED) or ()),
            vacancy_off_min=float(self.options.get(CONF_RT_VACANCY_MIN, 10)),
            temp_unit=self._temp_unit())
        return self._with_posterior(graph)

    def _with_posterior(self, graph: DecisionGraph) -> DecisionGraph:
        """Rules become the prior of a live posterior model: the learned part decides from day 1."""
        from .training import wrap_with_posterior

        # Only plain prior roots: an existing posterior keeps its counts, and a trained model
        # (logistic / blend) is not thrown away for its prior part.
        prior_roots = [r for r in graph.roots if r in graph.decisions
                       and isinstance(graph.decisions[r].model, dict)
                       and graph.decisions[r].model.get("type") == "prior"]
        if not prior_roots:
            return graph
        try:
            part = DecisionGraph(decisions=graph.decisions, roots=prior_roots, max_depth=graph.max_depth,
                                 version=graph.version, source=graph.source)
            wrapped = wrap_with_posterior(part, self.catalog)
            return DecisionGraph(decisions=wrapped.decisions, roots=list(graph.roots),
                                 max_depth=graph.max_depth, version=graph.version, source=graph.source)
        except Exception:  # noqa: BLE001 - fall back to the plain prior graph
            _LOGGER.exception("Could not wrap the real-time graph with posterior models")
            return graph

    async def _load_initial_graph(self) -> None:
        from .rdm import graph_from_dict, validate_graph

        graph = None
        if stored := self.data.get("graph"):
            try:
                graph = graph_from_dict(stored)
                # Structure only: an entity that is missing right now (offline integration) is not
                # a reason to throw away trained or AI-made decisions.
                if problems := validate_graph(graph):
                    _LOGGER.warning("Stored real-time graph is no longer valid (%s); rebuilding",
                                    "; ".join(problems[:3]))
                    graph = None
            except ValueError as err:
                _LOGGER.warning("Stored real-time graph unreadable (%s); rebuilding", err)
        if graph is None:
            graph = self._bootstrap()
        else:
            graph = self._with_new_defaults(graph)
        self.engine.load(graph)
        from .rdm import graph_to_dict

        self.data["graph"] = graph_to_dict(graph)  # the base of the first rollback snapshot

    def _with_new_defaults(self, graph: DecisionGraph) -> DecisionGraph:
        """Add default decisions for lights that appeared since the graph was made; keep the rest."""
        from .rdm import merge_graphs

        boot = self._bootstrap()
        new = {d: dec for d, dec in boot.decisions.items() if d not in graph.decisions}
        if not new:
            return graph
        overlay = DecisionGraph(decisions=new, roots=[r for r in boot.roots if r in new],
                                max_depth=graph.max_depth, source=graph.source)
        return merge_graphs(graph, overlay, source=graph.source)

    async def _save_graph(self, graph: DecisionGraph, *, snapshot: bool = True) -> None:
        from .rdm import graph_to_dict

        previous = self.data.get("graph")
        self.engine.load(graph)
        if snapshot and previous:
            history = [h for h in self.data.get("history") or [] if isinstance(h, dict)]
            history.append({"version": previous.get("version"), "source": previous.get("source"),
                            "ts": time.time(), "roots": len(previous.get("roots") or []),
                            "graph": previous})
            self.data["history"] = history[-HISTORY_SIZE:]
        self.data["graph"] = graph_to_dict(graph)
        await self.store.async_save(self.data)
        if self.cache is not None:
            self.cache.set_graph(graph, self.catalog)
        async_dispatcher_send(self.hass, SIGNAL_REALTIME)

    @callback
    def _on_registry(self, _event: HAEvent) -> None:
        if self._registry_timer:
            self._registry_timer()
        self._registry_timer = async_call_later(self.hass, REGISTRY_DEBOUNCE_S, self._registry_changed)

    async def _registry_changed(self, *_: Any) -> None:
        self._registry_timer = None
        await self._refresh_catalog()
        self.context.set_registry(*self._registry_maps())
        if self.brain is not None:
            self.brain.refresh()
        graph = self._with_new_defaults(self.engine.graph)
        if graph is not self.engine.graph:
            await self._save_graph(graph)
        else:
            self.engine.reindex()

    async def _on_automations(self, _event: HAEvent) -> None:
        await self._apply_settings()

    @callback
    def _schedule_settings_refresh(self) -> None:
        if self._settings_timer:
            self._settings_timer()
        self._settings_timer = async_call_later(self.hass, 2.0, self._settings_refresh)

    async def _settings_refresh(self, *_: Any) -> None:
        self._settings_timer = None
        await self._apply_settings()
        async_dispatcher_send(self.hass, SIGNAL_REALTIME)

    # ------------------------------------------------------------------- user controls

    async def async_set(self, *, enabled: bool | None = None, shadow: bool | None = None) -> None:
        if enabled is not None:
            self.data["enabled"] = enabled
        if shadow is not None:
            self.data["shadow"] = shadow
        await self.store.async_save(self.data)
        await self._apply_settings()
        async_dispatcher_send(self.hass, SIGNAL_REALTIME)

    async def async_reset(self) -> None:
        """Back to the catalog-derived defaults (drops trained and LLM decisions)."""
        if self.engine is None:
            raise ValueError("Real-time control is still starting")
        await self._refresh_catalog()
        await self._save_graph(self._bootstrap())

    def clear_hold(self, entity_id: str) -> None:
        if self.engine is not None:
            self.engine.clear_hold(entity_id)
        async_dispatcher_send(self.hass, SIGNAL_REALTIME)

    # ------------------------------------------------------------------- slow path: LLM

    def _feedback(self) -> dict:
        fb: dict[str, dict[str, int]] = {}
        for rec in self.engine.records:
            if rec.target:
                key = rec.status.split(":", 1)[-1] if rec.status.startswith("skipped") else rec.status
                fb.setdefault(rec.target, {}).setdefault(key, 0)
                fb[rec.target][key] += 1
        return fb

    async def _history(self) -> tuple[list, Any, dict]:
        """(events, tz, sun table) of the look-back window, for replays (executor read)."""
        await self.manager.collector.async_flush()
        since = time.time() - int(self.options.get("lookback_days", 14)) * 86400
        events = await self.hass.async_add_executor_job(self.manager.archive.since, since)
        tz = self.manager.source.tz
        days = {datetime.fromtimestamp(e.ts, tz).date() for e in events}
        return events, tz, self.manager.source.sun_table(days)

    def _ai(self) -> tuple[str | None, dict[str, Any]]:
        """The AI the advisor is set up with (any provider), and its privacy mode."""
        cfg = self.manager._provider_config()
        if not self.manager._is_ai_configured(cfg):
            raise ValueError("Set up an AI provider in the integration's options first")
        anonymize = self.options.get(CONF_PRIVACY_MODE) == PRIVACY_ANONYMIZED
        return cfg.ai_task_entity, {"provider_config": cfg, "anonymize": anonymize}

    async def async_propose(self, request: str | None = None, use_dsl: bool = True,
                            area_id: str | None = None, on_delta=None) -> dict:
        """Ask the LLM for new/changed decisions (rule templates by default, replay-checked on
        history before anyone sees them). Held as a proposal until applied."""
        from .policy_llm import async_propose
        from .rdm import graph_to_dict

        ai, ai_kwargs = self._ai()
        if self.engine is None:
            raise ValueError("Real-time control is still starting")
        if self.busy:
            raise ValueError(f"Busy: {self.busy}")
        self.busy = "asking the AI"
        try:
            await self._refresh_catalog()
            events, tz, sun = await self._history()
            graph, problems, notes = await async_propose(
                self.hass, ai, self.catalog, self.engine.graph, self._feedback(), request,
                on_delta=on_delta, use_dsl=use_dsl, area_id=area_id, events=events, tz=tz, sun=sun,
                **ai_kwargs)
        finally:
            self.busy = None
        return await self._hold_proposal(graph, problems, notes, request)

    async def _hold_proposal(self, graph: DecisionGraph | None, problems: list[str], notes: str,
                             request: str | None) -> dict:
        from .rdm import graph_to_dict

        if graph is None:
            return {"ok": False, "problems": problems, "notes": notes}
        base = self.engine.graph
        changed = sorted(d for d in graph.decisions
                         if d not in base.decisions or graph.decisions[d] != base.decisions[d])
        overlay = DecisionGraph(decisions={d: graph.decisions[d] for d in changed},
                                roots=[r for r in graph.roots if r in changed],
                                max_depth=graph.max_depth, source="llm")
        # Only the changed decisions are kept; applying merges them onto whatever graph is live
        # then, so a training run in between is not undone.
        self.data["proposal"] = {"graph": graph_to_dict(overlay), "request": request, "notes": notes,
                                 "ts": time.time(), "changed": changed}
        await self.store.async_save(self.data)
        async_dispatcher_send(self.hass, SIGNAL_REALTIME)
        return {"ok": True, **self.data["proposal"]}

    async def async_apply_proposal(self) -> None:
        from .rdm import graph_from_dict, merge_graphs, validate_graph

        if not (prop := self.data.get("proposal")):
            raise ValueError("No proposal to apply")
        merged = self._with_posterior(
            merge_graphs(self.engine.graph, graph_from_dict(prop["graph"]), source="llm"))
        if problems := validate_graph(merged, known_entities=set(self.catalog.get("entities", {}))):
            raise ValueError("The proposal no longer fits: " + "; ".join(problems[:3]))
        self.data["proposal"] = None
        await self._save_graph(merged)

    async def async_discard_proposal(self) -> None:
        self.data["proposal"] = None
        await self.store.async_save(self.data)
        async_dispatcher_send(self.hass, SIGNAL_REALTIME)

    # ------------------------------------------------------------------- slow path: training

    async def _scheduled_train(self, *_: Any) -> None:
        if self.brain is not None:
            return  # the local model is not in use
        try:
            await self.async_train()
        except Exception as err:
            _LOGGER.warning("Real-time model training failed: %s", err)

    async def _scheduled_posterior(self, *_: Any) -> None:
        if self.brain is not None:
            return
        try:
            await self.async_update_posterior()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Real-time posterior update failed: %s", err)
        await self._safe_scoreboard()

    async def _safe_scoreboard(self) -> None:
        try:
            await self.async_scoreboard()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Real-time scoreboard failed: %s", err)

    async def async_scoreboard(self) -> dict:
        """Per root / room: how often Kev agreed with what happened, overrides, misses, and whether
        the room is ready to graduate (cache.compute_scoreboard over the recorded outcomes)."""
        from . import cache as cache_mod

        self._require_engine()
        compute = getattr(cache_mod, "compute_scoreboard", None)
        if compute is None:
            return {}
        await self.manager.collector.async_flush()
        outcomes = await self.hass.async_add_executor_job(
            self.manager.archive.outcomes_since, time.time() - SCOREBOARD_WINDOW_S)
        board = await self.hass.async_add_executor_job(partial(
            compute, outcomes, self.engine.graph, self.catalog, stages=self.data.get("stages") or {},
            kev_available=bool(self.kev is not None and self.kev.available)))
        self._scoreboard = board
        async_dispatcher_send(self.hass, SIGNAL_REALTIME)
        return board

    async def async_update_posterior(self) -> dict:
        """Fold the outcomes recorded since the last update into the live posterior models."""
        from .training import apply_outcomes_to_graph

        if self.engine is None or self.engine.graph is None:
            return {"outcomes": 0}
        await self.manager.collector.async_flush()
        since = float(self.data.get("posterior_ts") or 0.0)
        now = time.time()
        outcomes = await self.hass.async_add_executor_job(
            partial(self.manager.archive.outcomes_since, since + 1e-6))
        outcomes = [o for o in outcomes if o.ts <= now]
        try:
            self._archive_stats = await self.hass.async_add_executor_job(self.manager.archive.stats)
        except Exception:  # noqa: BLE001
            pass
        if not outcomes:
            return {"outcomes": 0}
        graph, report = await self.hass.async_add_executor_job(
            partial(apply_outcomes_to_graph, self.engine.graph, outcomes, self.catalog))
        self.data["posterior_ts"] = max(o.ts for o in outcomes)
        if graph is not None:
            await self._save_graph(graph, snapshot=False)  # learning, not a new policy: no snapshot
        else:
            await self.store.async_save(self.data)
        return {**(report or {}), "outcomes": len(outcomes)}

    async def async_train(self) -> dict:
        """Fit the discriminative models to recorded history (executor), keep only winners."""
        from .training import train_graph, train_graph_lodo

        if self.engine is None:
            raise ValueError("Real-time control is still starting")
        if self.busy:
            raise ValueError(f"Busy: {self.busy}")
        self.busy = "training"
        try:
            await self.manager.collector.async_flush()
            now = time.time()
            since = now - int(self.options.get("lookback_days", 14)) * 86400
            events = await self.hass.async_add_executor_job(self.manager.archive.since, since)
            tz = self.manager.source.tz
            days = {datetime.fromtimestamp(e.ts, tz).date() for e in events}
            sun = self.manager.source.sun_table(days)
            try:
                graph, report = await self.hass.async_add_executor_job(
                    partial(train_graph_lodo, events, self.engine.graph, self.catalog, tz, now, sun=sun))
            except Exception as err:  # noqa: BLE001 - keep the proven trainer as a fallback
                _LOGGER.warning("Leave-one-day-out training failed (%s); using the holdout trainer", err)
                graph, report = await self.hass.async_add_executor_job(
                    partial(train_graph, events, self.engine.graph, self.catalog, tz, now, sun=sun))
            graph = await self._train_brightness(graph or self.engine.graph, since, tz, report) or graph
        finally:
            self.busy = None
        self.data["last_train"] = time.time()
        self.data["train_report"] = report
        if graph is not None:
            await self._save_graph(self._with_posterior(graph))
        else:
            await self.store.async_save(self.data)
        try:
            report["posterior"] = await self.async_update_posterior()
        except Exception as err:  # noqa: BLE001
            report["posterior"] = {"error": str(err)}
        return report

    async def _train_brightness(self, graph: DecisionGraph, since: float, tz: Any,
                                report: dict) -> DecisionGraph | None:
        """Brightness regressors from the attribute history (people's own brightness choices)."""
        from .training import train_brightness_regressors

        try:
            attrs = await self.hass.async_add_executor_job(
                partial(self.manager.archive.attrs_since, since))
            if not attrs:
                return None
            result = await self.hass.async_add_executor_job(
                partial(train_brightness_regressors, attrs, graph, tz))
        except Exception as err:  # noqa: BLE001
            report["brightness"] = {"error": str(err)}
            return None
        new_graph, rep = result if isinstance(result, tuple) else (result, None)
        if rep is not None:
            report["brightness"] = rep
        return new_graph

    # ------------------------------------------------------------------- modes, intents, feedback

    def _require_engine(self) -> None:
        if self.engine is None:
            raise ValueError("Real-time control is still starting")

    async def async_set_room_mode(self, area_id: str, mode: str) -> None:
        """auto: control the room; shadow: decide and log only; paused: leave it alone."""
        if mode not in ROOM_MODES:
            raise ValueError(f"Room mode must be one of {', '.join(ROOM_MODES)}")
        modes = dict(self.data.get("room_modes") or {})
        if mode == "auto":
            modes.pop(area_id, None)
        else:
            modes[area_id] = mode
        self.data["room_modes"] = modes
        await self.store.async_save(self.data)
        await self._apply_settings()
        async_dispatcher_send(self.hass, SIGNAL_REALTIME)

    async def async_set_home_mode(self, mode: str) -> None:
        """Home mode (awake / sleep / away ...). The select entity writes its state, which reaches
        the engine as an ordinary state change (feature mode.<name>)."""
        if mode not in HOME_MODES:
            raise ValueError(f"Home mode must be one of {', '.join(HOME_MODES)}")
        self.data["home_mode"] = mode
        await self.store.async_save(self.data)
        async_dispatcher_send(self.hass, SIGNAL_REALTIME)

    async def async_set_intent(self, key: str, minutes: float = DEFAULT_INTENT_MIN) -> None:
        """A temporary intent, e.g. keep_on:living_room for 3 h, or pause:nursery until morning."""
        self._require_engine()
        key = str(key).strip()
        if not key or minutes <= 0:
            raise ValueError("An intent needs a key and a positive duration")
        until = time.time() + float(minutes) * 60.0
        self.context.set_intent(key, until)
        self.data.setdefault("intents", {})[key] = until
        await self.store.async_save(self.data)
        self._intent_changed()

    async def async_clear_intent(self, key: str) -> None:
        self._require_engine()
        self.context.clear_intent(key)
        (self.data.get("intents") or {}).pop(key, None)
        await self.store.async_save(self.data)
        self._intent_changed()

    @callback
    def _intent_changed(self) -> None:
        now = time.time()
        records = self.engine.on_observation(Observation(INTENT_ENTITY, "changed", {}, now))
        self._after_records(records or [])
        if self.brain is not None:
            self.brain.on_intents_changed()
            return
        self._maybe_refresh_cache(force=True)

    async def async_set_soft_off(self, seconds: float) -> None:
        self.data["soft_off_s"] = max(0.0, float(seconds))
        await self.store.async_save(self.data)
        await self._apply_settings()

    async def async_feedback_wrong(self, root: str, target: str, ts: float | None = None,
                                   auto_heal: bool = False) -> dict:
        """"That was wrong" on a decision: a strong negative outcome, a back-off on the target, an
        immediate posterior update, and optionally an AI-drafted fix."""
        self._require_engine()
        if is_external(root):
            if self.brain is None:
                raise ValueError("Gemini is not deciding at the moment")
            self.brain.react(target, "wrong")
            self.engine.hold(target, self.engine.settings.override_backoff_s)
            async_dispatcher_send(self.hass, SIGNAL_REALTIME)
            return {"recorded": True}
        graph = self.engine.graph
        if root not in graph.decisions:
            raise ValueError(f"Unknown decision {root}")
        rec = next((r for r in reversed(self.engine.records)
                    if r.root == root and (ts is None or abs(r.ts - ts) < 1.0)), None)
        outcome = DecisionOutcome(
            ts=time.time(), root=root, target=target, outcome="overridden",
            action=rec.actions[0].service if rec and rec.actions else None,
            choice=(rec.trace[0].output if rec and rec.trace and isinstance(rec.trace[0].output, str)
                    else None),
            weight=2.0, source="engine", metadata={"feedback": "wrong", "decision_ts": ts})
        if rec is not None:
            keys = sorted(getattr(self.engine._loaded.compiled, "inputs", lambda r: [])(root))
            outcome.features = self.context.features(keys, rec.ts) if keys else {}
        self._on_outcome(outcome)
        self.engine.hold(target, self.engine.settings.override_backoff_s)
        result: dict[str, Any] = {"recorded": True, "posterior": await self.async_update_posterior()}
        if auto_heal:
            result["proposal"] = await self.async_self_heal(target)
        async_dispatcher_send(self.hass, SIGNAL_REALTIME)
        return result

    async def async_self_heal(self, target: str) -> dict:
        """Ask the AI for a fix for a target people keep correcting (replay-checked)."""
        from .policy_llm import async_propose_self_heal

        self._require_engine()
        ai, ai_kwargs = self._ai()
        if self.busy:
            raise ValueError(f"Busy: {self.busy}")
        self.busy = "asking the AI for a fix"
        try:
            events, tz, sun = await self._history()
            overrides = await self.hass.async_add_executor_job(partial(
                self.manager.archive.outcomes_since, time.time() - 14 * 86400, target,
                ["overridden", "reon", "missed"]))
            graph, problems, notes = await async_propose_self_heal(
                self.hass, ai, self.catalog, self.engine.graph, target, overrides,
                events=events, tz=tz, sun=sun, **ai_kwargs)
        finally:
            self.busy = None
        return await self._hold_proposal(graph, problems, notes, f"fix for {target}")

    # ------------------------------------------------------------------- rollback, stages, exports

    async def async_rollback(self, version: int | None = None) -> dict:
        """Back to an earlier graph snapshot (the latest one by default)."""
        from .rdm import graph_from_dict, validate_graph

        self._require_engine()
        history = [h for h in self.data.get("history") or [] if isinstance(h, dict) and h.get("graph")]
        if not history:
            raise ValueError("No earlier graph to roll back to")
        pick = history[-1] if version is None else next(
            (h for h in reversed(history) if h.get("version") == version), None)
        if pick is None:
            raise ValueError(f"No snapshot with version {version}")
        graph = graph_from_dict(pick["graph"])
        if problems := validate_graph(graph):
            raise ValueError("That snapshot is no longer valid: " + "; ".join(problems[:3]))
        self.data["history"] = [h for h in history if h is not pick]
        await self._save_graph(graph, snapshot=True)
        return {"version": graph.version, "source": graph.source}

    async def async_set_stage(self, root: str, stage: int) -> None:
        """1 assisted (rules + learning), 2 blended (System-1 model + learning), 3 full AI (no rule
        prior; safety rails stay in the engine)."""
        self._require_engine()
        if root not in self.engine.graph.decisions:
            raise ValueError(f"Unknown decision {root}")
        if int(stage) not in (1, 2, 3):
            raise ValueError("Stage must be 1, 2 or 3")
        self.data.setdefault("stages", {})[root] = int(stage)
        if self.cache is not None:
            self.cache.set_stage(root, int(stage))
        await self.store.async_save(self.data)
        async_dispatcher_send(self.hass, SIGNAL_REALTIME)

    def export_root_yaml(self, root: str) -> dict:
        """A decision as a plain Home Assistant automation (prior rules only)."""
        from .dsl import export_decision_to_ha_yaml

        self._require_engine()
        dec = self.engine.graph.decisions.get(root)
        if dec is None:
            raise ValueError(f"Unknown decision {root}")
        cfg = export_decision_to_ha_yaml(dec, self.catalog)
        if cfg is None:
            raise ValueError("This decision cannot be expressed as a plain automation")
        return {"config": cfg}

    async def async_export_kev_jsonl(self) -> dict:
        """Write labelled outcomes as kev.train JSONL (train / eval split by day) to .storage."""
        import json
        import os

        from .training import export_kev_jsonl

        self._require_engine()
        await self.manager.collector.async_flush()
        tz = self.manager.source.tz
        outcomes = await self.hass.async_add_executor_job(self.manager.archive.outcomes_since, 0.0)
        train, evaluation = export_kev_jsonl(outcomes, self.catalog, self.engine.graph, tz)
        base = self.hass.config.path(".storage")

        def write() -> str:
            for name, rows in (("train", train), ("eval", evaluation)):
                with open(os.path.join(base, f"{DOMAIN}_kev_{name}.jsonl"), "w", encoding="utf-8") as fh:
                    for row in rows:
                        fh.write(json.dumps(row) + "\n")
            return os.path.join(base, f"{DOMAIN}_kev_train.jsonl")

        path = await self.hass.async_add_executor_job(write)
        return {"train": len(train), "eval": len(evaluation), "path": path}

    async def async_export_catalog(self) -> dict:
        """The registry catalog (areas, entities, device classes) as JSON in .storage, for offline
        replays (simulator / audit --catalog)."""
        import json
        import os

        await self._refresh_catalog()
        path = self.hass.config.path(".storage", f"{DOMAIN}_catalog.json")
        data = json.dumps(self.catalog, indent=1, default=str)

        def write() -> None:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(data)
            os.chmod(path, 0o600)

        await self.hass.async_add_executor_job(write)
        return {"catalog": self.catalog, "path": path}

    # ------------------------------------------------------------------- automation takeover

    async def async_takeover_automation(self, automation_entity_id: str) -> dict:
        """Hand an automation's job to real-time control: the automation is turned off (never
        deleted) and its targets stop being blocked. Revert with async_revert_takeover."""
        self._require_engine()
        autos = {a.entity_id: a for a in await self.manager.source.async_automations()}
        auto = autos.get(automation_entity_id)
        if auto is None:
            raise ValueError(f"Unknown automation {automation_entity_id}")
        takeovers = [t for t in self.data.get("takeovers") or [] if t.get("automation") != auto.entity_id]
        targets = sorted(auto.action_entities)
        governed = self._roots_by_target()
        await self.hass.services.async_call("automation", "turn_off",
                                            {"entity_id": auto.entity_id}, blocking=True)
        takeovers.append({"automation": auto.entity_id, "alias": auto.alias, "targets": targets,
                          "ts": time.time(), "was_enabled": bool(auto.enabled)})
        self.data["takeovers"] = takeovers
        await self.store.async_save(self.data)
        await self._apply_settings()
        async_dispatcher_send(self.hass, SIGNAL_REALTIME)
        return {"automation": auto.entity_id, "targets": targets,
                "uncontrolled": [t for t in targets if t not in governed]}

    def _roots_by_target(self) -> dict[str, list[str]]:
        if self.brain is not None:
            return {eid: [external_root(eid)] for eid in self.brain.devices()}
        graph = self.engine.graph
        out: dict[str, list[str]] = {}
        for r in graph.roots:
            dec = graph.decisions.get(r)
            if dec is not None and dec.target:
                out.setdefault(dec.target, []).append(r)
        return out

    async def async_takeover_candidates(self) -> dict:
        """Automations whose actions drive targets real-time control has decisions for."""
        self._require_engine()
        by_target = self._roots_by_target()
        names = self.catalog.get("entities", {})
        taken = {t.get("automation") for t in self.data.get("takeovers") or []}
        out = []
        for auto in await self.manager.source.async_automations():
            targets = sorted(auto.action_entities)
            covered = [t for t in targets if t in by_target]
            if not covered:
                continue
            out.append({
                "automation": auto.entity_id, "alias": auto.alias, "enabled": bool(auto.enabled),
                "taken_over": auto.entity_id in taken, "targets": targets,
                "roots": sorted({r for t in covered for r in by_target[t]}),
                "areas": sorted({names.get(t, {}).get("area_id") for t in covered
                                 if names.get(t, {}).get("area_id")}),
                "uncontrolled": [t for t in targets if t not in by_target],
            })
        out.sort(key=lambda c: (c["taken_over"], not c["enabled"], c["alias"] or ""))
        return {"candidates": out}

    async def async_takeover_preview(self, automation_entity_id: str) -> dict:
        """Replay the live graph's decisions for an automation's targets over the look-back history,
        as if the automation were handed over: what the AI would have done, against what the
        automation and people actually did."""
        from dataclasses import replace

        from .simulator import simulate_graph

        self._require_engine()
        if self.brain is not None:
            raise ValueError("Gemini's decisions cannot be replayed on history. Use shadow mode to compare.")
        autos = {a.entity_id: a for a in await self.manager.source.async_automations()}
        auto = autos.get(automation_entity_id)
        if auto is None:
            raise ValueError(f"Unknown automation {automation_entity_id}")
        by_target = self._roots_by_target()
        targets = sorted(auto.action_entities)
        roots = sorted({r for t in targets for r in by_target.get(t, ())})
        if not roots:
            raise ValueError("Real-time control has no decisions for this automation's targets")
        graph = self.engine.graph
        part = DecisionGraph(decisions=graph.decisions, roots=roots, max_depth=graph.max_depth,
                             version=graph.version, source=graph.source)
        settings = replace(self.engine.settings, enabled=True, shadow=False, blocked=frozenset(),
                           room_modes={}, shadow_domains=frozenset(), log_size=5000)
        events, tz, sun = await self._history()
        res = await self.hass.async_add_executor_job(
            partial(simulate_graph, events, part, self.catalog, tz, sun=sun, settings=settings))
        per = {t: (res.per_target[t].as_dict() if t in res.per_target else {}) for t in targets}
        return {
            "automation": auto.entity_id, "alias": auto.alias, "targets": targets, "roots": roots,
            "days": round(res.days, 1), "automation_actions": res.automation_actions,
            "person_actions": res.person_actions, "ai_actions": res.total_acted,
            "agreed_automation": res.agreed_automation, "agreed_person": res.agreed_person,
            "helpful_off": res.helpful_off, "false_actions": res.false_actions,
            "missed_person": res.missed_person, "saved_min": round(res.saved_min, 1),
            "examples": list(res.examples[:5]), "per_target": per,
        }

    async def async_revert_takeover(self, automation_entity_id: str) -> None:
        self._require_engine()
        takeovers = self.data.get("takeovers") or []
        take = next((t for t in takeovers if t.get("automation") == automation_entity_id), None)
        if take is None:
            raise ValueError(f"{automation_entity_id} was not taken over")
        if take.get("was_enabled", True):
            await self.hass.services.async_call("automation", "turn_on",
                                                {"entity_id": automation_entity_id}, blocking=True)
        self.data["takeovers"] = [t for t in takeovers if t is not take]
        await self.store.async_save(self.data)
        await self._apply_settings()
        async_dispatcher_send(self.hass, SIGNAL_REALTIME)

    # ------------------------------------------------------------------- Gemini Decisions

    def _gemini_key(self) -> str | None:
        """The key set for live control, else the one of a Google AI provider set up already."""
        if key := (self.data.get("gemini") or {}).get("api_key"):
            return key
        cfg = self.manager._provider_config()
        return (self.options.get(CONF_AI_API_KEY) or None) if cfg.provider_type == PROVIDER_GOOGLE else None

    async def async_set_brain(self, brain: str) -> None:
        """Who decides: "gemini" (sends the live state of a room to Google on every event) or
        "local" (nothing leaves the home)."""
        if brain not in (BRAIN_LOCAL, BRAIN_GEMINI):
            raise ValueError("The decider must be gemini or local")
        if brain == BRAIN_GEMINI and not self._gemini_key():
            raise ValueError("Enter a Gemini API key first")
        self.data["brain"] = brain
        await self.store.async_save(self.data)
        await self._setup_brain()
        async_dispatcher_send(self.hass, SIGNAL_REALTIME)

    async def async_configure_gemini(self, *, api_key: str | None = None, notes: str | None = None,
                                     min_confidence: float | None = None,
                                     fallback_local: bool | None = None,
                                     write_fallback: bool | None = None) -> None:
        """Only what is given changes; an empty api_key removes the stored key."""
        cfg = dict(self.data.get("gemini") or {})
        old_key = self._gemini_key()
        if api_key is not None:
            cfg["api_key"] = api_key.strip()
        if notes is not None:
            cfg["notes"] = notes.strip()[:MAX_NOTES]
        if min_confidence is not None:
            if not 0.5 <= min_confidence <= 0.95:
                raise ValueError("The confidence bar must be between 50% and 95%")
            cfg["min_confidence"] = float(min_confidence)
        if fallback_local is not None:
            cfg["fallback_local"] = bool(fallback_local)
        if write_fallback is not None:
            cfg["write_fallback"] = bool(write_fallback)
        self.data["gemini"] = cfg
        if not self._gemini_key():
            self.data["brain"] = BRAIN_LOCAL
        await self.store.async_save(self.data)
        if self.brain is not None and self._gemini_key() == old_key:
            self.brain.configure(cfg)
        else:
            await self._setup_brain()
        async_dispatcher_send(self.hass, SIGNAL_REALTIME)

    async def _setup_brain(self) -> None:
        if self.engine is None:
            return
        if self.brain is not None:
            old, self.brain = self.brain, None
            await old.async_stop()
        key = self._gemini_key()
        use = self._gemini_decides()
        self.engine.set_settings(await self._settings())  # each decider has its own live device types
        self.engine.external = use
        self.engine.external_targets = frozenset()
        if not use:
            return
        from homeassistant.helpers.aiohttp_client import async_get_clientsession

        from .brain import GeminiBrain
        from .providers.gemini import GeminiDecisions

        cfg = self.data.get("gemini") or {}
        brain = GeminiBrain(self, GeminiDecisions(key, session=async_get_clientsession(self.hass)), cfg)
        await brain.async_start()
        self.brain = brain

    @callback
    def async_brain_acted(self) -> None:
        """Gemini decided something: update the panel, save, and time any soft turn-off."""
        self._schedule_soft_tick()
        self._schedule_state_save()
        async_dispatcher_send(self.hass, SIGNAL_REALTIME)

    def _gemini_status(self) -> dict[str, Any]:
        cfg = self.data.get("gemini") or {}
        base = {"has_key": bool(self._gemini_key()), "own_key": bool(cfg.get("api_key")),
                "notes": cfg.get("notes") or "", "min_confidence": cfg.get("min_confidence") or 0.6,
                "fallback_local": bool(cfg.get("fallback_local")),
                "write_fallback": cfg.get("write_fallback") is not False}
        return {**base, **self.brain.status()} if self.brain is not None else base

    def _brain_roots(self) -> list[dict[str, Any]]:
        names = self.catalog.get("entities", {})
        settings = self.engine.settings
        return [{"id": external_root(eid), "target": eid, "name": names.get(eid, {}).get("name"),
                 "description": "", "blocked": eid in self.brain.automated, "area_id": area,
                 "area_name": self.brain.area_name(area), "domain": eid.split(".", 1)[0],
                 "model_type": BRAIN_GEMINI, "shadow": eid.split(".", 1)[0] in settings.shadow_domains}
                for eid, area in self.brain.devices().items()]

    # ------------------------------------------------------------------- System-1 (Kev) server

    async def async_configure_kev(self, url: str | None, model: str = "kev-latest",
                                  allow_remote: bool = False) -> dict:
        """Point real-time control at a /v1/systemone server (Kev on the Mac or the Pi), or None
        to switch it off. Non-LAN addresses need allow_remote (live occupancy leaves the home)."""
        if url:
            from .providers.kev import is_lan_url

            if not is_lan_url(url) and not allow_remote:
                raise ValueError("That address is not on your local network; allow it explicitly "
                                 "(live occupancy would leave your home)")
            self.data["kev"] = {"url": url, "model": model or "kev-latest", "allow_remote": bool(allow_remote)}
        else:
            self.data["kev"] = None
        await self.store.async_save(self.data)
        await self._setup_kev()
        self._maybe_refresh_cache(force=True)
        async_dispatcher_send(self.hass, SIGNAL_REALTIME)
        return self._kev_status() or {"configured": False}

    async def _setup_kev(self) -> None:
        cfg = self.data.get("kev")
        if self.engine is None:
            return
        if not cfg or not cfg.get("url"):
            self.kev = self.cache = None
            self.engine.cache = None
            self.kev_online, self._kev_offline_since = False, None
            if self._kev_notified:
                from homeassistant.components import persistent_notification

                persistent_notification.async_dismiss(self.hass, KEV_NOTIFICATION_ID)
                self._kev_notified = False
            return
        from homeassistant.helpers.aiohttp_client import async_get_clientsession

        from .cache import SpeculativeCache
        from .providers.kev import KevProvider

        try:
            self.kev = KevProvider(cfg["url"], model=cfg.get("model") or "kev-latest",
                                   session=async_get_clientsession(self.hass),
                                   allow_remote=bool(cfg.get("allow_remote")))
        except ValueError as err:
            _LOGGER.warning("System-1 server not used: %s", err)
            self.kev = self.cache = None
            self.engine.cache = None
            return
        self.cache = SpeculativeCache(self.kev, self.engine.graph, self.catalog,
                                      stages={k: int(v) for k, v in (self.data.get("stages") or {}).items()},
                                      on_outcome=self._on_outcome)
        self.engine.cache = self.cache

    def _house_features(self) -> dict[str, float]:
        """Whole-house features for a System-1 refresh (one state, many questions)."""
        keys: set[str] = {"time.hour", "time.is_weekend", "time.weekday", "sun.elevation", "sun.is_up",
                          "weather.cloud", "weather.precip", "weather.temp", "home.people_home",
                          "home.anyone_home", "home.away_s"}
        keys |= {f"mode.{m}" for m in HOME_MODES}
        keys |= {f"intent:{k}" for k in self.context.intents(time.time())}
        areas = {e["area_id"] for e in self.catalog.get("entities", {}).values() if e.get("area_id")}
        for area in areas:
            keys |= {f"{p}:{area}" for p in ("area_occupied", "area_dark", "area_vacant_s", "area_temp",
                                             "area_humidity", "area_humidity_rise", "area_media")}
        graph = self.engine.graph
        for root in graph.roots:
            target = graph.decisions[root].target if root in graph.decisions else None
            if target:
                keys.add(f"on:{target}")
        return self.context.features(sorted(keys), time.time())

    @callback
    def _maybe_refresh_cache(self, force: bool = False) -> None:
        """Ask the System-1 model ahead of time when slow inputs changed (debounced in the cache)."""
        if (self.cache is None or self.brain is not None or self._refreshing
                or not self.data.get("enabled")):
            return
        self._refreshing = True
        self.hass.async_create_background_task(self._refresh_cache(force), "automation_advisor_s1_refresh")

    async def _refresh_cache(self, force: bool) -> None:
        ok = True
        try:
            await self.cache.async_refresh(self._house_features(),
                                           room_modes=dict(self.data.get("room_modes") or {}), force=force)
        except Exception as err:  # noqa: BLE001 - server down: the local posterior decides
            ok = False
            _LOGGER.debug("System-1 refresh failed: %s", err)
        finally:
            self._refreshing = False
        self._kev_seen(ok and self.kev is not None and self.kev.available)

    @callback
    def _kev_seen(self, online: bool) -> None:
        """Track Kev's reachability; notify after KEV_OFFLINE_NOTIFY_S when it matters (a room at
        stage 2/3), dismiss on recovery."""
        from homeassistant.components import persistent_notification

        now = time.time()
        changed = online != self.kev_online
        self.kev_online = online
        if online:
            self._kev_offline_since = None
            if self._kev_notified:
                persistent_notification.async_dismiss(self.hass, KEV_NOTIFICATION_ID)
                self._kev_notified = False
        else:
            if self._kev_offline_since is None:
                self._kev_offline_since = now
            relies = any(int(v) >= 2 for v in (self.data.get("stages") or {}).values())
            if (relies and self.kev is not None and not self._kev_notified
                    and now - self._kev_offline_since >= KEV_OFFLINE_NOTIFY_S):
                cfg = self.data.get("kev") or {}
                persistent_notification.async_create(
                    self.hass,
                    f"The System-1 model at {cfg.get('url')} has not answered for "
                    f"{(now - self._kev_offline_since) / 60:.0f} minutes. Rooms set to stage 2 or 3 "
                    "are decided by the local learning model until it is back.",
                    title="Automation Advisor: Kev is offline", notification_id=KEV_NOTIFICATION_ID)
                self._kev_notified = True
        if changed:
            async_dispatcher_send(self.hass, SIGNAL_REALTIME)

    async def _reconfirm(self, root: str, action: Any) -> None:
        try:
            graph = self.engine.graph
            keys = sorted(getattr(self.engine._loaded.compiled, "inputs", lambda r: [])(root))
            live = self.context.features(keys, time.time()) if keys and root in graph.decisions else {}
            rc = await self.cache.async_reconfirm(root, action, live,
                                                  room_modes=dict(self.data.get("room_modes") or {}))
            if getattr(rc, "allow_adjustment", False) and getattr(rc, "adjustment", None) is not None:
                self.engine.execute_guarded(rc.adjustment, root)
                async_dispatcher_send(self.hass, SIGNAL_REALTIME)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("System-1 re-confirm of %s failed: %s", root, err)

    def _kev_status(self) -> dict | None:
        if self.kev is None:
            return None
        out: dict[str, Any] = {"configured": True, **(self.data.get("kev") or {}),
                               "online": self.kev_online, "offline_since": self._kev_offline_since}
        try:
            out.update(self.kev.status())
            if self.cache is not None:
                out.update(self.cache.stats())
        except Exception:  # noqa: BLE001
            pass
        return out

    # ------------------------------------------------------------------- status

    def status(self, records: int = 50) -> dict:
        base = {"supported": self.supported, "enabled": bool(self.data.get("enabled")),
                "shadow": bool(self.data.get("shadow")), "busy": self.busy,
                "proposal": self.data.get("proposal"), "last_train": self.data.get("last_train"),
                "train_report": self.data.get("train_report"), "notes": self.notes,
                "home_mode": self.data.get("home_mode") or "auto", "home_modes": list(HOME_MODES),
                "room_modes": dict(self.data.get("room_modes") or {}),
                "soft_off_s": float(self.data.get("soft_off_s", DEFAULT_SOFT_OFF_S) or 0.0),
                "live_domains": self._live_domains(), "controlled_domains": list(self._controlled_domains()),
                "takeovers": [{k: t.get(k) for k in ("automation", "alias", "targets", "ts")}
                              for t in self.data.get("takeovers") or []],
                "history": [{k: h.get(k) for k in ("version", "source", "ts", "roots")}
                            for h in self.data.get("history") or [] if isinstance(h, dict)][::-1],
                "kev": self._kev_status(), "scoreboard": self._scoreboard,
                "brain": BRAIN_GEMINI if self.brain is not None else BRAIN_LOCAL,
                "gemini": self._gemini_status()}
        if self.engine is None:
            return base
        now = time.time()
        graph = self.engine.graph
        names = self.catalog.get("entities", {})
        area_names = {a["id"]: a.get("name") or a["id"] for a in self.catalog.get("areas") or []}
        settings = self.engine.settings
        stages = self.data.get("stages") or {}
        room_modes = settings.room_modes
        areas_used: set[str] = set()
        roots = []
        for r in graph.roots:
            dec = graph.decisions.get(r)
            if dec is None:
                continue
            target = dec.target or ""
            area = names.get(target, {}).get("area_id")
            if area:
                areas_used.add(area)
            model = dec.model if isinstance(dec.model, dict) else {}
            roots.append({
                "id": r, "target": dec.target, "name": names.get(target, {}).get("name"),
                "description": dec.description,
                # left alone: an enabled automation controls it, or it is excluded
                "blocked": target in (settings.blocked | settings.excluded),
                "area_id": area, "area_name": area_names.get(area, area) if area else None,
                "domain": target.split(".", 1)[0] if target else None,
                "model_type": model.get("type"),
                "observations": model.get("observations") or model.get("n"),
                "stage": int(stages.get(r, 1)),
            })
        if self.brain is not None:
            roots = self._brain_roots()
            areas_used = set(self.brain.devices().values())
        areas = []
        for area in sorted(areas_used):
            f = self.context.features([f"area_occupied:{area}", f"area_dark:{area}", f"area_temp:{area}",
                                       f"area_humidity:{area}", f"area_media:{area}"], now)
            areas.append({"id": area, "name": area_names.get(area, area),
                          "occupied": f.get(f"area_occupied:{area}"), "dark": f.get(f"area_dark:{area}"),
                          "temp": f.get(f"area_temp:{area}"), "humidity": f.get(f"area_humidity:{area}"),
                          "media_playing": f.get(f"area_media:{area}"),
                          "mode": room_modes.get(area, "auto")})
        archive = self._archive_stats
        base.update(
            stats=self.engine.stats(),
            holds=self.engine.holds(),
            breakers=self.engine.breakers(),
            vacancy_scale=self.engine.vacancy_scales(),
            intents=self.context.intents(now),
            areas=areas,
            roots=roots,
            records=[asdict(r) for r in list(self.engine.records)[-records:]][::-1],
            graph_source=graph.source, graph_version=graph.version,
            archive={"attr_events": archive.get("attr_events"), "outcomes": archive.get("outcomes")},
        )
        return base

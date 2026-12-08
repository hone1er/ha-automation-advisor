"""Shared contract for real-time AI control. Every realtime module builds against this file.

Pipeline (see docs/realtime-control.md):

    HA state_changed ──► ContextStore (context lives OUTSIDE the models)
                              │ features(names, now)
                              ▼
                     Engine.on_observation (hot path, sync, in the event loop, no I/O)
                              │ roots indexed by the entities their features read
                              ▼
                     RDM evaluate(graph, root, features_fn, max_depth)
                       └ each Decision = a discriminative model (classifier or regressor)
                         whose choices are actions, no-op, or a CALL to another Decision
                              ▼
                     guards (enabled, own-context, override back-off, rate limit, already
                     in state, blocked/allowed entities) ──► Actuator.execute (non-blocking)

    Slow path (never awaited by the hot path):
      bootstrap.py  catalog ─► default DecisionGraph with prior models (works with no LLM)
      training.py   recorded history ─► trained discriminative models (executor job)
      policy_llm.py LLM ─► candidate choices / decisions / priors, validated, then swapped in

Pure Python, no Home Assistant imports here, no new dependencies.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

# ------------------------------------------------------------------------------- features
#
# A feature is a float addressed by a string key. Naming scheme (ContextStore must support
# all of these; models and graphs may only reference these shapes):
#
#   time.hour            local hour as float, 0..24 (14.5 = 14:30)
#   time.sin_day         sin(2*pi*hour/24)          time.cos_day   cos(2*pi*hour/24)
#   time.weekday         0=Monday..6                time.is_weekend 1.0/0.0
#   sun.elevation        degrees (from sun.sun attribute "elevation")
#   sun.is_up            1.0 if sun.sun state == "above_horizon"
#   weather.cloud        cloud coverage 0..100 (weather.* attribute "cloud_coverage", else
#                        derived from condition: sunny/clear 0, partlycloudy 50, cloudy/fog 90,
#                        rainy/pouring/snowy/lightning* 100)
#   weather.precip       1.0 if condition is rainy/pouring/snowy/snowy-rainy/hail/lightning-rainy
#   weather.temp         temperature attribute
#   on:<entity_id>       1.0 if the entity is "on"-like (on, open, home, playing, unlocked,
#                        detected...) else 0.0
#   num:<entity_id>      numeric state (illuminance sensors, temperatures...)
#   attr:<entity_id>:<attribute>   numeric attribute (e.g. attr:light.kitchen:brightness)
#   since_on:<entity_id>   seconds since it last became on-like  (capped at FEATURE_CAP_S)
#   since_off:<entity_id>  seconds since it last became off-like (capped at FEATURE_CAP_S)
#   area_occupied:<area_id> 1.0 if any motion/occupancy/presence binary_sensor in the area is on
#   area_dark:<area_id>    1.0 if the area's darkest illuminance sensor < DARK_LUX, else, if the
#                          area has no illuminance sensor, 1.0 when sun.elevation < DARK_ELEVATION
#                          adjusted for clouds (see context.py)
#   area_vacant_s:<area_id> seconds since the area became unoccupied (0.0 while occupied,
#                          FEATURE_CAP_S if never seen occupied)
#   area_temp:<area_id>    mean temperature of the area's temperature sensors
#   area_humidity:<area_id> mean humidity of the area's humidity sensors
#   area_humidity_rise:<area_id> area humidity minus the median over all areas with humidity
#                          sensors (a shower / cooking spike); absent with < 2 such areas
#   area_media:<area_id>   1.0 if a media_player in the area is playing, else 0.0
#   home.people_home       number of person.* entities "home"
#   home.anyone_home       1.0 if any person.* is home (absent when there are no person entities)
#   home.away_s            seconds since the last person left (0.0 while anyone is home)
#   mode.<name>            1.0 if the home mode (HOME_MODES, select HOME_MODE_ENTITY) is <name>
#   intent:<key>           1.0 while a temporary intent with that key is active (TTL), else 0.0
#                          e.g. intent:keep_on:<area_id>, intent:pause:<area_id>, intent:quiet
#
# Missing / unknown / unavailable values are ABSENT from the returned dict. Models treat an
# absent feature as 0.0; a prior-rule condition on an absent feature is False.

Features = dict[str, float]
FeaturesFn = Callable[[Sequence[str]], Features]

FEATURE_CAP_S = 86_400.0
DARK_LUX = 30.0
DARK_ELEVATION = 3.0  # degrees; below this (clear sky) a room without a lux sensor is "dark"
TIME_FEATURE_PREFIXES = ("time.", "sun.", "weather.", "since_on:", "since_off:", "area_vacant_s:",
                         "home.away_s", "intent:")
AREA_FEATURE_PREFIXES = ("area_occupied:", "area_dark:", "area_vacant_s:", "area_temp:",
                         "area_humidity:", "area_humidity_rise:", "area_media:")
HOME_MODES = ("auto", "awake", "sleep", "away", "guest", "movie", "vacation")
HOME_MODE_ENTITY = "select.automation_advisor_home_mode"
INTENT_ENTITY = "automation_advisor.intent"  # pseudo entity id: intents changed (no HA entity)


def feature_entities(name: str) -> set[str]:
    """Entity ids a feature reads directly. Area features return {"area:<area_id>"}; the
    ContextStore expands that to concrete entities (ContextStore.entities_for)."""
    if name.startswith("sun."):
        return {"sun.sun"}
    if name.startswith("weather."):
        return {"weather.*"}
    if name.startswith(("on:", "num:", "since_on:", "since_off:")):
        return {name.split(":", 1)[1]}
    if name.startswith("attr:"):
        return {name.split(":")[1]}
    if name.startswith(AREA_FEATURE_PREFIXES):
        return {"area:" + name.split(":", 1)[1]}
    if name.startswith("home."):
        return {"person.*"}
    if name.startswith("mode."):
        return {HOME_MODE_ENTITY}
    if name.startswith("intent:"):
        return {INTENT_ENTITY}
    return set()


def is_time_dependent(name: str) -> bool:
    """Features that change without a state change; the engine re-evaluates them on a tick."""
    return name.startswith(TIME_FEATURE_PREFIXES)


@dataclass(frozen=True, slots=True)
class Observation:
    """One state change, as the hot path sees it."""

    entity_id: str
    state: str | None
    attributes: dict[str, Any]
    ts: float  # epoch seconds (time the state changed / event fired)
    context_id: str | None = None
    parent_id: str | None = None
    user_id: str | None = None
    old_state: str | None = None


@runtime_checkable
class ContextStore(Protocol):
    """Live world state, kept outside the decision models (implemented in context.py)."""

    def update(self, obs: Observation) -> None: ...
    def features(self, names: Sequence[str], now: float) -> Features: ...
    def entities_for(self, name: str) -> set[str]:
        """Concrete entity ids a feature depends on (area features expanded)."""
        ...
    def state(self, entity_id: str) -> str | None: ...
    def attributes(self, entity_id: str) -> dict[str, Any]: ...


# ------------------------------------------------------------------------------- models
#
# Discriminative models (Jev-style: classification / regression, never generation).
# Serialized form is a dict with "type"; models.model_from_dict(d) rebuilds it.
#   {"type": "prior", ...}     hand/LLM-written rules, usable cold-start (no training)
#   {"type": "logistic", ...}  multinomial logistic regression, trained on history
#   {"type": "linear", ...}    ridge regression (regressor)
#   {"type": "blend", ...}     prior + learned, weighted by training-sample count
#
# Prior rule condition: {"feature": "<key>", "op": "<"|"<="|">"|">="|"=="|"!=", "value": float}
# Prior rule:           {"when": [cond, ...], "label": "<choice id>", "weight": float}  (AND)
# Prior regressor rule: {"when": [cond, ...], "value": float}; first match wins, else default.


@runtime_checkable
class Classifier(Protocol):
    kind: str  # "classifier"
    inputs: list[str]  # feature keys it reads
    labels: list[str]  # choice ids it can output

    def predict_proba(self, x: Features) -> dict[str, float]:
        """Probabilities over self.labels, summing to 1. Must be fast (no allocation-heavy
        work, no I/O): it runs on every relevant state change."""
        ...

    def to_dict(self) -> dict: ...


@runtime_checkable
class Regressor(Protocol):
    kind: str  # "regressor"
    inputs: list[str]

    def predict(self, x: Features) -> float: ...
    def to_dict(self) -> dict: ...


# ------------------------------------------------------------------------------- RDM graph

NOOP = "noop"
ALLOWED_DOMAINS = frozenset({"light", "switch", "fan", "cover", "media_player", "climate",
                             "input_boolean"})
# Services the engine may ever call; everything else is rejected by rdm.validate_graph.
ALLOWED_SERVICES = frozenset({
    "light.turn_on", "light.turn_off", "switch.turn_on", "switch.turn_off",
    "fan.turn_on", "fan.turn_off", "fan.set_percentage",
    "cover.open_cover", "cover.close_cover", "cover.set_cover_position",
    "media_player.media_pause", "media_player.turn_off",
    "climate.set_temperature", "climate.set_hvac_mode",
    "input_boolean.turn_on", "input_boolean.turn_off",
})
DEFAULT_MAX_DEPTH = 4


@dataclass(slots=True)
class ActionSpec:
    service: str  # "light.turn_on"
    entity_id: str
    data: dict[str, Any] = field(default_factory=dict)
    # service-data key -> id of a REGRESSOR decision whose output fills it (recursive call)
    data_from: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class Choice:
    """Exactly one of: action (terminal), call (recurse into another decision), or neither
    (no-op). id must equal a label of the owning decision's classifier."""

    id: str
    action: ActionSpec | None = None
    call: str | None = None


@dataclass(slots=True)
class Decision:
    id: str
    kind: str  # "classifier" | "regressor"
    model: dict  # serialized model (models.model_from_dict)
    choices: list[Choice] = field(default_factory=list)  # classifier only
    target: str | None = None  # entity this decision governs (roots), for guards and UI
    min_confidence: float = 0.6  # classifier: below this the decision abstains
    clamp: tuple[float, float] | None = None  # regressor output clamp
    round_to: float | None = None  # regressor output rounding step
    triggers: list[str] | None = None  # feature keys that cause evaluation (default: model inputs)
    description: str = ""


# Serialized graph (rdm.graph_to_dict / graph_from_dict, and the LLM's output format): field
# names identical to the dataclasses above, tuples as lists, None as null, e.g.
# {"roots": ["light:light.kitchen"], "max_depth": 4, "version": 1, "source": "bootstrap",
#  "decisions": {"light:light.kitchen": {"id": ..., "kind": "classifier", "model": {...},
#     "target": "light.kitchen", "min_confidence": 0.6, "triggers": null, "description": "",
#     "clamp": null, "round_to": null,
#     "choices": [{"id": "turn_on", "call": null, "action": {"service": "light.turn_on",
#                  "entity_id": "light.kitchen", "data": {},
#                  "data_from": {"brightness_pct": "brightness:light.kitchen"}}},
#                 {"id": "noop", "action": null, "call": null}]}}}


@dataclass(slots=True)
class DecisionGraph:
    decisions: dict[str, Decision]
    roots: list[str]  # decisions the engine evaluates directly when their inputs change
    max_depth: int = DEFAULT_MAX_DEPTH
    version: int = 1
    source: str = "bootstrap"  # bootstrap | trained | llm | merged | user


@dataclass(slots=True)
class ResolvedAction:
    service: str
    entity_id: str
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class Step:
    decision_id: str
    depth: int
    output: str | float | None  # chosen choice id, or regressor value
    confidence: float | None = None
    probs: dict[str, float] | None = None


@dataclass(slots=True)
class Outcome:
    root: str
    actions: list[ResolvedAction] = field(default_factory=list)
    trace: list[Step] = field(default_factory=list)
    abstained: bool = False
    reason: str = ""  # "low_confidence" | "max_depth" | "cycle" | "noop" | "error: ..." | ""


# ------------------------------------------------------------------------------- engine I/O


@runtime_checkable
class Actuator(Protocol):
    def execute(self, action: ResolvedAction) -> str:
        """Schedule the service call WITHOUT awaiting it; return the HA Context id used so the
        engine can recognise the resulting state changes as its own."""
        ...


@dataclass(slots=True)
class EngineSettings:
    enabled: bool = False  # master switch; off by default
    shadow: bool = False  # decide and log, but never call services
    override_backoff_s: float = 1800.0  # after a user reverses an engine action
    override_window_s: float = 90.0  # a reversal this soon after an engine action = override
    manual_hold_s: float = 300.0  # after any non-engine change to a target, leave it alone
    min_interval_s: float = 5.0  # per entity, between two engine actions
    excluded: frozenset[str] = frozenset()
    blocked: frozenset[str] = frozenset()  # e.g. targets governed by enabled automations
    log_size: int = 200
    # --- v2 (all optional; defaults keep v1 behaviour except shadow_blocked, which only logs)
    shadow_blocked: bool = True  # still evaluate blocked targets and log "shadow:blocked" records
    soft_off_s: float = 0.0  # >0: dim to soft_off_pct for this long before a vacancy turn-off
    soft_off_pct: int = 30
    adaptive_vacancy: bool = True  # lengthen a room's vacancy timeout when people re-light it
    reon_window_s: float = 120.0  # person turns the light back on this soon after an engine off
    breaker_count: int = 3  # overrides of one target within breaker_window_s trip the breaker
    breaker_window_s: float = 7200.0
    breaker_hold_s: float = 6 * 3600.0  # the tripped target is shadow-only for this long
    room_modes: dict[str, str] = field(default_factory=dict)  # area_id -> auto | shadow | paused
    target_areas: dict[str, str] = field(default_factory=dict)  # target entity -> area_id
    shadow_domains: frozenset[str] = frozenset()  # domains decided and logged only (not yet live)
    temp_unit: str = "°C"  # the home's temperature unit (setpoint clamps)


@dataclass(slots=True)
class DecisionRecord:
    ts: float
    root: str
    target: str | None
    status: str  # acted | shadow | abstained | skipped:<reason>
    actions: list[ResolvedAction] = field(default_factory=list)
    trace: list[Step] = field(default_factory=list)
    trigger: str | None = None  # entity id whose change caused the evaluation, or "tick"
    latency_ms: float | None = None  # observation ts -> actuation scheduled
    reason: str = ""


# ------------------------------------------------------------------------------- feedback
#
# Every decision the engine acts on (or would have acted on) and every person action the engine
# could have taken becomes a DecisionOutcome. They are persisted (archive decision_outcomes),
# fed online to learners (Engine(on_outcome=...)), and exported for offline training.

OUTCOMES = ("acted", "confirmed", "overridden", "missed", "reon")
# acted       the engine called a service (or would have, in shadow)
# confirmed   an acted decision was not reversed within override_window_s
# overridden  a person reversed / adjusted an engine action within override_window_s
# missed      a person changed a target while the engine had no action for it (abstain / noop)
# reon        a person switched a target back on within reon_window_s of an engine turn-off


@dataclass(slots=True)
class DecisionOutcome:
    ts: float
    root: str | None
    target: str
    outcome: str  # one of OUTCOMES
    action: str | None = None  # service the engine called / would call ("light.turn_on")
    person_state: str | None = None  # state the person put the target in (overridden/missed/reon)
    features: Features = field(default_factory=dict)  # the root's inputs at decision time
    choice: str | None = None  # chosen choice id at the root
    shadow: bool = False
    weight: float = 1.0
    source: str = "engine"  # engine | replay | takeover
    prior_choice: str | None = None  # what the prior alone would have chosen (if known)
    metadata: dict[str, Any] = field(default_factory=dict)


OutcomeSink = Callable[[DecisionOutcome], None]


# ------------------------------------------------------------------------------- System 1
#
# External discriminative models (Kev / Laya / Jev, /v1/systemone). Never called on the hot
# path: the slow path asks them and fills a DecisionCache that the engine consults sync.


@dataclass(slots=True)
class System1Question:
    id: str
    kind: str  # "choice" | "noul" | "score"
    instructions: str
    # choice: {option: description}; noul: {"true": desc, "false": desc}; score: [levels, low first]
    criteria: dict[str, str] | list[str] = field(default_factory=dict)


@dataclass(slots=True)
class System1Answer:
    id: str
    kind: str
    choice: str | None = None  # choice: winning option; noul: "true"/"false" by p >= 0.5
    probs: dict[str, float] = field(default_factory=dict)  # noul: {"true": p, "false": 1-p}
    score: float | None = None  # score: mean level index
    confidence: float | None = None  # provider's confidence (not an accuracy rate)


@runtime_checkable
class System1Provider(Protocol):
    name: str

    @property
    def available(self) -> bool: ...

    async def ask(self, state: dict, questions: list[System1Question]) -> dict[str, System1Answer]:
        """One request: one state and many questions; raise on transport errors."""
        ...


@runtime_checkable
class DecisionCache(Protocol):
    def lookup(self, root: str, features: Features) -> Outcome | None:
        """Sync, O(1), no I/O. A precomputed Outcome for this root given its current inputs
        (the cache derives its own quantised key), or None: the engine then evaluates the graph."""
        ...

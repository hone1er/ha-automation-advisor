# Real-time AI control

Status: implemented on branch `realtime-ai-control`, behind a switch that is off by default.
Code: `custom_components/automation_advisor/realtime/`.

> Since v0.8.0 Gemini Decision 2 can make the decisions instead of the local model described here:
> see [realtime-gemini.md](realtime-gemini.md). The guards below apply to both.

## Goal

When the user switches it on, the advisor runs the house itself. It no longer depends only on
pre-made automations. It decides from live sensor, time, sun and weather inputs as they
change. It must react faster than a person reaching for the wall switch: a dark room with
someone walking in should light up within the time a motion sensor takes to report.

## The constraint that shapes the design

An LLM call takes seconds. A local Ollama model often takes much longer. So the LLM cannot sit
between a sensor and a light. The pipeline is split in two:

| Path | Runs | Latency budget | Contains |
|---|---|---|---|
| **Hot path** | on every relevant state change, in Home Assistant's event loop | well under 5 ms in-process (measured p95 is in the status panel) | context update → recursive decision model → guards → non-blocking service call |
| **Slow path** | on a schedule, on demand, or after overrides | seconds to minutes; never awaited by the hot path | bootstrap from the device catalog, training on recorded history, LLM-crafted choices |

The slow path only ever produces one thing: a new **DecisionGraph**. It is validated, then
swapped in atomically. A trigger with no matching decision does nothing.

```
                      ┌───────────────────────── slow path ──────────────────────────┐
 device catalog ──► bootstrap.py ─┐                                                  │
 recorded history ─► training.py ─┼─► rdm.validate_graph ─► merge ─► Engine.load() ──┼─┐
 LLM (AI Task) ───► policy_llm.py ┘   (safety, schema, depth, cycles)                │ │
                      └──────────────────────────────────────────────────────────────┘ │
                                                                                        ▼
 state_changed ─► LiveContext.update ─► Engine.on_observation ─► CompiledGraph.evaluate ─► guards ─► HassActuator
 (event loop)     (context outside      (roots indexed by the     (recursive, bounded        │        (async_call,
                   the models)           entities they read)       depth, discriminative)    │         blocking=False)
                                                                                    decision log + latency
```

## Pieces

### 1. Live context (`context.py`): the input pipeline
- One in-memory store of every relevant entity's state, kept **outside** the models.
- It updates incrementally from `state_changed` (an O(1) dict write) and is seeded from
  `hass.states` at start.
- Models never see raw state. They ask for **features** by key (`contract.py` lists them):
  - `time.hour`, `time.sin_day`, `sun.elevation`, `weather.cloud`, `weather.precip`
  - `on:<entity>`, `num:<entity>`, `attr:<entity>:<attr>`
  - `since_on:<entity>`, `since_off:<entity>`
  - `area_occupied:<area>`, `area_dark:<area>`, `area_vacant_s:<area>`
- `area_dark` uses the darkest lux sensor in the room. If the room has none, it falls back to
  the sun's elevation, adjusted for cloud cover from the weather entity. Rooms with and without
  lux sensors both work.

### 2. Recursive decision model (`rdm.py`): the decision layer
- A **DecisionGraph** is a set of **Decisions**. Each Decision is a discriminative model:
  - A **classifier** picks one of its **Choices**.
  - A **regressor** produces a number, such as a brightness.
- A Choice is a terminal **action**, a **no-op**, or a **call** to another Decision. Action
  data can also be filled by calling regressor Decisions (`data_from`). Recursion is bounded by
  `max_depth`, and cycles are rejected.
- The model gets a features callback, never the world. The context stays outside the model.
- It needs no generative model. It composes with LLMs and agents, because they can author
  Decisions and Choices as JSON that is validated before use.
- `compile_graph` builds every model once. `evaluate` fetches features once per root, walks
  the tree, and returns an `Outcome` with a full trace (each step's choice, confidence and
  probabilities). A decision below its `min_confidence` **abstains**. Doing nothing is always
  the default.

Example for a kitchen light:

```
light:light.kitchen   (classifier: turn_on | turn_off | noop, min_confidence 0.7)
 ├─ turn_on  ─► light.turn_on  brightness_pct ◄── brightness:light.kitchen (regressor, 1–100)
 ├─ turn_off ─► light.turn_off
 └─ noop
```

### 3. Discriminative models (`models.py`): "Jev-style", no dependencies
All models are pure Python, because the integration ships with no requirements. Predicting
takes microseconds.

| type | kind | use |
|---|---|---|
| `prior` | classifier/regressor | Rules written by bootstrap or by the LLM. Works cold, with no training. |
| `logistic` | classifier | Multinomial logistic regression trained on the home's history, with class weights for the rare "act" labels. |
| `linear` | regressor | Ridge regression, e.g. the brightness people actually pick at each hour. |
| `blend` | both | Prior + learned, weighted by how many training samples exist. Trust shifts from the rules to the data as history accumulates. |

Any other discriminative model can be dropped in behind the `Classifier` / `Regressor`
protocols, as long as it has `predict_proba` / `predict` and `to_dict`.

### 4. Engine (`engine.py`) and actuator (`actuator.py`): the hot path
- An index from entity → roots means a state change evaluates only the decisions that read
  that entity. Time-dependent decisions (vacancy timers, hour of day) are re-evaluated on a
  30-second tick.
- **Guards**, in order:
  - **Master switch.** The store stays current even while it is off.
  - **Own-change detection.** The engine ignores state changes carrying a Context it created,
    so it cannot loop.
  - **Override back-off.** If a user reverses an engine action within the override window, that
    entity is left alone for 30 minutes.
  - **Manual hold.** After any non-engine change to a target, the engine leaves it alone for
    5 minutes.
  - **Excluded entities** and **blocked entities**. By default, blocked means targets that an
    enabled automation already controls, so the two don't fight.
  - **Already-in-state check.**
  - **Per-entity rate limit.**
  - **Shadow mode.** The engine decides and logs, but calls nothing.
- The actuator schedules `hass.services.async_call(..., blocking=False, context=ctx)` and
  returns at once. The collector is told about the context id, so its effects are recorded as
  "other" and are never learned as someone's wall-switch habit.
- Every decision that gets past "noop" is logged with its trace, its status (acted, shadow,
  abstained, skipped:<reason>) and its latency.

### 5. Slow path: where Decisions come from
- **Bootstrap** (`bootstrap.py`): works with no LLM and no history. Every light in a room with
  a motion, occupancy or presence sensor gets:
  - on when the room is occupied and dark,
  - off after 10 minutes of vacancy,
  - brightness by time of day.

  Rooms without presence sensors are reported, not guessed.
- **Training** (`training.py`, executor job): replays the archive's recorded history through
  a fresh LiveContext. At each moment a trigger feature changed, it records the features and
  what the *person* did next (cause = manual or user, within the reaction window). It then
  trains logistic and linear models per target and blends them with the prior. A model is
  promoted only if it beats the prior on held-out days.
- **LLM as choice-crafter** (`policy_llm.py`):
  - **Input:** the feature vocabulary, the schema, the current graph, feedback (overrides,
    abstentions, actions), and an optional request from the user ("keep the hallway dim after
    11 pm", "close the blinds when it's sunny and hot").
  - **Output:** new or changed Decisions with **prior models only**. The LLM never writes
    learned weights.
  - **Validation:** schema, known entities, allowed services, depth and cycles, and the same
    safety rules as suggestions (no locks, alarms, or garage and gate covers). It gets one
    retry with the problems listed, and then the proposal is dropped.

## Safety
- Off by default. Shadow mode lets the user watch what it *would* do first.
- Only allow-listed domains and services can be called (`contract.ALLOWED_SERVICES`): lights,
  switches, fans, covers, some climate and media actions. Locks, alarms, garage doors and
  system services are excluded. The rules are enforced at validation time and are the only
  services the actuator ever sees.
- The engine never fights the user, because of override back-off and manual hold. By default
  it never fights existing automations either.
- v1 runs in **local mode only**. In remote mode, every service call would cross the network,
  so it would miss the latency goal, and it would need `allow_remote_write`.

## Measured latency
- **In-process latency:** from the state change reaching the event bus to the service call
  being scheduled. The status view reports it as p50, p95 and max (`latency_ms` on each
  record).
- **End-to-end latency:** add the device's own radio round trip, typically 20–150 ms for
  Zigbee/Z-Wave/Wi-Fi lights, and the motion sensor's reporting delay.

## Work breakdown (how this was built)
The contract (`realtime/contract.py`) was written first: the feature vocabulary, model
protocols, graph schema, actuator protocol and engine settings. Five streams then ran in
parallel against it, each owning its own files and tests:

1. `context.py`: live context and feature store
2. `models.py`: discriminative models and trainers
3. `rdm.py`: graph schema, validation, compiler, recursive evaluator
4. `engine.py` + `actuator.py`: hot path and guards
5. `bootstrap.py` + `policy_llm.py`: graphs from the catalog and from the LLM

Then, in sequence:

6. `training.py`, which needs context and models
7. Home Assistant wiring: controller, switch entity, websocket commands, collector attribution,
   persistence
8. Integration tests through the real `hass` fixture
9. Panel "Live control" tab: switches, what it controls, holds, recent decisions with traces,
   "Teach it" (LLM proposals with Apply/Discard), "Learn from history", "Reset to defaults"

## Interfaces for users
- **Entities:**
  - `switch.automation_advisor_ai_control`: the master switch
  - `switch.automation_advisor_ai_control_shadow_mode`: shadow mode
- **Panel:** the **Live control** tab.
- **Websocket commands:**
  - `automation_advisor/realtime/status`
  - `automation_advisor/realtime/subscribe`
  - `automation_advisor/realtime/control`, with these actions:
    - `enable`, `disable`, `shadow_on`, `shadow_off`
    - `propose`, `apply_proposal`, `discard_proposal`
    - `train`, `reset`, `clear_hold`
- **Options:**
  - "leave devices my automations control alone" (default on)
  - "lights off after a room is empty for" (default 10 min)

## Decisions and known limits
- **No-op is the default.** The bootstrap prior gives a light where no rule matches a no-op
  probability of 0.79, above its 0.7 confidence bar. Idle rooms log nothing. One matched rule
  wins at 0.87.
- **Training promotion is strict.** A trained model replaces the current one only if it makes
  no more wrong actions on held-out days and its action F1 is higher. Rooms with slow-clearing
  motion sensors may often show "not promoted". That is the safe outcome, because a promoted
  graph goes live at once. Training runs daily and on demand.
- **Moments where something other than a person changed the target are dropped from training,
  not labelled "no-op".** These are changes by an automation, script or the engine. Without
  this, the engine would teach itself never to act.
- **What is not learned yet:**
  - Brightness, because the archive keeps no attributes. The brightness regressors stay as
    priors.
  - Weather, which is not recorded.
  - Turn-off timing is learned only when people switch off after the sensor clears.
- **Override and hold behaviour:**
  - Override detection and the already-in-state check cover on/off and open/closed services
    only. Percentages, positions and climate rely on the rate limit.
  - During a back-off, repeated triggers log `skipped:hold`.
  - Shadow records are limited to one per entity per minute.
- **Start-up waits for Home Assistant.** The context and graph are built once Home Assistant
  has started, so boot-time gaps in entities don't shape the graph:
  - A stored graph is never dropped because an entity is missing right now.
  - Lights that appear later get default decisions on the next registry change.
- **AI proposals keep only the changed decisions.** At apply time they are merged onto the
  graph that is live then, so a training run in between is not undone.
- **Raw lux is not a learned input.** An unavailable sensor would read as "dark". The learned
  model uses `area_dark`, which falls back to the sun.
- **Remote mode is not supported in v1.**
- **The panel was checked headless only.** It parses and renders against sample data, but has
  not been tried in a browser.

## v2 Upgrades: Online Posterior, Kev System-1, Multi-Domain & Rule DSL

Engine, safety, archive, context, bootstrap and controller v2 are described in
[realtime-v2.md](realtime-v2.md).

### Online Bayesian Posterior & Crossed Features (`models.py`, `training.py`)
- **`PosteriorClassifier` (`type: "posterior"`):** Every classifier root is wrapped with an online
  Dirichlet/Beta count posterior over quantised room context buckets (`area_occupied`, `area_dark`,
  `time.hour:4`, `on:<target>`, `mode.sleep`). Hand-written rules act as **prior pseudo-counts**
  from Day 1, and every persisted `DecisionOutcome` (`overridden`, `missed`, `confirmed`, `reon`,
  plus occupied-only decayed `takeover` imitation samples) updates the posterior online without
  waiting for a noisy batch promotion gate.
- **Crossed interaction features (`a*b`):** `LogisticClassifier` and `train_graph_lodo` support
  explicit pairwise products (e.g. `area_occupied:kitchen*area_dark:kitchen`,
  `area_occupied:kitchen*mode.sleep`) validated with **Leave-One-Day-Out (LODO)** cross-validation
  pooled across all days.
- **Learned brightness regressors:** `train_brightness_regressors` fits `BlendRegressor` models
  from `archive.attrs_since()` (`attr_events` table).

### Kev System-1 Provider, Speculative Cache & 3-Stage Path to Full AI (`providers/kev.py`, `cache.py`)
- **`KevProvider` (`/v1/systemone`):** Talks to a local [Kev](https://github.com/jaredpalmer/kev)
  server (`scripts/kev_lan.sh` on an Apple Silicon Mac with MLX, or `Kev-0.8B` in a Pi 5 container)
  with strict timeouts, a transport circuit breaker, and a LAN-only privacy guard (`allow_remote=False`
  by default).
- **PrefixCache-optimal batching:** Sends **one** deterministic quantised whole-house `state` JSON
  object and places hypothetical triggers inside the typed `Choice`/`Score` **questions** so Kev
  computes the home prefix once per refresh.
- **`SpeculativeCache` (`DecisionCache`):** Runs O(1) synchronous lookups on the hot path while
  keeping timer-driven vacancy turn-offs local. Async re-confirmation enforces a strict
  **no-flicker invariant** (never reverses an on/off within `no_flicker_s`; only refines brightness
  or logs feedback).
- **3-Stage Graduation per root/room:**
  1. **Stage 1 (Assisted):** Local online posterior decides; Kev runs in shadow to score agreement.
  2. **Stage 2 (Blended):** Kev probabilities calibrated online by the room's `PosteriorClassifier`.
  3. **Stage 3 (Full AI Control):** `prior_strength = 0.0` (zero rule logic on decisions; Kev +
     online override calibration under hard safety rails only, with explicit `offline_policy`).
- **Kev Fine-Tuning Export & Benchmark:** `export_kev_jsonl` exports day-split `kev.train` JSONL
  from `decision_outcomes`; `scripts/bench_kev.py` measures cold vs `PrefixCache`-warm latency.

### Rule-Template DSL, Simulator & Static Escape Hatch (`dsl.py`, `policy_llm.py`, `simulator.py`)
- **Rule-Template DSL (`dsl.py`):** Per-area LLM calls emit compact typed templates (`on_when`,
  `off_after_vacant`, `brightness_by_hour`, `block_when`, `set_mode_behaviour`, `cover_rule`,
  `fan_rule`, `climate_rule`) compiled deterministically into validated RDM nodes, with plain-English
  descriptions (`describe_graph`) and static HA YAML export (`export_decision_to_ha_yaml`).
- **Fake-Clock Real-Engine Simulator (`simulator.py`):** Drives the real `Engine` on a fake clock
  over recorded SQLite archives (`python -m custom_components.automation_advisor.realtime.simulator
  --db <archive.db> [--catalog catalog.json]`) with `compare_graphs` wired into `policy_llm.py`
  (plus Ollama streaming and `async_propose_self_heal`).

### Live Scoreboard, Takeover Preview, Kev Resilience & Offline Audit
- **Live Agreement Scoreboard (`cache.compute_scoreboard`, `controller.async_scoreboard`):**
  Kev shadow predictions persist as `DecisionOutcome(source="kev_shadow")` and are matched against
  confirmed, overridden, missed, and re-on outcomes to show per-room and per-root agreement %,
  override %, and 1-click Stage 1 → 2 → 3 graduation / auto-demotion in the Live Control panel.
- **Takeover Picker & Replay Preview (`takeover_candidates`, `takeover_preview`):** Lists existing
  HA automations targeting bootstrapped roots, replays the AI graph side-by-side over recorded
  history, and takes over or reverts cleanly while preserving each automation's prior enabled state.
- **Kev Availability & macOS LaunchAgent (`binary_sensor.py`, `scripts/kev_launchagent.sh`):**
  Exposes `binary_sensor.automation_advisor_kev_online`, raises a persistent notification after 5 min
  offline when any root is at Stage 2/3 (auto-dismissing on recovery), and ships a user-level macOS
  LaunchAgent (`scripts/kev_launchagent.sh install`) running `caffeinate -is` + Kev with `KeepAlive`.
- **Offline 3-Decider Audit (`realtime/audit.py`, `scripts/audit_kev.py`):** Export your real HA
  catalog via **Export catalog JSON** in the panel, then compare local prior vs. prequential online
  posterior vs. Kev-4B on your archive copy:
  `python scripts/audit_kev.py --db <archive copy> --catalog <exported json> --kev-url http://127.0.0.1:8009`.

# Real-time AI control v2

Status: built on branch `realtime-ai-control`, not committed. It extends
[realtime-control.md](realtime-control.md), which still describes the v1 hot path, RDM and models.
Real-time control is still off by default.

**Do not run it live on the real home yet.** The first replay of the default graph over the real
archive does not make sense yet: the simulator's scoring and its guessed catalog are being fixed.
Until a replay with the real catalog looks right, use shadow mode only.

**Defaults that changed in v2.** Real-time control as a whole is still off by default.

| Default | Value |
|---|---|
| Lights an automation controls | Decided and logged in shadow |
| Soft pre-off | 20 s |
| Covers, fans, climate and media players | Bootstrapped, but shadow-only until switched on (`live_domains`, default `["light"]`) |

## What changed, by layer

### Safety (`safety.py`)
One rule set for everything the advisor can make Home Assistant do. It is used by the suggestion
checks (`llm.py`), by the LLM policy checks (`policy_llm.py`, `dsl.py`) and by the engine on every
action at run time. That covers every source: prior, posterior, cached System-1 answer, or a
re-confirm adjustment.

- **Refused:** services outside `contract.ALLOWED_SERVICES`, and unsafe services (locks, alarms,
  scripts, system).
- **Refused:** a service from one domain applied to another domain's entity.
- **Refused:** garage doors and gates.
- **Refused:** protected switches. These are matched on id and name: fridge, freezer, server,
  router, CPAP, aquarium, pump, boiler, security, camera and similar.
- **Refused:** templates in service data, and HVAC modes outside the allowed set.
- **Clamped:** climate setpoints to 16–26 °C, and percentages to 0–100. The setpoint range is
  converted to the home's unit: the engine gets `temp_unit` from `hass.config.units`, because
  climate states carry no unit.
- **`is_appliance_light`:** 3D-printer chamber lights, oven and hood lights, and status LEDs are
  skipped by bootstrap. This is not a hard block, so a user or the LLM can still add them.

### Engine (`realtime/engine.py`)
`Engine(store, actuator, settings, clock, compiler, *, cache=None, on_outcome=None)`.

**Decisions**
- **Decision cache first:** a precomputed `Outcome` from `DecisionCache.lookup(root, features)`
  is used when there is one. Otherwise the compiled graph decides. Cached answers pass through
  exactly the same guards.

**Guards**
- **Re-confirm adjustments:** a System-1 adjustment goes through `execute_guarded()`, which checks
  safety, exclusions, room mode, holds, the rate limit, shadow and the breaker first.
- **Shadow domains** (`shadow_domains`): a domain that is not switched on yet is decided and logged
  only.
- **Shadow on blocked targets** (`shadow_blocked`, on by default):
  - A light that an automation controls is still evaluated, and logged as
    `shadow` / "shadow: an automation controls it".
  - Nothing is called.
  - This gives side-by-side data for taking over an automation.
- **Room modes** (`room_modes`, by area):
  - `paused`: the room is left alone.
  - `shadow`: decisions are logged only.

**Feedback**
- **Outcomes** (`contract.DecisionOutcome`) go to `on_outcome`:

  | Outcome | When |
  |---|---|
  | `acted` | The engine acted (`shadow` flag set for shadow records). |
  | `confirmed` | No one reversed the action within the override window. |
  | `overridden` | A person reversed the action, or changed the brightness after it settled. |
  | `missed` | A person changed a target while the engine had nothing to do. Only person-caused changes count: a user id, or no parent context. |
  | `reon` | A person switched a light back on within 2 min of an engine turn-off. |

  For `missed` and `reon`, the features describe the moment before the person acted (the target in
  its old state), because that is the moment the engine should have decided.

  Which outcomes teach the posterior:
  - `acted` and shadow records never teach it, so the engine cannot teach itself.
  - `confirmed` reinforces the engine's own choice.
  - `overridden` teaches noop in that context.
  - `missed` and `reon` teach what the person did.
- **Circuit breaker:** 3 overrides within 2 h make the target shadow-only for 6 h. `clear_hold`
  resets it.

**Timing**
- **Adaptive vacancy:** each room has a scale that divides its `area_vacant_s` feature, so every
  vacancy threshold in the graph stretches.

  | Event | Scale |
  |---|---|
  | `reon`, or a quick reversal of a vacancy turn-off | × 1.5 |
  | Someone comes back during a soft turn-off | × 1.25 |
  | Each confirmed vacancy turn-off | × 0.97 |

  The scale is capped at 4×.
- **Soft pre-off** (`soft_off_s`, 20 s from the controller):
  - A vacancy `light.turn_off` first dims the light to 30 %.
  - If the room is occupied again, the previous brightness comes back.
  - If someone changes the brightness, the light stays on.
  - If someone switches it off, that agrees with the engine and is not an override.
  - When the grace period ends, the light turns off.
  - `next_due()` tells the controller when to wake up.
- **Brightness overrides:**
  - For `SETTLE_S + transition` after an engine `turn_on` with a brightness, reports that move
    toward the commanded value are ignored.
  - After that, a difference of more than 15 % is a person's override.
  - This keeps transitions and Home Assistant's 5 s context stamping from looking like people.

**State**
- **Persistence:** `export_state()` / `restore_state()` cover holds, breakers, override history
  and vacancy scales.
- **Cache lookups:** the root's inputs are passed together with the home mode, the hour and every
  active intent. That is the context the cache keys its whole-house refresh on, so a hit is
  reachable in every mode.
- **Mode and intent indexing:** roots are re-evaluated when any `mode.*` or `intent:*` feature
  they read changes, even when it is not in their triggers.

### Archive and collector (`archive.py`, `collector.py`)
Two new tables. The existing `events` table, and `analysis.py` / `backtest.py`, are unchanged.

- **`attr_events`** `(ts, entity_id, attrs JSON, cause)` holds significant changes of
  decision-relevant attributes:

  | Domain | Attributes |
  |---|---|
  | light | brightness (≥ 5 %), colour temperature in kelvin (≥ 150 K) |
  | cover | position (≥ 5 %) |
  | climate | setpoints / current temperature (≥ 0.5°), hvac action |
  | fan | percentage (≥ 5 %) |
  | media player | content type |
  | weather | condition, cloud cover (≥ 10), temperature, humidity |

  The cause is worked out as for states. Each entity's first values are taken from the previous
  state, not recorded, so every row is a real change with the right cause. Only the local bus is
  recorded; remote mode is unchanged.
- **`decision_outcomes`**: every `DecisionOutcome`. `Collector.record_outcome` is the engine's
  sink, buffered and flushed with the events.
- **API:** `add_attrs`, `attrs_since`, `add_outcomes`, `outcomes_since(ts, target, outcomes)`.
  `purge` and `stats` cover both tables.

### Live context (`realtime/context.py`) — new features

| Feature | Meaning |
|---|---|
| `area_temp:<area>`, `area_humidity:<area>` | Mean of the area's sensors |
| `area_humidity_rise:<area>` | The area's humidity minus the median of all areas; needs ≥ 2 areas |
| `area_media:<area>` | A media player in the area is playing |
| `home.people_home`, `home.anyone_home`, `home.away_s` | From `person.*` entities |
| `mode.<name>` | From `select.automation_advisor_home_mode` |
| `intent:<key>` | 1.0 until its TTL. `LiveContext.set_intent(key, until)` / `clear_intent` / `intents` |

### Bootstrap (`realtime/bootstrap.py`)
Prior rules only. The posterior and the System-1 model refine them, and safety lives in the engine.
Choice ids match the rule DSL.

- **Lights:**
  - As in v1, on when the room is occupied and dark, off after the vacancy timeout.
  - Never switched on in sleep, away or vacation mode.
  - `intent:pause:<area>` and `intent:keep_on:<area>` are honoured.
  - Appliance and indicator lights are skipped.
- **Covers** (never garage doors or gates):
  - `close_cover` when the sun is high and it is ≥ 27 °C and clear outside.
  - `open_cover` in the morning only when the home mode is `awake`.
- **Fans:**
  - With a humidity sensor in the area: on at a spike of ≥ 15 points over the rest of the home,
    off once it is ≤ 5 points and the fan has run 10 min.
  - Otherwise, with temperature and presence sensors: on when hot and occupied, off after a
    vacancy.
- **Climate:** after everyone has been away 30 min, `set_17` (outside < 18 °C) or `set_27`
  (outside > 24 °C). Back to `set_20` / `set_24` when someone is home.
- **Media players:** off after 60 min without presence, but never while playing. Someone sitting
  still while watching does not trip a motion sensor.
- **Units:** every temperature threshold and setpoint is written in the home's unit
  (`temp_unit`; for example `set_63` instead of `set_17` in °F).
- **Switches:** never bootstrapped; they are listed in the notes.

### Controller, entities, services (`realtime/controller.py`, `select.py`, `__init__.py`)

**Learning**
- **Posterior graph from day 1:**
  - Plain prior roots are wrapped with `training.wrap_with_posterior`, so the rules are the prior
    and the learned counts decide.
  - Existing posteriors keep their counts, and trained logistic / blend roots are kept as they
    are.
  - New outcomes are folded in every 15 min and on Train (`async_update_posterior`).

**Graph management**
- **Rollback:** 5 graph snapshots; `async_rollback(version=None)`.
- **Takeover:**
  - `async_takeover_automation` turns the automation off; it never deletes it. Its targets are no
    longer blocked by it, but a target that another enabled automation still drives stays blocked.
  - `async_revert_takeover` turns it back on if it was on before.
  - There is no replay preview yet (automation replay next to the candidate graph's replay).

**Modes, intents and feedback**
- **Home mode:** `select.automation_advisor_home_mode`.
- **Live domains:** `async_set_live_domains([...])`, shown in status as `live_domains` /
  `controlled_domains`.
- **Room modes:** `async_set_room_mode` and the `automation_advisor.set_room_mode` service.
- **Intents:** `automation_advisor.set_intent` / `clear_intent`, with `async_set_intent` /
  `async_clear_intent`. They persist across restarts and re-evaluate the affected rooms at once.
- **Feedback:** `async_feedback_wrong` records a weight-2 override, holds the target and updates
  the posterior. With `auto_heal`, it also asks the AI for a replay-checked fix
  (`async_self_heal`).

**System-1 server (Kev)**
- **Configure:** `async_configure_kev(url, model, allow_remote=False)`. Addresses outside the
  local network are refused unless allowed explicitly.
- **Speculative cache:** refreshed from the 30 s tick (debounced by the cache), on intent changes
  and on configure.
- **Re-confirm:** runs after cached actions.
- **Stages:** `async_set_stage(root, 1|2|3)`.

**Exports and timers**
- **Exports:** `export_root_yaml(root)`, and `async_export_kev_jsonl()` (written to `.storage`).
- **Timers:** the engine state is saved debounced and on stop, and soft turn-offs finish exactly
  on time.

**Status** adds:
- `home_mode` / `home_modes`, `room_modes`, `areas` (live occupancy, dark, temperature, humidity,
  media)
- `intents`, `history`, `kev`, `takeovers`, `breakers`, `vacancy_scale`, `soft_off_s`, `archive`
- per root: `area_id`, `area_name`, `domain`, `model_type`, `observations`, `stage`

## System-1 layer, models, training, DSL, simulator
See the v2 sections in [realtime-control.md](realtime-control.md).

## Not built yet
- Per-room `select` entities. Room modes exist as a service and a websocket action.
- A replay preview for automation takeover.
- A browser check of the panel, and any run against a real Kev server.

## Tests
- `tests/test_rt_engine_v2.py`, `tests/test_rt_archive_v2.py`, `tests/test_rt_context_v2.py`,
  `tests/test_rt_bootstrap_domains.py`, `tests/test_rt_controller_v2.py`,
  `tests/test_rt_learning_loop.py`.
- `test_rt_learning_loop.py` runs against the real context, bootstrap, posterior, training and
  cache code.
- These are unit and Home Assistant fixture tests. No browser, real Kev server or live house was
  involved.
- The whole suite passes on HA 2026.10 / Python 3.14 and on HA 2025.9 / Python 3.13.

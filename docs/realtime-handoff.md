# Handoff: real-time AI control

## Goal (user's words, paraphrased)
Add an opt-in mode to the Home Assistant advisor where AI controls the house's entities in real
time, instead of relying on pre-made automations. Decisions come from sensor, time and weather
inputs. They must be fast enough that nobody reaches for the wall switch (e.g. lights on when
someone walks into a dark room).

The decision layer should be a **recursive decision model (RDM)**:
- context stays outside the model;
- a decision can call another decision, up to a maximum depth;
- it works with no generative model, and composes with LLMs and agents.

Each decision is a **discriminative "System 1" model** (classification or regression, not
generation), in the family of Jev, Laya or CLM. An LLM may help craft the choices the decision
model picks from.

## State of the code
- **Branch:** `realtime-ai-control`. **Nothing is committed.**
- **Tests:** 251 pass on HA 2026.10 / Py 3.14 (`.venv/bin/python -m pytest tests -q`) and on
  HA 2025.9 / Py 3.13 (`.venv-2025.9/bin/python -m pytest tests -q`).
- **Pi install zip:** `dist/automation_advisor-0.5.1-realtime.zip` (built from the working copy;
  the version number was not bumped).
- **Design doc:** `docs/realtime-control.md`, which has the full detail.

## What is built (`custom_components/automation_advisor/realtime/`)

### Hot path, pure Python, in HA's event loop, no I/O
Measured under 50 ms in-process in the tests.

| Module | Role |
|---|---|
| `contract.py` | Shared types: feature-key vocabulary (`time.*`, `sun.*`, `weather.*`, `on:`, `num:`, `attr:`, `since_on/off:`, `area_occupied:`, `area_dark:`, `area_vacant_s:`), Decision/Choice/DecisionGraph, model protocols, allowed services, EngineSettings, DecisionRecord. |
| `context.py` | `LiveContext`: the in-memory world state (outside the models). It computes features on request and is seeded with `last_changed` at start-up. |
| `rdm.py` | The graph: serialisation, validation (services, entities, cycles, depth), `compile_graph`, and recursive `evaluate` (classifier picks a choice; a choice is an action, a no-op or a call; regressors fill `data_from`). Never raises. |
| `models.py` | Discriminative models in pure Python: `prior` (rule scores, softmax), `logistic`, `linear`, `blend`, plus trainers and evaluation. |
| `engine.py` | Indexes roots by the entities they read, evaluates on state changes plus a 30 s tick, and applies the guards. |
| `actuator.py` | Non-blocking service call. It tells the collector the context id before the call, so the engine's effects are logged as "other" and never learned as habits. |

The guards in `engine.py`, in order:
- master switch;
- ignore the engine's own context;
- override back-off: 30 min after a user reverses an action within 90 s;
- manual hold: 5 min after any other change to a target;
- excluded entities, and lights that enabled automations control;
- already in the target state;
- rate limit;
- shadow mode.

### Slow path, which only ever swaps in a new graph

| Module | Role |
|---|---|
| `bootstrap.py` | Default graph with no AI and no history: each light in a room with a presence sensor turns on when occupied and dark, off after N minutes vacant, with brightness by hour. No-op base 2.0, min confidence 0.7. |
| `training.py` | Replays the archive history and labels moments by what a *person* did within 2 min. Trains logistic, promotes a prior+learned blend only if it makes no more false actions and has better action-F1 on held-out days. Raw lux is deliberately excluded as an input. |
| `policy_llm.py` | "Teach it": the LLM writes prior-only decisions as JSON. They are validated and safety-checked, retried once, and held as a proposal; Apply merges them onto the live graph. Mislabelled types such as `CLASSIFIER_PRIOR` are normalised, and the prompt carries a worked example. It passed 3/3 times against real local `gemma4:12b-it-q4_K_M`, at 2–7 min per answer. |
| `controller.py` | HA wiring. Starts after `homeassistant_started`, keeps stored graphs, adds defaults for new lights on registry changes, and runs daily training. |

### Wiring outside `realtime/`
- `switch.py`: `switch.automation_advisor_ai_control` and `..._shadow_mode`.
- `websocket.py`: `realtime/status`, `realtime/subscribe`, `realtime/control`.
- `collector.py`: `mark_own()`.
- Options: defer to automations, and vacancy minutes.
- Panel: a "Live control" tab. It was checked headless only, never in a browser.

### Limits
- Local mode only (not the remote/Mac mode).
- No real-HA run confirmed yet. The user was about to copy the zip to their Pi.

## The open issue: the user's main complaint
The user says this is **not really a decision model making the calls**. In practice:
- hand-written priors drive almost every decision;
- the learned logistic model rarely gets promoted.

They want a real System 1 decision model doing the deciding on the Pi.

### Research done
- **Laya** (Convai Innovations, Apache-2.0, `convaiinnovations/laya`):
  - 421M ModernBERT-large plus a decision head.
  - `pip install laya`; `laya-serve` exposes the Jev-compatible `POST /v1/systemone` with
    `{state, questions}`.
  - Question types: `choice`, `score` and yes/no (`noul`). Returns probabilities, and in v0.5 also
    abstain and an auto/review route.
  - Speed: 33–40 ms on a T4 GPU; 193–464 ms per request on a desktop CPU. No ARM or Pi numbers.
  - Near chance zero-shot on new decision types (0.36). Needs fine-tuning or its `Learner`, which
    needs about 6.4 GB RAM on CPU.
  - No built-in recursion: the RDM layer provides that.
- **CLM-8B** (Contrastive-LM): a dual encoder on a frozen Qwen3-8B with cacheable action
  embeddings, about 15 ms when cached. It is too big for a Pi; Mac only.
- **Jev**: a closed hosted API. Laya's server mimics its interface.

### Proposed plan (not started; waiting on the user)
1. **Decide ahead of time.** When slow inputs change (lux, sun, hour, weather, presence), ask the
   model in the background what to do for the states each room could enter next, and cache the
   answers. A motion event is then a cache lookup (still milliseconds). Re-confirm with the real
   state right after and correct if the model disagrees.
2. **Map RDM decisions to model questions.** Each decision becomes a typed Laya question (or a CLM
   ranking). Follow-ups such as brightness become recursive calls.
3. **Learn from people.** Manual actions and undos become confirmed answers for Laya's Learner.
4. **Shrink the rules.** Hand-written rules become a fallback for when the model server is offline,
   plus the hard safety limits.
5. **Run the model outside HA.** Laya runs as a Home Assistant add-on (a Debian container; it
   can't run in HA OS's Alpine Python) on the user's **Raspberry Pi 5, 8 GB**, or on the Mac. Use
   a backend switch for Laya, Jev or CLM.

Estimate for the Pi 5: the model fits in memory (about 2 GB in use), but probably runs about
1–5 s per call (int8 ONNX may give 2–3× better). That is why step 1 is essential.

## Pending decisions and next steps
- **Benchmark (needs user approval).** The user has not yet approved installing `laya` and
  downloading about 0.8 GB of weights on the Mac. Once approved: benchmark on 4 CPU threads (a
  best-case proxy for the Pi) and on the Mac GPU. Then get a real number on the Pi through an
  add-on or a script the user runs.
- **Unanswered questions:** whether hand-written rules stay as cold-start plus guardrails (the
  recommendation) or the system is model-only.
- **Git:** do not commit until the user asks.

## Environment notes
- **Ollama:** running on the Mac on the LAN via `scripts/ollama_lan.sh start`, at
  `http://192.168.1.20:11434`. Stop it with `scripts/ollama_lan.sh stop` when done. It has no
  auth.
- **Local dev HA:** `.venv/bin/hass -c dev_config` (local mode). Its kitchen entities have no
  areas, and three automations already control `light.kitchen_light`, so real-time control won't
  act there until that's changed.
- **Pi install:** follow `INSTALL_PI.md` (Samba copy, replace the folder, restart).

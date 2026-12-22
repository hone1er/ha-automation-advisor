# Jarvis — Automation Advisor for Home Assistant

An AI-native custom integration for [Home Assistant](https://www.home-assistant.io/). **Jarvis** studies how your home is actually used, proposes new automations and fixes for the ones you have, tracks whether accepted automations actually work in practice, and sets up new devices when you ask. Every proposal is checked against your real devices and replayed on your own recorded history before you see it.

Run it **100% locally** with [Ollama](https://ollama.com), LM Studio, vLLM, or llama.cpp, or connect **OpenAI**, **Anthropic (Claude)**, **Google (Gemini)**, any **OpenAI-compatible** endpoint, or a Home Assistant **AI Task** entity.

> See [docs/JARVIS_IMPROVEMENT_PLAN.md](docs/JARVIS_IMPROVEMENT_PLAN.md) for the v0.6.0 architecture and improvement plan.

## What Jarvis does

- **Suggests new automations from your habits.** Example: you switch the kitchen light on right after the kitchen motion sensor fires, but only after dark. Jarvis proposes a motion-triggered automation limited to that window.
- **Fixes automations that misbehave.** Examples: lights that stay on for hours because the off-automation only watches one of the room's sensors; an automation you switch off again within seconds in the daytime. The card shows the replay **Today** vs **With this change** side-by-side.
- **Fixes on request.** On any automation: *"it turns the light on during the day"*. Jarvis reads the automation, its last runs (traces), and what your devices did, and proposes a verified fix.
- **Sets things up on request.** Example: *"Use my new bedroom 4-way remote: up = on, down = off, left = brighter, right = dimmer, hold to keep dimming."* Pick the device and Jarvis maps its real button events into a fast, well-formed automation.
- **Closed-loop learning & post-apply health.** After you apply a suggestion, Jarvis watches how often it runs and whether you undo it, surfacing a live health pill (**Healthy**, **Needs attention**, **Monitoring**, **Disabled**, **Removed**) on the Applied tab.
- **1-click Rollback.** Undo a created, modified, deleted, or disabled automation right from its Applied card (or via `automation_advisor.decide` with `action: rollback`).
- **Learns from your feedback & edits.** Give 👍 / 👎 feedback (with optional reason tags like *Too aggressive*, *Wrong time*, *Keep manual*, *Already handled*) or edit proposals with **Edit YAML** / **Change with Jarvis** (*"only after 10 pm"*). Jarvis suppresses rejected patterns and distills your preferences into future runs.
- **Live streaming & Cancel.** Watch steps, thinking, and output stream in real time, and click **Cancel** anytime to stop an active run cleanly.
- **Explains every suggestion clearly.** **What it does** in plain words, **Why**, **Exactly** (generated from the YAML itself), calibrated confidence with tooltip breakdown, and replay metrics.
- **Real-time AI control (experimental, off by default).** Decision models switch lights directly from live sensor, time and weather state, instead of through automations. Turn it on in the **Live control** tab or with `switch.automation_advisor_ai_control`, and start with **shadow mode**, which only logs what it would do. Locks, alarms, garage doors and gates are never controlled. Choose who decides: the **local model**, or **Gemini Decision 2**, which decides whether to act, how bright, and how long after the last motion to switch off, and then whether it should become an automation. Details: [docs/realtime-gemini.md](docs/realtime-gemini.md), [docs/realtime-control.md](docs/realtime-control.md) and [docs/realtime-v2.md](docs/realtime-v2.md).

## Requirements

- **Home Assistant 2025.9 or newer**, any installation type. Tested on 2025.9.4 and 2026.10.4.
- **An AI provider** (optional for activity collection):
  - **Local:** Ollama, LM Studio, vLLM, llama.cpp, or any OpenAI-compatible server on your LAN.
  - **Cloud:** OpenAI, Anthropic (Claude), Google (Gemini), or OpenRouter/Groq via OpenAI-compatible URL.
  - **Home Assistant AI Task:** Any existing `ai_task.*` entity.
- **An admin account.** The Jarvis panel and WebSocket API are admin-only.

## Install

### 1. Get the integration into Home Assistant

**HACS:** HACS → ⋮ → Custom repositories → add this repository's URL as type **Integration** → install **Automation Advisor** → restart Home Assistant.

**Manual:**
1. Download `automation_advisor-<version>.zip` from the [latest release](../../releases/latest) and unzip it. This gives a folder `automation_advisor`.
2. Copy that folder into your Home Assistant configuration folder under `custom_components`, so that `config/custom_components/automation_advisor/manifest.json` exists.
   - **Home Assistant OS** (e.g. on a Raspberry Pi): use the **Samba share** add-on and connect from your computer. Step-by-step instructions: **[INSTALL_PI.md](INSTALL_PI.md)**.
   - **Container / Core:** copy it into the mounted `config` directory.
3. Restart Home Assistant (Settings → System → ⋮ → Restart).

### 2. Optional: Set up local AI with Ollama

On a computer with enough memory (Apple Silicon Mac with 16 GB+, or a PC with a recent GPU):

```bash
brew install ollama                       # macOS; see ollama.com for Linux/Windows
ollama pull gemma4:12b-it-q4_K_M          # about 8 GB
```

Home Assistant must be able to reach Ollama over the network. On a Mac, this repository's script starts Ollama listening on your network only while you want it (nothing starts at login):

```bash
scripts/ollama_lan.sh start               # prints the URL to use in Home Assistant
scripts/ollama_lan.sh stop                # when you are done
```

Elsewhere, start Ollama with `OLLAMA_HOST=0.0.0.0:11434 ollama serve`.

| Model | RAM while loaded | Notes |
|---|---|---|
| `gemma4:12b-it-q4_K_M` (recommended) | ≈ 9–10 GB | Best local balance: 3–5 ideas per analysis held up on replay |
| `qwen3.5:9b-q4_K_M` (for 16 GB machines) | ≈ 7 GB | Lighter footprint; fewer usable ideas |

### 3. Add Jarvis in Home Assistant

1. Settings → Devices & services → **Add integration** → **Automation Advisor** (Jarvis) → **This Home Assistant**.
2. Choose your **AI provider** directly in the setup flow:
   - **Ollama (local):** Enter your Ollama URL (e.g. `http://192.168.1.20:11434`), pick or type a model (`gemma4:12b-it-q4_K_M`), set context window (`16384`), and Jarvis tests the connection before saving.
   - **OpenAI / Anthropic / Google / OpenAI-compatible:** Enter your API key (and custom base URL for LM Studio/vLLM/OpenRouter) and model; Jarvis validates connectivity and available models.
   - **Home Assistant AI Task:** Auto-detects any `ai_task.*` entities already set up in Home Assistant.
   - **Disabled (no AI):** Collect activity logs now and configure an AI provider later.
3. If your local AI is not always on (e.g. Ollama on a laptop), open **Configure** and set **Analyse every** to `0`, so it only runs when you press **Analyse now**.
4. You can switch AI providers, rotate keys, enable **Anonymized** privacy mode, or update Remote HA credentials anytime via **Reconfigure** without losing your event archive or suggestion history.
5. Open **Jarvis** in the sidebar → click **Test AI** (optional) → **Analyse now**.

On its first run Jarvis reads up to 10 days of history from Home Assistant's recorder, so you do not start empty.

## Using Jarvis

| You want to … | Do this in the panel |
|---|---|
| Verify AI connectivity | Click **Test AI** in the provider bar to check local/cloud reachability inline. |
| Get suggestions from your habits | **Analyse now**. The live card shows steps, thinking, and answer; click **Cancel** anytime to stop. |
| Find specific suggestions | Use the search box or category dropdown on any tab without losing focus while typing. |
| Understand a suggestion | Read **What it does**, **Why**, **Exactly**, confidence tooltip, and **Today** vs **With this change** replay. |
| Copy or edit before accepting | **Copy YAML**, **Edit YAML**, or **Change with Jarvis** (*"wait 15 minutes instead"*). |
| Give feedback | Click 👍 or 👎 (with optional reason tags) on any card so Jarvis learns your preferences. |
| Apply or undo a suggestion | **Create & enable** / **Apply change**; on Applied cards, monitor the **Health** pill or click **Rollback**. |
| Fix an automation that misbehaves | **Ask Jarvis about an automation that doesn't work right**, or **Not working as expected?** on its Applied card. |
| Set up a new device or idea | **Set something up with Jarvis**; pick the device if it is about one. |
| Start over | **Clear all** removes suggestions and resets active suppressions; existing automations stay untouched. |

Applying a fix to an automation that already has a card in **Applied** updates that card and keeps its edit/fix history without creating duplicates.

## How it works

1. **Context-aware event archive (`collector.py`, `archive.py`).** Home Assistant's history API drops the *context* of a state change, which is the only way to distinguish a wall switch or app tap from an automation. Jarvis logs relevant devices with explicit causes (`manual`, `user`, `automation`, `other`) into a WAL-mode SQLite database (`.storage/automation_advisor.db`), backfilling from the recorder on startup.
2. **Statistics as Jarvis's analyst (`analysis.py`).** Mines sensor → action habits, auto-off opportunities, daily routines, overridden automations, lights left on, and broken automations. Findings become leads for the AI.
3. **Closed-loop learning (`learning.py`).** Evaluates post-apply run/undo health on accepted automations, suppresses semantically similar rejected/rolled-back patterns, extracts delay and time-window preferences from your edits, and calibrates confidence scores.
4. **Unified AI providers (`providers.py`, `llm.py`).** Streams directly from Ollama, OpenAI, Anthropic, Google Gemini, OpenAI-compatible endpoints, or HA AI Task with bounded timeouts, retry backoff, and JSON repair.
5. **Security & historical verification (`security.py`, `backtest.py`).** Every proposal must pass strict entity/device/area existence checks, template and unsafe-action blocking, Home Assistant's automation validator, and historical replay before appearing in the panel.
6. **Review & diagnostics (`websocket.py`, `diagnostics.py`).** Admin-only panel and WebSocket API, persistent notifications, `sensor.automation_advisor_pending_suggestions`, and secret-redacted HA diagnostics download.

## Settings (Configure & Reconfigure)

| Option | Default | Notes |
|---|---|---|
| AI provider | None (or detected AI Task) | `ollama`, `openai`, `anthropic`, `google`, `openai_compatible`, `ha_ai_task`, or `none` |
| Privacy mode | `standard` | `anonymized` pseudonymizes `person.*` and `device_tracker.*` before sending prompts |
| Analyse every | 24 h | `0` = only when you press **Analyse now** |
| Look back over | 14 days | Longer catches weekly habits, reacts more slowly to change |
| Minimum times a pattern must happen | 5 | Also requires ≥ 3 different days |
| Minimum confidence | 0.6 | Share of your manual actions a pattern must explain |
| Undo window | 90 s | Reversing an automation within this counts as undoing it |
| Keep dismissed suggestions for | 30 days | Restorable, and not re-suggested, meanwhile |
| Ignore these entities | – | Never logged or suggested |
| Notify me about new suggestions | on | Persistent notification when new suggestions arrive |
| Allow changes on connected HA | off | Only for remote Home Assistant mode |
| Test mode: ignore existing automations | off | Designs as if you had no automations (for evaluation) |

Services: `automation_advisor.run_analysis` and `automation_advisor.decide` (`suggestion_id`, `action`: `accept` / `modify` / `delete` / `disable` / `rollback` / `dismiss` / `restore`).

## Privacy

- **Without an AI provider**, everything stays inside Home Assistant.
- **With a local provider** (Ollama, LM Studio, vLLM, llama.cpp on your LAN), prompts never leave your home network.
- **With a cloud provider** (OpenAI, Anthropic, Google), Jarvis sends a compact digest (`<home_context>`): entity IDs, sanitized names/areas, automations, statistical leads, learned preferences, and room-level timelines.
- **With Gemini live control** (off by default), the state of a room goes to Google each time something happens there: room and device names, what is on, which rooms are occupied, how many people are home (not who), time, weather, your written wishes and recent changes. Entity IDs are not sent with these. If your own AI is not set up or fails, Gemini Helium writes the automations, and that does send the device list with entity IDs; it can be switched off in **Gemini settings**. On Google's free tier this may be used to improve its products. Anonymized mode does not change room and device names.
- **Anonymized Privacy Mode:** Set **Privacy mode** to **Anonymized** in Configure/Reconfigure to replace `person.*` and `device_tracker.*` IDs and names with reversible pseudonyms (`person.person_1`, `device_tracker.tracker_1`) before prompts leave Home Assistant. Jarvis maps them back locally before validating and replaying suggestions.

## Limits and good to know

- **Only automations made in the UI can be edited or deleted.** These live in `automations.yaml`, including everything Jarvis creates. YAML-package automations can only be turned off; fixes for them are offered as new automations.
- **Button set-ups are tuned for speed** (`restart` mode, `transition: 0`, hold-to-dim loops) and cannot be replayed from past history because button events are stateless.
- **5-second device report echo:** Home Assistant attributes a device's immediate state report to the calling automation context; Jarvis accounts for manual undos cleanly.
- **"Manual" means "not from Home Assistant".** External hub schedules appear as manual actions.

## Optional: try it without installing it in your Home Assistant

You can run Jarvis in a separate, private Home Assistant on your Mac that **connects to your real Home Assistant read-only**:

```bash
<repo>/scripts/mac_advisor.sh   # opens http://localhost:8124
```

On your real Home Assistant, create a Long-Lived Access Token (Profile → Security), then add **Automation Advisor** → **Another Home Assistant on my network** on the Mac instance. Enable **Allow changes on the connected Home Assistant** in Options only after taking a backup.

## Security and license

See [SECURITY.md](SECURITY.md) for security protections and private vulnerability reporting. MIT licensed, see [LICENSE](LICENSE).

## Development

```bash
uv venv --python 3.13 .venv
uv pip install --python .venv "pytest-homeassistant-custom-component==0.13.281" \
    "home-assistant-frontend==20250903.5" ollama "pycares<5"
.venv/bin/python -m pytest tests -q
```

Repository layout (`custom_components/automation_advisor/`):

| File | Purpose |
|---|---|
| `security.py` | SSRF URL validation, secret redaction, prompt sanitization, unified safety/config validation |
| `providers.py` | Unified local & cloud AI providers (Ollama, OpenAI, Anthropic, Google, OpenAI-compatible, HA AI Task) |
| `learning.py` | Closed-loop post-apply outcome tracking, feedback store, semantic suppression, confidence calibration |
| `diagnostics.py` | Secret-redacted Home Assistant diagnostics export |
| `analysis.py` | Pure-Python pattern mining & diagnosis |
| `backtest.py` | Pure-Python historical replay & parameter tuning |
| `digest.py` | Home context builder with `<home_context>` isolation, privacy anonymization, and learning summary |
| `describe.py` | Plain-English automation config describer |
| `llm.py` | AI prompt orchestration, revision rounds, fixes, and button mapping |
| `archive.py` | WAL-mode SQLite event archive with busy timeout & schema versioning |
| `collector.py` | Live event & automation context collector + recorder backfill |
| `automations.py` | Atomic `automations.yaml` CRUD + HA reload/validation |
| `sources.py` | Local and SSRF-hardened Remote Home Assistant sources |
| `manager.py` | Lifecycle, scheduling, task cancellation, rollback, learning integration |
| `realtime/` | Live control: engine and safety guards, local model, Gemini decisions (`brain.py`, `tree.py`, `handoff.py`) |
| `websocket.py` | Admin-only WebSocket API |
| `config_flow.py` | Guided multi-provider setup, Reconfigure flow, and Options flow |
| `frontend/` | Zero-build Jarvis web component (`automation-advisor-panel.js`) |

Build a release zip:

```bash
cd custom_components && zip -r ../automation_advisor-$(python3 -c "import json;print(json.load(open('automation_advisor/manifest.json'))['version'])").zip automation_advisor -x "*/__pycache__/*"
```

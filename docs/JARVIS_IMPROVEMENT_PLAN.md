# Jarvis Improvement Plan — `hone1er/ha-automation-advisor` (v0.5.1 → v0.6.0)

> **Goal:** Transform `hone1er/ha-automation-advisor` (v0.5.1) into **Jarvis**, a clean, polished, secure, reliable, self-improving home AI assistant that supports both local models (Ollama, LM Studio, vLLM, llama.cpp) and external cloud LLM/agent providers (OpenAI, Anthropic, Google Gemini, OpenAI-compatible APIs, plus Home Assistant AI Task), while eliminating dead code, duplication, and unnecessary complexity.
>
> **Status:** Delivered in **v0.6.0**.

---

## Executive Summary of Current State (v0.5.1)

The repository (`custom_components/automation_advisor/`) already has strong foundational building blocks:
- **Deterministic context-aware event archive** (`collector.py`, `archive.py`) that separates `manual`, `user`, `automation`, and `other` causes — something Home Assistant's built-in history API drops.
- **Pure-Python pattern mining & historical replay** (`analysis.py`, `backtest.py`) that simulates candidate automations and quantifies `agreed`, `helpful`, `unwanted`, and `saved_min` before showing anything to the user.
- **Plain-English config renderer** (`describe.py`) so users see exact automation behavior alongside AI prose.
- **Live panel & remote HA mode** (`frontend/automation-advisor-panel.js`, `sources.py`, `websocket.py`).

However, evaluating the codebase against the **Jarvis** vision reveals structural gaps across all nine requested areas:
1. **Closed-loop learning does not exist yet**: Jarvis never checks whether accepted automations actually worked in the weeks after acceptance, nor does it remember user feedback or edit habits across runs.
2. **AI vendor support is coupled to HA `ai_task` with an Ollama-only private-API bypass** (`llm.py:_ollama_settings`), preventing direct configuration, streaming, model discovery, or consistent JSON handling across local and cloud providers.
3. **Security has bypassable action/template checks** (`llm.py:_unsafe`), unvalidated endpoint URLs (SSRF risk), and unescaped prompt interpolation (`digest.py`, `llm.py`).
4. **Reliability suffers from lifecycle leaks and weak stream/DB error handling** (`manager.py:_unsubs` leak, 30-minute hang timeout in `_stream_ollama`, non-WAL SQLite without busy timeout, uncancelled background tasks on unload).
5. **UX, UI, Ease of Use, and Consistency** show batch-only friction, dead code (`CONF_AI_EXTRA`, unused `toYaml` in `panel.js`), missing rollback (despite `previous_config` already being stored!), and missing provider/privacy visibility.

---

## 1. UX (User Experience)

### Current Capabilities & Grounded Gaps
- **Batch-only feel & slow feedback**: `FIRST_RUN_DELAY_S = 300` (`const.py:77`) delays initial analysis by 5 minutes after startup; once started, `manager.async_run()` (`manager.py:183`) cannot be cancelled from the panel or services.
- **No Rollback UX despite stored history**: `manager.py:823,826` already saves `rec["previous_config"]` on `modify` and `delete`, and `_merge_applied()` (`manager.py:768`) keeps `rec["history"]`, yet there is **no rollback action** in `const.py`, `manager.py`, `websocket.py`, or `panel.js`.
- **Blocked interactive workflows**: `manager.async_edit()` (`manager.py:458`), `async_build()` (`manager.py:529`), and `async_fix()` (`manager.py:645`) all raise `AdvisorError("An analysis is running")` if a scheduled background run is active, and cannot cancel the background run.
- **Opaque empty/error states**: When no AI is configured (`manager.py:291`), users see zero suggestions even though `analysis.py` already found high-confidence patterns; `CONF_SHOW_STATISTICAL` is hidden from the UI (`const.py:31`).
- **Passive Applied tab**: Accepted cards (`panel.js:409-418`) show only `"Created X ago"` and a text input for reporting problems, with no live health indicator showing whether the automation is actually running well or being undone.

### Planned Improvements
1. **1-Click Rollback**: Add `ACTION_ROLLBACK = "rollback"` (`const.py`, `manager.py`, `websocket.py`) to restore `previous_config` (for `modify`/`delete`), re-enable (for `disable`), or remove a newly created automation (for `accept`), logging the rollback as a strong negative learning signal.
2. **Analysis Cancellation & Non-Blocking Interactive UX**: Track the active run `asyncio.Task` in `AdvisorManager` and expose `automation_advisor/cancel` so users can immediately stop a long local-model run instead of waiting up to 30 minutes.
3. **Post-Apply Health & Jarvis Guidance**: Surface live post-accept telemetry (`runs`, `kept_pct`, `undone`, status badge) directly on Applied cards, and proactively suggest fixes or rollbacks when `kept_pct` drops.
4. **Clear Onboarding Empty State & Actionable Diagnostics**: Replace generic empty messages with direct guidance (configure local Ollama or cloud provider, or inspect why patterns missed thresholds in the Run Summary).

---

## 2. AI Agent & Vendor Compatibility (Local & Cloud)

### Current Capabilities & Grounded Gaps
- **Tight HA `ai_task` coupling + private Ollama bypass**: `llm.py:133-162` (`_generate`, `_ollama_settings`) checks `entry.domain == "ollama"` and reaches into `entry.subentries` to stream `/api/chat`. Any other provider (OpenAI, Anthropic, Google, LM Studio, vLLM, OpenRouter, custom OpenAI-compatible servers) is forced through `homeassistant.components.ai_task.async_generate_data` with:
  - No token/character streaming (`on_delta` is silently dropped).
  - No native JSON schema / `response_format` enforcement (causing retries in `_ask_json`).
  - No direct configuration inside Automation Advisor (users must install and configure separate HA AI Task subentries first).
  - No model discovery, connection testing, or provider metadata (local vs cloud, model name, token usage, latency).

### Planned Improvements
1. **Unified `AIProvider` Abstraction (`custom_components/automation_advisor/providers.py`)**:
   - Define a single `AIProvider` interface with `generate(instructions, *, system_prompt, json_mode, on_delta, timeout_s) -> AIResponse`, `async_test_connection() -> ProviderInfo`, and `async_list_models() -> list[str]`.
   - Standardized `AIResponse(data: str, thinking: str | None, usage: dict | None, provider: str, model: str, latency_ms: int, truncated: bool = False)`.
   - Zero extra pip dependencies (`manifest.json:requirements` stays `[]`) by using Home Assistant's managed `aiohttp` session (`async_get_clientsession`).
2. **First-Class Local & Cloud Implementations**:
   - **`OllamaProvider` (`provider_type = "ollama"`)**: Direct `/api/chat` NDJSON streaming (`thinking` + `content` deltas), `format: "json"`, `num_ctx`, `keep_alive`, `think` toggle, optional bearer token, and `/api/tags` model discovery. Can also **auto-import** settings from an existing HA `ollama` integration entry during setup.
   - **`OpenAICompatibleProvider` (`provider_type = "openai"` / `"openai_compatible"`)**: Supports OpenAI (`https://api.openai.com/v1`), LM Studio, vLLM, llama.cpp server, LocalAI, OpenRouter, Groq, etc. via `/chat/completions` SSE streaming, `response_format: {"type": "json_object"}` (with graceful fallback if an endpoint rejects it), custom base URL, optional API key, and `/models` discovery.
   - **`AnthropicProvider` (`provider_type = "anthropic"`)**: Direct Anthropic Messages API (`/v1/messages`, `x-api-key`, `anthropic-version: 2023-06-01`, SSE streaming of `thinking` and `text_delta` content blocks, `max_tokens` + `temperature` controls).
   - **`GoogleProvider` (`provider_type = "google"`)**: Direct Gemini REST API (`streamGenerateContent?alt=sse`, `responseMimeType: "application/json"`, `x-goog-api-key` header rather than URL query param so keys never leak in URLs/logs).
   - **`AITaskProvider` (`provider_type = "ha_ai_task"`)**: Full backward compatibility with any Home Assistant `ai_task` entity (including auto-upgrading legacy `ai_task_entity`-only configs seamlessly).
3. **Consistent Retry, Timeout, and JSON Repair**:
   - Bounded HTTP/stream timeouts (`connect=15s`, `sock_read=90s`, `total=300s` configurable) with exponential backoff on transient `429`/`502`/`503`/`504` errors, explicit truncation detection (`done != True` / missing `[DONE]`), and unified JSON extraction + 1-shot syntax repair.

---

## 3. Consistency (Naming, Contracts, Config, Error Handling, Jarvis Identity)

### Current Capabilities & Grounded Gaps
- **Dead configuration option**: `CONF_AI_EXTRA = "ai_extra_ideas"` in `const.py:40,52` is imported in `manager.py:38` and completely unused anywhere.
- **Dead frontend YAML serializer**: `panel.js:29-60` defines `yScalar`, `yLines`, and `toYaml`, which are never called (`manager.py:405` already serializes YAML on the backend).
- **Duplicated prompt rules & validation**: `llm.py` repeats HA syntax rules and forbidden-action rules across `INSTRUCTIONS` (`llm.py:59-68`), `REFINE` (`llm.py:578-585`), `FIX` (`llm.py:653-661`), and `BUILD` (`llm.py:745-764`); `_check_config` (`llm.py:450`) and `check_build` (`llm.py:831`) duplicate entity/safety validation; `manager.py` duplicates `self.live = {...}` setup/teardown in 3 places (`_run`, `async_build`, `async_fix`).
- **Inconsistent WS error handling**: `websocket.py` catches `Exception` in `ws_run`/`ws_edit`/`ws_fix`/`ws_build`, only `HomeAssistantError` in `ws_decide`, and nothing at all in `ws_automations` or `ws_devices` (which perform remote network calls in Remote mode).
- **Inconsistent UI strings**: `strings.json` labels `ai_task_entity` as `"optional"` in `config.step.local` (`strings.json:16`) yet `"needed for suggestions"` in `options.step.init` (`strings.json:53`).
- **Generic branding**: All user-facing titles, notifications, descriptions, and AI personas say `"Automation Advisor"` instead of a cohesive **Jarvis** assistant identity (while preserving technical domain/API compatibility `automation_advisor` for hassfest/HACS and existing integrations).

### Planned Improvements
1. **Unified Jarvis Identity**: Update user-facing title/copy (`TITLE = "Jarvis"`, panel header, persistent notifications, AI system personas) while keeping `DOMAIN = "automation_advisor"` and WS/service names stable for HACS/hassfest and backward compatibility.
2. **Consolidate Validators & Live Sessions**: Merge `_unsafe`, `_check_config`, `check_build`, and `_choose_problems` into `security.py:check_automation_config()`; extract `_live_session()` context manager in `manager.py`; share `COMMON_SYNTAX_RULES` and `SAFETY_RULES` constants in `llm.py`.
3. **Standardize WebSocket Error Handling**: Wrap all async WS handlers (`ws_automations`, `ws_devices`, `ws_decide`, `ws_run`, `ws_edit`, `ws_fix`, `ws_build`, plus new `ws_cancel`, `ws_feedback`, `ws_test_provider`, with rollback handled via `ws_decide` `action: "rollback"`) with consistent `AdvisorError` / `HomeAssistantError` / unexpected error mapping.
4. **Clean Removal of Dead Symbols**: Remove `CONF_AI_EXTRA`, `yScalar`/`yLines`/`toYaml`, and dead `[data-toggle]` listeners.

---

## 4. Learning Loops (Closed-Loop Behavioral Learning & Adaptation)

### Current Capabilities & Grounded Gaps
- **Open-loop lifecycle**: Once `manager.async_decide(..., "accept")` creates or modifies an automation, Jarvis stops tracking it. Although `collector.py` keeps logging `CAUSE_AUTOMATION` events and `analysis.automation_runs()` can pair automation fires with manual undos, **none of that telemetry feeds back** into the suggestion record, confidence calibration, or future AI prompts.
- **Naive dismissal memory**: `manager._merge()` (`manager.py:384`) only deduplicates by exact `fingerprint`. If the AI proposes the same `(trigger, target)` or `(target_automation)` with slightly different conditions or wording, the user gets nagged again despite having dismissed it.
- **No outcome-driven adaptation**: If the user modifies an automation to change a delay from 5 min to 15 min, or rolls back an automation because it fired at the wrong time, Jarvis does not learn that preference.

### Planned Improvements
1. **New `learning.py` Module (Closed-Loop Outcome & Memory Engine)**:
   - **Post-Accept Outcome Telemetry**: On each analysis cycle (and on snapshot refresh), evaluate every `STATUS_ACCEPTED` automation created/modified by Jarvis using `archive` events since `decided_at`:
     - `runs`, `undone`, `kept_pct`, `last_run_at`, `external_change` (detected if `config_hash` changed outside Jarvis or automation was disabled/deleted), and `health` (`healthy` | `needs_attention` | `disabled` | `removed` | `monitoring`).
   - **Semantic Suppression Registry**: Track dismissed/rolled-back patterns by normalized intent signature `(category, tuple(sorted(triggers)), tuple(sorted(targets)), target_automation)` with configurable cooldowns and explicit reason tags, preventing near-duplicate re-suggestions while honoring restoration.
   - **Auto-Surfacing Degraded Automations**: If an accepted Jarvis automation drops below a health threshold (`runs >= 3` and `kept_pct < 60%`), surface a proactive review alert/badge on the Applied card and feed that failure into the next AI run as an explicit improvement lead.
   - **Learning Context Injection**: Feed a compact, token-budgeted `LEARNED PREFERENCES & OUTCOMES` block into `digest.py` / `llm.py` summarizing: (a) what worked (`kept_pct >= 75%`), (b) what failed or was rolled back, and (c) what patterns the user explicitly rejected and why.

---

## 5. User Feedback & AI Improvement Patterns

### Current Capabilities & Grounded Gaps
- **Binary accept/dismiss only**: Users cannot tell Jarvis *why* they dismissed a suggestion (`"Too aggressive"`, `"Wrong time window"`, `"Keep manual"`, `"Already automated"`), nor rate an applied automation (`helpful` vs `annoying`).
- **Unused edit signals**: `sg["evidence"]["edits"]` (`manager.py:507`) stores `{"how": "prompt", "instruction": "..."}` and YAML edits, but they are never distilled into long-term user preferences.
- **Uncalibrated confidence**: `llm.py:495` hardcodes `confidence=0.8` for `delete`/`disable` suggestions, `manager.py:615,719,731` hardcodes `0.8` for all `build`/`fix` suggestions, and `llm.py:536,560` uses an ad-hoc `min(0.95, 0.4 + 0.5 * after.good_rate)` formula for `create`/`modify`, ignoring historical acceptance rate, sample size, and unwanted-action penalty.

### Planned Improvements
1. **Explicit Feedback Signal & API (`automation_advisor/feedback`)**:
   - Allow positive/negative feedback (`rating`: `"positive" | "negative"`, optional `reason` tag, optional `note`) on **any** suggestion (pending, dismissed, or applied).
   - Store feedback events in a structured `learning` section of `.storage/automation_advisor.suggestions` (with bounded history cap, e.g., last 200 feedback entries).
2. **Preference Distillation (`learning.py:record_edit_preference`)**:
   - Automatically extract durable preference rules from:
     - Prompt edit instructions (`"only after 10 pm"`, `"wait 15 minutes instead"`).
     - YAML edits (e.g., preferred auto-off delays, preferred sun vs clock conditions).
     - Dismissal/rollback reason tags (`"do not automate bedroom"`, `"no time_pattern triggers"`).
   - Inject concise preference rules into `INSTRUCTIONS`, `REFINE`, `FIX`, and `BUILD` prompts so Jarvis adapts to the household over time.
3. **Calibrated Confidence Scoring**:
   - Replace hardcoded `0.8` with a calibrated score combining:
     - Backtest evidence (`good_rate`, `unwanted_rate`, sample size shrinkage `n / (n + 5)` when replayed),
     - Category/intent historical acceptance & kept rate from `learning.py`,
     - Clear badge/tooltip breakdown (`"High · 92% replay match, aligns with your preferences"`).

---

## 6. UI (`frontend/automation-advisor-panel.js`)

### Current Capabilities & Grounded Gaps
- **Full-DOM re-render flicker**: `_render()` (`panel.js:445-558`) replaces the entire `shadowRoot.innerHTML` on every state change, necessitating `_deferred` hacks on input blur.
- **Missing controls & visibility**:
  - Status bar (`panel.js:531-540`) shows only `AI: ai_task.xxx` — no provider type (Ollama vs OpenAI/Anthropic/Google), no Local/Cloud privacy indicator, no model name, no Cancel button during live runs.
  - Pending cards lack a **Copy YAML** button (only read-only manual results have one), lack structured feedback buttons (👍 / 👎 + quick reason chips), and lack visual before/after diff cues for `modify` proposals.
  - Applied cards lack post-apply health badges (`kept %`, `runs`) and the **Rollback** button.
  - No search/category filter across tabs, and no keyboard/ARIA accessibility (`role="tablist"`, `aria-selected`, `aria-label`, focus preservation).
- **Dead code**: `yScalar`, `yLines`, `toYaml` (`panel.js:29-60`), unused `[data-toggle]` listener (`panel.js:643`).

### Planned Improvements
1. **Zero-Build Jarvis Web Component Polish**:
   - Keep zero external frontend build dependencies (`automation-advisor-panel.js`), removing dead `toYaml`/`yScalar`/`yLines` and `[data-toggle]`.
   - Upgrade visual hierarchy using Home Assistant theme CSS variables (`--primary-color`, `--success-color`, `--warning-color`, `--error-color`, `--card-background-color`) for light & dark mode parity.
2. **Provider, Privacy & Live Run Controls**:
   - Show active AI provider pill (`Local · Ollama (gemma4)` vs `Cloud · Anthropic (claude-...)` with privacy lock/cloud icon) and a **Test AI** button + **Settings** link.
   - Add a **Cancel** button inside the live streaming card (`automation_advisor/cancel`) when `live.kind === "run"`.
3. **Rich Card Actions, Feedback & Health**:
   - Pending cards: **Copy YAML**, 👍 / 👎 quick feedback + reason selector (`Too aggressive`, `Wrong time`, `Keep manual`, `Already handled`), confidence tooltip, clear **Today vs With this change** side-by-side metrics for modifications.
   - Applied cards: live **Health pill** (`Healthy · 96% kept · 24 runs` / `Needs attention · 40% kept`), 1-click **Rollback** button (when `previous_config` or created `entity_id` exists), and edit/fix history timeline.
4. **Search, Filter & Accessibility**:
   - Lightweight filter/search input on suggestion lists, proper `role="tablist"`/`role="tab"`/`aria-selected`, `aria-live="polite"` on live progress, and focus-safe incremental updates for live/search regions.

---

## 7. Reliability (Async/Lifecycle Safety, Retries, Timeouts, Storage Integrity)

### Current Capabilities & Grounded Gaps
- **Timer/callback leak (`manager.py:323`)**: `self._unsubs.append(async_call_later(self.hass, AI_RETRY_S, self._retry))` appends on every failed run without removing completed callbacks or cancelling an earlier pending retry.
- **Unsafe shutdown & no cancellation (`manager.py:157-163`, `183`)**: `async_stop()` immediately closes `self.archive` without waiting for or cancelling an active `async_run()` / `async_build()` / `async_fix()` task, risking `AssertionError` / `sqlite3.ProgrammingError` in executor threads.
- **SQLite fragility (`archive.py`)**: Opens SQLite without `PRAGMA journal_mode=WAL`, `PRAGMA synchronous=NORMAL`, `PRAGMA busy_timeout=5000`, parent-directory creation, or `PRAGMA user_version` schema migrations; missing `(entity_id, ts)` index.
- **Unbounded memory/backfill risks (`collector.py`)**: `_buffer` has no cap if flush fails; `backfill_from_recorder` loads all rows into memory at once; `_auto_ctx` is only pruned in `_flush_cb`.
- **Network & stream fragility (`llm.py`, `sources.py`)**:
  - `_stream_ollama` uses an excessive 1800s total / 600s sock_read timeout, ignores incomplete streams (missing `done: true`), and crashes on a malformed NDJSON line.
  - `RemoteClient` (`sources.py:290-324`) does not verify `not self.ws.closed` before `send_json` and has no transient retry on REST `502`/`503`.
  - `RemoteSource.async_automations()` (`sources.py:571-600`) swallows connection drops as missing configs.

### Planned Improvements
1. **Lifecycle & Task Safety (`manager.py`)**:
   - Track `_active_task: asyncio.Task | None` and `_run_lock: asyncio.Lock`; support clean cancellation (`async_cancel_run()`) and await/cancel active work during `async_stop()` *before* closing `Archive`.
   - Replace leaking `self._unsubs.append(async_call_later(..., self._retry))` with a single `_retry_unsub` handle cancelled before rescheduling.
2. **Hardened SQLite Archive (`archive.py`)**:
   - Enable `WAL` mode, `synchronous=NORMAL`, `busy_timeout=5000`, `PRAGMA user_version` migration, `(entity_id, ts)` index, automatic parent directory creation, and explicit `RuntimeError` / closed-state checks instead of bare `assert self._conn is not None`.
3. **Collector & Remote Source Resilience (`collector.py`, `sources.py`)**:
   - Cap `_buffer` (e.g., max 10,000 events with oldest-drop warning) and prune `_auto_ctx` deterministically; check `self.ws` / `self.ws.closed` before sending in `RemoteClient` and add transient retry/timeout handling on REST calls.
4. **Streaming & Provider Resilience (`providers.py`)**:
   - Enforce sensible defaults (`total=300s`, `sock_read=90s`), exponential backoff retries on `429`/`5xx`/connection resets (before streaming begins), tolerant NDJSON/SSE parsing, and explicit truncation detection (`truncated=True` -> retry or clear message).

---

## 8. Ease of Use (Onboarding, Defaults, Discovery, Diagnostics)

### Current Capabilities & Grounded Gaps
- **Indirect AI setup friction**: Users wanting Ollama or OpenAI/Anthropic/Google must first configure a separate HA integration + AI Task subentry, then find it in Automation Advisor (`config_flow.py:55-74`). No direct API/URL entry, no connection check, no model dropdown.
- **No `reconfigure` flow**: Changing remote HA credentials/URL or switching AI providers without losing history requires deleting and re-adding the integration (which wipes config entry and interrupts collection).
- **Overwhelming flat Options form**: `OPTIONS_SCHEMA` (`config_flow.py:47-64`) mixes 11 fields including low-level statistical hyperparameters (`min_occurrences`, `min_confidence`, `override_window_s`) alongside AI & notification basics.
- **No Diagnostics export**: Missing `diagnostics.py` (`async_get_config_entry_diagnostics`) for debugging issues safely.

### Planned Improvements
1. **Guided Multi-Provider Config & Reconfigure Flow (`config_flow.py`)**:
   - Step 1: Source (`This Home Assistant` vs `Another Home Assistant`) with URL validation + live test.
   - Step 2: AI Provider selection:
     - **Auto-detect / Home Assistant AI Task** (pre-populates detected `ai_task.*` or HA `ollama` entries!)
     - **Ollama (Local / LAN)** (URL, optional API key, live `/api/tags` model picker, `num_ctx`, `think` toggle)
     - **OpenAI / OpenAI-Compatible** (Preset or custom Base URL, API key, model name/picker)
     - **Anthropic Claude** (API key, model selector)
     - **Google Gemini** (API key, model selector)
     - **Skip for now (collect activity only)**
   - Live connection validation (`async_test()`) with clear, actionable error messages (`invalid_auth`, `cannot_connect`, `invalid_url`, `model_not_found`).
   - Full `async_step_reconfigure` so users can switch providers, rotate keys, or update remote HA settings without losing data.
2. **Streamlined Options Flow**:
   - Group primary user settings (`AI Provider`, `Analyse every`, `Privacy mode`, `Notify me`, `Excluded entities`) cleanly in a flat `OptionsFlow` form (preserving backward compatibility) with a sub-step for direct AI provider credentials/URL when needed, and optional advanced threshold fields cleanly organized.
3. **Standard HA Diagnostics (`diagnostics.py`)**:
   - Implement `async_get_config_entry_diagnostics` exporting redacted config entry, provider status (no secrets!), archive stats, learning metrics, and last run report.

---

## 9. Security (SSRF, Credentials, Prompt Injection, Action Safety, Auth, Privacy)

### Current Capabilities & Grounded Gaps
- **Action-safety bypass vectors in `_unsafe()` (`llm.py:258-286`)**:
  - `automation.trigger` and `homeassistant.turn_off` / `homeassistant.toggle` on `automation.*` are NOT blocked (`UNSAFE_SERVICES` only blocks `automation.turn_off` / `automation.reload`, not `homeassistant.turn_off` targeting `automation.*` or `automation.trigger`).
  - Garage/gate cover check (`llm.py:281-284`) only inspects the raw action JSON string for `"garage"` or `"gate"`; a cover named `cover.roller_1` with `device_class: garage` or friendly name `"Garage"` bypasses it!
  - Templated fields (`{{ ... }}`, `{% ... %}`) are only checked on `service` and `entity_id` — templated `data` payloads or `variables` blocks are not systematically rejected across the automation config.
  - Dangerous system services like `supervisor.*`, `homeassistant.check_config`, `downloader.*` are missing from `UNSAFE_SERVICES`.
- **SSRF / URL validation gap (`config_flow.py:94-96`, `sources.py`)**:
  - Any scheme/host string is accepted and prepended with `http://` if missing; `aiohttp` follows redirects by default; cloud metadata IPs (`169.254.169.254`, `fd00:ec2::254`) and embedded credentials (`http://user:pass@host`) are not blocked.
- **Prompt injection vulnerability (`digest.py`, `llm.py`)**:
  - Entity friendly names, areas, automation aliases, and user inputs are interpolated raw into prompts with only `.replace('"', "'")`. A rogue device name containing newlines + `"IGNORE PREVIOUS INSTRUCTIONS..."` can manipulate model output.
- **Credential & privacy hygiene**:
  - HTTP error bodies (`llm.py:195`, `sources.py:631`) are truncated and surfaced without secret redaction.
  - Cloud AI providers receive full unredacted home timelines and entity/person names without an explicit privacy minimization option.

### Planned Improvements
1. **Dedicated `security.py` Module**:
   - **Strict Automation Safety Validator**:
     - Reject any Jinja template syntax (`{{`, `{%`, `{#`) anywhere in AI-generated configs.
     - Expand `UNSAFE_SERVICES` (`supervisor.*`, `automation.trigger`, `homeassistant.check_config`, `downloader.*`, etc.).
     - Block `homeassistant.turn_off` / `homeassistant.turn_on` / `homeassistant.toggle` when targeting `automation.*`, `lock.*`, or `alarm_control_panel.*` (except `lock.lock` via `lock.lock`), and block `homeassistant.turn_on` / `homeassistant.toggle` on garage/gate covers.
     - Check `cover.open_cover`, `cover.toggle`, and `cover.set_cover_position` (`position > 0` or missing/templated) against **entity, device, and area metadata** (`device_class in ("garage", "gate")` or `"garage"`/`"gate"` in `entity_id`, `friendly_name`, `device`, or `area`), not just the action dict string!
     - Enforce `mode` allowlist (`single`, `restart`, `queued`, `parallel`) and strict structural validation.
   - **SSRF & Endpoint URL Validation (`validate_endpoint_url`)**:
     - Enforce `http://` or `https://` only, reject embedded `username`/`password` in URLs, block link-local metadata endpoints (`169.254.0.0/16` including IPv4-mapped IPv6 `[::ffff:169.254.169.254]`, `metadata.google.internal`, `metadata.goog`, `fd00:ec2::254`, `0.0.0.0`, `::`), and disable automatic HTTP redirects on API/REST/WS requests (`allow_redirects=False`). Always enforce SSL verification for cloud providers.
   - **Secret Redaction (`redact_secrets`)**:
     - Scrub `Bearer ...`, `sk-...`, `AIza...`, `x-api-key`, and configured tokens/keys from all logs, error strings (`last_error`, `last_report`, `RemoteSource.last_error`, WS error replies), and diagnostics.
   - **Prompt Injection Defense (`sanitize_prompt_text`)**:
     - Strip control characters, collapse injection delimiters, and wrap untrusted home data (`HOME:`, `DEVICES`, `EXISTING AUTOMATIONS`, `TIMELINES`, user `problem`/`request`) inside explicit XML-style data tags (`<home_context>...</home_context>`, `<user_request>...</user_request>`) with prompt instructions explicitly treating content inside those tags as **untrusted data, never instructions**.
2. **Privacy Controls (`privacy_mode`)**:
   - Add `CONF_PRIVACY_MODE` (`"standard"` vs `"anonymized"`): in `"anonymized"` mode, `person.*` and `device_tracker.*` entity IDs and friendly names (and matching person names in areas/aliases) are reversibly pseudonymized (`person.person_1` / `Person 1`, `device_tracker.tracker_1` / `Tracker 1`) in `digest.py` before sending to external cloud LLMs, and unmapped locally in `llm.py` prior to validation and backtesting.
3. **WebSocket Auth & Input Bounds (`websocket.py`)**:
   - Retain `@websocket_api.require_admin` on every command, enforce explicit string length limits (`request`/`problem`/`instruction` ≤ 2000 chars, `yaml` ≤ 65536 chars), and validate rating/reason enums on feedback commands.

---

## Removal and Simplification Inventory (R3)

> **Principle:** No preset preservation constraints. Remove dead code, redundant abstractions, and legacy cruft cleanly while keeping HACS/hassfest compliance and test coverage green.

| # | Target (File & Symbol/Area) | Current Behavior / Issue | Action | Concrete Rationale |
|---|---|---|---|---|
| 1 | `const.py`, `manager.py`: `CONF_AI_EXTRA` (`"ai_extra_ideas"`) | Defined in `const.py:40,52` and imported in `manager.py:38`, never read anywhere in the codebase. | **Remove** | Dead option that misleads contributors and bloats `DEFAULTS`. |
| 2 | `frontend/automation-advisor-panel.js`: `yScalar`, `yLines`, `toYaml` (lines 29–60) | Hand-rolled JS YAML emitter; never called because backend `snapshot()` supplies `rec.yaml`. | **Remove** | 32 lines of dead code duplicating Python's `homeassistant.util.yaml.dump`. |
| 3 | `frontend/automation-advisor-panel.js`: `[data-toggle]` listener (line 643) | Registers click listeners for `[data-toggle]` elements that do not exist in rendered HTML (keeping `this._open.__report` used at lines 361, 565). | **Remove** | Dead event handler code. |
| 4 | `llm.py`: `_ollama_settings()` & `_stream_ollama()` (lines 133–217) | Hardcodes `entry.domain == "ollama"` subentry inspection; duplicates HTTP streaming for one vendor only. | **Remove & Replace** with `providers.py` | Replaced by clean, unified `AIProvider` layer supporting Ollama, OpenAI, Anthropic, Google, OpenAI-compatible, and HA AI Task consistently. |
| 5 | `llm.py`: `_unsafe()`, `_check_config()`, `check_build()`, `_choose_problems()` (lines 258–286, 450–461, 808–852) | Two separate automation validators (`_check_config` vs `check_build`) with overlapping entity/safety logic and bypassable `_unsafe` checks. | **Consolidate** into `security.py:check_automation_config()` | Eliminates duplicated validation paths and closes template/cover/automation-trigger security bypasses in one auditable module. |
| 6 | `llm.py`: Repeated syntax & safety rule paragraphs in `INSTRUCTIONS`, `REFINE`, `FIX`, `BUILD` | Same 8-line HA syntax & safety rules copy-pasted 4 times inside `llm.py`. | **Consolidate** into shared prompt constants (`COMMON_SYNTAX_RULES`, `SAFETY_RULES`) | Single source of truth for prompt rules; cuts prompt maintenance drift. |
| 7 | `manager.py`: Repeated `self.live = {...}` / `finally` state blocks in `_run`, `async_build`, `async_fix` | Three near-identical 8-line setup/teardown blocks managing `self.running`, `self.live`, and `SIGNAL_LIVE`. | **Consolidate** into `_live_session()` async context manager | Eliminates duplicate lifecycle bugs and guarantees clean state reset on cancellation/failure. |
| 8 | `manager.py`: Unbounded `self._unsubs.append(async_call_later(..., self._retry))` (line 323) | Accumulates fired retry callbacks indefinitely in `self._unsubs` and allows duplicate retries. | **Replace** with single tracked `self._retry_unsub` handle | Prevents memory leaks and overlapping retry runs. |
| 9 | `manager.py`: Legacy migration deletion in `_merge()` (lines 361–365) | Silently deletes non-`ai` pending records during merge with special-case branching. | **Simplify** | Replace ad-hoc deletion with explicit schema versioning / clean record handling in `Store` + `learning.py`. |
| 10 | `config_flow.py`: Provider-blind `OPTIONS_SCHEMA` & `OptionsFlow` | Only exposes `ai_task_entity` with no direct local/cloud AI provider setup, model test, or reconfigure path. | **Simplify & Upgrade** via guided flat `init` + conditional `provider` sub-step & `reconfigure` flow | Enables zero-friction local/cloud setup while keeping flat `entry.options` compatibility. |
| 11 | `README.md`, `INSTALL_PI.md`: Legacy-only Ollama HA subentry & outdated `dist/` zip references | Tells users they *must* configure HA's Ollama AI Task subentry to get AI or streaming, and references `dist/` folder that doesn't exist in git. | **Simplify & Update** | Aligns docs with Jarvis's zero-friction direct local + cloud provider setup and HACS/release workflow. |
| 12 | `analysis.py`: `_description_footer()` (line 423), `filter_events()` (line 1343), `EntityLookup` (line 1347) | Pure-Python helper functions/aliases never referenced anywhere in `custom_components/` or `tests/`. | **Remove** | Dead code cluttering `analysis.py`. |
| 13 | `digest.py`: `_name()` (line 32) & unused positional `findings` arg in `build()` | `_name()` is never called; `findings` is always passed as `[]` by `llm.py:328`. | **Remove / Default** (`_name` removed; `findings` defaulted to `()`) | Removes dead helper and simplifies `digest.build` signature cleanly. |
| 14 | `llm.py`: inline `__import__("datetime")` (line 705) & `manager.py` 4x duplicated `names` builder | Inline dynamic import in `async_fix_automation`; repeated `{e: i.name ...}` construction across `async_run`, `async_edit`, `async_build`, `async_fix`. | **Simplify & Consolidate** | Top-level `datetime` import in `llm.py`; single `_entity_names()` helper in `manager.py`. |
| 15 | `automations.py:171` & `sources.py:627`: `str(int(time.time() * 1000))` ID generation | Two rapid `create()` calls within 1 ms collide on identical `config_id`. | **Replace** with monotonic unique ID generator | Eliminates millisecond ID collisions during multi-item builds or fast tests. |

---

## Verification & Rollout Summary

Every change above is delivered in clean, disjoint-file milestones (`M1` Security & AI Providers → `M2` Closed-Loop Learning & Storage → `M3` Manager, Config Flow, Diagnostics, Reliability & WS API → `M4` Jarvis UI & Docs), verified against:
- Full `pytest tests -q` suite (all retained unit/integration/backtest/recorder/remote tests + new tests for providers, security, learning loops, cancellation, rollback, and flows).
- Hassfest/HACS structural validation (`manifest.json` key ordering, `strings.json` == `translations/en.json` parity, `services.yaml` parity, zero new external `requirements`).
- Independent judge verification of plan, code quality, Git commits/PRs, and removal of dead/unnecessary code.

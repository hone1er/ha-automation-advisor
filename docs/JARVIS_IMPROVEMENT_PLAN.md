# Jarvis Improvement Plan — `hone1er/ha-automation-advisor` (v0.5.1 → v0.6.0)

> **Goal:** Transform `hone1er/ha-automation-advisor` (v0.5.1) into **Jarvis**, a clean, polished, secure, reliable, self-improving home AI assistant that supports both local models (Ollama, LM Studio, vLLM, llama.cpp) and external cloud LLM/agent providers (OpenAI, Anthropic, Google Gemini, OpenAI-compatible APIs, plus Home Assistant AI Task), while eliminating dead code, duplication, and unnecessary complexity.
>
> **Status (v0.6.0):** Implemented across `security.py`, `providers.py`, `learning.py`, `diagnostics.py`, `digest.py`, `archive.py`, `collector.py`, `sources.py`, `manager.py`, `config_flow.py`, `websocket.py`, and `frontend/automation-advisor-panel.js`.

---

## Executive Summary of Baseline State (v0.5.1)

The repository (`custom_components/automation_advisor/`) already had strong foundational building blocks:
- **Deterministic context-aware event archive** (`collector.py`, `archive.py`) that separates `manual`, `user`, `automation`, and `other` causes — something Home Assistant's built-in history API drops.
- **Pure-Python pattern mining & historical replay** (`analysis.py`, `backtest.py`) that simulates candidate automations and quantifies `agreed`, `helpful`, `unwanted`, and `saved_min` before showing anything to the user.
- **Plain-English config renderer** (`describe.py`) so users see exact automation behavior alongside AI prose.
- **Live panel & remote HA mode** (`frontend/automation-advisor-panel.js`, `sources.py`, `websocket.py`).

Evaluating the v0.5.1 codebase against the **Jarvis** vision revealed structural gaps across nine areas:
1. **Closed-loop learning did not exist**: Jarvis never checked whether accepted automations actually worked after acceptance, nor did it remember user feedback or edit habits across runs.
2. **AI vendor support was coupled to HA `ai_task` with an Ollama-only private-API bypass** (`llm.py:_ollama_settings`), preventing direct configuration, streaming, model discovery, or consistent JSON handling across local and cloud providers.
3. **Security had bypassable action/template checks** (`llm.py:_unsafe`), unvalidated endpoint URLs (SSRF risk), and unescaped prompt interpolation (`digest.py`, `llm.py`).
4. **Reliability suffered from lifecycle leaks and weak stream/DB error handling** (`manager.py:_unsubs` leak, 30-minute hang timeout in `_stream_ollama`, non-WAL SQLite without busy timeout, uncancelled background tasks on unload).
5. **UX, UI, Ease of Use, and Consistency** showed batch-only friction, dead code (`CONF_AI_EXTRA`, unused `toYaml` in `panel.js`), missing rollback (despite `previous_config` already being stored), and missing provider/privacy visibility.

---

## 1. UX (User Experience)

### Identified Gaps
- **Batch-only feel & slow feedback**: `FIRST_RUN_DELAY_S = 300` delayed initial analysis by 5 minutes after startup; once started, `manager.async_run()` could not be cancelled from the panel.
- **No Rollback UX despite stored history**: `manager.py` already saved `rec["previous_config"]` on `modify` and `delete`, and `_merge_applied()` kept `rec["history"]`, yet there was no rollback action in `const.py`, `manager.py`, `websocket.py`, or `panel.js`.
- **Blocked interactive workflows**: `manager.async_edit()`, `async_build()`, and `async_fix()` raised `AdvisorError("An analysis is running")` if a scheduled background run was active, with no way to cancel the run.
- **Opaque empty/error states**: When no AI was configured, users saw zero suggestions without clear onboarding guidance.
- **Passive Applied tab**: Accepted cards showed only `"Created X ago"` and a text input for reporting problems, with no live health indicator showing whether the automation was actually running well or being undone.

### Delivered Improvements
1. **1-Click Rollback**: Added `ACTION_ROLLBACK = "rollback"` (`const.py`, `manager.py`, `websocket.py` via `automation_advisor/decide`, `services.yaml`) to restore `previous_config` (for `modify`/`delete`), re-enable (for `disable`), or remove/disable a newly created automation (for `accept`), logging the rollback as a strong negative learning signal.
2. **Analysis Cancellation**: Tracked the active run `asyncio.Task` in `AdvisorManager` and exposed `automation_advisor/cancel` + a live **Cancel** button so users can stop a long run immediately.
3. **Post-Apply Health & Jarvis Guidance**: Surfaced live post-accept telemetry (`runs`, `kept_pct`, `undone`, `health`, `external_change`) directly on Applied cards.
4. **Clear Onboarding & Actionable Diagnostics**: Direct provider status pill, inline **Test AI** button (`automation_advisor/test_provider`), and guided onboarding banner linking to integration settings.

---

## 2. AI Agent & Vendor Compatibility (Local & Cloud)

### Identified Gaps
- **Tight HA `ai_task` coupling + private Ollama bypass**: `llm.py` inspected `entry.domain == "ollama"` subentries directly, while all other providers went through `homeassistant.components.ai_task.async_generate_data` with no streaming, no native JSON mode, no direct configuration, and no model discovery or provider metadata.

### Delivered Improvements
1. **Unified `AIProvider` Abstraction (`custom_components/automation_advisor/providers.py`)**:
   - Single `AIProvider` interface with `async_generate(...) -> AIResponse`, `async_test() -> dict`, and `async_list_models() -> list[str]`.
   - Standardized `AIResponse(data, thinking, usage, provider, model, latency_ms, truncated)`.
   - Zero extra pip dependencies (`manifest.json:requirements` stays `[]`) using Home Assistant's managed `aiohttp` session (`async_get_clientsession`).
2. **First-Class Local & Cloud Implementations**:
   - **`OllamaProvider` (`ollama`)**: Direct `/api/chat` NDJSON streaming (`thinking` + `content` deltas), `format: "json"`, `num_ctx`, `keep_alive`, `think` toggle, optional bearer token, and `/api/tags` model discovery.
   - **`OpenAICompatibleProvider` (`openai` / `openai_compatible`)**: Supports OpenAI (`https://api.openai.com/v1`), LM Studio, vLLM, llama.cpp server, LocalAI, OpenRouter, Groq, etc. via `/chat/completions` SSE streaming, `response_format: {"type": "json_object"}` (with automatic HTTP 400 fallback if unsupported), custom base URL, optional API key, and `/models` discovery.
   - **`AnthropicProvider` (`anthropic`)**: Direct Anthropic Messages API (`/v1/messages`, `x-api-key`, `anthropic-version: 2023-06-01`, SSE streaming of `thinking_delta` and `text_delta` blocks, `max_tokens: 4096`).
   - **`GoogleProvider` (`google`)**: Direct Gemini REST API (`streamGenerateContent?alt=sse`, `responseMimeType: "application/json"`, `x-goog-api-key` header so keys never leak in URLs/logs).
   - **`AITaskProvider` (`ha_ai_task`)**: Full backward compatibility with any Home Assistant `ai_task` entity (including auto-upgrading legacy `ai_task_entity`-only configs and streaming via `OllamaProvider` when backed by HA's Ollama integration).
3. **Consistent Retry, Timeout, and Truncation Detection**:
   - Bounded HTTP/stream timeouts (`connect=15s`, `sock_read=90s`, `total=300s`), jittered exponential backoff retries on transient `429`/`502`/`503`/`504` and connection errors, no retries on `401`/`403`, and explicit stream truncation detection.

---

## 3. Consistency (Naming, Contracts, Config, Error Handling, Jarvis Identity)

### Identified Gaps
- Dead configuration option `CONF_AI_EXTRA` (`"ai_extra_ideas"`).
- Dead frontend YAML serializer (`yScalar`, `yLines`, `toYaml`) and dead `[data-toggle]` listener in `panel.js`.
- Duplicated prompt rules and validators (`_unsafe`, `_check_config`, `check_build`, `_choose_problems`) in `llm.py`, plus repeated live-session blocks and `_entity_names` builders in `manager.py`.
- Inconsistent WebSocket error handling (`ws_automations` and `ws_devices` lacked try/except wrappers).
- Generic branding instead of a unified **Jarvis** identity.

### Delivered Improvements
1. **Unified Jarvis Identity**: User-facing title (`TITLE = "Jarvis"`), panel header, persistent notifications, and AI personas use **Jarvis**, while keeping `DOMAIN = "automation_advisor"` and WS/service names stable for hassfest, HACS, and existing entity IDs.
2. **Consolidated Validators & Live Sessions**: Unified automation safety + structure checking in `security.py:check_automation_config()`, extracted `_live_session()` in `manager.py`, and consolidated `COMMON_SYNTAX_RULES` / `SAFETY_RULES` in `llm.py`.
3. **Standardized WebSocket Error Handling**: All async WS handlers wrap errors consistently and pass error messages through `security.redact_secrets()`.
4. **Dead Code Removal**: Removed `CONF_AI_EXTRA`, `yScalar`/`yLines`/`toYaml`, `[data-toggle]` dead listener, `_ollama_settings`/`_stream_ollama`, `_description_footer`/`filter_events`/`EntityLookup` (`analysis.py`), and `_name` (`digest.py`).

---

## 4. Learning Loops (Closed-Loop Behavioral Learning & Adaptation)

### Identified Gaps
- Open-loop lifecycle: once accepted, automations were never evaluated against subsequent `archive` events.
- Exact-fingerprint dismissal deduplication only: near-duplicate proposals could nag users repeatedly.
- No learning context injected into future AI runs.

### Delivered Improvements (`learning.py`)
1. **Post-Accept Outcome Telemetry (`evaluate_accepted_outcomes`)**: Evaluates `STATUS_ACCEPTED` automations using `archive` events since `decided_at`: `runs`, `undone`, `kept_pct`, `external_change`, and `health` (`healthy` | `needs_attention` | `monitoring` | `disabled` | `removed`).
2. **Semantic Suppression Registry (`intent_key_for_suggestion`, `is_semantically_suppressed`)**: Tracks dismissed and rolled-back patterns by normalized intent signature with escalating cooldown windows, cleared when explicitly restored or given positive feedback.
3. **Learning Context Injection (`build_learning_context`)**: Feeds a concise, sanitized summary (≤ 1200 chars) into `digest.build()` / `llm.py` covering performing vs. struggling automations, rejected/rolled-back patterns, avoided entities/categories, and distilled preferences.

---

## 5. User Feedback & AI Improvement Patterns

### Delivered Improvements
1. **Explicit Feedback Signal & API (`automation_advisor/feedback`)**: Supports `positive` / `negative` ratings with optional reason tags (`too_aggressive`, `wrong_time`, `keep_manual`, `already_handled`, `helpful`, `other`) and optional notes on any suggestion (pending, dismissed, or applied), stored in a bounded history (max 200 entries).
2. **Preference Distillation (`record_edit_preference`)**: Extracts preferred `delay_min` values and time/behavior hints from prompt instructions and YAML edits into `learning["preferences"]`.
3. **Calibrated Confidence Scoring (`calibrate_confidence`)**: Combines backtest `good_rate` and `unwanted_rate` with sample-size shrinkage `n / (n + 5)` and historical category feedback in `[0.1, 0.99]`.

---

## 6. UI (`frontend/automation-advisor-panel.js`)

### Delivered Improvements
1. **Zero-Build Jarvis Web Component Polish**: Plain ES web component with Home Assistant theme CSS variables for light & dark mode parity, dead code removed.
2. **Provider, Privacy & Live Run Controls**: Active AI provider pill (`Local` vs `Cloud` + model), `Anonymized` privacy badge when enabled, inline **Test AI** button, Integration Settings link, `aria-live="polite"` live progress card, and **Cancel** button.
3. **Rich Card Actions, Feedback & Health**:
   - Pending cards: **Copy YAML**, 👍 / 👎 quick feedback + reason chips, confidence tier + tooltip breakdown, side-by-side **Today vs With this change** replay comparison.
   - Applied cards: live **Health pill**, 1-click **Rollback** button with confirmation, 👍 / 👎 feedback controls, and collapsible edit/fix history.
4. **Search, Filter & Accessibility**: `role="tablist"` / `role="tab"` / `aria-selected` tabs, focus-preserving search & category filter that updates cards in-place without dropping cursor position, and responsive mobile CSS with no horizontal overflow.

---

## 7. Reliability (Async/Lifecycle Safety, Retries, Timeouts, Storage Integrity)

### Delivered Improvements
1. **Lifecycle & Task Safety (`manager.py`)**: Tracked `_active_task` and `_run_lock`, clean `async_cancel_run()` handling `asyncio.CancelledError`, `async_stop()` cancelling retries and active runs *before* closing `Archive`, and single tracked `_retry_unsub` handle preventing timer leaks.
2. **Hardened SQLite Archive (`archive.py`)**: `WAL` journal mode, `synchronous=NORMAL`, `busy_timeout=5000`, `(entity_id, ts)` composite index, `PRAGMA user_version`, automatic parent directory creation, idempotent `close()`, and explicit `RuntimeError` when closed.
3. **Collector & Remote Source Resilience (`collector.py`, `sources.py`)**: Bounded `_buffer`, deterministic `_auto_ctx` pruning, `ws` closed-state guards, SSRF-validated URLs, `allow_redirects=False`, transient REST retries, and secret-redacted `RemoteSource.last_error`.
4. **Monotonic Config IDs (`automations.py`, `sources.py`)**: `_next_config_id()` prevents millisecond ID collisions during rapid sequential creates.

---

## 8. Ease of Use (Onboarding, Defaults, Discovery, Diagnostics)

### Delivered Improvements
1. **Guided Multi-Provider Config & Reconfigure Flow (`config_flow.py`)**: Auto-detects existing HA `ai_task.*` entities, supports direct local/cloud provider setup (`provider` step with live URL & connectivity test), and provides `async_step_reconfigure` to update source or AI provider settings without losing history.
2. **Streamlined Options Flow**: Flat `init` form preserving backward compatibility with conditional `provider` sub-step for credentials/URL/model.
3. **Standard HA Diagnostics (`diagnostics.py`)**: `async_get_config_entry_diagnostics` exports redacted config entry data/options, provider metadata, archive stats, learning metrics, and `last_report`.

---

## 9. Security (SSRF, Credentials, Prompt Injection, Action Safety, Auth, Privacy)

### Delivered Improvements (`security.py`, `digest.py`, `websocket.py`)
1. **Strict Automation Safety Validator (`check_unsafe_automation`, `check_automation_config`)**:
   - Rejects Jinja templates (`{{`, `{%`, `{#`) anywhere in triggers, conditions, actions, or variables.
   - Expands `UNSAFE_SERVICES` (`supervisor.*`, `automation.trigger`, `homeassistant.check_config`, `downloader.*`, etc.).
   - Blocks `homeassistant.turn_on`/`turn_off`/`toggle` targeting `automation.*`, `lock.*`, or `alarm_control_panel.*`, and `turn_on`/`toggle` on garage/gate covers.
   - Inspects entity, device, and area metadata (`device_class`, friendly name, area name) for garage/gate covers and protected domains.
2. **SSRF & Endpoint URL Validation (`validate_endpoint_url`)**: Enforces `http`/`https`, rejects embedded URL credentials, blocks cloud metadata endpoints (`169.254.0.0/16` including IPv4-mapped IPv6 `[::ffff:169.254.169.254]`, `metadata.google.internal`, `fd00:ec2::254`, `0.0.0.0`, `::`), disables redirects (`allow_redirects=False`), and enforces SSL verification for cloud providers.
3. **Secret Redaction (`redact_secrets`)**: Scrubs `Bearer`, `sk-...`, `AIza...`, API key headers, query tokens, and configured entry secrets from logs, WS errors, `last_error`, `RemoteSource.last_error`, and diagnostics.
4. **Prompt Injection Defense (`sanitize_prompt_text`, XML Boundaries)**: Sanitizes untrusted entity/device/area/automation names and user text and isolates home context inside `<home_context>...</home_context>` and `<user_request>...</user_request>`.
5. **Reversible Privacy Anonymization (`privacy_mode = "anonymized"`)**: Pseudonymizes `person.*` and `device_tracker.*` entities (`person.person_1`, `device_tracker.tracker_1`) before sending digests to AI providers, and maps them back locally prior to validation and replay.
6. **WebSocket Auth & Bounds**: Every WS command enforces `@websocket_api.require_admin` and explicit input length/enum bounds.

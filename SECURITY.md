# Security

## Reporting a problem

Please do **not** open a public issue for security problems. Use GitHub's private reporting instead: **Security → Report a vulnerability** on this repository. You will get an answer as soon as possible.

## How Jarvis protects your home

- **Nothing changes without an admin.** Every suggestion, fix, or device setup is presented as a review card. An administrator must review and click **Create & enable** or **Apply change** before Home Assistant is modified. Applied changes can also be reverted with 1-click **Rollback**.
- **Admin-only panel & WebSocket API.** The sidebar panel requires administrator privileges, and every WebSocket command in `websocket.py` enforces `@websocket_api.require_admin` with strict input length and enum bounds (`instruction` / `problem` / `request` ≤ 2000 chars, `yaml` ≤ 65536 chars, `note` ≤ 500 chars).
- **Unified safety & config validation (`security.py`).** Every AI-generated or user-edited automation must pass `security.check_automation_config()` and Home Assistant's own `async_validate_config_item` before it can be shown or saved:
  - **Only real targets:** Every `entity_id`, `device_id`, and `area_id` must exist in your Home Assistant catalog.
  - **No templates anywhere:** Jinja template expressions (`{{`, `{%`, `{#`) are rejected recursively across `triggers`, `conditions`, `actions`, and `variables` (both singular and plural keys), including templated service names.
  - **Forbidden services (`UNSAFE_SERVICES`):** Blocks `lock.unlock`, `lock.open`, `alarm_control_panel.*`, `shell_command.*`, `python_script.*`, `pyscript.*`, `command_line.*`, `hassio.*`, `supervisor.*`, `homeassistant.{restart,stop,reload,set_location,check_config}`, `backup.*`, `recorder.{purge,disable}`, `logger.*`, `system_log.*`, `downloader.*`, `automation.{trigger,turn_off,turn_on,reload}`, `script.reload`, `rest_command.*`, and `input_text.set_value` at every nesting depth (`choose`, `if`/`then`/`else`, `repeat`, `parallel`, `sequence`).
  - **Generic-service bypass protection:** Blocks `homeassistant.turn_on`, `homeassistant.turn_off`, and `homeassistant.toggle` whenever any resolved target (direct `entity_id`, `device_id`, or `area_id`) belongs to `automation.*`, `lock.*`, or `alarm_control_panel.*`.
  - **Garage door & gate protection:** Blocks `cover.open_cover`, `cover.toggle`, `cover.set_cover_position` (`position > 0` or missing/templated), `homeassistant.turn_on`, and `homeassistant.toggle` when targeting garage doors or gates — verified not only by action text, but by `device_class` (`garage` / `gate`), entity friendly name, device name, and area name across resolved `entity_id`, `device_id`, and `area_id` targets.
  - **Mode allowlist:** Restricts automation `mode` to `single`, `restart`, `queued`, or `parallel`.
- **Historical replay verification.** Habit-based suggestions and fixes are replayed over your recorded history (`backtest.py`) before they are surfaced.
- **Prompt injection defense (`sanitize_prompt_text`).** Entity names, area names, automation aliases, user instructions, and learning notes are stripped of ASCII control characters and XML-like tags before prompt insertion. Untrusted home context and user requests are isolated inside `<home_context>...</home_context>` and `<user_request>...</user_request>` boundary tags with explicit system instructions treating tag contents strictly as untrusted data.

## Data, network, and credential hygiene

- **SSRF endpoint validation (`validate_endpoint_url`).** All configured AI provider URLs and remote Home Assistant URLs must use `http://` or `https://` with no embedded credentials (`user:pass@host`). Unspecified addresses (`0.0.0.0`, `::`), multicast addresses, and cloud metadata endpoints (`169.254.0.0/16` including IPv4-mapped IPv6 `[::ffff:169.254.169.254]`, `metadata.google.internal`, `metadata.goog`, `fd00:ec2::254`) are blocked. HTTP requests disable automatic redirects (`allow_redirects=False`), and cloud providers (`OpenAI`, `Anthropic`, `Google`) always enforce SSL certificate verification.
- **Secret redaction (`redact_secrets`).** API keys, `Bearer` tokens, `sk-...` / `AIza...` keys, auth headers, query parameters (`key=`, `token=`), and configured integration credentials are masked with `***` before writing logs, `last_error`, `last_report`, `RemoteSource.last_error`, WebSocket error replies, or Home Assistant diagnostics (`diagnostics.py`).
- **Privacy minimization (`privacy_mode`).**
  - **Local AI:** With local Ollama or a LAN OpenAI-compatible server, your home digest stays on your local network.
  - **Cloud AI (`standard` vs `anonymized`):** Setting **Privacy mode** to **Anonymized** deterministically pseudonymizes `person.*` and `device_tracker.*` entity IDs and names (`person.person_1`, `device_tracker.tracker_1`) before prompts leave Home Assistant, and reverses the mapping locally prior to validation and replay.
- **Gemini live control (off by default).**
  - Live room state (names, occupancy, what is on, number of people home, wishes, recent changes) is sent to Google over HTTPS on each room event. Entity IDs and person names from Home Assistant are not included, but names you gave rooms and devices, and anything you write under **What Gemini should know**, are sent as they are.
  - The API key is stored in Home Assistant's `.storage`, never returned to the panel, and masked in errors and diagnostics.
  - Gemini can only answer fixed questions about devices in that room. Its answers go through the same guards as the local model: no locks, alarms, garage doors or gates, and no plugs named like a fridge, server or medical device. Smart plugs are logged only until you switch them on. Manual changes are respected, and shadow mode only logs.
  - Automations it asks for are written by your AI provider or, if that is missing or fails, by Gemini Helium (this sends Google the device list with entity IDs; it can be switched off). They are validated like every other suggestion and never enabled without your click.
- **Ollama on LAN.** `scripts/ollama_lan.sh start` exposes Ollama on port `11434` on your local network without authentication until you run `stop`. Do not expose port `11434` to the internet.
- **Remote Home Assistant mode.** Stores a long-lived access token in Home Assistant's config entry storage. Use a dedicated token, revoke it when finished, and leave **Allow changes on the connected Home Assistant** disabled unless you explicitly want remote writes.
- **Activity archive.** Stored locally in `.storage/automation_advisor.db` (WAL-mode SQLite) containing only state transitions for automation-relevant domains over your configured lookback window.

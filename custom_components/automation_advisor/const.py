"""Constants for Jarvis (Automation Advisor)."""

from __future__ import annotations

DOMAIN = "automation_advisor"
TITLE = "Jarvis"

PANEL_URL = "automation-advisor"
PANEL_COMPONENT = "automation-advisor-panel"
PANEL_JS_URL = "/automation_advisor_static/automation-advisor-panel.js"

STORE_VERSION = 1
STORE_KEY = f"{DOMAIN}.suggestions"
ARCHIVE_FILE = f".storage/{DOMAIN}.db"

SIGNAL_UPDATED = f"{DOMAIN}_updated"
SIGNAL_LIVE = f"{DOMAIN}_live"
SIGNAL_REALTIME = f"{DOMAIN}_realtime"
NOTIFICATION_ID = f"{DOMAIN}_new"

# Entry data (where the data comes from)
CONF_MODE = "mode"
MODE_LOCAL = "local"
MODE_REMOTE = "remote"
CONF_URL = "url"
CONF_TOKEN = "token"
CONF_VERIFY_SSL = "verify_ssl"

# Options
CONF_ALLOW_REMOTE_WRITE = "allow_remote_write"
CONF_IGNORE_EXISTING = "test_ignore_existing"
# Not in the UI: also show the statistics engine's own suggestions (tests, debugging).
CONF_SHOW_STATISTICAL = "show_statistical"
CONF_INTERVAL_HOURS = "interval_hours"
CONF_LOOKBACK_DAYS = "lookback_days"
CONF_MIN_OCCURRENCES = "min_occurrences"
CONF_MIN_CONFIDENCE = "min_confidence"
CONF_OVERRIDE_WINDOW = "override_window_s"
CONF_RETENTION_DAYS = "dismissed_retention_days"
CONF_AI_TASK_ENTITY = "ai_task_entity"
CONF_EXCLUDED = "excluded_entities"
CONF_NOTIFY = "notify"
# Real-time AI control
CONF_RT_DEFER_AUTOMATIONS = "realtime_defer_automations"
CONF_RT_VACANCY_MIN = "realtime_vacancy_off_min"

from .providers import (  # noqa: F401
    CONF_AI_API_KEY,
    CONF_AI_MODEL,
    CONF_AI_NUM_CTX,
    CONF_AI_PROVIDER,
    CONF_AI_THINK,
    CONF_AI_URL,
    CONF_PRIVACY_MODE,
    PRIVACY_ANONYMIZED,
    PRIVACY_STANDARD,
    PROVIDER_ANTHROPIC,
    PROVIDER_GOOGLE,
    PROVIDER_HA_AI_TASK,
    PROVIDER_LABELS,
    PROVIDER_NONE,
    PROVIDER_OLLAMA,
    PROVIDER_OPENAI,
    PROVIDER_OPENAI_COMPATIBLE,
)

DIRECT_PROVIDERS: tuple[str, ...] = (
    PROVIDER_OLLAMA,
    PROVIDER_OPENAI,
    PROVIDER_ANTHROPIC,
    PROVIDER_GOOGLE,
    PROVIDER_OPENAI_COMPATIBLE,
)

DEFAULTS = {
    CONF_INTERVAL_HOURS: 24,
    CONF_LOOKBACK_DAYS: 14,
    CONF_MIN_OCCURRENCES: 5,
    CONF_MIN_CONFIDENCE: 0.6,
    CONF_OVERRIDE_WINDOW: 90,
    CONF_RETENTION_DAYS: 30,
    CONF_AI_TASK_ENTITY: None,
    CONF_AI_PROVIDER: PROVIDER_NONE,
    CONF_AI_MODEL: "",
    CONF_AI_URL: "",
    CONF_AI_API_KEY: "",
    CONF_AI_NUM_CTX: 16384,
    CONF_AI_THINK: False,
    CONF_PRIVACY_MODE: PRIVACY_STANDARD,
    CONF_EXCLUDED: [],
    CONF_NOTIFY: True,
    CONF_ALLOW_REMOTE_WRITE: False,
    CONF_IGNORE_EXISTING: False,
    CONF_SHOW_STATISTICAL: False,
    CONF_RT_DEFER_AUTOMATIONS: True,
    CONF_RT_VACANCY_MIN: 10,
}

# Suggestion lifecycle
STATUS_PENDING = "pending"
STATUS_ACCEPTED = "accepted"
STATUS_DISMISSED = "dismissed"

ACTION_ACCEPT = "accept"
ACTION_MODIFY = "modify"
ACTION_DELETE = "delete"
ACTION_DISABLE = "disable"
ACTION_DISMISS = "dismiss"
ACTION_RESTORE = "restore"
ACTION_ROLLBACK = "rollback"
APPLY_ACTIONS = (ACTION_ACCEPT, ACTION_MODIFY, ACTION_DELETE, ACTION_DISABLE, ACTION_ROLLBACK)

FEEDBACK_REASONS: tuple[str, ...] = (
    "too_aggressive",
    "wrong_time",
    "keep_manual",
    "already_handled",
    "helpful",
    "other",
)

# How long a pending suggestion survives after its pattern was last seen.
PENDING_GRACE_DAYS = 3
# Delay of the first analysis after start, so start-up noise is not analysed and
# Home Assistant finishes loading first.
FIRST_RUN_DELAY_S = 300

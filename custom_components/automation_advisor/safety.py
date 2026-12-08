"""One set of safety rules for everything the advisor can make Home Assistant do.

Used by the suggestion checks (llm.py), the LLM policy checks (realtime/policy_llm.py) and, at
run time, by the real-time engine on every single action, whichever model produced it (prior,
learned, cached System-1 answer). Pure Python, no Home Assistant imports.
"""

from __future__ import annotations

from collections.abc import Mapping
import re
from typing import Any

from .realtime.contract import ALLOWED_SERVICES

# Actions an AI suggestion may never contain. Every suggestion is also reviewed by a person before
# anything changes, but these could unlock a home, run arbitrary code, or break Home Assistant.
UNSAFE_SERVICES = (
    "lock.unlock", "lock.open", "alarm_control_panel.",          # opening the home
    "shell_command.", "python_script.", "pyscript.", "command_line.",  # arbitrary code
    "hassio.", "homeassistant.restart", "homeassistant.stop", "homeassistant.reload",
    "homeassistant.set_location", "backup.",                       # the system itself
    "recorder.purge", "recorder.disable", "logger.", "system_log.",
    "automation.turn_off", "automation.reload", "script.reload",   # switching other automations off
    "rest_command.", "input_text.set_value",
)

# Covers that let people into the home: never controlled by real-time control, never opened by
# suggestions.
GATED_WORDS = ("garage", "gate")
GATED_DEVICE_CLASSES = frozenset({"garage", "gate"})

# Switches / plugs that must never be switched by real-time control (matched on id and name).
PROTECTED_WORDS = (
    "fridge", "refrigerator", "freezer", "server", "nas", "router", "modem", "network", "firewall",
    "medical", "cpap", "oxygen", "aquarium", "fish_tank", "pump", "sump", "boiler", "water_heater",
    "heat_pump", "furnace", "security", "camera", "alarm", "smoke", "ups",
)
_PROTECTED_RE = re.compile(r"(?:^|[^a-z])(" + "|".join(PROTECTED_WORDS) + r")(?:$|[^a-z])")

# Climate setpoints real-time control may ever ask for (°C; °F values are converted first).
CLIMATE_MIN_C = 16.0
CLIMATE_MAX_C = 26.0
CLIMATE_HVAC_MODES = frozenset({"off", "heat", "cool", "heat_cool", "auto", "dry", "fan_only"})


def unsafe_service(service: str) -> bool:
    """A service no AI output may ever call (suggestions included)."""
    service = service.strip().lower()
    return any(service == bad or (bad.endswith(".") and service.startswith(bad))
               for bad in UNSAFE_SERVICES)


def is_gated(entity_id: str, device_class: str | None = None, name: str | None = None) -> bool:
    """A garage door or gate (by device class, or for covers by id / name)."""
    if device_class in GATED_DEVICE_CLASSES:
        return True
    if not entity_id.startswith("cover."):
        return False
    blob = f"{entity_id} {name or ''}".lower()
    return any(w in blob for w in GATED_WORDS)


def is_protected(entity_id: str, name: str | None = None) -> bool:
    """A switch / plug whose power must not be cut by real-time control (fridge, server, CPAP...)."""
    if not entity_id.startswith(("switch.", "input_boolean.")):
        return False
    blob = f"{entity_id.split('.', 1)[1]} {name or ''}".lower().replace(" ", "_")
    return bool(_PROTECTED_RE.search(blob))


def clamp_setpoint(value: Any, unit: str | None = None) -> float | None:
    """A climate setpoint clamped into the safe range, in the entity's unit; None if not a number."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if unit and "F" in unit.upper():
        lo, hi = CLIMATE_MIN_C * 9 / 5 + 32, CLIMATE_MAX_C * 9 / 5 + 32
    else:
        lo, hi = CLIMATE_MIN_C, CLIMATE_MAX_C
    return min(max(v, lo), hi)


def has_template(value: Any) -> bool:
    if isinstance(value, str):
        return "{" in value
    if isinstance(value, Mapping):
        return any(has_template(k) or has_template(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(has_template(v) for v in value)
    return False


def realtime_action_problem(service: str, entity_id: str, data: Mapping[str, Any] | None = None,
                            device_class: str | None = None, name: str | None = None) -> str | None:
    """Why real-time control must not run this action, or None. Checked at validation time AND
    by the engine on every action it is about to run."""
    service = service.strip().lower()
    if service not in ALLOWED_SERVICES or unsafe_service(service):
        return f"service {service} is not allowed"
    if service.split(".", 1)[0] != entity_id.split(".", 1)[0]:
        return f"service {service} does not apply to {entity_id}"
    if is_gated(entity_id, device_class, name):
        return f"{entity_id} is a garage door or gate"
    if is_protected(entity_id, name):
        return f"{entity_id} looks like a device that must stay powered"
    data = data or {}
    if has_template(data):
        return "templates are not allowed in service data"
    if service == "climate.set_hvac_mode" and data.get("hvac_mode") not in CLIMATE_HVAC_MODES:
        return f"hvac mode {data.get('hvac_mode')!r} is not allowed"
    return None


def safe_action_data(service: str, data: Mapping[str, Any], unit: str | None = None) -> dict[str, Any]:
    """Service data with numeric values forced into safe ranges (setpoints, percentages)."""
    out = dict(data)
    if service == "climate.set_temperature":
        for key in ("temperature", "target_temp_low", "target_temp_high"):
            if key in out:
                v = clamp_setpoint(out[key], unit)
                if v is None:
                    out.pop(key)
                else:
                    out[key] = v
    for key in ("brightness_pct", "percentage", "position"):
        if key in out:
            try:
                out[key] = int(min(max(float(out[key]), 0.0), 100.0))
            except (TypeError, ValueError):
                out.pop(key)
    return out


__all__ = [
    "CLIMATE_MAX_C", "CLIMATE_MIN_C", "GATED_WORDS", "PROTECTED_WORDS", "UNSAFE_SERVICES",
    "clamp_setpoint", "has_template", "is_gated", "is_protected", "realtime_action_problem",
    "safe_action_data", "unsafe_service",
]


# Lights that belong to an appliance or show a status (3D-printer chamber light, oven / hood
# lights, indicator LEDs): real-time control does not take them over by default.
APPLIANCE_LIGHT_WORDS = (
    "printer", "chamber", "bambu", "prusa", "x1c", "p1s", "p1p", "a1_mini", "oven", "hood", "fridge",
    "microwave", "dishwasher", "washer", "dryer", "indicator", "status", "led_ring", "do_not_disturb",
    "dnd", "notification", "aquarium", "grow",
)
_APPLIANCE_RE = re.compile(r"(?:^|[^a-z0-9])(" + "|".join(APPLIANCE_LIGHT_WORDS) + r")(?:$|[^a-z0-9])")


def is_appliance_light(entity_id: str, name: str | None = None) -> bool:
    """A light that is part of an appliance or a status indicator (skipped by bootstrap)."""
    if not entity_id.startswith("light."):
        return False
    blob = f"{entity_id.split('.', 1)[1]} {name or ''}".lower().replace(" ", "_")
    return bool(_APPLIANCE_RE.search(blob))

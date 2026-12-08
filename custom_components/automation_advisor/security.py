"""Security primitives for Jarvis / Automation Advisor (pure Python, zero HA imports)."""

from __future__ import annotations

import ipaddress
import json
import re
import socket
from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import urlsplit

UNSAFE_SERVICES: tuple[str, ...] = (
    "lock.unlock",
    "lock.open",
    "alarm_control_panel.",
    "shell_command.",
    "python_script.",
    "pyscript.",
    "command_line.",
    "hassio.",
    "supervisor.",
    "homeassistant.restart",
    "homeassistant.stop",
    "homeassistant.reload",
    "homeassistant.set_location",
    "homeassistant.check_config",
    "backup.",
    "recorder.purge",
    "recorder.disable",
    "logger.",
    "system_log.",
    "downloader.",
    "automation.trigger",
    "automation.turn_off",
    "automation.turn_on",
    "automation.toggle",
    "automation.reload",
    "script.reload",
    "rest_command.",
    "input_text.set_value",
)

UNSAFE_TARGET_DOMAINS_FOR_GENERIC_SERVICES: frozenset[str] = frozenset(
    {"automation", "lock", "alarm_control_panel"}
)

GENERIC_TOGGLE_SERVICES: frozenset[str] = frozenset(
    {"homeassistant.turn_on", "homeassistant.turn_off", "homeassistant.toggle"}
)

_METADATA_HOSTNAMES: frozenset[str] = frozenset(
    {
        "metadata.google.internal",
        "metadata.goog",
        "metadata",
        "169.254.169.254",
        "fd00:ec2::254",
    }
)
_METADATA_V4_NET = ipaddress.ip_network("169.254.0.0/16")
_AWS_METADATA_V6 = ipaddress.ip_address("fd00:ec2::254")
_PRIVATE_HOST_SUFFIXES: tuple[str, ...] = (".localhost", ".local", ".internal")

_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:(?!\d+(?:/|$))")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_XML_TAG_RE = re.compile(r"</?[a-zA-Z_][a-zA-Z0-9_:-]*(?:\s[^>]*)?>?")
_WHITESPACE_RE = re.compile(r"\s+")

_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]+")
_SK_RE = re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{8,}")
_AIZA_RE = re.compile(r"\bAIza[A-Za-z0-9_-]{10,}")
_HEADER_KEY_RE = re.compile(
    r"(?i)\b(x-api-key|x-goog-api-key|api-key|authorization)(\s*[:=]\s*)(Bearer\s+)?[^\s,;\"']+"
)
_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:key|api_key|apikey|token|access_token|secret)=)[^&\s\"']+"
)


def _iter_ip_variants(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    variants: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [ip]
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        variants.append(mapped)
    return variants


def is_private_or_local_url(url: str) -> bool:
    """Return True if the URL points to loopback, RFC1918, ULA, or a local hostname."""
    try:
        normalized = validate_endpoint_url(url, allow_private=True)
    except ValueError:
        return False
    host = (urlsplit(normalized).hostname or "").rstrip(".").lower()
    if not host:
        return False
    if host == "localhost" or host.endswith(_PRIVATE_HOST_SUFFIXES):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "." not in host
    for addr in _iter_ip_variants(ip):
        if addr.is_loopback or addr.is_private or addr.is_link_local:
            return True
    return False


def validate_endpoint_url(url: str, *, allow_private: bool = True) -> str:
    """Validate and normalize an HTTP/HTTPS endpoint URL, blocking SSRF vectors."""
    if not isinstance(url, str):
        raise ValueError("URL must be a string")  # noqa: TRY004
    raw = url.strip()
    if not raw:
        raise ValueError("URL cannot be empty")

    if "://" in raw:
        candidate = raw
    elif _SCHEME_RE.match(raw):
        scheme = raw.split(":", 1)[0].lower()
        raise ValueError(f"Unsupported URL scheme: {scheme}")
    else:
        candidate = f"http://{raw}"

    parsed = urlsplit(candidate)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: {scheme or 'none'}")

    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("URL must not contain embedded credentials")

    # Access port to force ValueError on malformed ports.
    _ = parsed.port

    hostname = (parsed.hostname or "").rstrip(".").lower()
    if not hostname:
        raise ValueError("URL must include a valid hostname")

    if hostname in _METADATA_HOSTNAMES:
        raise ValueError(f"Blocked metadata endpoint: {hostname}")

    try:
        ip = ipaddress.ip_address(hostname)
    except ValueError:
        ip = None

    if ip is not None:
        for addr in _iter_ip_variants(ip):
            if addr.is_unspecified:
                raise ValueError(f"Blocked unspecified IP address: {hostname}")
            if isinstance(addr, ipaddress.IPv4Address) and addr in _METADATA_V4_NET:
                raise ValueError(f"Blocked link-local/metadata IP address: {hostname}")
            if addr == _AWS_METADATA_V6:
                raise ValueError(f"Blocked metadata IP address: {hostname}")
            if addr.is_multicast:
                raise ValueError(f"Blocked multicast IP address: {hostname}")
            if not allow_private and (
                addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved
            ):
                raise ValueError(f"Private or local IP address is not allowed: {hostname}")
    else:
        try:
            socket.inet_aton(hostname)
        except OSError:
            pass
        else:
            raise ValueError(f"Non-canonical IPv4 address is not allowed: {hostname}")
        if hostname.isdigit():
            raise ValueError(f"Non-canonical IPv4 address is not allowed: {hostname}")
        if not allow_private and (
            hostname == "localhost" or hostname.endswith(_PRIVATE_HOST_SUFFIXES)
        ):
            raise ValueError(f"Private or local hostname is not allowed: {hostname}")

    return candidate.rstrip("/")


def redact_secrets(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Mask API keys, bearer tokens, query parameters, and explicit secrets in text."""
    if not text:
        return ""
    out = str(text)
    for secret in extra_secrets:
        if isinstance(secret, str) and len(secret) >= 6:
            out = out.replace(secret, "***")
    out = _BEARER_RE.sub(r"\1***", out)
    out = _SK_RE.sub("***", out)
    out = _AIZA_RE.sub("***", out)
    out = _HEADER_KEY_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{m.group(3) or ''}***", out)
    out = _QUERY_SECRET_RE.sub(r"\1***", out)
    return out


def sanitize_prompt_text(text: str, max_len: int = 200) -> str:
    """Sanitize untrusted text before placing it inside an AI prompt."""
    if text is None:
        return ""
    cleaned = str(text).replace("\r", " ").replace("\n", " ").replace("\t", " ")
    cleaned = _CONTROL_CHARS_RE.sub("", cleaned)
    cleaned = _XML_TAG_RE.sub(" ", cleaned)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if max_len > 0 and len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip()
    elif max_len <= 0:
        return ""
    return cleaned


def contains_template(node: Any) -> bool:
    """Return True if node (or any nested dict/list/string) contains Jinja template markers."""
    if isinstance(node, str):
        return "{{" in node or "{%" in node or "{#" in node
    if isinstance(node, Mapping):
        return any(contains_template(v) for v in node.values())
    if isinstance(node, (list, tuple, set)):
        return any(contains_template(item) for item in node)
    return False


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _collect_refs(node: Any, key: str, out: set[str]) -> set[str]:
    if isinstance(node, Mapping):
        for k, v in node.items():
            if k == key:
                for item in _as_list(v):
                    if isinstance(item, str):
                        for part in item.split(","):
                            part = part.strip()
                            if part:
                                out.add(part)
            else:
                _collect_refs(v, key, out)
    elif isinstance(node, list):
        for item in node:
            _collect_refs(item, key, out)
    return out


def _iter_action_steps(node: Any) -> Iterable[Mapping[str, Any]]:
    """Yield every action mapping recursively (including choose/if/repeat/parallel/sequence)."""
    if isinstance(node, list):
        for item in node:
            yield from _iter_action_steps(item)
        return
    if not isinstance(node, Mapping):
        return

    yield node

    if "choose" in node:
        for opt in _as_list(node.get("choose")):
            if isinstance(opt, Mapping):
                yield from _iter_action_steps(opt.get("sequence"))
        yield from _iter_action_steps(node.get("default"))

    if "if" in node or "then" in node or "else" in node:
        yield from _iter_action_steps(node.get("then"))
        yield from _iter_action_steps(node.get("else"))

    if isinstance(node.get("repeat"), Mapping):
        yield from _iter_action_steps(node["repeat"].get("sequence"))

    for key in ("parallel", "sequence"):
        if key in node:
            yield from _iter_action_steps(node.get(key))


def _step_targets(step: Mapping[str, Any]) -> tuple[set[str], set[str], set[str]]:
    ents: set[str] = set()
    devs: set[str] = set()
    areas: set[str] = set()
    sources = [step]
    if isinstance(step.get("target"), Mapping):
        sources.append(step["target"])
    if isinstance(step.get("data"), Mapping):
        sources.append(step["data"])
    for src in sources:
        for key, bucket in (("entity_id", ents), ("device_id", devs), ("area_id", areas)):
            for item in _as_list(src.get(key)):
                if isinstance(item, str):
                    for part in item.split(","):
                        part = part.strip()
                        if part:
                            bucket.add(part)
    return ents, devs, areas


def _meta_attr(meta: Any, attr: str) -> str:
    if isinstance(meta, Mapping):
        val = meta.get(attr)
    else:
        val = getattr(meta, attr, None)
    return str(val).lower() if val is not None else ""


def _is_garage_or_gate_entity(
    eid: str,
    entities_meta: Mapping[str, Any] | None,
    catalog: Mapping[str, Any] | None,
) -> bool:
    low = eid.lower()
    if "garage" in low or "gate" in low:
        return True
    for source in (entities_meta, (catalog or {}).get("entities") if catalog else None):
        if isinstance(source, Mapping) and eid in source:
            meta = source[eid]
            if _meta_attr(meta, "device_class") in ("garage", "gate"):
                return True
            name = _meta_attr(meta, "name")
            friendly = _meta_attr(meta, "friendly_name")
            area = _meta_attr(meta, "area")
            if any(w in field for field in (name, friendly, area) for w in ("garage", "gate")):
                return True
    return False


def _catalog_entities_for_targets(
    devs: set[str],
    areas: set[str],
    catalog: Mapping[str, Any] | None,
) -> set[str]:
    if not catalog or not (devs or areas):
        return set()
    matched: set[str] = set()
    area_names = {
        a["id"]: str(a.get("name") or "").lower()
        for a in catalog.get("areas", [])
        if isinstance(a, Mapping) and a.get("id")
    }
    target_area_names = {area_names[aid] for aid in areas if area_names.get(aid)}
    for dev in catalog.get("devices", []):
        if isinstance(dev, Mapping) and dev.get("id") in devs:
            for eid in dev.get("entities") or ():
                if isinstance(eid, str):
                    matched.add(eid)
    for eid, info in (catalog.get("entities") or {}).items():
        if not isinstance(info, Mapping):
            continue
        if (
            info.get("area_id") in areas
            or (info.get("area") and str(info["area"]).lower() in target_area_names)
            or info.get("device_id") in devs
        ):
            matched.add(eid)
    return matched


def _targets_garage_or_gate(
    step: Mapping[str, Any],
    ents: set[str],
    devs: set[str],
    areas: set[str],
    entities_meta: Mapping[str, Any] | None,
    catalog: Mapping[str, Any] | None,
) -> bool:
    blob = json.dumps(step, default=str).lower()
    if "garage" in blob or "gate" in blob:
        return True
    for eid in ents:
        if _is_garage_or_gate_entity(eid, entities_meta, catalog):
            return True
    if catalog:
        for area in catalog.get("areas", []):
            if isinstance(area, Mapping) and area.get("id") in areas:
                aname = str(area.get("name") or "").lower()
                if "garage" in aname or "gate" in aname:
                    return True
        for dev in catalog.get("devices", []):
            if isinstance(dev, Mapping) and dev.get("id") in devs:
                dname = str(dev.get("name") or "").lower()
                if "garage" in dname or "gate" in dname:
                    return True
        for eid in _catalog_entities_for_targets(devs, areas, catalog):
            if eid.startswith("cover.") and _is_garage_or_gate_entity(eid, entities_meta, catalog):
                return True
    return False


def _is_unsafe_cover_position(step: Mapping[str, Any]) -> bool:
    data = step.get("data") if isinstance(step.get("data"), Mapping) else {}
    pos = data.get("position", step.get("position"))
    if pos is None:
        return True
    try:
        return float(pos) > 0
    except (TypeError, ValueError):
        return True


def check_unsafe_automation(
    config: Mapping[str, Any],
    entities_meta: Mapping[str, Any] | None = None,
    *,
    catalog: Mapping[str, Any] | None = None,
) -> str | None:
    """Return a human-readable reason if the automation uses unsafe services, targets, or templates."""
    if not isinstance(config, Mapping):
        return "invalid automation config"

    actions_node = config.get("actions", config.get("action", []))
    steps = list(_iter_action_steps(actions_node))

    # Check explicit templated service names first for clear diagnostics.
    for step in steps:
        raw_svc = step.get("action", step.get("service"))
        if isinstance(raw_svc, str) and "{" in raw_svc:
            return f"uses a templated action ({raw_svc.strip().lower()})"

    for key in (
        "triggers",
        "trigger",
        "conditions",
        "condition",
        "actions",
        "action",
        "variables",
        "trigger_variables",
    ):
        if key in config and contains_template(config[key]):
            return f"uses a templated expression in {key} (templates are not allowed)"

    for step in steps:
        raw_svc = step.get("action", step.get("service"))
        if not isinstance(raw_svc, str):
            continue
        service = raw_svc.strip().lower()
        if not service:
            continue

        for bad in UNSAFE_SERVICES:
            if service == bad or (bad.endswith(".") and service.startswith(bad)):
                return f"uses {service}"

        ents, devs, areas = _step_targets(step)
        resolved_ents = set(ents) | _catalog_entities_for_targets(devs, areas, catalog)

        if service in GENERIC_TOGGLE_SERVICES:
            for eid in sorted(resolved_ents):
                domain = eid.split(".", 1)[0].lower()
                if domain in UNSAFE_TARGET_DOMAINS_FOR_GENERIC_SERVICES:
                    return f"uses {service} on protected entity {eid}"
            if service in ("homeassistant.turn_on", "homeassistant.toggle"):
                cover_ents = {e for e in resolved_ents if e.startswith("cover.")}
                if (cover_ents or devs or areas) and _targets_garage_or_gate(
                    step, cover_ents, devs, areas, entities_meta, catalog
                ):
                    return f"uses {service} on a garage door or gate"

        if (
            service in ("cover.open_cover", "cover.toggle")
            or (service == "cover.set_cover_position" and _is_unsafe_cover_position(step))
        ) and _targets_garage_or_gate(step, ents, devs, areas, entities_meta, catalog):
            return f"uses {service} on a garage door or gate"

    return None


def check_choose_structure(config: Mapping[str, Any]) -> str | None:
    """Every 'trigger' condition in a choose must reference a defined trigger id, and vice versa."""
    trig_raw = config.get("triggers")
    if trig_raw is None:
        trig_raw = config.get("trigger")
    triggers = _as_list(trig_raw)
    trig_ids = {
        str(t.get("id"))
        for t in triggers
        if isinstance(t, Mapping) and t.get("id") is not None
    }

    used: set[str] = set()
    act_raw = config.get("actions")
    if act_raw is None:
        act_raw = config.get("action")
    actions = _as_list(act_raw)

    for step in actions:
        if not isinstance(step, Mapping):
            return "an action is not an object"
        choose_list = step.get("choose")
        if choose_list is None:
            continue
        if not isinstance(choose_list, list):
            return "choose must be a list"
        for opt in choose_list:
            if not isinstance(opt, Mapping):
                return "a choose option is not an object"
            for cond in _as_list(opt.get("conditions")):
                if isinstance(cond, Mapping) and cond.get("condition") == "trigger":
                    for cid in _as_list(cond.get("id")):
                        used.add(str(cid))

    if missing := sorted(used - trig_ids):
        return f"a choose option refers to trigger id(s) {missing} that no trigger has"
    if used and (unused := sorted(trig_ids - used)):
        return f"trigger id(s) {unused} have no choose option, so they would do nothing"
    return None


def check_automation_config(
    config: Any,
    known_entities: set[str],
    *,
    catalog: Mapping[str, Any] | None = None,
    entities_meta: Mapping[str, Any] | None = None,
    allow_device_or_area: bool = False,
) -> str | None:
    """Unified validator for AI-generated and user-edited automation configs."""
    if not isinstance(config, Mapping):
        return "no automation in the answer"

    if "mode" in config and config["mode"] not in ("single", "restart", "queued", "parallel"):
        return f"invalid mode {config['mode']!r}"

    if (err := check_choose_structure(config)) is not None:
        return err

    ents = _collect_refs(config, "entity_id", set())
    devs = _collect_refs(config, "device_id", set())
    areas = _collect_refs(config, "area_id", set())

    can_use_dev_area = allow_device_or_area or catalog is not None
    if can_use_dev_area:
        if not (ents or devs or areas):
            return "refers to no devices"
    elif not ents:
        return "refers to no devices"

    valid_entities = set(known_entities) | {"sun.sun"}
    if catalog is not None:
        valid_entities |= set((catalog.get("entities") or {}).keys())

    if bad := sorted(ents - valid_entities):
        return "unknown entities: " + ", ".join(bad[:3])

    if catalog is not None:
        known_devs = {d["id"] for d in catalog.get("devices", []) if isinstance(d, Mapping) and "id" in d}
        known_areas = {a["id"] for a in catalog.get("areas", []) if isinstance(a, Mapping) and "id" in a}
        if bad := sorted(devs - known_devs):
            return "unknown devices: " + ", ".join(bad[:3])
        if bad := sorted(areas - known_areas):
            return "unknown areas: " + ", ".join(bad[:3])

    if why := check_unsafe_automation(config, entities_meta=entities_meta, catalog=catalog):
        return f"not allowed ({why})"

    return None

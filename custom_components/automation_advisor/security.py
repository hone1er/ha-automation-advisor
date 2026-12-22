"""Security primitives for Jarvis / Automation Advisor (pure Python, zero HA imports)."""

from __future__ import annotations

import ipaddress
import json
import re
import socket
import unicodedata
from collections.abc import Iterable, Mapping
from datetime import date, time
from typing import Any
from urllib.parse import urlsplit, urlunsplit

# Named here only for a short, clear message: everything that is not in ALLOWED_ACTIONS is refused too.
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
    "homeassistant.reload_all",
    "homeassistant.reload_config_entry",
    "homeassistant.reload_core_config",
    "homeassistant.reload_custom_templates",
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

_SWITCHING = frozenset({"turn_on", "turn_off", "toggle"})
_SELECTING = frozenset({"select_option", "select_next", "select_previous", "select_first", "select_last"})

# All an AI-written or hand-edited automation may call. New Home Assistant actions are refused until
# they are added here. notify.*, tts.*_say and script.<id> have names of their own: service_problem().
ALLOWED_ACTIONS: dict[str, frozenset[str]] = {
    "homeassistant": _SWITCHING,
    "light": _SWITCHING,
    "switch": _SWITCHING,
    "input_boolean": _SWITCHING,
    "siren": _SWITCHING,
    "fan": _SWITCHING | {"set_percentage", "increase_speed", "decrease_speed", "oscillate", "set_direction",
                         "set_preset_mode"},
    "cover": frozenset({"open_cover", "close_cover", "stop_cover", "toggle", "set_cover_position",
                        "open_cover_tilt", "close_cover_tilt", "stop_cover_tilt", "toggle_cover_tilt",
                        "set_cover_tilt_position"}),
    "valve": frozenset({"close_valve", "stop_valve"}),
    "climate": _SWITCHING | {"set_temperature", "set_hvac_mode", "set_preset_mode", "set_fan_mode",
                             "set_humidity", "set_swing_mode", "set_swing_horizontal_mode"},
    "humidifier": _SWITCHING | {"set_humidity", "set_mode"},
    "media_player": _SWITCHING | {
        "volume_up", "volume_down", "volume_set", "volume_mute", "media_play", "media_pause", "media_stop",
        "media_play_pause", "media_next_track", "media_previous_track", "media_seek", "play_media",
        "select_source", "select_sound_mode", "shuffle_set", "repeat_set", "clear_playlist", "join", "unjoin"},
    "vacuum": _SWITCHING | {"start", "pause", "stop", "return_to_base", "locate", "clean_spot", "set_fan_speed"},
    "lock": frozenset({"lock"}),
    "button": frozenset({"press"}),
    "input_button": frozenset({"press"}),
    "number": frozenset({"set_value"}),
    "input_number": frozenset({"set_value", "increment", "decrement"}),
    "input_datetime": frozenset({"set_datetime"}),
    "select": _SELECTING,
    "input_select": _SELECTING,
    "timer": frozenset({"start", "pause", "cancel", "finish", "change"}),
    "counter": frozenset({"increment", "decrement", "reset", "set_value"}),
    "scene": frozenset({"turn_on"}),
    "script": frozenset({"turn_on"}),
    "tts": frozenset({"speak"}),
    "persistent_notification": frozenset({"create"}),
}

# Action steps and the keys each may have. Anything else (event, device actions, service_template,
# wait_template, response_variable...) is refused.
_STEP_KEYS: dict[str, frozenset[str]] = {
    "action": frozenset({"data", "target", "entity_id"}),
    "service": frozenset({"data", "target", "entity_id"}),
    "scene": frozenset(),
    "delay": frozenset(),
    "wait_for_trigger": frozenset({"timeout", "continue_on_timeout"}),
    "choose": frozenset({"default"}),
    "if": frozenset({"then", "else"}),
    "repeat": frozenset(),
    "parallel": frozenset(),
    "sequence": frozenset(),
    "stop": frozenset({"error"}),
    "variables": frozenset(),
    "set_conversation_response": frozenset(),
}
_STEP_COMMON = frozenset({"alias", "enabled", "continue_on_error", "note", "metadata"})
# Every key that makes Home Assistant pick a step type. With two of them it picks one by its own order
# (device_id before action), so a step must have exactly one.
_STEP_TYPES = frozenset(_STEP_KEYS) | {"condition", "and", "or", "not", "event", "device_id", "wait_template",
                                       "service_template"}
_CONFIG_KEYS = frozenset({
    "id", "alias", "description", "mode", "max", "max_exceeded", "initial_state", "trace", "variables",
    "trigger_variables", "triggers", "trigger", "conditions", "condition", "actions", "action",
})

UNSAFE_TARGET_DOMAINS_FOR_GENERIC_SERVICES: frozenset[str] = frozenset(
    {"automation", "lock", "alarm_control_panel", "camera", "group", "remote", "script", "valve", "water_heater"}
)

GENERIC_TOGGLE_SERVICES: frozenset[str] = frozenset(
    {"homeassistant.turn_on", "homeassistant.turn_off", "homeassistant.toggle"}
)

# What these do is not visible to the check, so their names must not suggest unlocking or opening.
_OPAQUE_DOMAINS = frozenset({"scene", "script", "button", "input_button", "switch", "input_boolean", "number",
                             "input_number", "select", "input_select"})
_UNLOCK_RE = re.compile(r"unlock|unlatch|disarm|factory reset|entsperr|entriegel|aufschlie|desbloque|destranc"
                        r"|d[eé]verrouill|sblocc")
_OPEN_RE = re.compile(r"open|release|buzzer|strike|abrir|öffn|ouvr")
_GATE_RE = re.compile(r"(?<![a-z])(?:front|back|side|main|driveway|garden|car|pool)?gates?(?![a-z])")
_DOOR_RE = re.compile(r"(?<!in)(?<!out)doors?(?![a-z])")
_HARMLESS_RE = re.compile(r"light|lamp|(?<![a-z])led|bulb|heat|(?<![a-z])fan|camera|bell|chime|sensor|battery|identify"
                          r"|restart|reboot|(?<![a-z])ping|update|firmware|timeout|delay|duration|threshold|brightness"
                          r"|temperature|volume|notif|remind|alert|clos(?!et)|shut")
_ENTITY_ID_RE = re.compile(r"[a-z0-9_]+\.[a-z0-9_]+")
_PROTECTED_REF_RE = re.compile(r"\s*(?:lock|alarm_control_panel|automation)\.[a-z0-9_]+\s*", re.IGNORECASE)
_MAX_NODES = 20_000
_MAX_DEPTH = 40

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
_NAT64_NET = ipaddress.ip_network("64:ff9b::/96")
_V4_COMPATIBLE_NET = ipaddress.ip_network("::/96")
_SHARED_NET = ipaddress.ip_network("100.64.0.0/10")  # carrier-grade NAT, also Tailscale
# Spelled out: ipaddress.is_private also covers documentation and benchmark ranges.
_LAN_NETS = tuple(ipaddress.ip_network(net) for net in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16",
    "::1/128", "fc00::/7", "fe80::/10",
))
_LAN_SUFFIXES: tuple[str, ...] = (".local", ".lan", ".home", ".home.arpa", ".internal")

_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:(?!\d+(?:/|$))")
_HOSTNAME_RE = re.compile(r"(?=.{1,253}$)(?:[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?(?:\.(?!$)|$))+")
_NUMERIC_HOST_RE = re.compile(r"(?:^|\.)(?:\d+|0x[0-9a-f]*)$")
_ZONE_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")

_LINE_BREAKS_RE = re.compile(r"[\t\n\v\f\r\x85\u2028\u2029]")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
# Characters nobody sees: zero-width, bidi controls, fillers, variation selectors, tag characters and
# lone surrogates. They can hide text from the person who reads a name but not from the AI.
_INVISIBLE_RE = re.compile(
    "[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b\u200e\u200f\u202a-\u202e\u2060-\u206f"
    "\u3164\ufe00-\ufe0f\ufeff\uffa0\ufff0-\ufffb\U0001bca0-\U0001bca3\U0001d173-\U0001d17a"
    "\U000e0000-\U000e0fff\ud800-\udfff]"
)
# The two zero-width joiners are part of normal spelling in Arabic, Persian and Indic scripts: kept
# (once) after such a letter, dropped everywhere else.
_JOINER_RE = re.compile("(?<![\u0600-\u08ff\u0900-\u0dff\u1000-\u109f\u1780-\u18af])[\u200c\u200d]")
_TAG_RE = re.compile(r"<\s*[/!?]\s*[^\W\d][^<>]*>|<[^\W\d][\w:.-]*(?:\s[^<>]*)?/?>")
_HALF_CLOSING_TAG_RE = re.compile(r"<\s*[/!?]+")
_HALF_TAG_RE = re.compile(r"<(?=\s*[^\W\d])")
_ANGLE_LOOKALIKES = str.maketrans({"\uff1c": "<", "\ufe64": "<", "\uff1e": ">", "\ufe65": ">"})
_WHITESPACE_RE = re.compile(r"\s+")

_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]+")
_SK_RE = re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{8,}")
_AIZA_RE = re.compile(r"\bAIza[A-Za-z0-9_-]{10,}")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
_HEADER_KEY_RE = re.compile(
    r"(?i)\b(x-api-key|x-goog-api-key|api[-_]key|authorization)([\"']?\s*[:=]\s*[\"']?)"
    r"((?:Bearer|Basic|Token)\s+)?[^\s,;\"'&]+"
)
_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:key|api_key|apikey|token|access_token|secret)=)[^&\s\"']+"
)
_USERINFO_RE = re.compile(r"(://)[^\s/@:\"']*:[^\s/@\"']+@")


# ------------------------------------------------------------------------------------------- URLs


def _ip_of(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """The address a literal host means, without zone; an IPv4-mapped IPv6 address is that IPv4 address."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address):
        return ip.ipv4_mapped or ipaddress.IPv6Address(int(ip))
    return ip


def _iter_ip_variants(
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """The address itself and the IPv4 address a gateway may translate it to (6to4, NAT64)."""
    variants: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [ip]
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.sixtofour is not None:
            variants.append(ip.sixtofour)
        elif ip in _NAT64_NET or (ip in _V4_COMPATIBLE_NET and int(ip) > 1):
            variants.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    return variants


def _is_lan_host(host: str) -> bool:
    host = host.rstrip(".").lower()
    if (ip := _ip_of(host)) is not None:
        return any(ip in net for net in _LAN_NETS if net.version == ip.version)
    return bool(host) and (host == "localhost" or "." not in host or host.endswith(_LAN_SUFFIXES))


def is_lan_url(url: str) -> bool:
    """True only for loopback, private / ULA / link-local literal IPs, localhost, single-label names and
    .local, .lan, .home, .home.arpa and .internal names.

    Judged by the text alone, without DNS. False for anything validate_endpoint_url refuses (such as
    cloud metadata addresses) and for 100.64.0.0/10: that range is shared by the customers of a provider,
    so it is not "at home", even though validate_endpoint_url treats it as private. Tailscale uses it
    too; use https:// or a MagicDNS single-label name there."""
    try:
        return _is_lan_host(urlsplit(validate_endpoint_url(url)).hostname or "")
    except ValueError:
        return False


def require_safe_transport(url: str, has_key: bool) -> None:
    """Raise ValueError when an API key or token would travel unencrypted beyond the local network."""
    if not has_key:
        return
    clean = validate_endpoint_url(url)
    if urlsplit(clean).scheme != "https" and not is_lan_url(clean):
        raise ValueError(
            f"The API key would be sent unencrypted to {urlsplit(clean).hostname}. Use https://, or an "
            "address on your own network."
        )


def validate_endpoint_url(url: str, *, allow_private: bool = True) -> str:
    """Validate and normalize an HTTP/HTTPS endpoint URL, blocking SSRF vectors."""
    if not isinstance(url, str):
        raise ValueError("URL must be a string")  # noqa: TRY004
    raw = url.strip()
    if not raw:
        raise ValueError("URL cannot be empty")
    # urlsplit drops some of these silently and HTTP clients read them differently.
    if "\\" in raw or any(c.isspace() or unicodedata.category(c)[0] == "C" for c in raw):
        raise ValueError("URL must not contain spaces, backslashes or control characters")
    if "#" in raw:
        raise ValueError("URL must not contain a fragment (#)")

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

    hostname = (parsed.hostname or "").removesuffix(".").lower()
    if not hostname:
        raise ValueError("URL must include a valid hostname")
    if not hostname.isascii():
        # HTTP clients turn look-alikes such as full-width digits and dots into a plain address.
        raise ValueError("Hostname must be plain ASCII (write an international name in its xn-- form)")

    if hostname in _METADATA_HOSTNAMES:
        raise ValueError(f"Blocked metadata endpoint: {hostname}")

    ip = _ip_of(hostname)
    if ip is not None:
        zone = hostname.partition("%")[2]
        if "%" in hostname and not (_ZONE_RE.fullmatch(zone) and ip.is_link_local):
            raise ValueError(f"Invalid IPv6 zone: {hostname}")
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
                or (isinstance(addr, ipaddress.IPv4Address) and addr in _SHARED_NET)
            ):
                raise ValueError(f"Private or local IP address is not allowed: {hostname}")
    else:
        try:
            socket.inet_aton(hostname)
        except OSError:
            numeric = _NUMERIC_HOST_RE.search(hostname) is not None  # inet_aton differs per platform
        else:
            numeric = True
        if numeric:
            raise ValueError(f"Non-canonical IPv4 address is not allowed: {hostname}")
        if not _HOSTNAME_RE.fullmatch(hostname):
            raise ValueError(f"Invalid hostname: {hostname}")
        if not allow_private and (_is_lan_host(hostname) or hostname.endswith(".localhost")):
            raise ValueError(f"Private or local hostname is not allowed: {hostname}")

    return urlunsplit((scheme, parsed.netloc, parsed.path, parsed.query, "")).rstrip("/")


# ------------------------------------------------------------------------------------------- text


def redact_secrets(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Mask API keys, bearer tokens, query parameters, and explicit secrets in text."""
    if not text:
        return ""
    out = str(text)
    known = {s for s in extra_secrets if isinstance(s, str) and len(s) >= 6}
    for secret in sorted(known, key=len, reverse=True):  # a secret may contain another one
        out = out.replace(secret, "***")
    out = _BEARER_RE.sub(r"\1***", out)
    out = _SK_RE.sub("***", out)
    out = _AIZA_RE.sub("***", out)
    out = _JWT_RE.sub("***", out)
    out = _HEADER_KEY_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{m.group(3) or ''}***", out)
    out = _QUERY_SECRET_RE.sub(r"\1***", out)
    out = _USERINFO_RE.sub(r"\1***@", out)
    return out


def sanitize_prompt_text(text: str, max_len: int = 200) -> str:
    """Sanitize untrusted text before placing it inside an AI prompt: one line, nothing invisible, and
    nothing that reads as an opening or closing tag. "Lux < 10" stays as it is."""
    if text is None or max_len <= 0:
        return ""
    cleaned = _LINE_BREAKS_RE.sub(" ", str(text))
    cleaned = _INVISIBLE_RE.sub("", _CONTROL_CHARS_RE.sub("", cleaned))
    cleaned = _JOINER_RE.sub("", cleaned).translate(_ANGLE_LOOKALIKES)
    for _ in range(10):  # removing a tag can join the halves of another one
        cleaned, found = _TAG_RE.subn(" ", cleaned)
        if not found:
            break
    cleaned = _HALF_TAG_RE.sub("‹", _HALF_CLOSING_TAG_RE.sub(" ", cleaned))
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    return cleaned[:max_len].rstrip()


# ----------------------------------------------------------------------------- automation checks


_MARKDOWN_RE = re.compile(r"([\\`*_{}\[\]<>#|~!])")


def escape_markdown(text: str) -> str:
    """Text for a notification: shown as it is, never as a link, picture or tag."""
    return _MARKDOWN_RE.sub(r"\\\1", str(text)).replace("://", ":\u200b//")


def contains_template(node: Any) -> bool:
    """Return True if node (or any nested key, value or item) contains Jinja template markers."""
    if isinstance(node, str):
        return "{{" in node or "{%" in node or "{#" in node
    if isinstance(node, Mapping):
        return any(contains_template(k) or contains_template(v) for k, v in node.items())
    if isinstance(node, (list, tuple, set, frozenset)):
        return any(contains_template(item) for item in node)
    return False


def _shape_problem(config: Mapping[str, Any]) -> str | None:
    """Only plain data of a sane size: YAML can hold loops, objects and aliases that multiply."""
    stack: list[tuple[Any, int]] = [(config, 0)]
    seen = 0
    while stack:
        node, depth = stack.pop()
        seen += 1
        if seen > _MAX_NODES or depth > _MAX_DEPTH:
            return "is too large or too deeply nested"
        if isinstance(node, Mapping):
            if not all(isinstance(key, str) for key in node):
                return "has a key that is not text"
            stack.extend((value, depth + 1) for value in node.values())
        elif isinstance(node, list):
            stack.extend((item, depth + 1) for item in node)
        elif node is not None and not isinstance(node, (str, int, float, date, time)):
            return f"has a value that is not plain data ({type(node).__name__})"
    return None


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
            if _meta_attr(meta, "device_class") in ("garage", "gate", "door"):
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


def _with_members(ents: set[str], catalog: Mapping[str, Any] | None) -> set[str]:
    """The entities and, for groups the catalog knows the members of, everything inside them."""
    known = (catalog or {}).get("entities") or {}
    out, todo = set(ents), list(ents)
    while todo:
        info = known.get(todo.pop())
        members = info.get("members") if isinstance(info, Mapping) else None
        new = {m for m in members or () if isinstance(m, str)} - out
        out |= new
        todo += new
    return out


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


def service_problem(service: str) -> str | None:
    """Why no automation may call this service, or None. Looks at the name only, not at the targets."""
    service = service.strip().lower()
    if any(service == bad or (bad.endswith(".") and service.startswith(bad)) for bad in UNSAFE_SERVICES):
        return f"uses {service}"
    domain, _, name = service.partition(".")
    if name in ALLOWED_ACTIONS.get(domain, ()):
        return None
    if _ENTITY_ID_RE.fullmatch(service) and (
        domain == "notify"
        or (domain == "tts" and name.endswith("_say"))
        or (domain == "script" and name not in ("turn_off", "toggle"))
    ):
        return None
    return (f"uses {service}, which is not on the list of allowed actions; use an ordinary light, switch, "
            "fan, cover, climate, media_player, helper, scene, script or notify action")


def _entity_names(eid: str, entities_meta: Mapping[str, Any] | None, catalog: Mapping[str, Any] | None) -> str:
    """The entity's id and known names as plain lower-case words."""
    parts = [eid.partition(".")[2]]
    for source in (entities_meta, (catalog or {}).get("entities")):
        if isinstance(source, Mapping) and eid in source:
            parts += [_meta_attr(source[eid], "name"), _meta_attr(source[eid], "friendly_name")]
    return re.sub(r"[\W_]+", " ", " ".join(parts).lower())


def _suggests_opening(domain: str, words: str) -> bool:
    """Whether a name reads like unlocking, disarming or opening a garage, gate or door."""
    if _UNLOCK_RE.search(words):
        return True
    garage, gate, door = "garage" in words, bool(_GATE_RE.search(words)), bool(_DOOR_RE.search(words))
    if _OPEN_RE.search(words) and (garage or gate or door):
        return True
    if _HARMLESS_RE.search(words):  # "Garage door light", "Gate camera restart", "Close garage door"
        return False
    return gate or (garage and door) or (domain in ("button", "input_button") and (garage or door))


def _target_ids(step: Mapping[str, Any]) -> tuple[set[str], set[str], set[str], str | None]:
    """The (entities, devices, areas) a service call acts on, or why they cannot be read."""
    found: dict[str, set[str]] = {"entity_id": set(), "device_id": set(), "area_id": set()}
    for where in ("target", "data"):
        if not isinstance(step.get(where), (Mapping, type(None))):
            return set(), set(), set(), f"has a {where} that is not an object"
    target, data = step.get("target") or {}, step.get("data") or {}
    for key in (*target, *data):
        if key in ("label_id", "floor_id"):
            return set(), set(), set(), f"targets a {key}, which cannot be checked; use entity_id or area_id"
    if unknown := sorted(set(target) - set(found)):
        return set(), set(), set(), f"has a target with {unknown[0]!r}; use entity_id, device_id or area_id"
    for source in (step, target, data):
        for key, bucket in found.items():
            for item in _as_list(source.get(key)):
                if not isinstance(item, str):
                    return set(), set(), set(), f"has a {key} that is not text"
                bucket.update(part.strip() for part in item.split(",") if part.strip())
    entities = {eid.lower() for eid in found["entity_id"]}
    if bad := sorted(eid for eid in entities if not _ENTITY_ID_RE.fullmatch(eid)):
        return set(), set(), set(), f"targets {bad[0]!r}, which is not an entity id; list the entities"
    return entities, found["device_id"], found["area_id"], None


def _protected_ref(node: Any) -> str | None:
    """A lock, alarm or automation handed over inside service data (for example to a script)."""
    if isinstance(node, str):
        return next((p.strip() for p in node.split(",") if _PROTECTED_REF_RE.fullmatch(p)), None)
    if isinstance(node, Mapping):
        node = [*node, *node.values()]
    if isinstance(node, list):
        return next((ref for item in node if (ref := _protected_ref(item))), None)
    return None


def _call_problem(
    step: Mapping[str, Any],
    raw_service: Any,
    entities_meta: Mapping[str, Any] | None,
    catalog: Mapping[str, Any] | None,
) -> str | None:
    """Why a service call is not allowed: the service, then everything it acts on."""
    if not isinstance(raw_service, str) or not raw_service.strip():
        return "has an action without a service name"
    service = raw_service.strip().lower()
    if why := service_problem(service):
        return why
    ents, devs, areas, why = _target_ids(step)
    if why:
        return f"{why} ({service})"

    domain, _, name = service.partition(".")
    data = step.get("data") or {}
    generic = service in GENERIC_TOGGLE_SERVICES
    opens = service in ("cover.open_cover", "cover.toggle") or (
        service == "cover.set_cover_position" and _is_unsafe_cover_position(step)
    )
    if domain == "script" and name != "turn_on":
        ents.add(service)
    resolved = _with_members(ents | _catalog_entities_for_targets(devs, areas, catalog), catalog)

    if generic or opens or domain in _OPAQUE_DOMAINS:
        if (devs or areas) and not catalog:
            return f"uses {service} on a whole area or device, which cannot be checked here; use entity_id"
        if not generic and (group := next((e for e in sorted(ents) if e.startswith("group.")), None)):
            return f"uses {service} on {group}, whose members cannot be checked; list the entities"

    if generic:
        for eid in sorted(resolved):
            if eid.split(".", 1)[0] in UNSAFE_TARGET_DOMAINS_FOR_GENERIC_SERVICES:
                return f"uses {service} on protected entity {eid}"
        for eid in sorted(ents):
            if name not in ALLOWED_ACTIONS.get(eid.split(".", 1)[0], ()) and not eid.startswith("cover."):
                return f"uses {service} on {eid}, which it cannot switch"
        if name != "turn_off":
            covers = {e for e in resolved if e.startswith("cover.")}
            if (covers or devs or areas) and _targets_garage_or_gate(
                step, covers, devs, areas, entities_meta, catalog
            ):
                return f"uses {service} on a garage door or gate"

    if opens and _targets_garage_or_gate(step, resolved, devs, areas, entities_meta, catalog):
        return f"uses {service} on a garage door or gate"

    if name != "turn_off":
        for eid in sorted(resolved):
            kind = eid.split(".", 1)[0]
            if (kind in _OPAQUE_DOMAINS and (generic or kind == domain)
                    and _suggests_opening(kind, _entity_names(eid, entities_meta, catalog))):
                return f"uses {service} on {eid}, whose name suggests unlocking or opening a door, garage or gate"
    if domain in ("select", "input_select") and _UNLOCK_RE.search(str(data.get("option", "")).lower()):
        return f"uses {service} with option {str(data['option'])[:40]!r}"
    if service != "lock.lock" and (ref := _protected_ref(data)):
        return f"hands {ref} to {service}"
    if domain == "notify" and str(data.get("message", "")).strip().lower().startswith("command_"):
        return f"uses {service} to send a command to a phone"
    return None


def _triggers_problem(node: Any) -> str | None:
    """Triggers only watch, whatever their kind. A webhook also opens an address to the outside."""
    for trigger in _as_list(node):
        if not isinstance(trigger, Mapping):
            return "a trigger is not an object"
        if "triggers" in trigger and (why := _triggers_problem(trigger["triggers"])):
            return why
        if "webhook" in (str(trigger.get(key)).strip().lower() for key in ("trigger", "platform")):
            return "uses a webhook trigger, which others could call"
    return None


def _step_problem(
    step: Any, entities_meta: Mapping[str, Any] | None, catalog: Mapping[str, Any] | None
) -> str | None:
    """Why one action step (with everything nested in it) is not allowed, or None."""
    if not isinstance(step, Mapping):
        return "an action is not an object"
    kinds = _STEP_TYPES.intersection(step)
    if "condition" in kinds and kinds <= {"condition", "device_id"}:
        return None  # only tests something
    if "device_id" in kinds:
        return ('uses a device action; call the service instead, e.g. "action": "light.turn_on" with '
                '"target": {"entity_id": ...}')
    if len(kinds) != 1:
        return (f"has one action step with {' and '.join(sorted(kinds))}" if kinds
                else f"has an action step it does not know ({', '.join(sorted(step)[:3]) or 'empty'})")
    kind = next(iter(kinds))
    if kind in ("and", "or", "not"):
        return None
    if kind == "event":
        return "fires an event, which is not allowed"
    if kind == "wait_template":
        return "uses wait_template (templates are not allowed); use wait_for_trigger"
    if kind == "service_template":
        return 'uses service_template; use "action"'
    if unknown := sorted(set(step) - _STEP_KEYS[kind] - _STEP_COMMON - {kind}):
        return f"has {unknown[0]!r} in an action step, which is not allowed there"

    body = step[kind]
    nested: list[Any] = []
    if kind in ("action", "service"):
        return _call_problem(step, body, entities_meta, catalog)
    if kind == "scene":
        return _call_problem({"entity_id": body}, "scene.turn_on", entities_meta, catalog)
    if kind == "wait_for_trigger":
        return _triggers_problem(body)
    if kind == "choose":
        for option in _as_list(body):
            if not isinstance(option, Mapping):
                return "a choose option is not an object"
            if unknown := sorted(set(option) - {"alias", "note", "conditions", "sequence"}):
                return f"has {unknown[0]!r} in a choose option, which is not allowed there"
            nested.append(option.get("sequence"))
        nested.append(step.get("default"))
    elif kind == "if":
        nested += [step.get("then"), step.get("else")]
    elif kind == "repeat":
        if not isinstance(body, Mapping):
            return "repeat is not an object"
        if unknown := sorted(set(body) - {"count", "for_each", "while", "until", "sequence"}):
            return f"has {unknown[0]!r} in repeat, which is not allowed there"
        nested.append(body.get("sequence"))
    elif kind in ("parallel", "sequence"):
        nested += _as_list(body)
    return _steps_problem(nested, entities_meta, catalog)


def _steps_problem(
    node: Any, entities_meta: Mapping[str, Any] | None, catalog: Mapping[str, Any] | None
) -> str | None:
    for step in _as_list(node):
        if step is None:
            continue
        check = _steps_problem if isinstance(step, list) else _step_problem
        if why := check(step, entities_meta, catalog):
            return why
    return None


def check_unsafe_automation(
    config: Mapping[str, Any],
    entities_meta: Mapping[str, Any] | None = None,
    *,
    catalog: Mapping[str, Any] | None = None,
) -> str | None:
    """Return a human-readable reason if the automation does anything that is not on the allowlist
    (steps, services, targets, keys) or uses templates. Never raises."""
    if not isinstance(config, Mapping):
        return "invalid automation config"
    try:
        return _shape_problem(config) or _unsafe_problem(config, entities_meta, catalog)
    except Exception as err:  # noqa: BLE001 - what cannot be checked is not allowed
        return f"cannot be checked ({type(err).__name__})"


def _unsafe_problem(
    config: Mapping[str, Any], entities_meta: Mapping[str, Any] | None, catalog: Mapping[str, Any] | None
) -> str | None:
    if "use_blueprint" in config:
        return "uses a blueprint, whose content cannot be checked"
    if unknown := sorted(set(config) - _CONFIG_KEYS):
        return f"has the key {unknown[0]!r}, which is not allowed"
    for plural, singular in (("triggers", "trigger"), ("conditions", "condition"), ("actions", "action")):
        if plural in config and singular in config:
            return f"has both {plural!r} and {singular!r}"
    actions = config.get("actions", config.get("action"))

    # Check explicit templated service names first for clear diagnostics.
    for step in _iter_action_steps(actions):
        raw_svc = step.get("action", step.get("service"))
        if isinstance(raw_svc, str) and "{" in raw_svc:
            return f"uses a templated action ({raw_svc.strip().lower()})"
    for key, value in config.items():
        if key not in ("alias", "description") and contains_template(value):  # those two are never rendered
            return f"uses a templated expression in {key} (templates are not allowed)"

    return _triggers_problem(config.get("triggers", config.get("trigger"))) or _steps_problem(
        actions, entities_meta, catalog
    )


def check_choose_structure(config: Mapping[str, Any]) -> str | None:
    """Every 'trigger' condition in a choose must reference a defined trigger id, and vice versa."""
    if not isinstance(config, Mapping):
        return "invalid automation config"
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


def _called_entities(actions: Any) -> set[str]:
    """Scenes and scripts named by a step itself instead of by an entity_id."""
    out: set[str] = set()
    for step in _iter_action_steps(actions):
        out.update(s.strip() for s in _as_list(step.get("scene")) if isinstance(s, str))
        service = str(step.get("action", step.get("service"))).strip().lower()
        if service.startswith("script.") and service != "script.turn_on" and service_problem(service) is None:
            out.add(service)
    return out


def check_automation_config(
    config: Any,
    known_entities: set[str],
    *,
    catalog: Mapping[str, Any] | None = None,
    entities_meta: Mapping[str, Any] | None = None,
    allow_device_or_area: bool = False,
) -> str | None:
    """Unified validator for AI-generated and user-edited automation configs. Never raises."""
    if not isinstance(config, Mapping):
        return "no automation in the answer"
    try:
        if why := _shape_problem(config):
            return f"not allowed ({why})"
        return _config_problem(config, known_entities, catalog, entities_meta, allow_device_or_area)
    except Exception as err:  # noqa: BLE001 - what cannot be checked is not allowed
        return f"not allowed (cannot be checked: {type(err).__name__})"


def _config_problem(
    config: Mapping[str, Any],
    known_entities: set[str],
    catalog: Mapping[str, Any] | None,
    entities_meta: Mapping[str, Any] | None,
    allow_device_or_area: bool,
) -> str | None:
    if "mode" in config and config["mode"] not in ("single", "restart", "queued", "parallel"):
        return f"invalid mode {config['mode']!r}"

    if (err := check_choose_structure(config)) is not None:
        return err

    ents = _collect_refs(config, "entity_id", set())
    ents |= _called_entities(config.get("actions", config.get("action")))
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

"""A compact, readable description of the home for the AI (pure Python, unit-tested).

Sized for a local model's context window (about 4-5k tokens): the device list with rooms, the
existing automations in one line each, and a few typical days as timelines where every change is
marked with who did it. Motion is collapsed to "motion" once per 5 minutes per sensor.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Callable, Sequence
from datetime import date, datetime

from .analysis import (
    CAUSE_AUTOMATION,
    CAUSE_USER,
    MANUAL_CAUSES,
    MOTION_CLASSES,
    Context,
    Event,
    ExistingAutomation,
)
from .security import sanitize_prompt_text

MAX_TIMELINE_LINES = 90  # per day
MAX_DAYS = 3
MAX_AUTOMATION_CHARS = 260
MOTION_COLLAPSE_S = 300

_PRESENCE_ID_RE = re.compile(r"\b(?:person|device_tracker)\.[a-z0-9_]+\b")
_XML_ANY_TAG_RE = re.compile(r"<[^>]{1,64}>")


def _kind(ctx: Context, eid: str) -> str:
    info = ctx.entities.get(eid)
    domain = eid.split(".", 1)[0]
    if domain in ("binary_sensor", "sensor") and info and info.device_class:
        return f"{domain}/{info.device_class}"
    return domain


def _auto_line(a: ExistingAutomation, redact_fn=None) -> str:
    cfg = a.config or {}
    body = {
        k: cfg[k]
        for k in ("triggers", "trigger", "conditions", "condition", "actions", "action")
        if cfg.get(k)
    }
    text = json.dumps(body, separators=(",", ":"), default=str)
    text = _XML_ANY_TAG_RE.sub(" ", text)
    if redact_fn is not None:
        text = redact_fn(text)
    if len(text) > MAX_AUTOMATION_CHARS:
        text = text[:MAX_AUTOMATION_CHARS] + "…"
    state = "" if a.enabled else " [off]"
    alias = sanitize_prompt_text(a.alias, 120)
    if redact_fn is not None:
        alias = redact_fn(alias)
    return f'- {a.entity_id} "{alias}"{state}: {text}'


def _pick_days(ctx: Context) -> list[date]:
    days: dict[date, int] = defaultdict(int)
    for e in ctx.events:
        days[datetime.fromtimestamp(e.ts, ctx.tz).date()] += 1
    if not days:
        return []
    complete = sorted(days)[1:-1] or sorted(days)  # skip the partial first/last day
    picked = complete[-2:]  # two most recent full days
    weekend = [d for d in complete if d.weekday() >= 5 and d not in picked]
    if weekend:
        picked.append(weekend[-1])
    busiest = max((d for d in complete if d not in picked), key=lambda d: days[d], default=None)
    if busiest:
        picked.append(busiest)
    return sorted(picked)[:MAX_DAYS]


def _who(e: Event, ctx: Context) -> str:
    if e.cause == CAUSE_AUTOMATION:
        autos = {a.entity_id: sanitize_prompt_text(a.alias, 32) for a in ctx.automations}
        name = autos.get(e.cause_ref or "", e.cause_ref or "?")
        return f" (auto: {name[:32]})"
    if e.cause == CAUSE_USER:
        return " (by you, in the app)"
    if e.cause in MANUAL_CAUSES and e.entity_id.split(".", 1)[0] in (
        "light",
        "switch",
        "fan",
        "cover",
        "lock",
        "media_player",
        "climate",
        "input_boolean",
    ):
        return " (by hand)"
    return ""


def timeline(ctx: Context, day: date, skip: set[str] | None = None) -> list[str]:
    start = datetime.combine(day, datetime.min.time(), ctx.tz).timestamp()
    end = start + 86400
    last_motion: dict[str, float] = {}
    lines = []
    for e in ctx.events:
        if not start <= e.ts < end or e.new == "triggered" or e.entity_id in (skip or ()):
            continue
        if e.entity_id.startswith("automation."):
            continue
        info = ctx.entities.get(e.entity_id)
        if e.entity_id.startswith("binary_sensor."):
            # one line per sensor per 5 minutes of activity; "off" adds nothing for the AI
            if e.new != "on" or e.ts - last_motion.get(e.entity_id, 0) < MOTION_COLLAPSE_S:
                if e.new == "on":
                    last_motion[e.entity_id] = e.ts
                continue
            last_motion[e.entity_id] = e.ts
            what = "motion" if info and info.device_class in MOTION_CLASSES else "on (opened/active)"
        elif e.entity_id.startswith("sensor."):
            what = f"light level {e.new} lx"
        else:
            what = e.new
        hhmm = datetime.fromtimestamp(e.ts, ctx.tz).strftime("%H:%M")
        lines.append(f"{hhmm} {e.entity_id} {what}{_who(e, ctx)}")
    if len(lines) > MAX_TIMELINE_LINES:
        keep = MAX_TIMELINE_LINES // 2
        lines = lines[:keep] + [f"… {len(lines) - 2 * keep} more lines …"] + lines[-keep:]
    return lines


def _build_anonymizer(
    ctx: Context,
    alias_map_out: dict[str, str] | None,
    extra_texts: Sequence[str] = (),
) -> tuple[dict[str, str], dict[str, str], Callable[[str], str]]:
    """Build deterministic pseudonyms for person.* and device_tracker.* entities."""
    existing_real_to_pseudo: dict[str, str] = {}
    max_person_idx = 0
    max_tracker_idx = 0
    if alias_map_out:
        for pseudo_id, real_id in alias_map_out.items():
            if not isinstance(pseudo_id, str) or not isinstance(real_id, str):
                continue
            if real_id.startswith(("person.", "device_tracker.")):
                existing_real_to_pseudo[real_id] = pseudo_id
            if pseudo_id.startswith("person.person_"):
                suffix = pseudo_id.removeprefix("person.person_")
                if suffix.isdigit():
                    max_person_idx = max(max_person_idx, int(suffix))
            elif pseudo_id.startswith("device_tracker.tracker_"):
                suffix = pseudo_id.removeprefix("device_tracker.tracker_")
                if suffix.isdigit():
                    max_tracker_idx = max(max_tracker_idx, int(suffix))

    presence_ids: set[str] = set(existing_real_to_pseudo)
    for eid in ctx.entities:
        if eid.startswith(("person.", "device_tracker.")):
            presence_ids.add(eid)
    for e in ctx.events:
        if e.entity_id.startswith(("person.", "device_tracker.")):
            presence_ids.add(e.entity_id)
    for a in ctx.automations:
        for eid in a.trigger_entities | a.action_entities:
            if eid.startswith(("person.", "device_tracker.")):
                presence_ids.add(eid)
    for txt in extra_texts:
        if txt:
            presence_ids.update(_PRESENCE_ID_RE.findall(txt))

    person_ids = sorted(eid for eid in presence_ids if eid.startswith("person."))
    tracker_ids = sorted(eid for eid in presence_ids if eid.startswith("device_tracker."))

    id_to_pseudo: dict[str, str] = {}
    pseudo_names: dict[str, str] = {}
    name_pairs: list[tuple[str, str]] = []

    def _add_name_candidates(real_id: str, pseudo_name: str) -> None:
        info = ctx.entities.get(real_id)
        if info and info.name:
            base_part = re.split(r"[\r\n<]", info.name, maxsplit=1)[0].strip()
            for candidate in {info.name, sanitize_prompt_text(info.name, 100), base_part}:
                if len(candidate) >= 2:
                    name_pairs.append((candidate, pseudo_name))

    next_person_idx = max_person_idx + 1
    for real_id in person_ids:
        if real_id in existing_real_to_pseudo:
            pseudo_id = existing_real_to_pseudo[real_id]
            suffix = pseudo_id.removeprefix("person.person_")
            pseudo_name = f"Person {suffix}" if suffix.isdigit() else pseudo_id
        else:
            pseudo_id = f"person.person_{next_person_idx}"
            pseudo_name = f"Person {next_person_idx}"
            next_person_idx += 1
        id_to_pseudo[real_id] = pseudo_id
        pseudo_names[real_id] = pseudo_name
        if alias_map_out is not None:
            alias_map_out[pseudo_id] = real_id
        _add_name_candidates(real_id, pseudo_name)

    next_tracker_idx = max_tracker_idx + 1
    for real_id in tracker_ids:
        if real_id in existing_real_to_pseudo:
            pseudo_id = existing_real_to_pseudo[real_id]
            suffix = pseudo_id.removeprefix("device_tracker.tracker_")
            pseudo_name = f"Tracker {suffix}" if suffix.isdigit() else pseudo_id
        else:
            pseudo_id = f"device_tracker.tracker_{next_tracker_idx}"
            pseudo_name = f"Tracker {next_tracker_idx}"
            next_tracker_idx += 1
        id_to_pseudo[real_id] = pseudo_id
        pseudo_names[real_id] = pseudo_name
        if alias_map_out is not None:
            alias_map_out[pseudo_id] = real_id
        _add_name_candidates(real_id, pseudo_name)

    id_pairs = sorted(id_to_pseudo.items(), key=lambda kv: -len(kv[0]))
    sorted_names = sorted(name_pairs, key=lambda kv: -len(kv[0]))

    def redact_text(text: str) -> str:
        out = text
        for real_id, pseudo_id in id_pairs:
            out = re.sub(
                rf"(?<![a-zA-Z0-9_]){re.escape(real_id)}(?![a-zA-Z0-9_])",
                pseudo_id,
                out,
            )
        for real_name, pseudo_name in sorted_names:
            out = re.sub(
                rf"(?<!\w){re.escape(real_name)}(?!\w)",
                pseudo_name,
                out,
                flags=re.IGNORECASE,
            )
        return out

    return id_to_pseudo, pseudo_names, redact_text


def anonymize_texts(
    ctx: Context,
    texts: Sequence[str],
    *,
    alias_map_out: dict[str, str] | None = None,
) -> list[str]:
    """Deterministically pseudonymize person.* and device_tracker.* entities in texts."""
    _, _, redact_fn = _build_anonymizer(ctx, alias_map_out, extra_texts=texts)
    return [redact_fn(t) for t in texts]


def build(
    ctx: Context,
    findings: Sequence[dict] = (),
    *,
    learning_summary: str = "",
    privacy_mode: str = "standard",
    alias_map_out: dict[str, str] | None = None,
) -> str:
    from .analysis import mirrored_targets

    id_to_pseudo: dict[str, str] = {}
    pseudo_names: dict[str, str] = {}
    redact_fn = None
    if privacy_mode == "anonymized":
        extra_texts = [learning_summary, *(str(f) for f in findings)]
        id_to_pseudo, pseudo_names, redact_fn = _build_anonymizer(
            ctx, alias_map_out, extra_texts=extra_texts
        )

    mirrors = mirrored_targets(ctx)
    used = sorted(
        {
            e.entity_id
            for e in ctx.events
            if e.entity_id in ctx.entities
            and not e.entity_id.startswith("automation.")
            and e.entity_id not in mirrors
        }
    )
    rise = [datetime.fromtimestamp(v[0], ctx.tz).strftime("%H:%M") for v in ctx.sun.values()]
    sset = [datetime.fromtimestamp(v[1], ctx.tz).strftime("%H:%M") for v in ctx.sun.values()]
    days = max(1, round((ctx.events[-1].ts - ctx.events[0].ts) / 86400)) if ctx.events else 0
    out = [
        "<home_context>",
        (
            f"HOME: {days} days of history. Sunrise about {min(rise, default='?')}–{max(rise, default='?')}, "
            f"sunset about {min(sset, default='?')}–{max(sset, default='?')}."
        ),
    ]
    out.append("\nDEVICES (entity_id | name | room | kind). These are the ONLY entities that exist:")
    for eid in used:
        info = ctx.entities[eid]
        twins = [m for m, p in mirrors.items() if p == eid]
        note = f" (switches together with {', '.join(twins)})" if twins else ""
        shown_eid = id_to_pseudo.get(eid, eid)
        shown_name = pseudo_names.get(eid, sanitize_prompt_text(info.name, 100))
        shown_area = sanitize_prompt_text(info.area or "-", 80) or "-"
        if redact_fn is not None:
            shown_area = redact_fn(shown_area)
            note = redact_fn(note)
        out.append(f"{shown_eid} | {shown_name} | {shown_area} | {_kind(ctx, eid)}{note}")
    if not any(e.split(".", 1)[0] in ("person", "device_tracker") for e in used):
        out.append(
            "(There are no person or device_tracker entities, so presence/home/away "
            "cannot be used. Motion sensors are the only sign that someone is around.)"
        )
    if ctx.automations:
        out.append("\nEXISTING AUTOMATIONS:")
        out += [_auto_line(a, redact_fn=redact_fn) for a in ctx.automations]
    else:
        out.append("\nEXISTING AUTOMATIONS: none.")
    if findings:
        out.append("\nFOUND BY STATISTICS (already suggested, do not repeat):")
        for f in findings:
            line = sanitize_prompt_text(str(f), 300)
            if redact_fn is not None:
                line = redact_fn(line)
            out.append(f"- {line}")
    for day in _pick_days(ctx):
        out.append(f"\nTIMELINE {day.strftime('%A %d %b')} (local time):")
        tlines = timeline(ctx, day, set(mirrors))
        if redact_fn is not None:
            tlines = [redact_fn(line) for line in tlines]
        out += tlines or ["(nothing)"]
    if learning_summary and learning_summary.strip():
        out.append("\nLEARNED PREFERENCES & OUTCOMES:")
        for raw_line in learning_summary.strip().splitlines():
            clean_line = sanitize_prompt_text(raw_line, 240)
            if not clean_line:
                continue
            if redact_fn is not None:
                clean_line = redact_fn(clean_line)
            out.append(clean_line)
    out.append("</home_context>")
    return "\n".join(out)

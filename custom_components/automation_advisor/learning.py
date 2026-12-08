"""Closed-loop learning for Jarvis / Automation Advisor (pure Python, zero HA imports).

Tracks post-accept automation outcomes, explicit/implicit feedback, semantic suppression windows,
user edit preferences, and empirical Bayesian confidence calibration.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterable, Mapping
from statistics import median
from typing import Any

from . import analysis as A
from .security import sanitize_prompt_text

MAX_FEEDBACK = 200
MAX_NOTES = 15
MAX_DELAYS = 20
DEFAULT_COOLDOWN_DAYS = 30
MAX_LEARNING_CONTEXT_CHARS = 1200
DAY_SECONDS = 86400

_DELAY_TEXT_RE = re.compile(r"\b(\d{1,3})\s*(?:min|mins|minute|minutes)\b", re.IGNORECASE)
_TIME_HINT_RE = re.compile(
    r"\b(?:after|before|between|from|until|during|only\s+(?:at|in|on|when|after|before)|"
    r"except|not\s+(?:at|on|when|during)|weekdays?|weekends?|night|morning|evening)\b[^.;\n]*",
    re.IGNORECASE,
)


def default_learning_state() -> dict[str, Any]:
    """Return a fresh learning state dictionary."""
    return {
        "version": 1,
        "feedback": [],
        "suppressed": {},
        "preferences": {
            "preferred_delay_min": [],
            "avoid_entities": {},
            "avoid_categories": {},
            "notes": [],
        },
        "outcomes": {},
    }


def _ensure_state(state: dict[str, Any]) -> dict[str, Any]:
    state.setdefault("version", 1)
    if not isinstance(state.get("feedback"), list):
        state["feedback"] = []
    if not isinstance(state.get("suppressed"), dict):
        state["suppressed"] = {}
    prefs = state.get("preferences")
    if not isinstance(prefs, dict):
        prefs = {}
        state["preferences"] = prefs
    if not isinstance(prefs.get("preferred_delay_min"), list):
        prefs["preferred_delay_min"] = []
    if not isinstance(prefs.get("avoid_entities"), dict):
        prefs["avoid_entities"] = {}
    if not isinstance(prefs.get("avoid_categories"), dict):
        prefs["avoid_categories"] = {}
    if not isinstance(prefs.get("notes"), list):
        prefs["notes"] = []
    if not isinstance(state.get("outcomes"), dict):
        state["outcomes"] = {}
    return state


def _sg_dict(sg: A.Suggestion | Mapping[str, Any]) -> Mapping[str, Any]:
    if isinstance(sg, A.Suggestion):
        return sg.as_dict()
    if isinstance(sg, Mapping) and "suggestion" in sg and isinstance(sg["suggestion"], Mapping):
        return sg["suggestion"]
    return sg


def _collect_entity_ids(node: Any, out: set[str] | None = None) -> set[str]:
    if out is None:
        out = set()
    if isinstance(node, str):
        return out
    if isinstance(node, list):
        for item in node:
            _collect_entity_ids(item, out)
        return out
    if isinstance(node, Mapping):
        for k, v in node.items():
            if k == "entity_id":
                items = v if isinstance(v, list) else [v]
                for item in items:
                    if isinstance(item, str):
                        for part in item.split(","):
                            eid = part.strip().lower()
                            if eid and "{" not in eid:
                                out.add(eid)
            else:
                _collect_entity_ids(v, out)
    return out


def _suggestion_entities(sg: Mapping[str, Any]) -> tuple[set[str], set[str]]:
    cfg = sg.get("automation") if isinstance(sg.get("automation"), Mapping) else {}
    ev = sg.get("evidence") if isinstance(sg.get("evidence"), Mapping) else {}

    trig_node = cfg.get("triggers") if cfg.get("triggers") is not None else cfg.get("trigger")
    act_node = cfg.get("actions") if cfg.get("actions") is not None else cfg.get("action")

    trigs = _collect_entity_ids(trig_node)
    acts = _collect_entity_ids(act_node)

    if not trigs and isinstance(ev.get("trigger"), str) and ev["trigger"]:
        trigs.add(ev["trigger"].strip().lower())
    if not acts and isinstance(ev.get("target"), str) and ev["target"]:
        acts.add(ev["target"].strip().lower())
    return trigs, acts


def intent_key_for_suggestion(sg: A.Suggestion | Mapping[str, Any]) -> str:
    """Compute a stable normalized semantic key for a suggestion."""
    data = _sg_dict(sg)
    kind = str(data.get("kind") or A.KIND_CREATE).strip().lower()
    category = str(data.get("category") or "unknown").strip().lower()
    target_auto = data.get("target_automation")

    if kind == A.KIND_REVIEW or target_auto:
        target = str(target_auto or "").strip().lower()
        if not target:
            ev = data.get("evidence") if isinstance(data.get("evidence"), Mapping) else {}
            target = str(ev.get("automation") or data.get("fingerprint") or "").strip().lower()
        return f"review:{category}:{target}"

    trigs, acts = _suggestion_entities(data)
    if trigs or acts:
        return f"{kind}:{category}:trig=[{','.join(sorted(trigs))}]->act=[{','.join(sorted(acts))}]"

    ev = data.get("evidence") if isinstance(data.get("evidence"), Mapping) else {}
    ents = sorted(str(e).strip().lower() for e in (ev.get("entities") or ()) if e)
    if ents:
        return f"{kind}:{category}:ents=[{','.join(ents)}]"

    fp = str(data.get("fingerprint") or sanitize_prompt_text(str(data.get("title") or ""), 80)).lower()
    return f"{kind}:{category}:{fp}"


def _functional_body(cfg: Mapping[str, Any]) -> dict[str, Any]:
    trigs = cfg.get("triggers") if cfg.get("triggers") is not None else cfg.get("trigger") or []
    conds = cfg.get("conditions") if cfg.get("conditions") is not None else cfg.get("condition") or []
    acts = cfg.get("actions") if cfg.get("actions") is not None else cfg.get("action") or []
    return {
        "triggers": trigs if isinstance(trigs, list) else [trigs],
        "conditions": conds if isinstance(conds, list) else [conds],
        "actions": acts if isinstance(acts, list) else [acts],
    }


def evaluate_accepted_outcomes(
    records: Mapping[str, Mapping[str, Any]],
    ctx: A.Context,
    learning_state: dict[str, Any],
    *,
    now: float | None = None,
) -> dict[str, dict[str, Any]]:
    """Evaluate post-acceptance run health and external edits for accepted suggestions."""
    state = _ensure_state(learning_state)
    eval_now = now if now is not None else (ctx.now if ctx.now is not None else time.time())
    autos_by_id = {a.entity_id: a for a in ctx.automations}
    runs_map = A.automation_runs(ctx)

    runs_by_auto: dict[str, list[tuple[A.Event, A.Event | None]]] = {}
    for (auto_id, _entity_id), items in runs_map.items():
        runs_by_auto.setdefault(auto_id, []).extend(items)

    evaluated: dict[str, dict[str, Any]] = {}
    for sid, rec in records.items():
        if rec.get("status") != "accepted":
            continue
        result = rec.get("result") if isinstance(rec.get("result"), Mapping) else {}
        if result.get("manual"):
            continue
        sg = rec.get("suggestion") if isinstance(rec.get("suggestion"), Mapping) else {}
        entity_id = result.get("entity_id") or sg.get("target_automation")
        if not entity_id:
            continue

        decided_at = float(rec.get("decided_at") or 0.0)
        action = rec.get("action")
        auto = autos_by_id.get(entity_id)

        post_runs = [
            (ev, undo)
            for ev, undo in runs_by_auto.get(entity_id, ())
            if ev.ts > decided_at
        ]
        runs = len(post_runs)
        undone = sum(1 for _, undo in post_runs if undo is not None)
        kept_pct = round(100 * (runs - undone) / runs) if runs else 100

        external_change = False
        if action == "delete" or result.get("deleted"):
            external_change = auto is not None
            health = "removed" if auto is None else ("disabled" if not auto.enabled else "monitoring")
        elif action == "disable" or result.get("disabled"):
            if auto is None:
                external_change = True
                health = "removed"
            elif not auto.enabled:
                external_change = False
                health = "disabled"
            else:
                external_change = True
                health = _health_from_runs(runs, kept_pct)
        else:
            if auto is None:
                external_change = True
                health = "removed"
            elif not auto.enabled:
                external_change = True
                health = "disabled"
            else:
                sg_cfg = sg.get("automation")
                if (
                    isinstance(sg_cfg, Mapping)
                    and isinstance(auto.config, Mapping)
                    and _functional_body(sg_cfg) != _functional_body(auto.config)
                ):
                    external_change = True
                health = _health_from_runs(runs, kept_pct)

        outcome = {
            "entity_id": entity_id,
            "runs": runs,
            "undone": undone,
            "kept_pct": kept_pct,
            "health": health,
            "evaluated_at": eval_now,
            "external_change": external_change,
        }
        state["outcomes"][sid] = outcome
        evaluated[sid] = outcome

    return evaluated


def _health_from_runs(runs: int, kept_pct: int) -> str:
    if runs < 3:
        return "monitoring"
    if kept_pct >= 75:
        return "healthy"
    if kept_pct < 60:
        return "needs_attention"
    return "monitoring"


def _append_note(notes: list[str], text: str) -> None:
    clean = sanitize_prompt_text(text, max_len=160)
    if not clean:
        return
    if clean in notes:
        notes.remove(clean)
    notes.append(clean)
    if len(notes) > MAX_NOTES:
        del notes[:-MAX_NOTES]


def record_feedback(
    learning_state: dict[str, Any],
    rec: Mapping[str, Any],
    *,
    rating: str,
    reason: str | None = None,
    note: str | None = None,
    action_context: str = "explicit",
    cooldown_days: int = DEFAULT_COOLDOWN_DAYS,
    now: float | None = None,
) -> dict[str, Any]:
    """Record explicit/implicit user feedback and update suppression + preference counters."""
    if rating not in ("positive", "negative", "dismiss", "rollback"):
        raise ValueError(f"Invalid feedback rating: {rating!r}")

    state = _ensure_state(learning_state)
    ts = float(now if now is not None else time.time())
    sg = _sg_dict(rec)
    suggestion_id = str(rec.get("id") or sg.get("fingerprint") or "")
    intent_key = intent_key_for_suggestion(sg)
    category = str(sg.get("category") or "unknown")

    is_negative = rating in ("negative", "dismiss", "rollback")
    stored_rating = "negative" if is_negative else "positive"
    ctx_label = action_context
    if rating in ("dismiss", "rollback") and ctx_label == "explicit":
        ctx_label = rating

    clean_reason = sanitize_prompt_text(reason, max_len=64) if reason else None
    clean_reason = clean_reason or None
    clean_note = sanitize_prompt_text(note, max_len=200) if note else None
    clean_note = clean_note or None

    entry = {
        "at": ts,
        "suggestion_id": suggestion_id,
        "intent_key": intent_key,
        "category": category,
        "rating": stored_rating,
        "reason": clean_reason,
        "note": clean_note,
        "action_context": sanitize_prompt_text(ctx_label, max_len=32) or "explicit",
    }

    feedback: list[dict[str, Any]] = state["feedback"]
    feedback.append(entry)
    if len(feedback) > MAX_FEEDBACK:
        del feedback[:-MAX_FEEDBACK]

    suppressed: dict[str, Any] = state["suppressed"]
    prefs: dict[str, Any] = state["preferences"]
    avoid_entities: dict[str, int] = prefs["avoid_entities"]
    avoid_categories: dict[str, int] = prefs["avoid_categories"]
    notes: list[str] = prefs["notes"]

    if is_negative:
        prev = suppressed.get(intent_key)
        count = (int(prev.get("count", 0)) + 1) if isinstance(prev, Mapping) else 1
        multiplier = min(4, max(1, count))
        until = ts + max(1, cooldown_days) * DAY_SECONDS * multiplier
        if isinstance(prev, Mapping):
            until = max(until, float(prev.get("until") or 0.0))
        suppressed[intent_key] = {
            "until": until,
            "reason": clean_reason,
            "count": count,
            "last_at": ts,
        }

        trigs, acts = _suggestion_entities(sg)
        ev = sg.get("evidence") if isinstance(sg.get("evidence"), Mapping) else {}
        extra_ents = {
            str(e).strip().lower()
            for e in (ev.get("entities") or ())
            if isinstance(e, str) and "." in e
        }
        for eid in sorted(trigs | acts | extra_ents):
            avoid_entities[eid] = int(avoid_entities.get(eid, 0)) + 1

        avoid_categories[category] = int(avoid_categories.get(category, 0)) + 1
        if clean_note:
            _append_note(notes, clean_note)
    else:
        suppressed.pop(intent_key, None)
        if clean_note:
            _append_note(notes, clean_note)

    return entry


def _extract_minutes_from_duration(dur: Any) -> int | None:
    if isinstance(dur, Mapping):
        try:
            mins = int(dur.get("hours", 0) or 0) * 60 + int(dur.get("minutes", 0) or 0)
            if 1 <= mins <= 240:
                return mins
        except (TypeError, ValueError):
            return None
    elif isinstance(dur, str) and dur.count(":") == 2:
        parts = dur.split(":")
        try:
            mins = int(parts[0]) * 60 + int(parts[1])
            if 1 <= mins <= 240:
                return mins
        except ValueError:
            return None
    return None


def _extract_delay_minutes(cfg: Mapping[str, Any] | None) -> list[int]:
    if not isinstance(cfg, Mapping):
        return []
    found: list[int] = []
    trigs = cfg.get("triggers") if cfg.get("triggers") is not None else cfg.get("trigger") or []
    if isinstance(trigs, Mapping):
        trigs = [trigs]
    if isinstance(trigs, list):
        for trig in trigs:
            if isinstance(trig, Mapping) and trig.get("for") is not None:
                mins = _extract_minutes_from_duration(trig["for"])
                if mins is not None:
                    found.append(mins)
    acts = cfg.get("actions") if cfg.get("actions") is not None else cfg.get("action") or []
    if isinstance(acts, Mapping):
        acts = [acts]
    if isinstance(acts, list):
        for step in acts:
            if isinstance(step, Mapping) and step.get("delay") is not None:
                mins = _extract_minutes_from_duration(step["delay"])
                if mins is not None:
                    found.append(mins)
    return found


def record_edit_preference(
    learning_state: dict[str, Any],
    sg: Mapping[str, Any],
    edit: Mapping[str, Any],
) -> None:
    """Extract delay preferences and prompt hints from a user edit."""
    state = _ensure_state(learning_state)
    prefs = state["preferences"]
    delays: list[int] = prefs["preferred_delay_min"]
    notes: list[str] = prefs["notes"]

    explicit_delay = edit.get("delay_min")
    if explicit_delay is not None:
        try:
            dval = int(explicit_delay)
            if 1 <= dval <= 240:
                delays.append(dval)
        except (TypeError, ValueError):
            pass

    sg_data = _sg_dict(sg)
    cfg = edit.get("automation") if isinstance(edit.get("automation"), Mapping) else sg_data.get("automation")
    delays.extend(_extract_delay_minutes(cfg))

    instruction = edit.get("instruction") or edit.get("note") or ""
    if isinstance(instruction, str) and instruction.strip():
        clean_instr = sanitize_prompt_text(instruction, max_len=160)
        for m in _DELAY_TEXT_RE.finditer(clean_instr):
            dval = int(m.group(1))
            if 1 <= dval <= 240:
                delays.append(dval)

        hint_match = _TIME_HINT_RE.search(clean_instr)
        if hint_match:
            _append_note(notes, hint_match.group(0).strip())
        else:
            _append_note(notes, clean_instr)

    if len(delays) > MAX_DELAYS:
        del delays[:-MAX_DELAYS]


def is_semantically_suppressed(
    sg: A.Suggestion | Mapping[str, Any],
    learning_state: Mapping[str, Any] | None,
    now: float,
) -> bool:
    """Return True if the suggestion's semantic intent is currently suppressed."""
    if not learning_state:
        return False
    suppressed = learning_state.get("suppressed")
    if not isinstance(suppressed, Mapping):
        return False
    key = intent_key_for_suggestion(sg)
    entry = suppressed.get(key)
    if not isinstance(entry, Mapping):
        return False
    until = entry.get("until")
    try:
        return float(until) > now
    except (TypeError, ValueError):
        return False


def build_learning_context(
    learning_state: Mapping[str, Any] | None,
    records: Mapping[str, Mapping[str, Any]],
) -> str:
    """Build a concise, sanitized summary (<= 1200 chars) of outcomes and preferences."""
    if not learning_state:
        return ""

    outcomes = learning_state.get("outcomes") if isinstance(learning_state.get("outcomes"), Mapping) else {}
    feedback = learning_state.get("feedback") if isinstance(learning_state.get("feedback"), list) else []
    suppressed = learning_state.get("suppressed") if isinstance(learning_state.get("suppressed"), Mapping) else {}
    prefs = learning_state.get("preferences") if isinstance(learning_state.get("preferences"), Mapping) else {}

    healthy_items: list[str] = []
    struggling_items: list[str] = []
    for sid, outcome in outcomes.items():
        if not isinstance(outcome, Mapping):
            continue
        rec = records.get(sid) or {}
        sg = rec.get("suggestion") if isinstance(rec.get("suggestion"), Mapping) else {}
        label = sanitize_prompt_text(str(sg.get("title") or outcome.get("entity_id") or sid), 48)
        health = outcome.get("health")
        runs = int(outcome.get("runs") or 0)
        kept = int(outcome.get("kept_pct") or 0)
        if health == "healthy":
            healthy_items.append(f"{label} ({kept}% kept, {runs} runs)")
        elif health in ("needs_attention", "disabled", "removed"):
            detail = f"{kept}% kept, {runs} runs" if health == "needs_attention" else str(health)
            struggling_items.append(f"{label} ({detail})")

    lines: list[str] = []
    if healthy_items:
        lines.append("- Performing well: " + "; ".join(healthy_items[:4]))
    if struggling_items:
        lines.append("- Struggling or disabled: " + "; ".join(struggling_items[:4]))

    neg_items: list[str] = []
    seen_neg: set[str] = set()
    for fb in reversed(feedback):
        if not isinstance(fb, Mapping) or fb.get("rating") != "negative":
            continue
        sid = str(fb.get("suggestion_id") or "")
        rec = records.get(sid) or {}
        sg = rec.get("suggestion") if isinstance(rec.get("suggestion"), Mapping) else {}
        label = sanitize_prompt_text(str(sg.get("title") or fb.get("intent_key") or sid), 48)
        if not label or label in seen_neg:
            continue
        seen_neg.add(label)
        parts = [label]
        if fb.get("action_context") == "rollback":
            parts.append("rolled back")
        if fb.get("reason"):
            parts.append(sanitize_prompt_text(str(fb["reason"]), 32))
        neg_items.append(f"{parts[0]} ({', '.join(parts[1:])})" if len(parts) > 1 else parts[0])
        if len(neg_items) >= 4:
            break
    if neg_items:
        lines.append("- Avoid repeating (negative feedback): " + "; ".join(neg_items))
    elif suppressed:
        lines.append(f"- Active suppressed patterns: {len(suppressed)}")

    avoid_entities = prefs.get("avoid_entities") if isinstance(prefs.get("avoid_entities"), Mapping) else {}
    if avoid_entities:
        top_ents = sorted(avoid_entities.items(), key=lambda kv: (-int(kv[1]), kv[0]))[:4]
        lines.append("- Avoid automating entities: " + ", ".join(f"{e} ({c}x)" for e, c in top_ents))

    avoid_cats = prefs.get("avoid_categories") if isinstance(prefs.get("avoid_categories"), Mapping) else {}
    if avoid_cats:
        top_cats = sorted(avoid_cats.items(), key=lambda kv: (-int(kv[1]), kv[0]))[:3]
        lines.append("- Disliked categories: " + ", ".join(f"{c} ({n}x)" for c, n in top_cats))

    delays: Iterable[int] = prefs.get("preferred_delay_min") or ()
    valid_delays = [int(d) for d in delays if isinstance(d, (int, float)) and d > 0]
    if valid_delays:
        med = round(median(valid_delays))
        lines.append(f"- Preferred auto-off delay: ~{med} min")

    notes = prefs.get("notes") if isinstance(prefs.get("notes"), list) else []
    clean_notes = [sanitize_prompt_text(str(n), 100) for n in notes if n]
    clean_notes = [n for n in clean_notes if n]
    if clean_notes:
        lines.append("- User notes & preferences: " + "; ".join(clean_notes[-5:]))

    if not lines:
        return ""

    out = "\n".join(lines)
    if len(out) > MAX_LEARNING_CONTEXT_CHARS:
        out = out[: MAX_LEARNING_CONTEXT_CHARS - 3].rstrip() + "..."
    return out


def calibrate_confidence(
    base_confidence: float,
    backtest_dict: Mapping[str, Any] | None,
    category: str,
    learning_state: Mapping[str, Any] | None,
) -> float:
    """Empirical Bayesian + sample-size-adjusted confidence bounded in [0.1, 0.99]."""
    conf = max(0.1, min(0.99, float(base_confidence)))

    if isinstance(backtest_dict, Mapping) and backtest_dict.get("supported", True):
        try:
            n = max(0, int(backtest_dict.get("actions") or 0))
        except (TypeError, ValueError):
            n = 0
        if n > 0:
            shrinkage = n / (n + 5.0)
            good_rate = float(backtest_dict.get("good_rate", conf))
            unwanted_rate = float(backtest_dict.get("unwanted_rate", 0.0))
            bt_score = max(0.0, min(1.0, good_rate - 0.5 * unwanted_rate))
            conf = (1.0 - shrinkage) * conf + shrinkage * bt_score

    if isinstance(learning_state, Mapping):
        feedback = learning_state.get("feedback") if isinstance(learning_state.get("feedback"), list) else []
        pos = sum(
            1
            for fb in feedback
            if isinstance(fb, Mapping) and fb.get("category") == category and fb.get("rating") == "positive"
        )
        neg = sum(
            1
            for fb in feedback
            if isinstance(fb, Mapping) and fb.get("category") == category and fb.get("rating") == "negative"
        )
        if neg == 0:
            prefs = learning_state.get("preferences")
            if isinstance(prefs, Mapping) and isinstance(prefs.get("avoid_categories"), Mapping):
                neg = max(0, int(prefs["avoid_categories"].get(category, 0) or 0))

        total = pos + neg
        if total > 0:
            cat_rate = (pos + 2.0) / (total + 4.0)
            evidence_weight = total / (total + 4.0)
            conf += (cat_rate - 0.5) * 0.35 * evidence_weight

    return round(max(0.1, min(0.99, conf)), 3)

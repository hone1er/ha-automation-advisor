"""Constrained Rule-Template DSL -> RDM DecisionGraph compiler, human-readable describer,
and static Home Assistant YAML exporter.

Why a DSL front-end for ``policy_llm.py``?
Small local models (e.g. ``gemma4:12b``) struggle to produce complex raw RDM JSON across many
domains without schema slips. Giving the LLM a tiny, typed template vocabulary scoped to ONE area
and compiling it deterministically in Python guarantees valid RDM graphs, safety compliance, and
clean round-trip explainability.
"""

from __future__ import annotations

import copy
from typing import Any

from ..safety import realtime_action_problem
from .contract import (
    HOME_MODES,
    NOOP,
    ActionSpec,
    Choice,
    Decision,
    DecisionGraph,
)
from .models import OPS, PosteriorClassifier, PriorClassifier, PriorRegressor, model_from_dict
from .rdm import merge_graphs

__all__ = [
    "TEMPLATE_KINDS",
    "compile_templates",
    "describe_decision",
    "describe_graph",
    "export_decision_to_ha_yaml",
]

TEMPLATE_KINDS = (
    "on_when",
    "off_after_vacant",
    "brightness_by_hour",
    "block_when",
    "set_mode_behaviour",
    "cover_rule",
    "fan_rule",
    "climate_rule",
)

_DEFAULT_BASE = 2.0
_DEFAULT_WEIGHT = 4.0


def _cond(feature: str, op: str, value: float) -> dict[str, Any]:
    if op not in OPS:
        raise ValueError(f"Unknown operator {op!r} (allowed: {', '.join(OPS)})")
    return {"feature": str(feature), "op": str(op), "value": float(value)}


def _parse_conditions(raw: Any, where: str) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError(f"{where}: conditions must be a list")
    out: list[dict[str, Any]] = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"{where}[{i}]: condition must be an object")
        feat = item.get("feature")
        op = item.get("op")
        val = item.get("value")
        if not isinstance(feat, str) or not feat:
            raise ValueError(f"{where}[{i}]: missing feature")
        if op not in OPS:
            raise ValueError(f"{where}[{i}]: invalid op {op!r}")
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise ValueError(f"{where}[{i}]: value must be numeric")
        out.append(_cond(feat, op, float(val)))
    return out


def _unwrap_prior_rules(model_dict: dict) -> tuple[list[dict], float, str]:
    """Extract editable prior rules from a prior, posterior, or blend model dict."""
    cur = model_dict
    while isinstance(cur, dict) and cur.get("type") in ("posterior", "blend"):
        cur = cur.get("prior") or {}
    if isinstance(cur, dict) and cur.get("type") == "prior":
        return list(cur.get("rules") or []), float(cur.get("base", _DEFAULT_BASE)), str(cur.get("default", NOOP))
    return [], _DEFAULT_BASE, NOOP


def _rebuild_model_with_prior(existing_model: dict | None, new_prior: dict, *, wrap_posterior: bool, buckets: list[str]) -> dict:
    """Replace the inner prior of a posterior/prior model while preserving learned online counts."""
    if isinstance(existing_model, dict) and existing_model.get("type") == "posterior":
        return {**existing_model, "prior": new_prior, "labels": list(new_prior["labels"])}
    if wrap_posterior:
        return {
            "type": "posterior",
            "kind": "classifier",
            "labels": list(new_prior["labels"]),
            "buckets": buckets,
            "prior": new_prior,
            "counts": {},
            "prior_strength": 3.0,
            "decay": 0.98,
            "observations": 0,
        }
    return new_prior


def _action_problem(service: str, eid: str, data: dict[str, Any], catalog: dict) -> str | None:
    info = ((catalog or {}).get("entities") or {}).get(eid) or {}
    return realtime_action_problem(
        service, eid, data, device_class=info.get("device_class"), name=info.get("name")
    )


def _ensure_entity(eid: str, catalog: dict, allowed_entities: set[str] | None) -> tuple[str, str]:
    entities = (catalog or {}).get("entities") or {}
    if eid not in entities:
        raise ValueError(f"Unknown entity {eid!r}")
    if allowed_entities is not None and eid not in allowed_entities:
        raise ValueError(f"Entity {eid!r} is outside the scoped area")
    area = str(entities[eid].get("area_id") or "")
    domain = eid.split(".", 1)[0]
    return domain, area


def _default_choices(eid: str, domain: str, *, include_brightness: bool = False) -> list[Choice]:
    if domain == "light":
        data_from = {"brightness_pct": f"brightness:{eid}"} if include_brightness else {}
        return [
            Choice("turn_on", action=ActionSpec("light.turn_on", eid, data_from=data_from)),
            Choice("turn_off", action=ActionSpec("light.turn_off", eid)),
            Choice(NOOP),
        ]
    if domain == "cover":
        return [
            Choice("open_cover", action=ActionSpec("cover.open_cover", eid)),
            Choice("close_cover", action=ActionSpec("cover.close_cover", eid)),
            Choice(NOOP),
        ]
    if domain == "fan":
        return [
            Choice("turn_on", action=ActionSpec("fan.turn_on", eid)),
            Choice("turn_off", action=ActionSpec("fan.turn_off", eid)),
            Choice(NOOP),
        ]
    if domain == "media_player":
        return [
            Choice("media_pause", action=ActionSpec("media_player.media_pause", eid)),
            Choice("turn_off", action=ActionSpec("media_player.turn_off", eid)),
            Choice(NOOP),
        ]
    return [
        Choice("turn_on", action=ActionSpec(f"{domain}.turn_on", eid)),
        Choice("turn_off", action=ActionSpec(f"{domain}.turn_off", eid)),
        Choice(NOOP),
    ]


def compile_templates(
    templates: list[dict[str, Any]],
    base: DecisionGraph,
    catalog: dict[str, Any],
    *,
    allowed_entities: set[str] | None = None,
    wrap_posterior: bool = True,
) -> tuple[DecisionGraph | None, list[str]]:
    """Compile a list of high-level rule templates into a validated merged ``DecisionGraph``.

    Supported template shapes:
      - ``{"kind": "on_when", "target": "light.x", "conditions": [...], "weight": 4}``
      - ``{"kind": "off_after_vacant", "target": "light.x", "minutes": 10}``
      - ``{"kind": "brightness_by_hour", "target": "light.x", "points": [{"after": 22, "before": 6, "pct": 15}, ...], "default": 100}``
      - ``{"kind": "block_when", "target": "light.x", "conditions": [...], "weight": 6}``
      - ``{"kind": "set_mode_behaviour", "target": "light.x", "mode": "sleep", "behavior": "block"|"turn_off"|"dim", "brightness_pct": 15}``
      - ``{"kind": "cover_rule", "target": "cover.x", "action": "open_cover"|"close_cover", "conditions": [...]}``
      - ``{"kind": "fan_rule", "target": "fan.x", "action": "turn_on"|"turn_off", "conditions": [...]}``
      - ``{"kind": "climate_rule", "target": "climate.x", "temperature": 19.0, "conditions": [...]}``
    """
    if not isinstance(templates, list) or not templates:
        return None, ["templates must be a non-empty list"]

    problems: list[str] = []
    # Deep-copy so failed or previewed compilations never mutate the live base graph in place.
    working_decs: dict[str, Decision] = {k: copy.deepcopy(v) for k, v in base.decisions.items()}
    new_roots: list[str] = []

    def ensure_choice(dec: Decision, label: str, eid: str, domain: str) -> None:
        if label == NOOP or any(c.id == label for c in dec.choices):
            return
        has_br = domain == "light" and f"brightness:{eid}" in working_decs
        candidate = next((c for c in _default_choices(eid, domain, include_brightness=has_br) if c.id == label), None)
        if candidate is None:
            raise ValueError(f"cannot add choice {label!r} to {dec.id}")
        if candidate.action is not None:
            if err := _action_problem(candidate.action.service, candidate.action.entity_id, candidate.action.data, catalog):
                raise ValueError(err)
        # Insert before NOOP if present, else append.
        noop_idx = next((i for i, c in enumerate(dec.choices) if c.id == NOOP), len(dec.choices))
        dec.choices.insert(noop_idx, candidate)

    def get_or_init_root(eid: str, domain: str, area: str) -> Decision:
        rid = f"{domain}:{eid}"
        if rid in working_decs:
            return working_decs[rid]
        has_br = domain == "light" and f"brightness:{eid}" in working_decs
        choices = _default_choices(eid, domain, include_brightness=has_br)
        for c in choices:
            if c.action is not None:
                if err := _action_problem(c.action.service, c.action.entity_id, c.action.data, catalog):
                    raise ValueError(err)
        labels = [c.id for c in choices]
        prior = {"type": "prior", "kind": "classifier", "labels": labels, "default": NOOP, "base": _DEFAULT_BASE, "rules": []}
        buckets = ([f"area_occupied:{area}", f"area_dark:{area}"] if area else []) + ["time.hour:4", f"on:{eid}", "mode.sleep"]
        model = _rebuild_model_with_prior(None, prior, wrap_posterior=wrap_posterior, buckets=buckets)
        dec = Decision(id=rid, kind="classifier", target=eid, min_confidence=0.7, model=model, choices=choices, description=f"AI rule for {eid}")
        working_decs[rid] = dec
        if rid not in base.roots and rid not in new_roots:
            new_roots.append(rid)
        return dec

    def update_root_rules(dec: Decision, area: str, mutator, *, eid: str | None = None, domain: str | None = None) -> None:
        rules, base_s, default_lab = _unwrap_prior_rules(dec.model)
        rules = mutator(rules)
        target_eid = eid or dec.target or ""
        target_dom = domain or (target_eid.split(".", 1)[0] if "." in target_eid else "")
        for r in rules:
            lab = r.get("label")
            if isinstance(lab, str) and target_eid and target_dom:
                ensure_choice(dec, lab, target_eid, target_dom)
        labels = [c.id for c in dec.choices]
        new_prior = {"type": "prior", "kind": "classifier", "labels": labels, "default": default_lab, "base": base_s, "rules": rules}
        buckets = ([f"area_occupied:{area}", f"area_dark:{area}"] if area else []) + ["time.hour:4", f"on:{dec.target}", "mode.sleep"]
        dec.model = _rebuild_model_with_prior(dec.model, new_prior, wrap_posterior=wrap_posterior, buckets=buckets)
        # Recompute triggers from prior inputs
        inputs = model_from_dict(new_prior).inputs
        dec.triggers = list(dict.fromkeys([*(dec.triggers or []), *inputs]))

    for idx, tpl in enumerate(templates):
        where = f"templates[{idx}]"
        if not isinstance(tpl, dict):
            problems.append(f"{where}: must be an object")
            continue
        kind = str(tpl.get("kind") or "")
        if kind not in TEMPLATE_KINDS:
            problems.append(f"{where}: unknown kind {kind!r} (expected {', '.join(TEMPLATE_KINDS)})")
            continue
        eid = str(tpl.get("target") or "")
        try:
            domain, area = _ensure_entity(eid, catalog, allowed_entities)

            if kind == "on_when":
                dec = get_or_init_root(eid, domain, area)
                conds = _parse_conditions(tpl.get("conditions"), f"{where}.conditions")
                if not conds:
                    raise ValueError(f"{where}: on_when needs at least one condition")
                if not any(c["feature"] == f"on:{eid}" for c in conds):
                    conds.append(_cond(f"on:{eid}", "==", 0.0))
                w = float(tpl.get("weight", _DEFAULT_WEIGHT))
                update_root_rules(dec, area, lambda rs: [*rs, {"when": conds, "label": "turn_on", "weight": w}])
                if tpl.get("description"):
                    dec.description = str(tpl["description"])

            elif kind == "off_after_vacant":
                if not area:
                    raise ValueError(f"{where}: {eid} has no area for vacancy tracking")
                mins = float(tpl.get("minutes", 10))
                if not (0.5 <= mins <= 240):
                    raise ValueError(f"{where}: minutes must be between 0.5 and 240")
                dec = get_or_init_root(eid, domain, area)
                vac_feat, occ_feat = f"area_vacant_s:{area}", f"area_occupied:{area}"
                new_rule = {
                    "when": [_cond(occ_feat, "==", 0.0), _cond(vac_feat, ">=", mins * 60.0), _cond(f"on:{eid}", "==", 1.0)],
                    "label": "turn_off",
                    "weight": float(tpl.get("weight", _DEFAULT_WEIGHT)),
                }
                # Replace any previous vacancy turn_off rule cleanly.
                def _replace_vac(rs):
                    kept = [r for r in rs if not (r.get("label") == "turn_off" and any(c.get("feature") == vac_feat for c in r.get("when", [])))]
                    return [*kept, new_rule]
                update_root_rules(dec, area, _replace_vac)

            elif kind == "block_when":
                dec = get_or_init_root(eid, domain, area)
                conds = _parse_conditions(tpl.get("conditions"), f"{where}.conditions")
                if not conds:
                    raise ValueError(f"{where}: block_when needs at least one condition")
                w = float(tpl.get("weight", 6.0))
                update_root_rules(dec, area, lambda rs: [*rs, {"when": conds, "label": NOOP, "weight": w}])

            elif kind == "brightness_by_hour":
                if domain != "light":
                    raise ValueError(f"{where}: brightness_by_hour only applies to light.*")
                pts = tpl.get("points")
                if not isinstance(pts, list):
                    raise ValueError(f"{where}: points must be a list")
                rules: list[dict[str, Any]] = []
                for p in pts:
                    pct = max(1.0, min(100.0, float(p["pct"])))
                    after = p.get("after")
                    before = p.get("before")
                    if after is not None and before is not None and float(after) > float(before):
                        # Wrap-midnight window splits into two rules (>= after OR < before)
                        rules.append({"when": [_cond("time.hour", ">=", float(after))], "value": pct})
                        rules.append({"when": [_cond("time.hour", "<", float(before))], "value": pct})
                    else:
                        conds = []
                        if after is not None:
                            conds.append(_cond("time.hour", ">=", float(after)))
                        if before is not None:
                            conds.append(_cond("time.hour", "<", float(before)))
                        if conds:
                            rules.append({"when": conds, "value": pct})
                default_pct = max(1.0, min(100.0, float(tpl.get("default", 100.0))))
                bid = f"brightness:{eid}"
                working_decs[bid] = Decision(
                    id=bid,
                    kind="regressor",
                    model={"type": "prior", "kind": "regressor", "rules": rules, "default": default_pct},
                    clamp=(1.0, 100.0),
                    round_to=1.0,
                    description=str(tpl.get("description") or f"Brightness schedule for {eid}"),
                )

            elif kind == "set_mode_behaviour":
                mode = str(tpl.get("mode") or "")
                if mode not in HOME_MODES:
                    raise ValueError(f"{where}: unknown mode {mode!r} (expected {', '.join(HOME_MODES)})")
                behavior = str(tpl.get("behavior") or "block")
                dec = get_or_init_root(eid, domain, area)
                if behavior == "block":
                    update_root_rules(dec, area, lambda rs: [*rs, {"when": [_cond(f"mode.{mode}", "==", 1.0)], "label": NOOP, "weight": 6.0}])
                elif behavior == "turn_off":
                    update_root_rules(dec, area, lambda rs: [*rs, {"when": [_cond(f"mode.{mode}", "==", 1.0), _cond(f"on:{eid}", "==", 1.0)], "label": "turn_off", "weight": 5.0}])
                elif behavior == "dim" and domain == "light":
                    pct = max(1.0, min(100.0, float(tpl.get("brightness_pct", 15.0))))
                    bid = f"brightness:{eid}"
                    if bid in working_decs and working_decs[bid].kind == "regressor":
                        reg_m = dict(working_decs[bid].model)
                        reg_rules = [{"when": [_cond(f"mode.{mode}", "==", 1.0)], "value": pct}, *list(reg_m.get("rules") or [])]
                        reg_m["rules"] = reg_rules
                        working_decs[bid] = Decision(
                            id=bid, kind="regressor", model=reg_m,
                            clamp=(1.0, 100.0), round_to=1.0, description=working_decs[bid].description,
                        )
                else:
                    raise ValueError(f"{where}: unsupported behavior {behavior!r}")

            elif kind in ("cover_rule", "fan_rule"):
                expected_dom = "cover" if kind == "cover_rule" else "fan"
                if domain != expected_dom:
                    raise ValueError(f"{where}: {kind} requires a {expected_dom}.* entity")
                action = str(tpl.get("action") or "")
                valid_acts = ("open_cover", "close_cover") if kind == "cover_rule" else ("turn_on", "turn_off")
                if action not in valid_acts:
                    raise ValueError(f"{where}: action must be one of {valid_acts}")
                if err := _action_problem(f"{domain}.{action}", eid, {}, catalog):
                    raise ValueError(err)
                dec = get_or_init_root(eid, domain, area)
                conds = _parse_conditions(tpl.get("conditions"), f"{where}.conditions")
                if not conds:
                    raise ValueError(f"{where}: {kind} needs at least one condition")
                w = float(tpl.get("weight", _DEFAULT_WEIGHT))
                update_root_rules(dec, area, lambda rs: [*rs, {"when": conds, "label": action, "weight": w}])

            elif kind == "climate_rule":
                if domain != "climate":
                    raise ValueError(f"{where}: climate_rule requires a climate.* entity")
                temp = float(tpl["temperature"])
                if err := _action_problem("climate.set_temperature", eid, {"temperature": temp}, catalog):
                    raise ValueError(err)
                conds = _parse_conditions(tpl.get("conditions"), f"{where}.conditions")
                if not conds:
                    raise ValueError(f"{where}: climate_rule needs at least one condition")
                rid = f"climate:{eid}"
                label = f"set_{int(round(temp))}"
                choice = Choice(label, action=ActionSpec("climate.set_temperature", eid, data={"temperature": temp}))
                if rid in working_decs:
                    dec = working_decs[rid]
                    if label not in {c.id for c in dec.choices}:
                        dec.choices.insert(0, choice)
                else:
                    prior = {"type": "prior", "kind": "classifier", "labels": [label, NOOP], "default": NOOP, "base": _DEFAULT_BASE, "rules": []}
                    dec = Decision(id=rid, kind="classifier", target=eid, min_confidence=0.7, model=prior, choices=[choice, Choice(NOOP)])
                    working_decs[rid] = dec
                    if rid not in base.roots and rid not in new_roots:
                        new_roots.append(rid)
                update_root_rules(dec, area, lambda rs: [*rs, {"when": conds, "label": label, "weight": float(tpl.get("weight", _DEFAULT_WEIGHT))}])
        except (KeyError, TypeError, ValueError) as err:
            problems.append(f"{where}: {err}")

    if problems:
        return None, problems

    changed = {
        did: dec for did, dec in working_decs.items()
        if did not in base.decisions or dec != base.decisions[did]
    }
    overlay = DecisionGraph(
        decisions=changed,
        roots=new_roots,
        max_depth=base.max_depth,
        version=base.version,
        source="llm",
    )
    return merge_graphs(base, overlay, source="llm"), []


# ------------------------------------------------------------------------------- plain-English describer


def _fmt_cond(c: dict[str, Any]) -> str:
    f, op, v = c.get("feature", "?"), c.get("op", "?"), c.get("value", 0)
    if f.startswith("area_occupied:"):
        area = f.split(":", 1)[1]
        return f"{area} is occupied" if (op == "==" and v == 1) else f"{area} is empty"
    if f.startswith("area_dark:"):
        area = f.split(":", 1)[1]
        return f"{area} is dark" if (op == "==" and v == 1) else f"{area} is bright"
    if f.startswith("area_vacant_s:"):
        area = f.split(":", 1)[1]
        return f"{area} empty for {op} {float(v) / 60:.0f} min"
    if f.startswith("mode."):
        return f"mode is {f.split('.', 1)[1]}"
    if f.startswith("on:"):
        ent = f.split(":", 1)[1]
        return f"{ent} is on" if (op == "==" and v == 1) else f"{ent} is off"
    if f == "time.hour":
        return f"hour {op} {v:g}:00"
    return f"{f} {op} {v:g}"


def describe_decision(dec: Decision) -> str:
    """Human-readable one-line summary of an RDM Decision (for UI and per-area LLM prompts)."""
    if dec.kind == "regressor":
        m = dec.model
        if isinstance(m, dict) and m.get("type") == "prior":
            parts = [f"{r['value']:g} when {' and '.join(_fmt_cond(c) for c in r.get('when', []))}" for r in m.get("rules", [])]
            parts.append(f"else {m.get('default'):g}")
            return f"{dec.id}: " + "; ".join(parts)
        return f"{dec.id}: learned regressor ({m.get('type') if isinstance(m, dict) else '?'})"
    rules, _, _ = _unwrap_prior_rules(dec.model)
    mtype = dec.model.get("type") if isinstance(dec.model, dict) else "?"
    if not rules:
        return f"{dec.id} ({mtype}): {dec.description or 'no prior rules'}"
    bits = []
    for r in rules:
        when = " and ".join(_fmt_cond(c) for c in r.get("when", []))
        bits.append(f"{r.get('label')} when {when}")
    suffix = " (+ online learning)" if mtype == "posterior" else ""
    return f"{dec.id}{suffix}: " + "; ".join(bits)


def describe_graph(graph: DecisionGraph, *, area_entities: set[str] | None = None) -> str:
    lines = []
    for rid in graph.roots:
        dec = graph.decisions.get(rid)
        if dec is None:
            continue
        if area_entities is not None and dec.target not in area_entities:
            continue
        lines.append(f"- {describe_decision(dec)}")
    return "\n".join(lines) or "(none)"


# ------------------------------------------------------------------------------- static YAML export


def export_decision_to_ha_yaml(dec: Decision, catalog: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Export a simple prior/posterior classifier root to a standard Home Assistant automation dict.

    Serves as the no-lock-in escape hatch: users can always freeze a dynamic decision into a static
    HA automation if desired. Returns ``None`` if the decision has no exportable rules.
    """
    if dec.kind != "classifier" or not dec.target:
        return None
    rules, _, _ = _unwrap_prior_rules(dec.model)
    choice_map = {c.id: c for c in dec.choices if c.action is not None}
    entities = (catalog or {}).get("entities") or {}
    area_sensors: dict[str, list[str]] = {}
    for eid, info in entities.items():
        if eid.startswith("binary_sensor.") and info.get("device_class") in ("motion", "occupancy", "presence") and info.get("area_id"):
            area_sensors.setdefault(info["area_id"], []).append(eid)

    triggers: list[dict[str, Any]] = []
    choose_branches: list[dict[str, Any]] = []
    for idx, rule in enumerate(rules):
        choice = choice_map.get(str(rule.get("label")))
        if choice is None or choice.action is None:
            continue
        tid = f"rule_{idx}_{choice.id}"
        conds: list[dict[str, Any]] = []
        added_trigger = False
        for c in rule.get("when", []):
            f, op, v = c.get("feature", ""), c.get("op", ""), float(c.get("value", 0))
            if f.startswith("area_occupied:"):
                sensors = sorted(area_sensors.get(f.split(":", 1)[1], []))
                if sensors:
                    if op == "==" and v == 1 and not added_trigger:
                        triggers.append({"id": tid, "trigger": "state", "entity_id": sensors, "to": "on"})
                        added_trigger = True
                    elif op == "==" and v == 0:
                        conds.append({"condition": "state", "entity_id": sensors, "state": "off"})
            elif f.startswith("area_vacant_s:"):
                sensors = sorted(area_sensors.get(f.split(":", 1)[1], []))
                if sensors and not added_trigger:
                    triggers.append({"id": tid, "trigger": "state", "entity_id": sensors, "to": "off", "for": {"seconds": int(v)}})
                    added_trigger = True
            elif f.startswith("area_dark:") and op == "==" and v == 1:
                conds.append({"condition": "state", "entity_id": "sun.sun", "state": "below_horizon"})
            elif f.startswith("on:"):
                ent = f.split(":", 1)[1]
                conds.append({"condition": "state", "entity_id": ent, "state": "on" if v >= 0.5 else "off"})
            elif f == "time.hour":
                hh = f"{int(v) % 24:02d}:00:00"
                conds.append({"condition": "time", "after" if op in (">", ">=") else "before": hh})
        if not added_trigger:
            continue
        action_step: dict[str, Any] = {
            "action": choice.action.service,
            "target": {"entity_id": choice.action.entity_id},
        }
        if choice.action.data:
            action_step["data"] = dict(choice.action.data)
        choose_branches.append({
            "conditions": [{"condition": "trigger", "id": tid}, *conds],
            "sequence": [action_step],
        })

    if not triggers or not choose_branches:
        return None
    name = entities.get(dec.target, {}).get("name") or dec.target
    return {
        "alias": f"AI Export: {name}",
        "description": dec.description or f"Exported from Automation Advisor dynamic decision {dec.id}",
        "mode": "restart",
        "triggers": triggers,
        "conditions": [],
        "actions": [{"choose": choose_branches}],
    }

"""The LLM as a choice-crafter, never in the real-time path.

Asynchronously, the LLM proposes new or changed decisions (prior models, choices, calls) for the
RDM to choose from. A proposal is merged onto the current graph only if it validates: prior models
only (no invented learned weights), real entities, allowed services, no garage doors or gates.
"""

from __future__ import annotations

from collections.abc import Callable
import json
import re
from types import SimpleNamespace
from typing import Any

from .. import safety
from ..security import sanitize_prompt_text
from . import dsl, models, rdm
from .contract import ALLOWED_DOMAINS, ALLOWED_SERVICES, DEFAULT_MAX_DEPTH, HOME_MODES, DecisionGraph, DecisionOutcome

TASK_NAME = "automation_advisor_realtime"
SENSOR_DOMAINS = frozenset({"binary_sensor", "sensor", "sun", "weather", "person", "device_tracker"})
PROMPT_DOMAINS = ALLOWED_DOMAINS | SENSOR_DOMAINS
MAX_ENTITIES = 250
MAX_GRAPH_CHARS = 12_000
MAX_FEEDBACK_CHARS = 3_000

FEATURES = """time.hour (local hour 0..24, 14.5 = 14:30)   time.sin_day / time.cos_day
time.weekday (0=Monday..6)   time.is_weekend (1/0)
sun.elevation (degrees)   sun.is_up (1/0)
weather.cloud (0..100)   weather.precip (1/0)   weather.temp
on:<entity_id>          1 if on/open/home/playing/detected..., else 0
num:<entity_id>         numeric state (illuminance, temperature...)
attr:<entity_id>:<attribute>   numeric attribute (e.g. attr:light.kitchen:brightness)
since_on:<entity_id> / since_off:<entity_id>   seconds since it last turned on / off
area_occupied:<area_id> 1 if any motion/occupancy/presence sensor in the area is on
area_dark:<area_id>     1 if the area is dark (lux sensor, else sun and clouds)
area_vacant_s:<area_id> seconds since the area became unoccupied (0 while occupied)
A missing value counts as 0 and makes any rule condition on it false."""

SCHEMA = """{"decisions": {"<decision id>": {
   "id": "<decision id>", "kind": "classifier" | "regressor",
   "target": "<entity id this decision governs, for roots>" | null,
   "min_confidence": 0.7, "triggers": ["<feature>", ...] | null, "description": "...",
   "clamp": [lo, hi] | null, "round_to": 1 | null,          (regressors only)
   "model": <classifier or regressor model, see below>,
   "choices": [                                              (classifiers only; one per label)
     {"id": "<label>", "action": {"service": "light.turn_on", "entity_id": "light.x",
        "data": {...}, "data_from": {"<service data key>": "<regressor decision id>"}}, "call": null},
     {"id": "<label>", "action": null, "call": "<another decision id>"},
     {"id": "noop", "action": null, "call": null}]}},
 "roots": ["<decision ids the engine evaluates directly>"],
 "notes": "<one or two sentences: what you changed and why>"}

Classifier decision "model" (copy "type": "prior" and "kind" literally):
  {"type": "prior", "kind": "classifier", "labels": ["turn_on", "noop"],
  "rules": [{"when": [{"feature": "<feature>", "op": "<|<=|>|>=|==|!=", "value": <number>}, ...],
             "label": "<label>", "weight": 4}],
  "default": "noop", "base": 2.0}
  Probabilities = softmax over labels of (sum of weights of matching rules; +base for default).
  All conditions of a rule must hold (AND). With 3 labels and base 2: no match gives noop 0.79,
  one matching weight-4 rule gives 0.87; keep min_confidence at or below those (0.7).
Regressor decision "model" (copy "type": "prior" and "kind" literally):
  {"type": "prior", "kind": "regressor",
   "rules": [{"when": [...], "value": <number>}], "default": <number>}   first matching rule wins.

COMPLETE EXAMPLE (a request like "turn on the kitchen light when there is motion"; adapt the ids):
{"decisions": {
  "light:light.kitchen": {"kind": "classifier", "target": "light.kitchen", "min_confidence": 0.7,
    "description": "Kitchen light on when the kitchen is occupied and dark",
    "triggers": ["area_occupied:kitchen", "area_dark:kitchen", "on:light.kitchen"],
    "model": {"type": "prior", "kind": "classifier", "labels": ["turn_on", "noop"],
      "rules": [{"when": [{"feature": "area_occupied:kitchen", "op": "==", "value": 1},
                          {"feature": "area_dark:kitchen", "op": "==", "value": 1},
                          {"feature": "on:light.kitchen", "op": "==", "value": 0}],
                 "label": "turn_on", "weight": 4}],
      "default": "noop", "base": 2.0},
    "choices": [{"id": "turn_on", "call": null, "action": {"service": "light.turn_on",
                  "entity_id": "light.kitchen", "data": {},
                  "data_from": {"brightness_pct": "brightness:light.kitchen"}}},
                {"id": "noop", "action": null, "call": null}]},
  "brightness:light.kitchen": {"kind": "regressor", "clamp": [1, 100], "round_to": 1,
    "model": {"type": "prior", "kind": "regressor",
      "rules": [{"when": [{"feature": "time.hour", "op": ">=", "value": 22}], "value": 20}],
      "default": 100}}},
 "roots": ["light:light.kitchen"],
 "notes": "Kitchen light turns on with motion when it is dark; dimmer late at night."}"""

PROMPT = """You design the choices of a real-time home controller. A recursive decision model evaluates
small discriminative models (decisions) on every relevant state change; each decision picks one of
its choices: a service call, "noop", or a call to another decision (recursion, max depth {max_depth}).
Regressor decisions fill numeric service data (e.g. brightness_pct) through "data_from".
You do NOT run in real time: you only write the decisions and their PRIOR models. Never write
learned weights; the only model type allowed is "prior".

FEATURES (the only inputs a rule may read):
{features}

ALLOWED SERVICES (nothing else): {services}
Never touch locks, alarms, garage doors or gates. Use only the entity and area ids listed below.

FORMAT:
{schema}

AREAS (id | name):
{areas}

ENTITIES (entity id | name | area id | kind):
{entities}

CURRENT GRAPH (one decision per line):
{graph}

FEEDBACK FROM THE LIVE SYSTEM (user overrides per target, actions taken, abstentions):
{feedback}

USER REQUEST: {request}

Answer with ONE JSON object {{"decisions": {{...}}, "roots": [...], "notes": "..."}} containing ONLY
new or changed decisions (a changed decision replaces the old one with the same id). "roots" lists
new root decision ids only. Prefer small, safe changes that address the feedback and the request.
"""

FIX = """Your previous proposal was rejected:
{problems}

Answer again with ONE corrected JSON object in the same format, or {{"decisions": {{}}, "roots": [],
"notes": "..."}} if it cannot be done safely."""


def _entity_rows(catalog: dict) -> str:
    rows = []
    for eid, info in sorted(catalog.get("entities", {}).items(),
                            key=lambda kv: (kv[1].get("area_id") or "", kv[0])):
        domain = eid.split(".", 1)[0]
        if domain not in PROMPT_DOMAINS or (not info.get("area_id") and domain not in ("sun", "weather")):
            continue
        kind = domain + (f"/{info['device_class']}" if info.get("device_class") else "")
        rows.append(f"{eid} | {sanitize_prompt_text(info.get('name') or eid, 100)} | {info.get('area_id') or '-'} | {kind}")
    if len(rows) > MAX_ENTITIES:
        rows = rows[:MAX_ENTITIES] + [f"... and {len(rows) - MAX_ENTITIES} more (not listed)"]
    return "\n".join(rows) or "(none)"


def _graph_lines(graph: DecisionGraph | None) -> str:
    if graph is None or not graph.decisions:
        return "(empty)"
    data = rdm.graph_to_dict(graph)
    roots = set(data.get("roots", []))
    lines, size = [], 0
    for did, dec in data.get("decisions", {}).items():
        dec = {k: v for k, v in dec.items() if v not in (None, "", [], {})}
        line = ("ROOT " if did in roots else "") + json.dumps(dec, separators=(",", ":"), default=str)
        size += len(line)
        if size > MAX_GRAPH_CHARS:
            lines.append(f"... and {len(data['decisions']) - len(lines)} more decisions (not listed)")
            break
        lines.append(line)
    return "\n".join(lines)


def _feedback_text(feedback: dict | None) -> str:
    if not feedback:
        return "(none yet)"
    text = json.dumps(feedback, separators=(",", ":"), sort_keys=True, default=str)
    return text if len(text) <= MAX_FEEDBACK_CHARS else text[:MAX_FEEDBACK_CHARS] + " ...(truncated)"


def build_prompt(catalog: dict, graph: DecisionGraph | None, feedback: dict | None,
                 request: str | None) -> str:
    """The instructions for one proposal round."""
    areas = "\n".join(f"{a['id']} | {sanitize_prompt_text(a.get('name') or a['id'], 100)}" for a in catalog.get("areas", []))
    return PROMPT.format(
        max_depth=graph.max_depth if graph is not None else DEFAULT_MAX_DEPTH,
        features=FEATURES, services=", ".join(sorted(ALLOWED_SERVICES)), schema=SCHEMA,
        areas=areas or "(no areas)", entities=_entity_rows(catalog), graph=_graph_lines(graph),
        feedback=_feedback_text(feedback),
        request=(request or "").strip().replace('"', "'") or "(none: improve the graph from the feedback)")


def _is_gated(eid: str, catalog: dict) -> bool:
    """A garage door or gate (by device class, name or id)."""
    info = catalog.get("entities", {}).get(eid) or {}
    return safety.is_gated(eid, info.get("device_class"), info.get("name"))


def _is_protected(eid: str, catalog: dict) -> bool:
    info = catalog.get("entities", {}).get(eid) or {}
    return safety.is_protected(eid, info.get("name"))


_has_template = safety.has_template


def _normalise_model(raw: dict) -> dict:
    """Accept the obvious ways a model mislabels a prior model ("CLASSIFIER_PRIOR", "Prior",
    "prior_regressor", missing "kind") and fix them; anything else is left for _safety to reject."""
    model = raw.get("model")
    if not isinstance(model, dict) or not isinstance(model.get("type"), str):
        return raw
    typ = model["type"].strip().lower().replace("-", "_").replace(" ", "_")
    if "prior" not in typ:
        return raw
    kind = model.get("kind")
    if not isinstance(kind, str) or kind.lower() not in ("classifier", "regressor"):
        kind = ("regressor" if "regress" in typ else "classifier" if "classif" in typ
                else raw.get("kind"))
    fixed = {**model, "type": "prior"}
    if isinstance(kind, str):
        fixed["kind"] = kind.lower()
    return {**raw, "model": fixed}


def _safety(did: str, raw: dict, catalog: dict) -> list[str]:
    """Checks beyond rdm.validate_graph, on one proposed (serialized) decision."""
    problems = []
    model = raw.get("model")
    if not isinstance(model, dict) or model.get("type") != "prior":
        problems.append(f"{did}: model type must be \"prior\" "
                        f"(got {model.get('type') if isinstance(model, dict) else model!r})")
    if isinstance(model, dict) and model.get("kind") not in (None, raw.get("kind")):
        problems.append(f"{did}: model kind {model.get('kind')!r} does not match decision kind "
                        f"{raw.get('kind')!r}")
    for choice in raw.get("choices") or []:
        action = choice.get("action") if isinstance(choice, dict) else None
        if not isinstance(action, dict):
            continue
        service = str(action.get("service", "")).strip().lower()
        eid = str(action.get("entity_id", ""))
        if service not in ALLOWED_SERVICES:
            problems.append(f"{did}: service {service!r} is not allowed")
        elif service.split(".", 1)[0] != eid.split(".", 1)[0]:
            problems.append(f"{did}: service {service} does not apply to {eid}")
        if _is_gated(eid, catalog):
            problems.append(f"{did}: {eid} is a garage door or gate; it is never controlled")
        if _is_protected(eid, catalog):
            problems.append(f"{did}: {eid} looks like a device that must stay powered; it is never "
                            "controlled")
        if _has_template(action.get("data")):
            problems.append(f"{did}: templates are not allowed in service data")
    target = raw.get("target")
    if target and str(target) not in catalog.get("entities", {}):
        problems.append(f"{did}: target {target!r} is unknown")
    elif target and _is_gated(str(target), catalog):
        problems.append(f"{did}: {target} is a garage door or gate; it is never controlled")
    return problems


def parse_proposal(answer: dict, catalog: dict,
                   base: DecisionGraph, *,
                   allowed_entities: set[str] | None = None) -> tuple[DecisionGraph | None, list[str]]:
    """Validate an LLM proposal (DSL ``templates`` OR raw RDM ``decisions``) and merge onto base."""
    if not isinstance(answer, dict):
        return None, ["the answer is not a JSON object"]
    if isinstance(answer.get("templates"), list) and answer["templates"]:
        merged, problems = dsl.compile_templates(
            answer["templates"], base, catalog, allowed_entities=allowed_entities
        )
        if problems or merged is None:
            return None, list(problems)
        vprobs = rdm.validate_graph(
            merged, known_entities=set(catalog.get("entities", {})),
            model_validator=models.validate_model,
        )
        return (None, list(vprobs)) if vprobs else (merged, [])
    raw = answer.get("decisions") or {}
    if isinstance(raw, list):  # tolerate a list of decisions
        raw = {d.get("id"): d for d in raw if isinstance(d, dict)}
    if not isinstance(raw, dict):
        return None, ["\"decisions\" must be an object of decision id -> decision"]
    roots = answer.get("roots") or []
    if not isinstance(roots, list) or not all(isinstance(r, str) for r in roots):
        return None, ["\"roots\" must be a list of decision ids"]
    if not raw and not roots:
        return None, ["the proposal contains no decisions"]

    problems: list[str] = []
    decisions = {}
    for did, d in raw.items():
        if not isinstance(d, dict) or not did:
            problems.append(f"{did!r}: not a decision object")
            continue
        d = _normalise_model({**d, "id": str(did)})
        found = _safety(str(did), d, catalog)
        if found:
            problems += found
            continue
        try:
            decisions[str(did)] = rdm.decision_from_dict(d, str(did))
        except Exception as err:  # malformed shapes from the model
            problems.append(f"{did}: malformed decision ({err})")
    if problems:
        return None, problems

    overlay = DecisionGraph(decisions=decisions, roots=list(dict.fromkeys(roots)),
                            max_depth=base.max_depth, version=base.version, source="llm")
    try:
        merged = rdm.merge_graphs(base, overlay, source="llm")
    except Exception as err:
        return None, [f"could not merge the proposal ({err})"]
    problems = rdm.validate_graph(merged, known_entities=set(catalog.get("entities", {})),
                                  model_validator=models.validate_model)
    return (None, list(problems)) if problems else (merged, [])


DSL_PROMPT = """You configure a real-time home automation controller using small, safe RULE TEMPLATES.
Do NOT write raw model JSON. Emit ONE JSON object: {{"templates": [...], "notes": "..."}}.

ALLOWED TEMPLATE KINDS:
- {{"kind": "on_when", "target": "<entity>", "conditions": [cond...], "description": "..."}}
- {{"kind": "off_after_vacant", "target": "<entity>", "minutes": <number>}}
- {{"kind": "brightness_by_hour", "target": "light.<x>", "points": [{{"after": 22, "before": 6, "pct": 15}}], "default": 100}}
- {{"kind": "block_when", "target": "<entity>", "conditions": [cond...]}}
- {{"kind": "set_mode_behaviour", "target": "<entity>", "mode": "{modes}", "behavior": "block"|"turn_off"|"dim", "brightness_pct": 15}}
- {{"kind": "cover_rule", "target": "cover.<x>", "action": "open_cover"|"close_cover", "conditions": [cond...]}}
- {{"kind": "fan_rule", "target": "fan.<x>", "action": "turn_on"|"turn_off", "conditions": [cond...]}}
- {{"kind": "climate_rule", "target": "climate.<x>", "temperature": <num>, "conditions": [cond...]}}

Each condition is {{"feature": "<feature>", "op": "<|<=|>|>=|==|!=", "value": <number>}}.
FEATURES (use ONLY these):
{features}
Never touch locks, alarms, garage doors, gates, or critical power switches (fridge/server/medical).

SCOPE ({scope_label}):
ENTITIES (entity id | name | area id | kind):
{entities}

CURRENT RULES (plain English):
{rules}

FEEDBACK / OVERRIDES:
{feedback}

USER REQUEST: {request}
"""


def _infer_area_scope(catalog: dict, request: str | None, area_id: str | None) -> tuple[str | None, set[str] | None]:
    if area_id:
        ents = {e for e, i in (catalog.get("entities") or {}).items() if i.get("area_id") == area_id}
        return area_id, ents or None
    text = (request or "").lower()
    if not text:
        return None, None
    matched = [
        a["id"]
        for a in (catalog.get("areas") or [])
        if a["id"].lower() in text or (a.get("name") or "").lower() in text
    ]
    if len(matched) == 1:
        aid = matched[0]
        ents = {e for e, i in (catalog.get("entities") or {}).items() if i.get("area_id") == aid}
        return aid, ents or None
    return None, None


def build_dsl_prompt(
    catalog: dict,
    graph: DecisionGraph | None,
    feedback: dict | None,
    request: str | None,
    *,
    area_id: str | None = None,
) -> tuple[str, set[str] | None]:
    """Build a compact, area-scoped DSL prompt + allowed entity set (if scoped to one area)."""
    scoped_area, area_ents = _infer_area_scope(catalog, request, area_id)
    if scoped_area and area_ents:
        rows = []
        for eid in sorted(area_ents):
            info = catalog["entities"][eid]
            domain = eid.split(".", 1)[0]
            if domain not in PROMPT_DOMAINS:
                continue
            kind = domain + (f"/{info['device_class']}" if info.get("device_class") else "")
            rows.append(f"{eid} | {sanitize_prompt_text(info.get('name') or eid, 100)} | {scoped_area} | {kind}")
        ent_text = "\n".join(rows) or "(none)"
        scope_label = f"area '{scoped_area}' only"
        rules_text = dsl.describe_graph(graph, area_entities=area_ents) if graph else "(empty)"
    else:
        ent_text = _entity_rows(catalog)
        scope_label = "whole home"
        rules_text = dsl.describe_graph(graph) if graph else "(empty)"

    extra_feats = (
        FEATURES
        + "\narea_temp:<area_id>   area_humidity:<area_id>   area_humidity_rise:<area_id>   area_media:<area_id>"
        + f"\nhome.anyone_home   home.people_home   home.away_s   mode.<{'|'.join(HOME_MODES)}>   intent:<key>"
    )
    prompt = DSL_PROMPT.format(
        modes="|".join(HOME_MODES),
        features=extra_feats,
        scope_label=scope_label,
        entities=ent_text,
        rules=rules_text,
        feedback=_feedback_text(feedback),
        request=(request or "").strip().replace('"', "'") or "(improve rules from overrides/feedback)",
    )
    return prompt, area_ents


def _anonymizer(catalog: dict, prompt: str) -> tuple[Callable[[str], str], Callable[[Any], Any]]:
    """Privacy mode "anonymized": (hide people and trackers in a prompt, restore them in the answer)."""
    from ..digest import _build_anonymizer

    ctx = SimpleNamespace(
        entities={eid: SimpleNamespace(name=info.get("name") or "")
                  for eid, info in (catalog.get("entities") or {}).items()},
        events=(), automations=())
    aliases: dict[str, str] = {}
    _, _, redact = _build_anonymizer(ctx, aliases, extra_texts=(prompt,))

    def restore(answer: Any) -> Any:
        # Ids also appear inside feature keys ("on:person.x"), so replace within every string.
        if isinstance(answer, str):
            return re.sub(r"(?:person\.person|device_tracker\.tracker)_\d+",
                          lambda m: aliases.get(m.group(0), m.group(0)), answer)
        if isinstance(answer, list):
            return [restore(v) for v in answer]
        if isinstance(answer, dict):
            return {restore(k): restore(v) for k, v in answer.items()}
        return answer

    return redact, restore


async def async_propose(
    hass: Any,
    ai_entity: str | None,
    catalog: dict,
    base: DecisionGraph,
    feedback: dict | None = None,
    request: str | None = None,
    *,
    on_delta=None,
    use_dsl: bool = False,
    area_id: str | None = None,
    events: list | None = None,
    tz: Any = None,
    sun: dict | None = None,
    provider_config: Any = None,
    anonymize: bool = False,
) -> tuple[DecisionGraph | None, list[str], str]:
    """Ask the LLM for a proposal (raw RDM or compact DSL), with streaming, optional Simulator
    replay verification, and one repair round on validation or replay regression."""
    from .. import llm

    allowed_ents: set[str] | None = None
    if use_dsl:
        prompt, allowed_ents = build_dsl_prompt(catalog, base, feedback, request, area_id=area_id)
    else:
        prompt = build_prompt(catalog, base, feedback, request)

    redact, restore = _anonymizer(catalog, prompt) if anonymize else (str, lambda answer: answer)
    prompt = redact(prompt)
    ask_kwargs: dict[str, Any] = {"task_name": TASK_NAME, "entity_id": ai_entity, "instructions": prompt}
    if provider_config is not None:
        ask_kwargs["provider_config"] = provider_config
    if on_delta is not None:
        ask_kwargs["on_delta"] = on_delta
    answer = restore(await llm._ask_json(hass, **ask_kwargs))
    graph, problems = parse_proposal(answer, catalog, base, allowed_entities=allowed_ents)

    # Optional pre-apply Simulator replay check: treat clear regressions as repairable problems.
    sim_notes = ""
    if graph is not None and not problems and events and tz is not None:
        from .simulator import compare_graphs

        diff = compare_graphs(events, base, graph, catalog, tz, sun=sun)
        if diff.verdict == "regressed":
            ex = "; ".join(diff.candidate.examples[:3])
            problems = [f"replayed worse on history ({diff.reason})" + (f"; examples: {ex}" if ex else "")]
            graph = None
        else:
            sim_notes = f" [Replay: {diff.verdict} — {diff.reason}]"

    if problems:
        text = "\n".join(f"- {p}" for p in problems)
        retry_kwargs = {**ask_kwargs, "instructions": prompt + "\n\n" + redact(FIX.format(problems=text))}
        answer = restore(await llm._ask_json(hass, **retry_kwargs))
        graph, problems = parse_proposal(answer, catalog, base, allowed_entities=allowed_ents)
        if graph is not None and not problems and events and tz is not None:
            from .simulator import compare_graphs

            diff = compare_graphs(events, base, graph, catalog, tz, sun=sun)
            sim_notes = f" [Replay: {diff.verdict} — {diff.reason}]"

    notes = (str(answer.get("notes") or "") if isinstance(answer, dict) else "") + sim_notes
    return graph, problems, notes.strip()


async def async_propose_self_heal(
    hass: Any,
    ai_entity: str | None,
    catalog: dict,
    base: DecisionGraph,
    target_entity: str,
    recent_overrides: list[DecisionOutcome],
    *,
    events: list | None = None,
    tz: Any = None,
    sun: dict | None = None,
    on_delta=None,
    provider_config: Any = None,
    anonymize: bool = False,
) -> tuple[DecisionGraph | None, list[str], str]:
    """Proactively draft a per-area DSL fix when an entity trips the override circuit breaker."""
    area_id = ((catalog.get("entities") or {}).get(target_entity) or {}).get("area_id")
    summary = [
        {
            "action": oc.action,
            "person_state": oc.person_state,
            "hour": round(oc.features.get("time.hour", -1.0), 1),
            "dark": oc.features.get(f"area_dark:{area_id}") if area_id else None,
            "mode_sleep": oc.features.get("mode.sleep"),
        }
        for oc in recent_overrides[-10:]
    ]
    req = (
        f"The user repeatedly overrode {target_entity} ({len(recent_overrides)} times recently). "
        f"Add a minimal block_when, mode behaviour, or timing adjustment so it stops firing at the wrong times."
    )
    return await async_propose(
        hass,
        ai_entity,
        catalog,
        base,
        feedback={target_entity: {"recent_overrides": summary}},
        request=req,
        on_delta=on_delta,
        use_dsl=True,
        area_id=area_id,
        events=events,
        tz=tz,
        sun=sun,
        provider_config=provider_config,
        anonymize=anonymize,
    )


__all__ = [
    "async_propose",
    "async_propose_self_heal",
    "build_dsl_prompt",
    "build_prompt",
    "parse_proposal",
]

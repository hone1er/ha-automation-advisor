"""Recursive Decision Model (RDM): a graph of discriminative decisions evaluated over live context.

The context stays OUTSIDE the models: evaluation receives a ``features_fn`` callback, never the
world state. Each Decision is a classifier (picks a Choice) or a regressor (yields a number); a
Choice is a terminal action, a no-op, or a CALL to another decision. Recursion is bounded by
``max_depth`` (depth counts edges from the root, which is depth 0). No generative model is needed;
an LLM may author decisions as JSON, which ``graph_from_dict`` + ``validate_graph`` check.
"""

from __future__ import annotations

import copy
import math
from collections.abc import Callable, Iterable
from typing import Any

from .contract import (
    ALLOWED_SERVICES,
    DEFAULT_MAX_DEPTH,
    ActionSpec,
    Choice,
    Decision,
    DecisionGraph,
    FeaturesFn,
    Outcome,
    ResolvedAction,
    Step,
)

ModelFactory = Callable[[dict], Any]
KINDS = ("classifier", "regressor")

__all__ = [
    "CompiledGraph",
    "compile_graph",
    "decision_from_dict",
    "decision_to_dict",
    "graph_from_dict",
    "graph_to_dict",
    "merge_graphs",
    "model_labels",
    "validate_graph",
]


# ------------------------------------------------------------------------------- serialisation


def _action_to_dict(a: ActionSpec) -> dict:
    return {"service": a.service, "entity_id": a.entity_id, "data": copy.deepcopy(a.data),
            "data_from": dict(a.data_from)}


def _choice_to_dict(c: Choice) -> dict:
    return {"id": c.id, "action": _action_to_dict(c.action) if c.action else None, "call": c.call}


def decision_to_dict(dec: Decision) -> dict:
    """Serialise one Decision (tuples as lists, None as null)."""
    return {
        "id": dec.id,
        "kind": dec.kind,
        "model": copy.deepcopy(dec.model),
        "choices": [_choice_to_dict(c) for c in dec.choices],
        "target": dec.target,
        "min_confidence": dec.min_confidence,
        "clamp": list(dec.clamp) if dec.clamp is not None else None,
        "round_to": dec.round_to,
        "triggers": list(dec.triggers) if dec.triggers is not None else None,
        "description": dec.description,
    }


def graph_to_dict(graph: DecisionGraph) -> dict:
    """Serialise a DecisionGraph to the JSON-safe form documented in the contract."""
    return {
        "roots": list(graph.roots),
        "max_depth": graph.max_depth,
        "version": graph.version,
        "source": graph.source,
        "decisions": {k: decision_to_dict(d) for k, d in graph.decisions.items()},
    }


def _req(d: dict, key: str, typ: type | tuple[type, ...], where: str) -> Any:
    if key not in d:
        raise ValueError(f"{where}: missing required key {key!r}")
    val = d[key]
    if not isinstance(val, typ):
        raise ValueError(f"{where}: {key!r} must be {_tname(typ)}, got {type(val).__name__}")
    return val


def _opt(d: dict, key: str, typ: type | tuple[type, ...], where: str, default: Any = None) -> Any:
    val = d.get(key)
    if val is None:
        return default
    if not isinstance(val, typ) or isinstance(val, bool) and bool not in _tuple(typ):
        raise ValueError(f"{where}: {key!r} must be {_tname(typ)} or null, got {type(val).__name__}")
    return val


def _tuple(typ: type | tuple[type, ...]) -> tuple[type, ...]:
    return typ if isinstance(typ, tuple) else (typ,)


def _tname(typ: type | tuple[type, ...]) -> str:
    return " or ".join(t.__name__ for t in _tuple(typ))


def _action_from_dict(d: Any, where: str) -> ActionSpec:
    if not isinstance(d, dict):
        raise ValueError(f"{where}: action must be an object, got {type(d).__name__}")
    data_from = _opt(d, "data_from", dict, where, {})
    for k, v in data_from.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise ValueError(f"{where}: data_from must map strings to decision ids")
    return ActionSpec(
        service=_req(d, "service", str, where),
        entity_id=_req(d, "entity_id", str, where),
        data=copy.deepcopy(_opt(d, "data", dict, where, {})),
        data_from=dict(data_from),
    )


def _choice_from_dict(d: Any, where: str) -> Choice:
    if not isinstance(d, dict):
        raise ValueError(f"{where}: choice must be an object, got {type(d).__name__}")
    cid = _req(d, "id", str, where)
    where = f"{where} choice {cid!r}"
    action = d.get("action")
    return Choice(
        id=cid,
        action=_action_from_dict(action, where) if action is not None else None,
        call=_opt(d, "call", str, where),
    )


def decision_from_dict(d: Any, key: str | None = None) -> Decision:
    """Rebuild a Decision; ``key`` (its id in the graph) fills a missing "id"."""
    where = f"decision {key!r}" if key is not None else "decision"
    if not isinstance(d, dict):
        raise ValueError(f"{where}: must be an object, got {type(d).__name__}")
    did = d.get("id", key)
    if not isinstance(did, str) or not did:
        raise ValueError(f"{where}: 'id' must be a non-empty string")
    if key is not None and did != key:
        raise ValueError(f"{where}: id {did!r} does not match its key")
    where = f"decision {did!r}"
    kind = _req(d, "kind", str, where)
    if kind not in KINDS:
        raise ValueError(f"{where}: kind must be one of {KINDS}, got {kind!r}")
    model = _req(d, "model", dict, where)
    choices = _opt(d, "choices", list, where, [])
    clamp = _opt(d, "clamp", (list, tuple), where)
    if clamp is not None:
        if len(clamp) != 2 or not all(_is_num(v) for v in clamp):
            raise ValueError(f"{where}: clamp must be [low, high] numbers")
        clamp = (float(clamp[0]), float(clamp[1]))
    round_to = _opt(d, "round_to", (int, float), where)
    min_conf = _opt(d, "min_confidence", (int, float), where, 0.6)
    triggers = _opt(d, "triggers", list, where)
    if triggers is not None and not all(isinstance(t, str) for t in triggers):
        raise ValueError(f"{where}: triggers must be a list of feature keys")
    return Decision(
        id=did,
        kind=kind,
        model=copy.deepcopy(model),
        choices=[_choice_from_dict(c, where) for c in choices],
        target=_opt(d, "target", str, where),
        min_confidence=float(min_conf),
        clamp=clamp,
        round_to=round_to,
        triggers=list(triggers) if triggers is not None else None,
        description=_opt(d, "description", str, where, ""),
    )


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def graph_from_dict(d: Any) -> DecisionGraph:
    """Rebuild a DecisionGraph; raises ValueError on malformed input (structure only: use
    ``validate_graph`` for semantic checks)."""
    if not isinstance(d, dict):
        raise ValueError(f"graph must be an object, got {type(d).__name__}")
    raw = _req(d, "decisions", dict, "graph")
    decisions = {k: decision_from_dict(v, k) for k, v in raw.items()}
    roots = _opt(d, "roots", list, "graph", [])
    if not all(isinstance(r, str) for r in roots):
        raise ValueError("graph: roots must be a list of decision ids")
    max_depth = _opt(d, "max_depth", int, "graph", DEFAULT_MAX_DEPTH)
    version = _opt(d, "version", int, "graph", 1)
    if isinstance(max_depth, bool) or isinstance(version, bool):
        raise ValueError("graph: max_depth and version must be integers")
    return DecisionGraph(decisions=decisions, roots=list(roots), max_depth=max_depth,
                         version=version, source=_opt(d, "source", str, "graph", "bootstrap"))


# ------------------------------------------------------------------------------- validation


def model_labels(model: dict) -> list[str] | None:
    """Labels a serialized classifier can output (blend: prior ∪ learned), or None if unknown."""
    if not isinstance(model, dict):
        return None
    if model.get("type") == "blend":
        out: list[str] = []
        for part in (model.get("prior"), model.get("learned")):
            for lab in model_labels(part) or []:
                if lab not in out:
                    out.append(lab)
        if not out and isinstance(model.get("labels"), list):
            return [str(x) for x in model["labels"]]
        return out or None
    labels = model.get("labels")
    if isinstance(labels, list):
        return [str(x) for x in labels]
    return None


def _edges(dec: Decision) -> list[str]:
    out = [c.call for c in dec.choices if c.call]
    for c in dec.choices:
        if c.action:
            out.extend(c.action.data_from.values())
    return out


def validate_graph(graph: DecisionGraph, known_entities: set[str] | None = None,
                   model_validator: Callable[[dict], list[str]] | None = None) -> list[str]:
    """Return human-readable problems; an empty list means the graph is safe to compile."""
    problems: list[str] = []
    decs = graph.decisions
    if graph.max_depth < 0:
        problems.append(f"max_depth must be >= 0, got {graph.max_depth}")
    for r in graph.roots:
        if r not in decs:
            problems.append(f"root {r!r}: unknown decision")
    for key, dec in decs.items():
        p = f"decision {key!r}"
        if dec.id != key:
            problems.append(f"{p}: id {dec.id!r} does not match its key")
        if dec.kind not in KINDS:
            problems.append(f"{p}: unknown kind {dec.kind!r}")
        if model_validator is not None:
            try:
                problems.extend(f"{key}: {m}" for m in model_validator(dec.model))
            except Exception as err:  # noqa: BLE001 - report, never raise
                problems.append(f"{key}: model validation failed: {err}")
        if dec.kind == "regressor":
            if dec.choices:
                problems.append(f"{p}: a regressor must not have choices")
            if dec.clamp is not None and dec.clamp[0] > dec.clamp[1]:
                problems.append(f"{p}: clamp low {dec.clamp[0]} > high {dec.clamp[1]}")
            if dec.round_to is not None and not dec.round_to > 0:
                problems.append(f"{p}: round_to must be > 0")
            continue
        if dec.kind != "classifier":
            continue
        if not 0.0 <= dec.min_confidence <= 1.0:
            problems.append(f"{p}: min_confidence {dec.min_confidence} outside [0, 1]")
        if not dec.choices:
            problems.append(f"{p}: classifier has no choices")
        ids = [c.id for c in dec.choices]
        for dup in sorted({i for i in ids if ids.count(i) > 1}):
            problems.append(f"{p}: duplicate choice id {dup!r}")
        labels = model_labels(dec.model)
        if labels is None:
            problems.append(f"{p}: model declares no labels")
        elif dec.choices:
            if missing := [lab for lab in labels if lab not in ids]:
                problems.append(f"{p}: model labels without a choice: {missing}")
            if extra := [i for i in ids if i not in labels]:
                problems.append(f"{p}: choices not among model labels: {extra}")
        for c in dec.choices:
            problems.extend(_check_choice(graph, p, c, known_entities))
    problems.extend(_check_structure(graph))
    return problems


def _check_choice(graph: DecisionGraph, p: str, c: Choice,
                  known_entities: set[str] | None) -> list[str]:
    out: list[str] = []
    cp = f"{p} choice {c.id!r}"
    if c.action is not None and c.call is not None:
        out.append(f"{cp}: has both an action and a call")
    if c.call is not None and c.call not in graph.decisions:
        out.append(f"{cp}: calls unknown decision {c.call!r}")
    a = c.action
    if a is None:
        return out
    if a.service not in ALLOWED_SERVICES:
        out.append(f"{cp}: service {a.service!r} is not allowed")
    if a.service.split(".", 1)[0] != a.entity_id.split(".", 1)[0]:
        out.append(f"{cp}: service {a.service!r} does not match entity {a.entity_id!r}")
    if known_entities is not None and a.entity_id not in known_entities:
        out.append(f"{cp}: entity {a.entity_id!r} is unknown or excluded")
    for key, rid in a.data_from.items():
        target = graph.decisions.get(rid)
        if target is None:
            out.append(f"{cp}: data_from[{key!r}] refers to unknown decision {rid!r}")
        elif target.kind != "regressor":
            out.append(f"{cp}: data_from[{key!r}] refers to non-regressor {rid!r}")
    return out


def _check_structure(graph: DecisionGraph) -> list[str]:
    """Cycles and over-deep chains reachable from the roots (call + data_from edges)."""
    decs = graph.decisions
    out: list[str] = []
    state: dict[str, int] = {}  # 1 = on stack, 2 = done
    height: dict[str, int] = {}  # longest chain (edges) below a node, ignoring back edges
    seen_cycles: set[frozenset[str]] = set()

    def dfs(node: str, stack: list[str]) -> int:
        state[node] = 1
        stack.append(node)
        best = 0
        for nxt in _edges(decs[node]):
            if nxt not in decs:
                continue
            st = state.get(nxt)
            if st == 1:
                cyc = stack[stack.index(nxt):]
                if (k := frozenset(cyc)) not in seen_cycles:
                    seen_cycles.add(k)
                    out.append("cycle: " + " -> ".join([*cyc, nxt]))
                continue
            best = max(best, 1 + (height[nxt] if st == 2 else dfs(nxt, stack)))
        stack.pop()
        state[node] = 2
        height[node] = best
        return best

    for r in graph.roots:
        if r in decs:
            h = height[r] if state.get(r) == 2 else dfs(r, [])
            if h > graph.max_depth:
                out.append(f"root {r!r}: chain depth {h} exceeds max_depth {graph.max_depth}")
    return out


# ------------------------------------------------------------------------------- compile / evaluate


class _Abstain(Exception):  # noqa: N818 - control flow, not an error
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _Node:
    __slots__ = ("choice_by_id", "choices", "dec", "kind", "model")

    def __init__(self, dec: Decision, model: Any) -> None:
        self.dec = dec
        self.kind = dec.kind
        self.model = model
        self.choices = list(dec.choices)
        self.choice_by_id = {c.id: c for c in dec.choices}


def _default_factory(d: dict) -> Any:
    from .models import model_from_dict  # noqa: PLC0415 - lazy: models.py is optional here

    return model_from_dict(d)


class CompiledGraph:
    """A DecisionGraph with every model built once and per-root feature keys precomputed."""

    def __init__(self, graph: DecisionGraph, factory: ModelFactory | None = None) -> None:
        build = factory or _default_factory
        self.graph = graph
        self.roots: list[str] = list(graph.roots)
        self._nodes: dict[str, _Node] = {k: _Node(d, build(d.model)) for k, d in graph.decisions.items()}
        self._inputs: dict[str, set[str]] = {}
        self._keys: dict[str, list[str]] = {}
        for r in self.roots:
            self._keys[r] = sorted(self._subtree_inputs(r))
            self._inputs[r] = set(self._keys[r])

    def _subtree_inputs(self, root: str) -> set[str]:
        seen: set[str] = set()
        todo = [root]
        feats: set[str] = set()
        while todo:
            did = todo.pop()
            if did in seen or did not in self._nodes:
                continue
            seen.add(did)
            node = self._nodes[did]
            feats.update(getattr(node.model, "inputs", ()) or ())
            todo.extend(_edges(node.dec))
        return feats

    def triggers(self, root_id: str) -> list[str]:
        """Feature keys whose change should re-evaluate ``root_id``."""
        node = self._nodes.get(root_id)
        if node is None:
            return []
        if node.dec.triggers is not None:
            return list(node.dec.triggers)
        return list(getattr(node.model, "inputs", ()) or ())

    def inputs(self, root_id: str) -> set[str]:
        """Every feature read anywhere in the subtree reachable from ``root_id``."""
        if root_id not in self._inputs and root_id in self._nodes:
            self._keys[root_id] = sorted(self._subtree_inputs(root_id))
            self._inputs[root_id] = set(self._keys[root_id])
        return set(self._inputs.get(root_id, ()))

    def evaluate(self, root_id: str, features_fn: FeaturesFn) -> Outcome:
        """Evaluate one root. Never raises: failures become an abstained Outcome."""
        out = Outcome(root=root_id)
        try:
            keys = self._keys.get(root_id)
            if keys is None:
                self.inputs(root_id)
                keys = self._keys.get(root_id, [])
            x = features_fn(keys)
            self._visit(root_id, 0, [], x, out)
            if not out.actions and not out.reason:
                out.reason = "noop"
        except _Abstain as ab:
            out.abstained, out.reason, out.actions = True, ab.reason, []
        except Exception as err:  # noqa: BLE001 - runs in the HA event loop; never raise
            out.abstained, out.reason, out.actions = True, f"error: {err}", []
        return out

    def _enter(self, did: str, depth: int, path: list[str]) -> _Node:
        if depth > self.graph.max_depth:
            raise _Abstain("max_depth")
        if did in path:
            raise _Abstain("cycle")
        node = self._nodes.get(did)
        if node is None:
            raise _Abstain(f"error: unknown decision {did!r}")
        return node

    def _visit(self, did: str, depth: int, path: list[str], x: dict, out: Outcome) -> None:
        node = self._enter(did, depth, path)
        if node.kind == "regressor":
            self._regress(did, depth, path, x, out)
            return
        probs = node.model.predict_proba(x)
        best: Choice | None = None
        conf = -1.0
        for c in node.choices:  # ties broken by choice order (strict >)
            p = probs.get(c.id, 0.0)
            if p > conf:
                best, conf = c, p
        out.trace.append(Step(did, depth, best.id if best else None, round(conf, 3) if best else None,
                              {k: round(v, 3) for k, v in probs.items()}))
        if best is None:
            raise _Abstain(f"error: decision {did!r} has no choices")
        if conf < node.dec.min_confidence:
            raise _Abstain("low_confidence")
        if best.call is not None:
            path.append(did)
            self._visit(best.call, depth + 1, path, x, out)
            path.pop()
            return
        a = best.action
        if a is None:
            return
        data = dict(a.data)
        if a.data_from:
            path.append(did)
            for key, rid in a.data_from.items():
                data[key] = self._regress(rid, depth + 1, path, x, out)
            path.pop()
        out.actions.append(ResolvedAction(a.service, a.entity_id, data))

    def _regress(self, did: str, depth: int, path: list[str], x: dict, out: Outcome) -> float | int:
        node = self._enter(did, depth, path)
        if node.kind != "regressor":
            raise _Abstain(f"error: {did!r} is not a regressor")
        dec = node.dec
        v = float(node.model.predict(x))
        if not math.isfinite(v):
            raise _Abstain(f"error: regressor {did!r} returned {v}")
        if dec.round_to:
            v = round(v / dec.round_to) * dec.round_to
        if dec.clamp is not None:
            v = min(max(v, dec.clamp[0]), dec.clamp[1])
        val: float | int = v
        if dec.round_to and float(dec.round_to).is_integer():
            val = int(round(v))
        else:
            val = round(v, 6)
        out.trace.append(Step(did, depth, val))
        return val


def compile_graph(graph: DecisionGraph, factory: ModelFactory | None = None) -> CompiledGraph:
    """Build every model once (``factory``: dict -> model; default models.model_from_dict)."""
    return CompiledGraph(graph, factory)


# ------------------------------------------------------------------------------- merge


def merge_graphs(base: DecisionGraph, overlay: DecisionGraph, source: str = "merged") -> DecisionGraph:
    """Overlay decisions replace same-id ones; roots unioned in order; version = max + 1.
    max_depth is the larger of the two. Inputs are not mutated (decisions are deep-copied)."""
    decisions = copy.deepcopy(base.decisions)
    decisions.update(copy.deepcopy(overlay.decisions))
    return DecisionGraph(decisions=decisions, roots=_union(base.roots, overlay.roots),
                         max_depth=max(base.max_depth, overlay.max_depth), version=max(base.version, overlay.version) + 1,
                         source=source)


def _union(*seqs: Iterable[str]) -> list[str]:
    out: list[str] = []
    for seq in seqs:
        for item in seq:
            if item not in out:
                out.append(item)
    return out

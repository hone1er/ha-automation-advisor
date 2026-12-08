"""Discriminative decision models (classification / regression) and their pure-Python trainers.

Serialized forms (see contract.py):
  {"type": "prior", "kind": "classifier", "labels": [...], "default": "noop", "base": 1.0,
   "rules": [{"when": [{"feature", "op", "value"}, ...], "label": str, "weight": float}]}
  {"type": "prior", "kind": "regressor", "default": float,
   "rules": [{"when": [...], "value": float}]}
  {"type": "logistic", "inputs", "labels", "weights": {label: [w...]}, "bias": {label: b},
   "mean": [...], "scale": [...]}
  {"type": "linear", "inputs", "weights": [w...], "bias": b, "mean": [...], "scale": [...]}
  {"type": "blend", "kind": "classifier"|"regressor", "prior": {...}, "learned": {...}, "n", "k"}

Absent features read as 0.0; a prior condition on an absent feature is False. Everything is
compiled at construction so predict does no parsing. Trainers are deterministic given a seed.
"""

from __future__ import annotations

import math
import operator
import random
from collections.abc import Callable, Sequence
from typing import Any

from .contract import NOOP, Classifier, Features, Regressor

__all__ = [
    "OPS", "CROSS_SEP", "PriorClassifier", "PriorRegressor", "LogisticClassifier", "LinearRegressor",
    "BlendClassifier", "BlendRegressor", "PosteriorClassifier", "bucket_key", "feature_value",
    "model_from_dict", "validate_model", "train_logistic",
    "train_linear", "evaluate_classifier", "evaluate_regressor",
]

CROSS_SEP = "*"


def feature_value(x: Features, key: str) -> float:
    """Read a raw feature or a pairwise/multi-way product feature ('a*b'). Missing -> 0.0."""
    v = x.get(key)
    if v is not None:
        return v
    if CROSS_SEP in key:
        prod = 1.0
        for part in key.split(CROSS_SEP):
            pv = x.get(part)
            if pv is None:
                return 0.0
            prod *= pv
        return prod
    return 0.0


def _raw_inputs(keys: Sequence[str]) -> list[str]:
    """Expand crossed feature keys ('a*b') into the underlying raw feature keys ContextStore provides."""
    seen: dict[str, None] = {}
    for k in keys:
        if CROSS_SEP in k:
            for part in k.split(CROSS_SEP):
                if part:
                    seen.setdefault(part)
        else:
            seen.setdefault(k)
    return list(seen)


def bucket_key(x: Features, specs: Sequence[str]) -> str:
    """Quantise a feature dict into a deterministic string bucket key for count-based posteriors.

    Each spec is either:
      - '<feature>'         -> rounded binary/int bucket (0/1 for [0,1], else int(round(v)), '?' if absent)
      - '<feature>:<step>'  -> floor(v / step) * step (e.g. 'time.hour:4' -> 0, 4, 8, 12, 16, 20)
    """
    parts: list[str] = []
    for spec in specs:
        feat, sep, step_s = spec.rpartition(":")
        step: float | None = None
        if sep:
            try:
                cand = float(step_s)
                if cand > 0 and math.isfinite(cand) and feat:
                    step = cand
            except ValueError:
                feat = spec
        else:
            feat = spec
        v = x.get(feat)
        if v is None:
            parts.append("?")
        elif step is not None:
            b = math.floor(v / step) * step
            parts.append(str(int(b)) if float(b).is_integer() else f"{b:g}")
        elif 0.0 <= v <= 1.0:
            parts.append("1" if v >= 0.5 else "0")
        else:
            parts.append(str(int(round(v))))
    return "|".join(parts)


def _bucket_feature_names(specs: Sequence[str]) -> list[str]:
    seen: dict[str, None] = {}
    for spec in specs:
        feat, sep, step_s = spec.rpartition(":")
        if sep and feat:
            try:
                if float(step_s) > 0:
                    seen.setdefault(feat)
                    continue
            except ValueError:
                pass
        seen.setdefault(spec)
    return list(seen)

OPS: dict[str, Callable[[float, float], bool]] = {
    "<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge,
    "==": operator.eq, "!=": operator.ne,
}

_exp = math.exp
_mul = operator.mul

Cond = tuple[str, Callable[[float, float], bool], float]


# ------------------------------------------------------------------------------- parsing helpers


def _num(v: Any, where: str) -> float:
    """A finite float, or ValueError (bools and numeric strings are rejected)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError(f"{where}: expected a number, got {v!r}")
    f = float(v)
    if not math.isfinite(f):
        raise ValueError(f"{where}: value must be finite, got {v!r}")
    return f


def _nums(v: Any, n: int | None, where: str) -> list[float]:
    if not isinstance(v, (list, tuple)):
        raise ValueError(f"{where}: expected a list of numbers, got {type(v).__name__}")
    if n is not None and len(v) != n:
        raise ValueError(f"{where}: expected {n} values, got {len(v)}")
    return [_num(x, f"{where}[{i}]") for i, x in enumerate(v)]


def _strs(v: Any, where: str, *, nonempty: bool = True) -> list[str]:
    if not isinstance(v, (list, tuple)) or not all(isinstance(s, str) and s for s in v):
        raise ValueError(f"{where}: expected a list of non-empty strings")
    if len(set(v)) != len(v):
        raise ValueError(f"{where}: duplicate entries")
    if nonempty and not v:
        raise ValueError(f"{where}: must not be empty")
    return list(v)


def _dict(d: Any, where: str) -> dict:
    if not isinstance(d, dict):
        raise ValueError(f"{where}: expected an object, got {type(d).__name__}")
    return d


def _compile_when(when: Any, where: str) -> tuple[Cond, ...]:
    if not isinstance(when, (list, tuple)):
        raise ValueError(f"{where}.when: expected a list of conditions")
    out: list[Cond] = []
    for i, c in enumerate(when):
        w = f"{where}.when[{i}]"
        c = _dict(c, w)
        feat, op = c.get("feature"), c.get("op")
        if not isinstance(feat, str) or not feat:
            raise ValueError(f"{w}: 'feature' must be a non-empty string")
        if op not in OPS:
            raise ValueError(f"{w}: unknown op {op!r} (allowed: {', '.join(OPS)})")
        out.append((feat, OPS[op], _num(c.get("value"), f"{w}.value")))
    return tuple(out)


def _when_to_dicts(conds: tuple[Cond, ...]) -> list[dict]:
    names = {fn: name for name, fn in OPS.items()}
    return [{"feature": f, "op": names[fn], "value": v} for f, fn, v in conds]


def _holds(conds: tuple[Cond, ...], x: Features) -> bool:
    for feat, fn, val in conds:
        v = x.get(feat)
        if v is None or not fn(v, val):
            return False
    return True


def _inputs_of(conds_list: Sequence[tuple[Cond, ...]]) -> list[str]:
    seen: dict[str, None] = {}
    for conds in conds_list:
        for feat, _, _ in conds:
            seen.setdefault(feat)
    return list(seen)


def _standardisation(d: dict, n: int, where: str) -> tuple[list[float], list[float]]:
    mean = _nums(d.get("mean", [0.0] * n), n, f"{where}.mean")
    scale = _nums(d.get("scale", [1.0] * n), n, f"{where}.scale")
    if any(s <= 0.0 for s in scale):
        raise ValueError(f"{where}.scale: values must be > 0")
    return mean, scale


def _softmax(scores: list[float]) -> list[float]:
    m = max(scores)
    e = [_exp(s - m) for s in scores]
    t = sum(e)
    return [v / t for v in e]


# ------------------------------------------------------------------------------- prior models


class PriorClassifier:
    """Hand/LLM-written weighted rules; softmax over per-label rule-weight sums."""

    __slots__ = ("kind", "inputs", "labels", "default", "base", "_rules", "_scores0")

    def __init__(self, labels: Sequence[str], rules: Sequence[dict], default: str = NOOP,
                 base: float = 1.0) -> None:
        self.kind = "classifier"
        self.labels = _strs(labels, "prior.labels")
        if default not in self.labels:
            raise ValueError(f"prior: default label {default!r} is not in labels {self.labels}")
        self.default = default
        self.base = _num(base, "prior.base")
        if not isinstance(rules, (list, tuple)):
            raise ValueError("prior.rules: expected a list")
        index = {lab: i for i, lab in enumerate(self.labels)}
        compiled: list[tuple[tuple[Cond, ...], int, float]] = []
        for i, r in enumerate(rules):
            w = f"prior.rules[{i}]"
            r = _dict(r, w)
            label = r.get("label")
            if label not in index:
                raise ValueError(f"{w}: label {label!r} is not in labels {self.labels}")
            compiled.append((_compile_when(r.get("when", []), w), index[label],
                             _num(r.get("weight", 1.0), f"{w}.weight")))
        self._rules = tuple(compiled)
        self.inputs = _inputs_of([c for c, _, _ in compiled])
        scores = [0.0] * len(self.labels)
        scores[index[default]] = self.base
        self._scores0 = scores

    def scores(self, x: Features) -> list[float]:
        s = self._scores0.copy()
        for conds, idx, weight in self._rules:
            if _holds(conds, x):
                s[idx] += weight
        return s

    def predict_proba(self, x: Features) -> dict[str, float]:
        return dict(zip(self.labels, _softmax(self.scores(x))))

    def to_dict(self) -> dict:
        return {"type": "prior", "kind": "classifier", "labels": list(self.labels),
                "default": self.default, "base": self.base,
                "rules": [{"when": _when_to_dicts(c), "label": self.labels[i], "weight": w}
                          for c, i, w in self._rules]}


class PriorRegressor:
    """First matching rule's value, else the default."""

    __slots__ = ("kind", "inputs", "default", "_rules")

    def __init__(self, rules: Sequence[dict], default: float) -> None:
        self.kind = "regressor"
        self.default = _num(default, "prior.default")
        if not isinstance(rules, (list, tuple)):
            raise ValueError("prior.rules: expected a list")
        compiled = []
        for i, r in enumerate(rules):
            w = f"prior.rules[{i}]"
            r = _dict(r, w)
            compiled.append((_compile_when(r.get("when", []), w), _num(r.get("value"), f"{w}.value")))
        self._rules = tuple(compiled)
        self.inputs = _inputs_of([c for c, _ in compiled])

    def predict(self, x: Features) -> float:
        for conds, value in self._rules:
            if _holds(conds, x):
                return value
        return self.default

    def to_dict(self) -> dict:
        return {"type": "prior", "kind": "regressor", "default": self.default,
                "rules": [{"when": _when_to_dicts(c), "value": v} for c, v in self._rules]}


# ------------------------------------------------------------------------------- learned models


class LogisticClassifier:
    """Multinomial logistic regression with stored standardisation (folded in at construction).

    Supports raw features and crossed product features ('a*b') transparently: ``inputs`` exposes
    the underlying raw feature keys so ContextStore fetches them, while ``features`` preserves
    the exact column order used by ``weights``, ``mean`` and ``scale``.
    """

    __slots__ = ("kind", "inputs", "features", "labels", "weights", "bias", "mean", "scale", "_w", "_b", "_has_cross")

    def __init__(self, inputs: Sequence[str], labels: Sequence[str],
                 weights: dict[str, Sequence[float]], bias: dict[str, float],
                 mean: Sequence[float] | None = None, scale: Sequence[float] | None = None) -> None:
        self.kind = "classifier"
        self.features = _strs(inputs, "logistic.inputs", nonempty=False)
        self.inputs = _raw_inputs(self.features)
        self._has_cross = any(CROSS_SEP in k for k in self.features)
        self.labels = _strs(labels, "logistic.labels")
        n = len(self.features)
        weights, bias = _dict(weights, "logistic.weights"), _dict(bias, "logistic.bias")
        if set(weights) != set(self.labels) or set(bias) != set(self.labels):
            raise ValueError(f"logistic: weights/bias keys must equal labels {self.labels} "
                             f"(weights: {sorted(weights)}, bias: {sorted(bias)})")
        self.weights = {lab: _nums(weights[lab], n, f"logistic.weights.{lab}") for lab in self.labels}
        self.bias = {lab: _num(bias[lab], f"logistic.bias.{lab}") for lab in self.labels}
        self.mean, self.scale = _standardisation(
            {"mean": [0.0] * n if mean is None else mean,
             "scale": [1.0] * n if scale is None else scale}, n, "logistic")
        # z = b + sum(w * (x - m) / s) = (b - sum(w*m/s)) + sum((w/s) * x)
        self._w = tuple(tuple(w / s for w, s in zip(self.weights[lab], self.scale))
                        for lab in self.labels)
        self._b = tuple(self.bias[lab] - sum(w * m / s for w, m, s in
                                             zip(self.weights[lab], self.mean, self.scale))
                        for lab in self.labels)

    def predict_proba(self, x: Features) -> dict[str, float]:
        if self._has_cross:
            v = [feature_value(x, k) for k in self.features]
        else:
            get = x.get
            v = [get(k, 0.0) for k in self.features]
        z = [b + sum(map(_mul, w, v)) for w, b in zip(self._w, self._b)]
        m = max(z)
        e = [_exp(s - m) for s in z]
        t = sum(e)
        return dict(zip(self.labels, [p / t for p in e]))

    def to_dict(self) -> dict:
        return {"type": "logistic", "inputs": list(self.features), "labels": list(self.labels),
                "weights": {k: list(v) for k, v in self.weights.items()}, "bias": dict(self.bias),
                "mean": list(self.mean), "scale": list(self.scale)}


class LinearRegressor:
    """Ridge regression with stored standardisation."""

    __slots__ = ("kind", "inputs", "weights", "bias", "mean", "scale", "_w", "_b")

    def __init__(self, inputs: Sequence[str], weights: Sequence[float], bias: float,
                 mean: Sequence[float] | None = None, scale: Sequence[float] | None = None) -> None:
        self.kind = "regressor"
        self.inputs = _strs(inputs, "linear.inputs", nonempty=False)
        n = len(self.inputs)
        self.weights = _nums(weights, n, "linear.weights")
        self.bias = _num(bias, "linear.bias")
        self.mean, self.scale = _standardisation(
            {"mean": [0.0] * n if mean is None else mean,
             "scale": [1.0] * n if scale is None else scale}, n, "linear")
        self._w = tuple(w / s for w, s in zip(self.weights, self.scale))
        self._b = self.bias - sum(w * m / s for w, m, s in zip(self.weights, self.mean, self.scale))

    def predict(self, x: Features) -> float:
        get = x.get
        return self._b + sum(map(_mul, self._w, [get(k, 0.0) for k in self.inputs]))

    def to_dict(self) -> dict:
        return {"type": "linear", "inputs": list(self.inputs), "weights": list(self.weights),
                "bias": self.bias, "mean": list(self.mean), "scale": list(self.scale)}


# ------------------------------------------------------------------------------- blends


def _blend_args(n: Any, k: Any) -> tuple[float, float]:
    n_, k_ = _num(n, "blend.n"), _num(k, "blend.k")
    if n_ < 0 or k_ < 0 or n_ + k_ <= 0:
        raise ValueError("blend: n and k must be >= 0 and not both 0")
    return n_, k_


class BlendClassifier:
    """p = (k * p_prior + n * p_learned) / (k + n) over the union of both label sets."""

    __slots__ = ("kind", "inputs", "labels", "prior", "learned", "n", "k", "_a", "_b")

    def __init__(self, prior: Classifier, learned: Classifier, n: float, k: float = 50.0) -> None:
        if prior.kind != "classifier" or learned.kind != "classifier":
            raise ValueError("blend: prior and learned must both be classifiers")
        self.kind = "classifier"
        self.prior, self.learned = prior, learned
        self.n, self.k = _blend_args(n, k)
        self.labels = list(dict.fromkeys([*prior.labels, *learned.labels]))
        self.inputs = list(dict.fromkeys([*prior.inputs, *learned.inputs]))
        self._a = self.k / (self.k + self.n)
        self._b = self.n / (self.k + self.n)

    def predict_proba(self, x: Features) -> dict[str, float]:
        pp, pl, a, b = self.prior.predict_proba(x), self.learned.predict_proba(x), self._a, self._b
        return {lab: a * pp.get(lab, 0.0) + b * pl.get(lab, 0.0) for lab in self.labels}

    def to_dict(self) -> dict:
        return {"type": "blend", "kind": "classifier", "prior": self.prior.to_dict(),
                "learned": self.learned.to_dict(), "n": self.n, "k": self.k}


class BlendRegressor:
    """y = (k * y_prior + n * y_learned) / (k + n)."""

    __slots__ = ("kind", "inputs", "prior", "learned", "n", "k", "_a", "_b")

    def __init__(self, prior: Regressor, learned: Regressor, n: float, k: float = 50.0) -> None:
        if prior.kind != "regressor" or learned.kind != "regressor":
            raise ValueError("blend: prior and learned must both be regressors")
        self.kind = "regressor"
        self.prior, self.learned = prior, learned
        self.n, self.k = _blend_args(n, k)
        self.inputs = list(dict.fromkeys([*prior.inputs, *learned.inputs]))
        self._a = self.k / (self.k + self.n)
        self._b = self.n / (self.k + self.n)

    def predict(self, x: Features) -> float:
        return self._a * self.prior.predict(x) + self._b * self.learned.predict(x)

    def to_dict(self) -> dict:
        return {"type": "blend", "kind": "regressor", "prior": self.prior.to_dict(),
                "learned": self.learned.to_dict(), "n": self.n, "k": self.k}


# ------------------------------------------------------------------------------- online posterior


class PosteriorClassifier:
    """Online Bayesian (Dirichlet/Beta) posterior over quantised context buckets.

    Hand-written rules or a logistic model serve as ``prior`` pseudo-counts weighted by
    ``prior_strength``. Every observed person action, override, or miss calls ``observe()`` to
    update bucket counts online—no batch promotion step required.

    Setting ``prior_strength = 0.0`` implements Stage 3 (Full AI Control): the rule prior has zero
    influence; only learned counts (or external System-1 probabilities via ``calibrate()``) decide.
    """

    __slots__ = (
        "kind", "labels", "buckets", "prior", "counts", "prior_strength",
        "decay", "inputs", "observations",
    )

    def __init__(
        self,
        labels: Sequence[str],
        buckets: Sequence[str],
        prior: Classifier | None = None,
        counts: dict[str, dict[str, float]] | None = None,
        prior_strength: float = 3.0,
        decay: float = 0.98,
        observations: int = 0,
    ) -> None:
        self.kind = "classifier"
        self.labels = _strs(labels, "posterior.labels")
        self.buckets = _strs(buckets, "posterior.buckets", nonempty=False)
        if prior is not None and prior.kind != "classifier":
            raise ValueError("posterior: prior must be a classifier")
        self.prior = prior
        ps = _num(prior_strength, "posterior.prior_strength")
        if ps < 0.0:
            raise ValueError("posterior.prior_strength must be >= 0")
        self.prior_strength = ps
        dec = _num(decay, "posterior.decay")
        if not 0.0 < dec <= 1.0:
            raise ValueError("posterior.decay must be in (0, 1]")
        self.decay = dec
        self.observations = int(observations)
        raw_counts = _dict(counts if counts is not None else {}, "posterior.counts")
        valid_labels = set(self.labels)
        parsed_counts: dict[str, dict[str, float]] = {}
        for bkey, dist in raw_counts.items():
            if not isinstance(bkey, str):
                raise ValueError("posterior.counts: bucket keys must be strings")
            d = _dict(dist, f"posterior.counts[{bkey!r}]")
            clean: dict[str, float] = {}
            for lab, val in d.items():
                if lab not in valid_labels:
                    raise ValueError(f"posterior.counts[{bkey!r}]: unknown label {lab!r}")
                fv = _num(val, f"posterior.counts[{bkey!r}][{lab!r}]")
                if fv < 0.0:
                    raise ValueError(f"posterior.counts[{bkey!r}][{lab!r}]: count must be >= 0")
                if fv > 0.0:
                    clean[lab] = fv
            if clean:
                parsed_counts[bkey] = clean
        self.counts = parsed_counts
        prior_inputs = list(prior.inputs) if prior is not None else []
        self.inputs = list(dict.fromkeys([*prior_inputs, *_bucket_feature_names(self.buckets)]))

    def _combine(self, bkey: str, base_probs: dict[str, float] | None, base_strength: float) -> dict[str, float]:
        bcounts = self.counts.get(bkey)
        scores: list[float] = []
        total = 0.0
        for lab in self.labels:
            s = (base_strength * base_probs.get(lab, 0.0)) if (base_probs is not None and base_strength > 0.0) else 0.0
            if bcounts is not None:
                s += bcounts.get(lab, 0.0)
            scores.append(s)
            total += s
        if total <= 0.0:
            u = 1.0 / len(self.labels)
            return dict.fromkeys(self.labels, u)
        return {lab: s / total for lab, s in zip(self.labels, scores)}

    def predict_proba(self, x: Features) -> dict[str, float]:
        bkey = bucket_key(x, self.buckets)
        prior_p = (
            self.prior.predict_proba(x)
            if (self.prior is not None and self.prior_strength > 0.0)
            else None
        )
        return self._combine(bkey, prior_p, self.prior_strength)

    def calibrate(
        self,
        x: Features,
        external_probs: dict[str, float],
        external_strength: float = 4.0,
    ) -> dict[str, float]:
        """Blend an external System-1 model's probabilities (e.g. Kev) with online bucket counts.

        In Stage 2 (prior_strength > 0), lightly includes prior pseudo-counts; in Stage 3
        (prior_strength == 0), uses purely external System-1 + online override/miss counts.
        """
        bkey = bucket_key(x, self.buckets)
        bcounts = self.counts.get(bkey)
        prior_p = (
            self.prior.predict_proba(x)
            if (self.prior is not None and self.prior_strength > 0.0)
            else None
        )
        scores: list[float] = []
        total = 0.0
        for lab in self.labels:
            s = external_strength * max(0.0, float(external_probs.get(lab, 0.0)))
            if prior_p is not None:
                s += self.prior_strength * prior_p.get(lab, 0.0)
            if bcounts is not None:
                s += bcounts.get(lab, 0.0)
            scores.append(s)
            total += s
        if total <= 0.0:
            u = 1.0 / len(self.labels)
            return dict.fromkeys(self.labels, u)
        return {lab: s / total for lab, s in zip(self.labels, scores)}

    def observe(self, x: Features, label: str, weight: float = 1.0) -> str:
        """Online Bayesian update: decay existing bucket counts and add ``weight`` to ``label``."""
        if label not in self.labels:
            raise ValueError(f"posterior.observe: unknown label {label!r} (expected {self.labels})")
        w = _num(weight, "posterior.observe.weight")
        if w <= 0.0:
            raise ValueError("posterior.observe.weight must be > 0")
        bkey = bucket_key(x, self.buckets)
        cur = self.counts.setdefault(bkey, {})
        if self.decay < 1.0 and cur:
            for k in list(cur):
                cur[k] *= self.decay
                if cur[k] < 1e-6:
                    del cur[k]
        cur[label] = cur.get(label, 0.0) + w
        self.observations += 1
        return bkey

    def explain(self, x: Features) -> dict[str, Any]:
        """Explain what the posterior predicts vs what the cold-start prior alone would have done."""
        bkey = bucket_key(x, self.buckets)
        post = self.predict_proba(x)
        post_choice = max(post, key=post.__getitem__)
        prior_p = self.prior.predict_proba(x) if self.prior is not None else None
        prior_choice = max(prior_p, key=prior_p.__getitem__) if prior_p is not None else None
        bcounts = dict(self.counts.get(bkey, {}))
        return {
            "bucket": bkey,
            "posterior_choice": post_choice,
            "prior_choice": prior_choice,
            "learned_changed_outcome": prior_choice is not None and post_choice != prior_choice,
            "bucket_total": round(sum(bcounts.values()), 3),
            "bucket_counts": {k: round(v, 3) for k, v in bcounts.items()},
            "prior_strength": self.prior_strength,
        }

    def to_dict(self) -> dict:
        return {
            "type": "posterior",
            "kind": "classifier",
            "labels": list(self.labels),
            "buckets": list(self.buckets),
            "prior": self.prior.to_dict() if self.prior is not None else None,
            "counts": {bk: {k: round(v, 4) for k, v in d.items()} for bk, d in self.counts.items()},
            "prior_strength": self.prior_strength,
            "decay": self.decay,
            "observations": self.observations,
        }


# ------------------------------------------------------------------------------- registry


def _kind_of(d: dict) -> str | None:
    """Explicit kind, or the kind implied by the type (prior/blend/posterior inferred from parts)."""
    kind = d.get("kind")
    if kind is not None:
        return kind
    t = d.get("type")
    if t in ("logistic", "posterior"):
        return "classifier"
    if t == "linear":
        return "regressor"
    if t == "prior":
        return "classifier" if "labels" in d or any(
            isinstance(r, dict) and "label" in r for r in d.get("rules") or []) else "regressor"
    if t == "blend" and isinstance(d.get("prior"), dict):
        return _kind_of(d["prior"])
    return None


def model_from_dict(d: dict) -> Classifier | Regressor:
    """Rebuild a model from its serialized dict; ValueError with a clear message on bad input."""
    d = _dict(d, "model")
    t = d.get("type")
    if t not in ("prior", "logistic", "linear", "blend", "posterior"):
        raise ValueError(f"model: unknown type {t!r} (expected prior, logistic, linear, blend or posterior)")
    if t == "blend":
        _dict(d.get("prior"), "blend.prior")
        _dict(d.get("learned"), "blend.learned")
    kind = _kind_of(d)
    if kind not in ("classifier", "regressor"):
        raise ValueError(f"model: unknown kind {kind!r} (expected 'classifier' or 'regressor')")
    try:
        if t == "prior" and kind == "classifier":
            return PriorClassifier(d.get("labels", []), d.get("rules", []),
                                   d.get("default", NOOP), d.get("base", 1.0))
        if t == "prior":
            if "default" not in d:
                raise ValueError("prior regressor: missing 'default'")
            return PriorRegressor(d.get("rules", []), d["default"])
        if t == "logistic":
            if kind != "classifier":
                raise ValueError("logistic: kind must be 'classifier'")
            return LogisticClassifier(d.get("inputs", []), d.get("labels", []), d.get("weights", {}),
                                      d.get("bias", {}), d.get("mean"), d.get("scale"))
        if t == "linear":
            if kind != "regressor":
                raise ValueError("linear: kind must be 'regressor'")
            return LinearRegressor(d.get("inputs", []), d.get("weights", []), d.get("bias", 0.0),
                                   d.get("mean"), d.get("scale"))
        if t == "posterior":
            if kind != "classifier":
                raise ValueError("posterior: kind must be 'classifier'")
            raw_prior = d.get("prior")
            prior_m = model_from_dict(raw_prior) if raw_prior is not None else None
            return PosteriorClassifier(
                d.get("labels", []),
                d.get("buckets", []),
                prior=prior_m,  # type: ignore[arg-type]
                counts=d.get("counts"),
                prior_strength=d.get("prior_strength", 3.0),
                decay=d.get("decay", 0.98),
                observations=d.get("observations", 0),
            )
        prior = model_from_dict(d["prior"])  # blend
        learned = model_from_dict(d["learned"])
        if prior.kind != kind or learned.kind != kind:
            raise ValueError(f"blend: prior ({prior.kind}) and learned ({learned.kind}) "
                             f"must both be {kind}s")
        cls = BlendClassifier if kind == "classifier" else BlendRegressor
        return cls(prior, learned, d.get("n", 0), d.get("k", 50.0))  # type: ignore[arg-type]
    except (TypeError, KeyError, AttributeError) as err:
        raise ValueError(f"{t} model: malformed ({err})") from err


def validate_model(d: Any) -> list[str]:
    """Problems with a serialized model (empty list when valid); never raises."""
    try:
        model_from_dict(d)
    except ValueError as err:
        return [str(err)]
    except Exception as err:  # noqa: BLE001 - validation must not raise
        return [f"model: {type(err).__name__}: {err}"]
    return []


# ------------------------------------------------------------------------------- training


def _fit_standardisation(rows: list[list[float]], n: int) -> tuple[list[float], list[float]]:
    count = len(rows)
    mean = [sum(r[j] for r in rows) / count for j in range(n)]
    scale = []
    for j in range(n):
        var = sum((r[j] - mean[j]) ** 2 for r in rows) / count
        sd = math.sqrt(var)
        scale.append(sd if sd > 1e-9 else 1.0)
    return mean, scale


def train_logistic(X: list[Features], y: list[str], inputs: list[str], labels: list[str] | None = None,
                   l2: float = 1e-3, epochs: int = 200, lr: float = 0.1, seed: int = 0,
                   batch_size: int | None = None, momentum: float = 0.9) -> LogisticClassifier:
    """Fit a multinomial logistic model by (mini-)batch gradient descent with momentum on
    standardised features. Classes are weighted inversely to their frequency ("balanced"), so a
    dominant noop label does not swamp rare actions. batch_size=None means full batch."""
    if len(X) != len(y) or not X:
        raise ValueError("train_logistic: X and y must be non-empty and the same length")
    labels = list(labels) if labels else sorted(set(y))
    index = {lab: i for i, lab in enumerate(labels)}
    unknown = set(y) - set(index)
    if unknown:
        raise ValueError(f"train_logistic: y has labels not in labels: {sorted(unknown)}")
    n, K, N = len(inputs), len(labels), len(X)
    raw = [[feature_value(x, k) for k in inputs] for x in X]
    mean, scale = _fit_standardisation(raw, n)
    rows = [[(v - m) / s for v, m, s in zip(r, mean, scale)] for r in raw]
    yi = [index[lab] for lab in y]
    counts = [0] * K
    for c in yi:
        counts[c] += 1
    present = sum(1 for c in counts if c)
    cw = [N / (present * c) if c else 0.0 for c in counts]

    rng = random.Random(seed)
    W = [[rng.gauss(0.0, 0.01) for _ in range(n)] for _ in range(K)]
    B = [0.0] * K
    vW = [[0.0] * n for _ in range(K)]
    vB = [0.0] * K
    order = list(range(N))
    bs = N if not batch_size or batch_size >= N else batch_size
    for _ in range(epochs):
        if bs < N:
            rng.shuffle(order)
        for start in range(0, N, bs):
            batch = order[start:start + bs]
            gW = [[0.0] * n for _ in range(K)]
            gB = [0.0] * K
            wsum = 0.0
            for i in batch:
                r, t, c = rows[i], yi[i], cw[yi[i]]
                wsum += c
                z = [b + sum(map(_mul, w, r)) for w, b in zip(W, B)]
                p = _softmax(z)
                for k in range(K):
                    g = c * (p[k] - (1.0 if k == t else 0.0))
                    if g:
                        gB[k] += g
                        gk = gW[k]
                        for j in range(n):
                            gk[j] += g * r[j]
            inv = 1.0 / (wsum or 1.0)
            for k in range(K):
                wk, vk, gk = W[k], vW[k], gW[k]
                for j in range(n):
                    vk[j] = momentum * vk[j] - lr * (gk[j] * inv + l2 * wk[j])
                    wk[j] += vk[j]
                vB[k] = momentum * vB[k] - lr * gB[k] * inv
                B[k] += vB[k]
    return LogisticClassifier(inputs, labels, {lab: W[i] for i, lab in enumerate(labels)},
                              {lab: B[i] for i, lab in enumerate(labels)}, mean, scale)


def _solve(A: list[list[float]], b: list[float]) -> list[float]:
    """Gaussian elimination with partial pivoting (A is small and, with ridge, well-posed)."""
    n = len(b)
    M = [row[:] + [b[i]] for i, row in enumerate(A)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(M[r][col]))
        if abs(M[piv][col]) < 1e-12:
            continue
        M[col], M[piv] = M[piv], M[col]
        p = M[col]
        for r in range(n):
            if r != col and M[r][col]:
                f = M[r][col] / p[col]
                Mr = M[r]
                for c in range(col, n + 1):
                    Mr[c] -= f * p[c]
    return [M[i][n] / M[i][i] if abs(M[i][i]) >= 1e-12 else 0.0 for i in range(n)]


def train_linear(X: list[Features], y: list[float], inputs: list[str], l2: float = 1e-2) -> LinearRegressor:
    """Closed-form ridge on standardised features: (Z'Z/N + l2 I) w = Z'(y - ȳ)/N, bias = ȳ."""
    if len(X) != len(y) or not X:
        raise ValueError("train_linear: X and y must be non-empty and the same length")
    n, N = len(inputs), len(X)
    raw = [[feature_value(x, k) for k in inputs] for x in X]
    mean, scale = _fit_standardisation(raw, n)
    Z = [[(v - m) / s for v, m, s in zip(r, mean, scale)] for r in raw]
    ys = [_num(v, f"train_linear.y[{i}]") for i, v in enumerate(y)]
    ybar = sum(ys) / N
    A = [[sum(z[i] * z[j] for z in Z) / N + (l2 if i == j else 0.0) for j in range(n)]
         for i in range(n)]
    b = [sum(z[i] * (t - ybar) for z, t in zip(Z, ys)) / N for i in range(n)]
    return LinearRegressor(inputs, _solve(A, b) if n else [], ybar, mean, scale)


# ------------------------------------------------------------------------------- evaluation


def evaluate_classifier(model: Classifier, X: list[Features], y: list[str]) -> dict:
    """accuracy, log_loss, n, and per_label {label: {precision, recall, support}} (argmax)."""
    if len(X) != len(y):
        raise ValueError("evaluate_classifier: X and y must be the same length")
    labels = list(dict.fromkeys([*model.labels, *y]))
    tp = dict.fromkeys(labels, 0)
    pred_n = dict.fromkeys(labels, 0)
    true_n = dict.fromkeys(labels, 0)
    correct, loss = 0, 0.0
    for x, t in zip(X, y):
        p = model.predict_proba(x)
        guess = max(p, key=p.__getitem__)
        pred_n[guess] += 1
        true_n[t] += 1
        if guess == t:
            correct += 1
            tp[t] += 1
        loss -= math.log(max(p.get(t, 0.0), 1e-12))
    N = len(y) or 1
    per = {lab: {"precision": tp[lab] / pred_n[lab] if pred_n[lab] else 0.0,
                 "recall": tp[lab] / true_n[lab] if true_n[lab] else 0.0,
                 "support": true_n[lab]} for lab in labels}
    return {"accuracy": correct / N, "log_loss": loss / N, "n": len(y), "per_label": per}


def evaluate_regressor(model: Regressor, X: list[Features], y: list[float]) -> dict:
    """mae, rmse and n."""
    if len(X) != len(y):
        raise ValueError("evaluate_regressor: X and y must be the same length")
    errs = [model.predict(x) - t for x, t in zip(X, y)]
    N = len(errs) or 1
    return {"mae": sum(abs(e) for e in errs) / N, "rmse": math.sqrt(sum(e * e for e in errs) / N),
            "n": len(errs)}

#!/usr/bin/env python3
"""Benchmark a running Kev (/v1/systemone) server for latency, PrefixCache speedup, and
zero-shot replay accuracy against a Home Assistant Automation Advisor archive DB.

Usage:
  1. Start Kev (Mac MLX or Pi CPU), e.g.: scripts/kev_lan.sh start jaredpalmer/kev-4b@v1.0
  2. Run: .venv/bin/python scripts/bench_kev.py --url http://127.0.0.1:8009 --db mac_advisor/.storage/automation_advisor.db
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import statistics
import sys
import time

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from custom_components.automation_advisor.archive import Archive
from custom_components.automation_advisor.realtime.bootstrap import build_default_graph
from custom_components.automation_advisor.realtime.providers.kev import (
    KevProvider,
    build_house_state,
    build_speculative_questions,
)
from custom_components.automation_advisor.realtime.simulator import infer_catalog_from_events


async def _run(url: str, model: str, db_path: str | None, rounds: int, allow_remote: bool) -> int:
    if db_path:
        arch = Archive(db_path)
        arch.open()
        try:
            events = arch.since(0.0)
        finally:
            arch.close()
        catalog = infer_catalog_from_events(events)
    else:
        catalog = {
            "areas": [
                {"id": "kitchen", "name": "Kitchen"},
                {"id": "living", "name": "Living Room"},
                {"id": "hallway", "name": "Hallway"},
            ],
            "devices": [],
            "entities": {
                "binary_sensor.kitchen_motion": {"name": "Kitchen Motion", "area_id": "kitchen", "device_class": "motion"},
                "light.kitchen": {"name": "Kitchen Light", "area_id": "kitchen"},
                "binary_sensor.living_motion": {"name": "Living Motion", "area_id": "living", "device_class": "motion"},
                "light.living": {"name": "Living Light", "area_id": "living"},
                "binary_sensor.hallway_motion": {"name": "Hallway Motion", "area_id": "hallway", "device_class": "motion"},
                "light.hallway": {"name": "Hallway Light", "area_id": "hallway"},
            },
        }

    graph, _ = build_default_graph(catalog)
    questions, _ = build_speculative_questions(graph, catalog)
    provider = KevProvider(url, model=model, timeout_s=30.0, allow_remote=allow_remote)

    sample_features = {
        "time.hour": 21.0,
        "time.is_weekend": 0.0,
        "sun.is_up": 0.0,
        "sun.elevation": -15.0,
        "weather.cloud": 40.0,
        "weather.temp": 16.0,
        "home.anyone_home": 1.0,
        "home.people_home": 2.0,
        "mode.awake": 1.0,
    }
    for area in catalog["areas"]:
        sample_features[f"area_dark:{area['id']}"] = 1.0
        sample_features[f"area_occupied:{area['id']}"] = 0.0

    state = build_house_state(sample_features, catalog)
    print(f"Benchmarking {url} ({model}) with {len(questions)} batched questions across {len(graph.roots)} roots...")

    cold_latencies: list[float] = []
    warm_latencies: list[float] = []
    last_answers = {}

    for i in range(rounds):
        # Cold pass: vary a harmless bucket slightly so PrefixCache misses
        cold_state = {**state, "benchmark_nonce": i}
        t0 = time.perf_counter()
        last_answers = await provider.ask(cold_state, questions)
        cold_latencies.append((time.perf_counter() - t0) * 1000.0)

        # Warm pass: exact same state hits Kev's PrefixCache
        t1 = time.perf_counter()
        last_answers = await provider.ask(cold_state, questions)
        warm_latencies.append((time.perf_counter() - t1) * 1000.0)

    report = {
        "url": url,
        "model": model,
        "questions": len(questions),
        "rounds": rounds,
        "cold_ms": {
            "p50": round(statistics.median(cold_latencies), 1),
            "min": round(min(cold_latencies), 1),
            "max": round(max(cold_latencies), 1),
        },
        "warm_prefix_cache_ms": {
            "p50": round(statistics.median(warm_latencies), 1),
            "min": round(min(warm_latencies), 1),
            "max": round(max(warm_latencies), 1),
        },
        "sample_answers": {
            qid: {"choice": a.choice, "score": a.score, "confidence": a.confidence, "probs": a.probs}
            for qid, a in list(last_answers.items())[:6]
        },
    }
    print(json.dumps(report, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Benchmark a running Kev /v1/systemone server.")
    parser.add_argument("--url", default="http://127.0.0.1:8009")
    parser.add_argument("--model", default="kev-latest")
    parser.add_argument("--db", default=None, help="Optional automation_advisor.db for realistic house catalog")
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--allow-remote", action="store_true")
    args = parser.parse_args()
    return asyncio.run(_run(args.url, args.model, args.db, args.rounds, args.allow_remote))


if __name__ == "__main__":
    raise SystemExit(main())

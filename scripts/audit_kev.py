#!/usr/bin/env python3
"""Offline audit of real-time control on recorded history: rules vs learning model vs Kev.

    .venv/bin/python scripts/audit_kev.py --db path/to/automation_advisor.db \
        --catalog path/to/automation_advisor_catalog.json [--kev-url http://127.0.0.1:8009] [--days 7]

* ``--db``: the advisor's archive. It is copied to a temporary file first; the original is never
  opened (opening an archive adds the v2 tables).
* ``--catalog``: the registry catalog from the panel's "Export catalog" (written to
  ``.storage/automation_advisor_catalog.json``). Without it, areas are guessed from entity names.
* ``--kev-url``: a running ``kev.serve`` (/v1/systemone). Without it only rules and the learning
  model are compared. Only local-network addresses are accepted unless ``--allow-remote``.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import sys
import tempfile
import time
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from custom_components.automation_advisor.archive import Archive  # noqa: E402
from custom_components.automation_advisor.realtime.audit import format_report, run_audit  # noqa: E402
from custom_components.automation_advisor.realtime.simulator import (  # noqa: E402
    _approx_sun_table,
    infer_catalog_from_events,
)


async def _http_post(url: str, payload: dict, headers: dict, timeout_s: float) -> dict:
    def call() -> dict:
        req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                     headers={"Content-Type": "application/json", **headers})
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 - user-given LAN URL
            return json.loads(resp.read().decode())

    return await asyncio.to_thread(call)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", required=True)
    ap.add_argument("--catalog")
    ap.add_argument("--kev-url")
    ap.add_argument("--model", default="kev-latest")
    ap.add_argument("--allow-remote", action="store_true")
    ap.add_argument("--days", type=int, default=0, help="only the last N days (0 = all)")
    ap.add_argument("--vacancy-min", type=float, default=10.0)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "archive.db"
        shutil.copyfile(args.db, copy)
        archive = Archive(str(copy))
        archive.open()
        try:
            events = archive.since(0.0)
        finally:
            archive.close()
    if not events:
        print("The archive has no events.", file=sys.stderr)
        return 1
    tz = datetime.now().astimezone().tzinfo or timezone.utc
    if args.days:
        cutoff = events[-1].ts - args.days * 86400
        events = [e for e in events if e.ts >= cutoff]
    if args.catalog:
        catalog = json.loads(Path(args.catalog).read_text(encoding="utf-8"))
    else:
        catalog = infer_catalog_from_events(events)
        print("No --catalog: areas are guessed from entity names; treat the numbers with care.",
              file=sys.stderr)

    provider = None
    if args.kev_url:
        from custom_components.automation_advisor.realtime.providers.kev import KevProvider

        provider = KevProvider(args.kev_url, model=args.model, timeout_s=30.0, http_post=_http_post,
                               allow_remote=args.allow_remote, max_failures=1000)

    t0 = time.time()
    report = run_audit(events, catalog, tz, sun=_approx_sun_table(events, tz), provider=provider,
                       vacancy_off_min=args.vacancy_min,
                       progress=lambda msg: print(msg, file=sys.stderr))
    report["seconds"] = round(time.time() - t0, 1)
    print(json.dumps(report, indent=1) if args.json else format_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

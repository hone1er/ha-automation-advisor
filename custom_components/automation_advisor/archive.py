"""Compact event log (SQLite) kept by Automation Advisor.

Why not just read the recorder? The recorder's history API drops the *context* of a state change,
and the context is the only way to tell "you pressed the wall switch" from "an automation did it".
The recorder also keeps only ~10 days by default. So the integration logs the few domains it
cares about itself, with the cause already worked out, and backfills once from the recorder.

All methods are blocking; call them from an executor.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .analysis import Event
from .realtime.contract import DecisionOutcome

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    ts REAL NOT NULL,
    entity_id TEXT NOT NULL,
    old TEXT,
    new TEXT NOT NULL,
    cause TEXT NOT NULL,
    cause_ref TEXT
);
CREATE INDEX IF NOT EXISTS events_ts ON events (ts);
CREATE INDEX IF NOT EXISTS events_entity_ts ON events (entity_id, ts);
CREATE UNIQUE INDEX IF NOT EXISTS events_uniq ON events (entity_id, ts, new);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
-- v2: decision-relevant attributes (brightness, colour temperature, position, setpoint, fan
-- speed, weather...), only on significant change, as a JSON object of the changed keys.
CREATE TABLE IF NOT EXISTS attr_events (
    ts REAL NOT NULL,
    entity_id TEXT NOT NULL,
    attrs TEXT NOT NULL,
    cause TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS attr_events_ts ON attr_events (ts);
-- v2: what real-time control did and how people reacted (see contract.DecisionOutcome).
CREATE TABLE IF NOT EXISTS decision_outcomes (
    ts REAL NOT NULL,
    root TEXT,
    target TEXT NOT NULL,
    outcome TEXT NOT NULL,
    action TEXT,
    person_state TEXT,
    choice TEXT,
    prior_choice TEXT,
    shadow INTEGER NOT NULL DEFAULT 0,
    weight REAL NOT NULL DEFAULT 1.0,
    source TEXT NOT NULL DEFAULT 'engine',
    features TEXT,
    metadata TEXT
);
CREATE INDEX IF NOT EXISTS decision_outcomes_ts ON decision_outcomes (ts);
CREATE INDEX IF NOT EXISTS decision_outcomes_target ON decision_outcomes (target, ts);
-- What Gemini decided for a device, from which inputs, and how people reacted (realtime/brain.py).
-- kind 'person' rows are changes people made themselves.
CREATE TABLE IF NOT EXISTS live_decisions (
    uid TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    area_id TEXT NOT NULL,
    target TEXT NOT NULL,
    kind TEXT NOT NULL,
    event TEXT NOT NULL,
    body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS live_decisions_area_ts ON live_decisions (area_id, ts);
"""

AttrEvent = tuple[float, str, dict[str, Any], str]  # (ts, entity_id, changed attributes, cause)


class Archive:
    def __init__(self, path: str) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None

    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("Archive is not open")
        return self._conn

    def open(self) -> None:
        with self._lock:
            if self._path != ":memory:":
                Path(self._path).parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self._path, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.executescript(SCHEMA)
            row = conn.execute("PRAGMA user_version;").fetchone()
            version = int(row[0]) if row else 0
            if version < SCHEMA_VERSION:
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")
            conn.commit()
            self._conn = conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def add(self, events: Iterable[Event]) -> int:
        rows = [(e.ts, e.entity_id, e.old, e.new, e.cause, e.cause_ref) for e in events]
        if not rows:
            return 0
        with self._lock:
            conn = self._require_conn()
            cur = conn.executemany(
                "INSERT OR IGNORE INTO events VALUES (?, ?, ?, ?, ?, ?)", rows,
            )
            conn.commit()
            return cur.rowcount

    def since(self, ts: float) -> list[Event]:
        with self._lock:
            conn = self._require_conn()
            cur = conn.execute(
                "SELECT ts, entity_id, old, new, cause, cause_ref FROM events "
                "WHERE ts >= ? ORDER BY ts",
                (ts,),
            )
            return [Event(*row) for row in cur.fetchall()]

    def since_for_entities(self, ts: float, entity_ids: Iterable[str]) -> list[Event]:
        ids = sorted({eid for eid in entity_ids if eid})
        with self._lock:
            conn = self._require_conn()
            if not ids:
                return []
            placeholders = ",".join("?" for _ in ids)
            cur = conn.execute(
                f"SELECT ts, entity_id, old, new, cause, cause_ref FROM events "
                f"WHERE ts >= ? AND entity_id IN ({placeholders}) ORDER BY ts",
                (ts, *ids),
            )
            return [Event(*row) for row in cur.fetchall()]

    def purge(self, before: float) -> int:
        """Delete everything older than ``before``; returns the number of events deleted."""
        with self._lock:
            conn = self._require_conn()
            cur = conn.execute("DELETE FROM events WHERE ts < ?", (before,))
            n = cur.rowcount
            conn.execute("DELETE FROM attr_events WHERE ts < ?", (before,))
            conn.execute("DELETE FROM decision_outcomes WHERE ts < ?", (before,))
            conn.execute("DELETE FROM live_decisions WHERE ts < ?", (before,))
            conn.commit()
            return n

    # -- v2: attributes ------------------------------------------------------------------------

    def add_attrs(self, rows: Iterable[AttrEvent]) -> int:
        data = [(ts, eid, json.dumps(attrs, separators=(",", ":"), sort_keys=True), cause)
                for ts, eid, attrs, cause in rows]
        if not data:
            return 0
        with self._lock:
            conn = self._require_conn()
            conn.executemany("INSERT INTO attr_events VALUES (?, ?, ?, ?)", data)
            conn.commit()
            return len(data)

    def attrs_since(self, ts: float, entity_ids: Iterable[str] | None = None) -> list[AttrEvent]:
        query = "SELECT ts, entity_id, attrs, cause FROM attr_events WHERE ts >= ?"
        args: list[Any] = [ts]
        if entity_ids is not None:
            ids = list(entity_ids)
            if not ids:
                return []
            query += f" AND entity_id IN ({','.join('?' * len(ids))})"
            args += ids
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(query + " ORDER BY ts", args).fetchall()
        out: list[AttrEvent] = []
        for t, eid, raw, cause in rows:
            try:
                attrs = json.loads(raw)
            except ValueError:
                continue
            if isinstance(attrs, dict):
                out.append((t, eid, attrs, cause))
        return out

    # -- v2: decision outcomes -------------------------------------------------------------------

    def add_outcomes(self, outcomes: Iterable[DecisionOutcome]) -> int:
        data = [(o.ts, o.root, o.target, o.outcome, o.action, o.person_state, o.choice, o.prior_choice,
                 int(o.shadow), o.weight, o.source, json.dumps(o.features, separators=(",", ":")),
                 json.dumps(o.metadata, separators=(",", ":"), default=str))
                for o in outcomes]
        if not data:
            return 0
        with self._lock:
            conn = self._require_conn()
            conn.executemany(
                "INSERT INTO decision_outcomes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", data)
            conn.commit()
            return len(data)

    def outcomes_since(self, ts: float, target: str | None = None,
                       outcomes: Iterable[str] | None = None) -> list[DecisionOutcome]:
        query = ("SELECT ts, root, target, outcome, action, person_state, choice, prior_choice, shadow, "
                 "weight, source, features, metadata FROM decision_outcomes WHERE ts >= ?")
        args: list[Any] = [ts]
        if target is not None:
            query += " AND target = ?"
            args.append(target)
        if outcomes is not None:
            kinds = list(outcomes)
            query += f" AND outcome IN ({','.join('?' * len(kinds))})"
            args += kinds
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(query + " ORDER BY ts", args).fetchall()
        out = []
        for (t, root, tgt, kind, action, person, choice, prior, shadow, weight, source, feats,
             meta) in rows:
            out.append(DecisionOutcome(
                ts=t, root=root, target=tgt, outcome=kind, action=action, person_state=person,
                features=_loads(feats), choice=choice, shadow=bool(shadow), weight=weight,
                source=source, prior_choice=prior, metadata=_loads(meta)))
        return out

    # -- live decisions (Gemini) -----------------------------------------------------------------

    def put_live_decisions(self, rows: Iterable[dict[str, Any]]) -> int:
        """Insert rows, or replace them once more is known (how people reacted)."""
        data = [(r["uid"], r["ts"], r["area_id"], r["target"], r["kind"], r["event"],
                 json.dumps({k: v for k, v in r.items() if k not in _LIVE_COLUMNS},
                            separators=(",", ":"), default=str)) for r in rows]
        if not data:
            return 0
        with self._lock:
            conn = self._require_conn()
            conn.executemany("INSERT OR REPLACE INTO live_decisions VALUES (?, ?, ?, ?, ?, ?, ?)", data)
            conn.commit()
            return len(data)

    def live_decisions(self, ts: float, area_id: str | None = None, limit: int = 2000
                       ) -> list[dict[str, Any]]:
        """The newest ``limit`` rows since ``ts``, oldest first."""
        query = f"SELECT {', '.join(_LIVE_COLUMNS)}, body FROM live_decisions WHERE ts >= ?"
        args: list[Any] = [ts]
        if area_id is not None:
            query += " AND area_id = ?"
            args.append(area_id)
        with self._lock:
            conn = self._require_conn()
            rows = conn.execute(query + " ORDER BY ts DESC LIMIT ?", (*args, limit)).fetchall()
        return [{**_loads(row[-1]), **dict(zip(_LIVE_COLUMNS, row, strict=False))} for row in reversed(rows)]

    def stats(self) -> dict:
        with self._lock:
            conn = self._require_conn()
            n, first, last = conn.execute(
                "SELECT COUNT(*), MIN(ts), MAX(ts) FROM events"
            ).fetchone()
            attrs = conn.execute("SELECT COUNT(*) FROM attr_events").fetchone()[0]
            outcomes = conn.execute("SELECT COUNT(*) FROM decision_outcomes").fetchone()[0]
            return {"events": n, "first": first, "last": last, "attr_events": attrs,
                    "outcomes": outcomes}

    def get_meta(self, key: str) -> str | None:
        with self._lock:
            conn = self._require_conn()
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            conn = self._require_conn()
            conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))
            conn.commit()


_LIVE_COLUMNS = ("uid", "ts", "area_id", "target", "kind", "event")


def _loads(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}

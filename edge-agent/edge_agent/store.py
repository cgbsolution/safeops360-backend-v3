"""Local SQLite store-and-forward queue.

Tables: `events` (event metadata, never evicted), `evidence` (spooled, already-blurred files;
evictable oldest-first when the queue exceeds `queueMaxMb`), `command_results`, `dead` (items the
server permanently rejected, kept for inspection) and `acked` (recently acknowledged keys, so
evidence of an already-acknowledged event is released).

Delivery guarantee: an event row is deleted only after the server answered `accepted` or
`duplicate` for its idempotency key, so every event is delivered at least once and - because the
server de-duplicates by that key - recorded exactly once.

Evidence of an event waits (`ready = 0`) until its event is acknowledged: the server checks that
the event exists before it stores evidence.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

log = logging.getLogger(__name__)

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  idem TEXT UNIQUE NOT NULL,
  rule_code TEXT NOT NULL,
  body TEXT NOT NULL,
  bytes INTEGER NOT NULL,
  created REAL NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  next_at REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS evidence (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  idem TEXT,
  command_id TEXT,
  rule_code TEXT,
  kind TEXT NOT NULL,
  mime TEXT NOT NULL,
  meta TEXT NOT NULL,
  path TEXT NOT NULL,
  bytes INTEGER NOT NULL,
  created REAL NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  next_at REAL NOT NULL DEFAULT 0,
  ready INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS evidence_idem ON evidence(idem);
CREATE TABLE IF NOT EXISTS command_results (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  command_id TEXT UNIQUE NOT NULL,
  body TEXT NOT NULL,
  evidence_row INTEGER,
  created REAL NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  next_at REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS acked (idem TEXT PRIMARY KEY, status TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS dead (
  id INTEGER PRIMARY KEY AUTOINCREMENT, what TEXT NOT NULL, ref TEXT, reason TEXT, body TEXT, at REAL NOT NULL
);
"""


@dataclass
class EventRow:
    id: int
    idem: str
    rule_code: str
    body: dict
    attempts: int


@dataclass
class EvidenceRow:
    id: int
    idem: str | None
    command_id: str | None
    rule_code: str | None
    kind: str
    mime: str
    meta: dict
    path: str
    bytes: int
    attempts: int


def _in(values: Iterable[str]) -> tuple[str, list[str]]:
    vals = sorted(values)
    return ",".join("?" * len(vals)), vals


class Store:
    def __init__(self, path: str | os.PathLike, clock=time.time):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None, timeout=30)
        self._db.executescript(SCHEMA)
        self._lock = threading.RLock()
        self._clock = clock
        self.evicted_evidence = 0

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _w(self, sql: str, args: Iterable[Any] = ()) -> tuple[int, int]:
        """Write -> (rowcount, lastrowid), read while holding the connection lock."""
        with self._lock:
            cur = self._db.execute(sql, tuple(args))
            return cur.rowcount, int(cur.lastrowid or 0)

    def _q(self, sql: str, args: Iterable[Any] = ()) -> list[tuple]:
        """Read -> rows fetched while holding the connection lock."""
        with self._lock:
            return self._db.execute(sql, tuple(args)).fetchall()

    # ---------------------------------------------------------------- events -------------
    def add_event(self, event: dict) -> bool:
        body = json.dumps(event, separators=(",", ":"), sort_keys=True)
        n, _ = self._w("INSERT OR IGNORE INTO events(idem, rule_code, body, bytes, created) VALUES (?,?,?,?,?)",
                       (event["idempotencyKey"], event["ruleCode"], body, len(body), self._clock()))
        return n == 1

    def next_events(self, limit: int, allowed_rules: frozenset[str] | None = None) -> list[EventRow]:
        sql = "SELECT id, idem, rule_code, body, attempts FROM events WHERE next_at <= ?"
        args: list[Any] = [self._clock()]
        if allowed_rules is not None:
            if not allowed_rules:
                return []
            q, vals = _in(allowed_rules)
            sql += f" AND rule_code IN ({q})"
            args += vals
        rows = self._q(sql + " ORDER BY id LIMIT ?", (*args, limit))
        return [EventRow(r[0], r[1], r[2], json.loads(r[3]), r[4]) for r in rows]

    def ack_event(self, idem: str, status: str) -> None:
        """accepted | duplicate: delete the event, release its evidence (one transaction)."""
        with self._lock:
            self._db.execute("BEGIN")
            try:
                self._db.execute("DELETE FROM events WHERE idem = ?", (idem,))
                self._db.execute("UPDATE evidence SET ready = 1 WHERE idem = ?", (idem,))
                self._db.execute("INSERT OR REPLACE INTO acked(idem, status, at) VALUES (?,?,?)",
                                 (idem, status, self._clock()))
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def reject_event(self, idem: str, reason: str) -> None:
        """Permanently rejected by the server: dead-letter the event (kept), drop its evidence."""
        with self._lock:
            row = self._db.execute("SELECT body FROM events WHERE idem = ?", (idem,)).fetchone()
            self._db.execute("INSERT INTO dead(what, ref, reason, body, at) VALUES ('event',?,?,?,?)",
                             (idem, reason, row[0] if row else None, self._clock()))
            self._db.execute("DELETE FROM events WHERE idem = ?", (idem,))
            for (rid,) in self._db.execute("SELECT id FROM evidence WHERE idem = ?", (idem,)).fetchall():
                self._drop_evidence_locked(rid)

    def defer_events(self, ids: list[int], delay: float) -> None:
        if not ids:
            return
        q = ",".join("?" * len(ids))
        self._w(f"UPDATE events SET attempts = attempts + 1, next_at = ? WHERE id IN ({q})",
                (self._clock() + delay, *ids))

    def is_acked(self, idem: str) -> bool:
        return bool(self._q("SELECT 1 FROM acked WHERE idem = ?", (idem,)))

    # ---------------------------------------------------------------- evidence -----------
    def add_evidence(self, *, idem: str | None, command_id: str | None, rule_code: str | None, kind: str,
                     mime: str, meta: dict, path: str, nbytes: int) -> int:
        with self._lock:
            ready = 1 if command_id else (1 if (idem and self.is_acked(idem)) else 0)
            _, rid = self._w("INSERT INTO evidence(idem, command_id, rule_code, kind, mime, meta, path, bytes, "
                             "created, ready) VALUES (?,?,?,?,?,?,?,?,?,?)",
                             (idem, command_id, rule_code, kind, mime, json.dumps(meta), path, nbytes,
                              self._clock(), ready))
            return rid

    def next_evidence(self, allowed_rules: frozenset[str] | None = None) -> EvidenceRow | None:
        sql = ("SELECT id, idem, command_id, rule_code, kind, mime, meta, path, bytes, attempts FROM evidence "
               "WHERE ready = 1 AND next_at <= ?")
        args: list[Any] = [self._clock()]
        if allowed_rules is not None:
            if not allowed_rules:
                return None
            q, vals = _in(allowed_rules)
            sql += f" AND rule_code IN ({q})"
            args += vals
        rows = self._q(sql + " ORDER BY id LIMIT 1", args)
        if not rows:
            return None
        r = rows[0]
        return EvidenceRow(r[0], r[1], r[2], r[3], r[4], r[5], json.loads(r[6]), r[7], r[8], r[9])

    def done_evidence(self, row_id: int, evidence_id: str | None) -> None:
        with self._lock:
            self._drop_evidence_locked(row_id)
            self._db.execute("UPDATE command_results SET evidence_row = NULL, "
                             "body = json_set(body, '$.evidenceId', ?) WHERE evidence_row = ?", (evidence_id, row_id))

    def drop_evidence(self, row_id: int, reason: str) -> None:
        with self._lock:
            r = self._db.execute("SELECT idem, command_id, kind FROM evidence WHERE id = ?", (row_id,)).fetchone()
            if r:
                self._db.execute("INSERT INTO dead(what, ref, reason, at) VALUES ('evidence',?,?,?)",
                                 (f"{r[0] or r[1]}:{r[2]}", reason, self._clock()))
            self._drop_evidence_locked(row_id)
            self._fail_command_locked(row_id, f"evidence not stored: {reason}")

    def defer_evidence(self, row_id: int, delay: float) -> None:
        self._w("UPDATE evidence SET attempts = attempts + 1, next_at = ? WHERE id = ?", (self._clock() + delay, row_id))

    def _drop_evidence_locked(self, row_id: int) -> None:
        r = self._db.execute("SELECT path FROM evidence WHERE id = ?", (row_id,)).fetchone()
        self._db.execute("DELETE FROM evidence WHERE id = ?", (row_id,))
        if r:
            try:
                os.unlink(r[0])
            except OSError:
                pass

    def _fail_command_locked(self, evidence_row: int, error: str) -> None:
        self._db.execute("UPDATE command_results SET evidence_row = NULL, body = json_set(body, '$.status', "
                         "'FAILED', '$.error', ?, '$.evidenceId', NULL) WHERE evidence_row = ?", (error, evidence_row))

    # ---------------------------------------------------------------- command results ----
    def add_command_result(self, command_id: str, body: dict, evidence_row: int | None = None) -> None:
        self._w("INSERT OR REPLACE INTO command_results(command_id, body, evidence_row, created) VALUES (?,?,?,?)",
                (command_id, json.dumps(body), evidence_row, self._clock()))

    def next_command_results(self, limit: int = 20) -> list[tuple[int, str, dict]]:
        rows = self._q("SELECT id, command_id, body FROM command_results WHERE evidence_row IS NULL "
                       "AND next_at <= ? ORDER BY id LIMIT ?", (self._clock(), limit))
        return [(r[0], r[1], json.loads(r[2])) for r in rows]

    def done_command_result(self, row_id: int) -> None:
        self._w("DELETE FROM command_results WHERE id = ?", (row_id,))

    def defer_command_result(self, row_id: int, delay: float) -> None:
        self._w("UPDATE command_results SET attempts = attempts + 1, next_at = ? WHERE id = ?",
                (self._clock() + delay, row_id))

    # ---------------------------------------------------------------- size cap ------------
    def total_bytes(self) -> int:
        e = self._q("SELECT COALESCE(SUM(bytes),0) FROM events")[0][0]
        v = self._q("SELECT COALESCE(SUM(bytes),0) FROM evidence")[0][0]
        return int(e) + int(v)

    def enforce_cap(self, max_bytes: int) -> int:
        """Evict the OLDEST EVIDENCE until under the cap. Event metadata is never evicted; if
        events alone exceed the cap they are all kept (the overflow is visible in queueDepth)."""
        evicted = 0
        with self._lock:
            while self.total_bytes() > max_bytes:
                r = self._db.execute("SELECT id, idem, command_id, kind FROM evidence ORDER BY id LIMIT 1").fetchone()
                if r is None:
                    break
                self._db.execute("INSERT INTO dead(what, ref, reason, at) VALUES ('evidence',?,?,?)",
                                 (f"{r[1] or r[2]}:{r[3]}", "EVICTED_QUEUE_CAP", self._clock()))
                self._drop_evidence_locked(r[0])
                self._fail_command_locked(r[0], "evicted from the gateway queue")
                evicted += 1
        self.evicted_evidence += evicted
        if evicted:
            log.warning("queue over cap: evicted %d oldest evidence item(s); event metadata kept", evicted)
        return evicted

    def prune_acked(self, older_than_sec: float = 7 * 86400) -> None:
        self._w("DELETE FROM acked WHERE at < ?", (self._clock() - older_than_sec,))

    def depth(self) -> dict[str, int]:
        ev = self._q("SELECT COUNT(*) FROM events")[0][0]
        evi = self._q("SELECT COUNT(*) FROM evidence")[0][0]
        return {"events": int(ev), "evidence": int(evi), "bytes": self.total_bytes()}

    def dead_count(self) -> int:
        return int(self._q("SELECT COUNT(*) FROM dead")[0][0])

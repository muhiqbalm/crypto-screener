"""Studio scan rows in lab.db (table created on demand, additive and idempotent). Stdlib only."""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any, Optional

from src.lab import queue as q
from src.lab.db import dumps, loads, utcnow

JOB_KIND = "studio_scan"
MAX_ACTIVE_PER_USER = 1
MAX_ACTIVE_TOTAL = 2
LIST_LIMIT = 20
ACTIVE = ("queued", "running")
TERMINAL = ("done", "error", "cancelled")

SCHEMA = """
-- Studio strategi scans (quick multi-symbol signal scans; analysis only).
CREATE TABLE IF NOT EXISTS studio_scans (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id        TEXT    NOT NULL,
    status         TEXT    NOT NULL DEFAULT 'queued', -- queued|running|done|error|cancelled
    timeframe      TEXT    NOT NULL,
    universe       TEXT    NOT NULL,                  -- bmtm29 | top50 | top100 | top200
    bars           INTEGER NOT NULL,
    strategy_json  TEXT    NOT NULL,                  -- normalised StrategySpec
    job_id         INTEGER,                           -- lab_jobs.id (kind studio_scan)
    progress_done  INTEGER NOT NULL DEFAULT 0,
    progress_total INTEGER NOT NULL DEFAULT 0,
    results_json   TEXT,
    errors_json    TEXT,
    error          TEXT,
    created_at     TEXT    NOT NULL,
    started_at     TEXT,
    finished_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_studio_scans_user ON studio_scans (user_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_studio_scans_status ON studio_scans (status);
"""
# Additive column migrations for studio_scans created by an earlier version: (column, type).
_COLUMN_MIGRATIONS: list[tuple[str, str]] = []

_lock = threading.Lock()


class CapError(Exception):
    """Too many queued/running scans; the message is user-facing Indonesian."""


def ensure_schema(conn: sqlite3.Connection) -> None:
    have = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='studio_scans'"
                        ).fetchone()[0]
    with _lock:
        if not have:
            if conn.in_transaction:
                conn.commit()
            conn.executescript(SCHEMA)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(studio_scans)")}
        for col, typ in _COLUMN_MIGRATIONS:
            if col not in cols:
                conn.execute(f"ALTER TABLE studio_scans ADD COLUMN {col} {typ}")
        conn.commit()


def to_unix(iso: Optional[str]) -> Optional[int]:
    if not iso:
        return None
    try:
        return int(datetime.strptime(iso, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc).timestamp())
    except ValueError:
        try:
            return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())
        except ValueError:
            return None


def reconcile(conn: sqlite3.Connection) -> None:
    """A scan whose job ended without the child closing the scan (killed, timeout, crash)
    takes the job's final status, so caps and polling never hang on a dead scan."""
    rows = conn.execute(
        "SELECT s.id, j.status AS jstatus, j.error AS jerror FROM studio_scans s "
        "JOIN lab_jobs j ON j.id = s.job_id WHERE s.status IN ('queued','running') "
        "AND j.status IN ('done','error','cancelled')").fetchall()
    for r in rows:
        status = {"done": "done", "cancelled": "cancelled"}.get(r["jstatus"], "error")
        err = None
        if status == "error":
            err = "Scan berhenti di tengah jalan (batas waktu atau proses mati). Coba jalankan lagi."
            if r["jerror"] and "timeout" in r["jerror"]:
                err = "Scan melewati batas waktu. Coba universe yang lebih kecil."
        conn.execute("UPDATE studio_scans SET status=?, error=COALESCE(error, ?), "
                     "finished_at=COALESCE(finished_at, ?) WHERE id=? AND status IN ('queued','running')",
                     (status, err, utcnow(), r["id"]))
    if rows:
        conn.commit()


def create_scan(conn: sqlite3.Connection, user_id: str, timeframe: str, universe: str, bars: int,
                strategy: dict) -> tuple[int, int]:
    """Insert the scan and queue its job, enforcing the caps atomically. Raises CapError."""
    ensure_schema(conn)
    reconcile(conn)
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        mine = conn.execute("SELECT COUNT(*) FROM studio_scans WHERE user_id=? AND status IN ('queued','running')",
                            (user_id,)).fetchone()[0]
        if mine >= MAX_ACTIVE_PER_USER:
            raise CapError("Scan kamu sebelumnya masih berjalan. Tunggu selesai atau batalkan dulu.")
        total = conn.execute("SELECT COUNT(*) FROM studio_scans WHERE status IN ('queued','running')").fetchone()[0]
        if total >= MAX_ACTIVE_TOTAL:
            raise CapError("Sedang ada 2 scan yang berjalan. Coba lagi beberapa menit lagi.")
        scan_id = int(conn.execute(
            "INSERT INTO studio_scans (user_id, status, timeframe, universe, bars, strategy_json, created_at) "
            "VALUES (?, 'queued', ?, ?, ?, ?, ?)",
            (user_id, timeframe, universe, int(bars), dumps(strategy), utcnow())).lastrowid)
        job_id = q.enqueue(conn, JOB_KIND, scan_id, {"scan_id": scan_id})
        conn.execute("UPDATE studio_scans SET job_id=? WHERE id=?", (job_id, scan_id))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return scan_id, job_id


def get_row(conn: sqlite3.Connection, scan_id: int) -> Optional[sqlite3.Row]:
    ensure_schema(conn)
    reconcile(conn)
    return conn.execute("SELECT * FROM studio_scans WHERE id=?", (scan_id,)).fetchone()


def list_rows(conn: sqlite3.Connection, user_id: str, limit: int = LIST_LIMIT) -> list[sqlite3.Row]:
    ensure_schema(conn)
    reconcile(conn)
    return conn.execute("SELECT * FROM studio_scans WHERE user_id=? ORDER BY id DESC LIMIT ?",
                        (user_id, limit)).fetchall()


def cancel(conn: sqlite3.Connection, scan_id: int) -> str:
    """Queued/running -> cancelled at once (the job is cancelled or flagged for the worker)."""
    row = conn.execute("SELECT status, job_id FROM studio_scans WHERE id=?", (scan_id,)).fetchone()
    if row is None or row["status"] in TERMINAL:
        return row["status"] if row else "missing"
    conn.execute("UPDATE studio_scans SET status='cancelled', finished_at=? WHERE id=? "
                 "AND status IN ('queued','running')", (utcnow(), scan_id))
    conn.commit()
    if row["job_id"] is not None:
        q.request_cancel(conn, int(row["job_id"]))
    return "cancelled"


def _sort_key(r: dict):
    has = 0 if r.get("signal_now") else 1
    since = r.get("bars_since_last_signal")
    return (has, since if since is not None else 10**9, -(r.get("quote_volume_24h") or 0.0))


def _progress(row: sqlite3.Row) -> dict[str, Any]:
    """done/total plus an honest ETA (seconds, from the pace so far; null until one symbol is done)."""
    done, total = int(row["progress_done"] or 0), int(row["progress_total"] or 0)
    eta = None
    started = to_unix(row["started_at"])
    if row["status"] == "running" and started and 0 < done < total:
        elapsed = max(0.0, datetime.now(timezone.utc).timestamp() - started)
        eta = int(round(elapsed / done * (total - done)))
    return {"done": done, "total": total, "eta_s": eta}


def public(row: sqlite3.Row, with_results: bool = True) -> dict[str, Any]:
    d: dict[str, Any] = {
        "scan_id": row["id"], "status": row["status"], "created_at": to_unix(row["created_at"]),
        "finished_at": to_unix(row["finished_at"]), "timeframe": row["timeframe"], "universe": row["universe"],
        "bars": row["bars"], "progress": _progress(row),
        "error": row["error"],
    }
    if with_results:
        d["results"] = sorted(loads(row["results_json"], []) or [], key=_sort_key)
        d["errors"] = loads(row["errors_json"], []) or []
        d["strategy"] = loads(row["strategy_json"], {})
    return d


# ── job side (worker child) ──────────────────────────────────────────────

def is_active(conn: sqlite3.Connection, scan_id: int) -> bool:
    row = conn.execute("SELECT status FROM studio_scans WHERE id=?", (scan_id,)).fetchone()
    return bool(row and row["status"] in ACTIVE)


def mark_running(conn: sqlite3.Connection, scan_id: int, total: int) -> bool:
    cur = conn.execute("UPDATE studio_scans SET status='running', started_at=?, progress_total=?, progress_done=0 "
                       "WHERE id=? AND status IN ('queued','running')", (utcnow(), int(total), scan_id))
    conn.commit()
    return cur.rowcount > 0


def write_progress(conn: sqlite3.Connection, scan_id: int, done: int, results: list, errors: list) -> bool:
    cur = conn.execute("UPDATE studio_scans SET progress_done=?, results_json=?, errors_json=? "
                       "WHERE id=? AND status='running'", (int(done), dumps(results), dumps(errors), scan_id))
    conn.commit()
    return cur.rowcount > 0


def finish(conn: sqlite3.Connection, scan_id: int, status: str, error: Optional[str] = None) -> None:
    assert status in TERMINAL
    conn.execute("UPDATE studio_scans SET status=?, error=?, finished_at=? WHERE id=? AND status IN ('queued','running')",
                 (status, error, utcnow(), scan_id))
    conn.commit()

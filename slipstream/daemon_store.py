"""Durable, privacy-conscious state for the local daemon.

The transfer engines own resumability through their manifests.  This store is
only a small job journal: it lets the daemon reconstruct its UI and reconcile
an interrupted process with those manifests after a restart.  Callers must
pass already-sanitized URLs, request payloads, and errors.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any


SCHEMA_VERSION = 1


def default_daemon_db_path() -> Path:
    """Return the configurable per-user daemon database path."""
    explicit = os.environ.get("SLIPSTREAM_DAEMON_DB", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    state_dir = Path(
        os.environ.get("SLIPSTREAM_STATE_DIR", "~/.slipstream")
    ).expanduser()
    return state_dir / "daemon-jobs.sqlite3"


class DaemonJobStore:
    """SQLite-backed job journal using one short-lived connection per call."""

    def __init__(self, path: Path):
        self.path = path.expanduser()
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    def _initialize(self) -> None:
        parent_existed = self.path.parent.exists()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not parent_existed:
            try:
                self.path.parent.chmod(0o700)
            except OSError:
                pass
        flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(self.path, flags, 0o600)
        except FileExistsError:
            if self.path.is_symlink() or not self.path.is_file():
                raise RuntimeError("daemon database path must be a regular file")
        else:
            os.close(descriptor)
        try:
            self.path.chmod(0o600)
        except OSError:
            pass
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    operation TEXT NOT NULL,
                    url TEXT NOT NULL,
                    output TEXT NOT NULL,
                    status TEXT NOT NULL,
                    started_at REAL NOT NULL,
                    request_json TEXT NOT NULL,
                    finished_at REAL,
                    return_code INTEGER,
                    error TEXT,
                    expires_at REAL,
                    recoverable INTEGER NOT NULL DEFAULT 1,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS jobs_updated_at_idx
                    ON jobs(updated_at DESC);
                """
            )
            connection.execute(
                "INSERT OR REPLACE INTO metadata(key, value) VALUES('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )

    def upsert(self, record: dict[str, Any]) -> None:
        """Insert or replace one sanitized job record."""
        request_json = json.dumps(
            record.get("request") or {}, separators=(",", ":"), sort_keys=True
        )
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO jobs(
                    id, operation, url, output, status, started_at,
                    request_json, finished_at, return_code, error, expires_at,
                    recoverable, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    operation=excluded.operation,
                    url=excluded.url,
                    output=excluded.output,
                    status=excluded.status,
                    started_at=excluded.started_at,
                    request_json=excluded.request_json,
                    finished_at=excluded.finished_at,
                    return_code=excluded.return_code,
                    error=excluded.error,
                    expires_at=excluded.expires_at,
                    recoverable=excluded.recoverable,
                    updated_at=excluded.updated_at
                """,
                (
                    record["id"],
                    record["operation"],
                    record["url"],
                    record["output"],
                    record["status"],
                    float(record["started_at"]),
                    request_json,
                    record.get("finished_at"),
                    record.get("return_code"),
                    record.get("error"),
                    record.get("expires_at"),
                    1 if record.get("recoverable", True) else 0,
                    float(record.get("updated_at") or time.time()),
                ),
            )

    def load(self, *, limit: int) -> list[dict[str, Any]]:
        """Load all active rows plus bounded history, oldest first."""
        if limit <= 0:
            return []
        with self._connect() as connection:
            active_rows = connection.execute(
                """
                SELECT * FROM jobs
                WHERE status IN ('running', 'pausing', 'cancelling', 'reserved')
                ORDER BY updated_at DESC
                """
            ).fetchall()
            history_limit = max(0, limit - len(active_rows))
            history_rows = connection.execute(
                """
                SELECT * FROM jobs
                WHERE status NOT IN ('running', 'pausing', 'cancelling', 'reserved')
                ORDER BY updated_at DESC LIMIT ?
                """,
                (history_limit,),
            ).fetchall()
            rows = sorted(
                [*active_rows, *history_rows], key=lambda row: row["updated_at"]
            )
        records: list[dict[str, Any]] = []
        for row in rows:
            try:
                request = json.loads(row["request_json"])
            except (json.JSONDecodeError, TypeError):
                request = {}
            if not isinstance(request, dict):
                request = {}
            records.append(
                {
                    "id": row["id"],
                    "operation": row["operation"],
                    "url": row["url"],
                    "output": row["output"],
                    "status": row["status"],
                    "started_at": row["started_at"],
                    "request": request,
                    "finished_at": row["finished_at"],
                    "return_code": row["return_code"],
                    "error": row["error"],
                    "expires_at": row["expires_at"],
                    "recoverable": bool(row["recoverable"]),
                }
            )
        return records

    def delete(self, job_ids: list[str]) -> None:
        if not job_ids:
            return
        placeholders = ",".join("?" for _ in job_ids)
        with self._connect() as connection:
            connection.execute(
                f"DELETE FROM jobs WHERE id IN ({placeholders})",  # noqa: S608
                job_ids,
            )

    def prune(
        self, *, max_jobs: int, max_age_seconds: float, now: float | None = None
    ) -> list[str]:
        """Delete expired history and cap retained rows.

        Running transfers are never removed. Reservations have a separate short
        expiry in the daemon and become terminal before this method is called.
        """
        current = time.time() if now is None else now
        cutoff = current - max(0.0, max_age_seconds)
        active = ("running", "pausing", "cancelling", "reserved")
        with self._connect() as connection:
            aged = connection.execute(
                """
                SELECT id FROM jobs
                WHERE updated_at < ? AND status NOT IN (?, ?, ?, ?)
                """,
                (cutoff, *active),
            ).fetchall()
            delete_ids = [str(row["id"]) for row in aged]
            if delete_ids:
                placeholders = ",".join("?" for _ in delete_ids)
                connection.execute(
                    f"DELETE FROM jobs WHERE id IN ({placeholders})",  # noqa: S608
                    delete_ids,
                )

            total = int(connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0])
            overflow = max(0, total - max(1, max_jobs))
            if overflow:
                rows = connection.execute(
                    """
                    SELECT id FROM jobs
                    WHERE status NOT IN (?, ?, ?, ?)
                    ORDER BY updated_at ASC LIMIT ?
                    """,
                    (*active, overflow),
                ).fetchall()
                extra = [str(row["id"]) for row in rows]
                if extra:
                    placeholders = ",".join("?" for _ in extra)
                    connection.execute(
                        f"DELETE FROM jobs WHERE id IN ({placeholders})",  # noqa: S608
                        extra,
                    )
                    delete_ids.extend(extra)
        return delete_ids

"""SQLite storage for translation jobs."""

from __future__ import annotations

import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    cache_key TEXT NOT NULL,
    source TEXT NOT NULL,
    target TEXT NOT NULL,
    domain TEXT NOT NULL,
    mode TEXT NOT NULL,
    text TEXT NOT NULL,
    status TEXT NOT NULL,
    request_id INTEGER,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL,
    translation TEXT,
    error_code INTEGER,
    error_message TEXT,
    created_at REAL NOT NULL,
    submitted_at REAL,
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS jobs_cache ON jobs (cache_key, status);
CREATE INDEX IF NOT EXISTS jobs_due ON jobs (status, next_attempt_at);
"""

# queued: waiting to be sent. submitted: sent, waiting for eTranslation's callback.
# done and failed are final.
FINAL = frozenset({"done", "failed"})


@dataclass(frozen=True)
class Job:
    id: str
    cache_key: str
    source: str
    target: str
    domain: str
    mode: str
    text: str
    status: str
    request_id: int | None
    attempts: int
    next_attempt_at: float
    translation: str | None
    error_code: int | None
    error_message: str | None
    created_at: float
    submitted_at: float | None
    finished_at: float | None

    @property
    def final(self) -> bool:
        return self.status in FINAL


class Store:
    def __init__(self, path: str | Path):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript(SCHEMA)

    def close(self) -> None:
        self._db.close()

    def _one(self, sql: str, args: tuple = ()) -> Job | None:
        with self._lock:
            row = self._db.execute(sql, args).fetchone()
        return Job(**dict(row)) if row else None

    def _many(self, sql: str, args: tuple = ()) -> list[Job]:
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
        return [Job(**dict(r)) for r in rows]

    def _run(self, sql: str, args: tuple = ()) -> int:
        with self._lock:
            return self._db.execute(sql, args).rowcount

    def get(self, job_id: str) -> Job | None:
        return self._one("SELECT * FROM jobs WHERE id = ?", (job_id,))

    def find_reusable(self, cache_key: str) -> Job | None:
        """The newest job for the same text and languages that has not failed."""
        return self._one(
            "SELECT * FROM jobs WHERE cache_key = ? AND status != 'failed' "
            "ORDER BY created_at DESC LIMIT 1",
            (cache_key,),
        )

    def create(self, *, cache_key: str, source: str, target: str, domain: str,
               mode: str, text: str, now: float | None = None) -> Job:
        now = time.time() if now is None else now
        job_id = uuid.uuid4().hex
        self._run(
            "INSERT INTO jobs (id, cache_key, source, target, domain, mode, text, status, "
            "next_attempt_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)",
            (job_id, cache_key, source, target, domain, mode, text, now, now),
        )
        return self.get(job_id)  # type: ignore[return-value]

    def due(self, now: float, limit: int) -> list[Job]:
        return self._many(
            "SELECT * FROM jobs WHERE status = 'queued' AND next_attempt_at <= ? "
            "ORDER BY created_at LIMIT ?",
            (now, limit),
        )

    def count(self, status: str) -> int:
        with self._lock:
            return self._db.execute(
                "SELECT COUNT(*) FROM jobs WHERE status = ?", (status,)).fetchone()[0]

    def expired(self, submitted_before: float) -> list[Job]:
        return self._many(
            "SELECT * FROM jobs WHERE status = 'submitted' AND submitted_at < ?",
            (submitted_before,),
        )

    def mark_sending(self, job_id: str, now: float) -> bool:
        """Mark a queued job as sent, before the request goes out.

        The callback can arrive before askTranslate's response is read, so the
        job must already be waiting for it.
        """
        return self._run(
            "UPDATE jobs SET status = 'submitted', attempts = attempts + 1, "
            "submitted_at = ?, request_id = NULL WHERE id = ? AND status = 'queued'",
            (now, job_id),
        ) == 1

    def set_request_id(self, job_id: str, request_id: int) -> None:
        self._run("UPDATE jobs SET request_id = ? WHERE id = ? AND request_id IS NULL",
                  (request_id, job_id))

    def refund_attempt(self, job_id: str) -> None:
        self._run("UPDATE jobs SET attempts = MAX(attempts - 1, 0) WHERE id = ?", (job_id,))

    def requeue(self, job_id: str, retry_at: float, code: int | None, message: str) -> bool:
        return self._run(
            "UPDATE jobs SET status = 'queued', next_attempt_at = ?, request_id = NULL, "
            "error_code = ?, error_message = ? WHERE id = ? AND status = 'submitted'",
            (retry_at, code, message, job_id),
        ) == 1

    def fail(self, job_id: str, code: int | None, message: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        return self._run(
            "UPDATE jobs SET status = 'failed', error_code = ?, error_message = ?, "
            "finished_at = ? WHERE id = ? AND status NOT IN ('done', 'failed')",
            (code, message, now, job_id),
        ) == 1

    def complete(self, job_id: str, translation: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        return self._run(
            "UPDATE jobs SET status = 'done', translation = ?, error_code = NULL, "
            "error_message = NULL, finished_at = ? WHERE id = ? AND status NOT IN ('done', 'failed')",
            (translation, now, job_id),
        ) == 1

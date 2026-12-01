"""Upload records and upload defaults in a local SQLite database (data/clipmaster.sqlite3)."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE youtube_uploads (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    clip_id TEXT NOT NULL,
    job_name TEXT NOT NULL,
    clip_index INTEGER NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    tags TEXT NOT NULL,
    category_id TEXT NOT NULL,
    privacy TEXT NOT NULL CHECK (privacy IN ('private', 'unlisted', 'public')),
    made_for_kids INTEGER NOT NULL,
    notify_subscribers INTEGER NOT NULL,
    custom INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL CHECK (status IN ('approval', 'queued', 'uploading', 'uploaded', 'failed', 'cancelled')),
    approval TEXT,
    approved_at INTEGER,
    bytes_sent INTEGER NOT NULL DEFAULT 0,
    bytes_total INTEGER NOT NULL DEFAULT 0,
    session_url TEXT,
    file_stamp TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    video_id TEXT,
    video_url TEXT,
    actual_privacy TEXT,
    channel_id TEXT,
    channel_title TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    uploaded_at INTEGER,
    UNIQUE (job_id, clip_id)
);
CREATE INDEX youtube_uploads_due ON youtube_uploads (status, next_attempt_at);
CREATE TABLE youtube_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""
BOOLEANS = ("made_for_kids", "notify_subscribers", "custom")


class UploadStore:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():  # holds upload session addresses, so only this user may read it
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))
        self._lock = threading.RLock()
        with self._connect() as db:
            if db.execute("PRAGMA user_version").fetchone()[0] < 1:
                db.executescript(f"BEGIN; {SCHEMA} PRAGMA user_version = 1; COMMIT;")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            db = sqlite3.connect(self.path, timeout=10)
            db.row_factory = sqlite3.Row
            try:
                with db:  # commits, or rolls back on error
                    yield db
            finally:
                db.close()

    @staticmethod
    def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        result = dict(row)
        result["tags"] = json.loads(result["tags"])
        for key in BOOLEANS:
            result[key] = bool(result[key])
        return result

    def get(self, upload_id: str) -> dict[str, Any] | None:
        with self._connect() as db:
            return self._row(db.execute("SELECT * FROM youtube_uploads WHERE id = ?", (upload_id,)).fetchone())

    def for_clip(self, job_id: str, clip_id: str) -> dict[str, Any] | None:
        with self._connect() as db:
            return self._row(db.execute("SELECT * FROM youtube_uploads WHERE job_id = ? AND clip_id = ?",
                                        (job_id, clip_id)).fetchone())

    def list(self, statuses: tuple[str, ...] | None = None, job_id: str | None = None) -> list[dict[str, Any]]:
        where, values = [], []
        if statuses:
            where.append(f"status IN ({','.join('?' * len(statuses))})")
            values += statuses
        if job_id:
            where.append("job_id = ?")
            values.append(job_id)
        sql = "SELECT * FROM youtube_uploads" + (f" WHERE {' AND '.join(where)}" if where else "")
        with self._connect() as db:
            return [self._row(r) for r in db.execute(sql + " ORDER BY created_at DESC, clip_index", values)]

    def next_due(self, now: int) -> dict[str, Any] | None:
        with self._connect() as db:
            return self._row(db.execute(
                "SELECT * FROM youtube_uploads WHERE status = 'queued' AND next_attempt_at <= ? "
                "ORDER BY next_attempt_at, created_at, clip_index LIMIT 1", (now,)).fetchone())

    def last_scheduled(self) -> int | None:
        with self._connect() as db:
            return db.execute("SELECT MAX(next_attempt_at) FROM youtube_uploads "
                              "WHERE status IN ('queued', 'approval')").fetchone()[0]

    def insert(self, values: dict[str, Any]) -> dict[str, Any]:
        now = int(time.time())
        row = {"id": uuid.uuid4().hex, "created_at": now, "updated_at": now, **values}
        row["tags"] = json.dumps(row["tags"])
        with self._connect() as db:
            db.execute(f"INSERT INTO youtube_uploads ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
                       list(row.values()))
        return self.get(row["id"])

    def update(self, upload_id: str, only_if: tuple[str, ...] | None = None, **values: Any) -> dict[str, Any] | None:
        """Change a row, optionally only while it is in one of the given states. Returns None if it wasn't."""
        values["updated_at"] = int(time.time())
        if "tags" in values:
            values["tags"] = json.dumps(values["tags"])
        sql = f"UPDATE youtube_uploads SET {', '.join(f'{k} = ?' for k in values)} WHERE id = ?"
        arguments = [*values.values(), upload_id]
        if only_if:
            sql += f" AND status IN ({','.join('?' * len(only_if))})"
            arguments += only_if
        with self._connect() as db:
            changed = db.execute(sql, arguments).rowcount
        return self.get(upload_id) if changed else None

    def delete(self, upload_id: str) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM youtube_uploads WHERE id = ?", (upload_id,))

    def settings(self) -> dict[str, Any]:
        with self._connect() as db:
            return {r["key"]: json.loads(r["value"]) for r in db.execute("SELECT key, value FROM youtube_settings")}

    def save_settings(self, values: dict[str, Any]) -> None:
        with self._connect() as db:
            db.executemany("INSERT INTO youtube_settings (key, value) VALUES (?, ?) "
                           "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                           [(k, json.dumps(v)) for k, v in values.items()])

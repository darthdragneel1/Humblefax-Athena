"""SQLite-backed state store for idempotent fax forwarding and polling cursors."""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any


class ForwardedFaxStore:
    """Thread-safe SQLite store tracking forwarded faxes and application state."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = Path(db_path)
        if str(self._db_path) != ":memory:":
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            if str(self._db_path) != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS forwarded_faxes (
                    incoming_fax_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    sent_fax_id TEXT,
                    from_number TEXT,
                    to_number TEXT,
                    target_number TEXT NOT NULL,
                    num_pages INTEGER,
                    incoming_status TEXT,
                    received_at INTEGER,
                    error TEXT,
                    attempts INTEGER NOT NULL DEFAULT 1,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS app_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                )
                """
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def try_claim(
        self,
        incoming_fax_id: str,
        *,
        target_number: int,
        from_number: str | None = None,
        to_number: str | None = None,
        num_pages: int | None = None,
        incoming_status: str | None = None,
        received_at: int | None = None,
        force: bool = False,
        max_attempts: int = 5,
        stale_processing_seconds: int = 600,
    ) -> bool:
        """Atomically claim an incoming fax ID for forwarding.

        Returns True if this caller should proceed with forwarding, or False if it
        is already forwarded, skipped, actively processing, or exhausted retries.
        """
        fax_id = str(incoming_fax_id)
        now = int(time.time())
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT status, attempts, updated_at FROM forwarded_faxes WHERE incoming_fax_id = ?",
                (fax_id,),
            ).fetchone()

            if row is None:
                self._conn.execute(
                    """
                    INSERT INTO forwarded_faxes (
                        incoming_fax_id, status, sent_fax_id, from_number, to_number,
                        target_number, num_pages, incoming_status, received_at,
                        error, attempts, created_at, updated_at
                    ) VALUES (?, 'processing', NULL, ?, ?, ?, ?, ?, ?, NULL, 1, ?, ?)
                    """,
                    (
                        fax_id,
                        from_number,
                        to_number,
                        str(target_number),
                        num_pages,
                        incoming_status,
                        received_at,
                        now,
                        now,
                    ),
                )
                return True

            status = row["status"]
            attempts = int(row["attempts"])
            updated_at = int(row["updated_at"])

            if not force:
                if status in ("forwarded", "skipped"):
                    return False
                if status == "processing" and (now - updated_at) < stale_processing_seconds:
                    return False
                if status == "failed" and attempts >= max_attempts:
                    return False

            self._conn.execute(
                """
                UPDATE forwarded_faxes
                SET status = 'processing',
                    from_number = COALESCE(?, from_number),
                    to_number = COALESCE(?, to_number),
                    target_number = ?,
                    num_pages = COALESCE(?, num_pages),
                    incoming_status = COALESCE(?, incoming_status),
                    received_at = COALESCE(?, received_at),
                    error = NULL,
                    attempts = attempts + 1,
                    updated_at = ?
                WHERE incoming_fax_id = ?
                """,
                (
                    from_number,
                    to_number,
                    str(target_number),
                    num_pages,
                    incoming_status,
                    received_at,
                    now,
                    fax_id,
                ),
            )
            return True

    def mark_forwarded(self, incoming_fax_id: str, sent_fax_id: str) -> None:
        now = int(time.time())
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE forwarded_faxes
                SET status = 'forwarded', sent_fax_id = ?, error = NULL, updated_at = ?
                WHERE incoming_fax_id = ?
                """,
                (str(sent_fax_id), now, str(incoming_fax_id)),
            )

    def mark_skipped(self, incoming_fax_id: str, reason: str) -> None:
        now = int(time.time())
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE forwarded_faxes
                SET status = 'skipped', error = ?, updated_at = ?
                WHERE incoming_fax_id = ?
                """,
                (reason, now, str(incoming_fax_id)),
            )

    def mark_failed(self, incoming_fax_id: str, error: str) -> None:
        now = int(time.time())
        with self._lock, self._conn:
            self._conn.execute(
                """
                UPDATE forwarded_faxes
                SET status = 'failed', error = ?, updated_at = ?
                WHERE incoming_fax_id = ?
                """,
                (error, now, str(incoming_fax_id)),
            )

    def get_record(self, incoming_fax_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM forwarded_faxes WHERE incoming_fax_id = ?",
                (str(incoming_fax_id),),
            ).fetchone()
            return dict(row) if row is not None else None

    def list_recent(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM forwarded_faxes
                ORDER BY updated_at DESC, created_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(row) for row in rows]

    def get_state(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM app_state WHERE key = ?",
                (key,),
            ).fetchone()
            return str(row["value"]) if row is not None else None

    def set_state(self, key: str, value: str) -> None:
        now = int(time.time())
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO app_state (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, str(value), now),
            )

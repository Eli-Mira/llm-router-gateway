"""SQLite ledger via stdlib sqlite3.

One connection guarded by a lock; async callers go through
``asyncio.to_thread`` so the event loop never blocks on disk.
Ponytail: no SQLAlchemy / aiosqlite — two tables, plain SQL, done.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path


@dataclass(frozen=True)
class ApiKeyRecord:
    id: str
    key_hash: str
    daily_token_limit: int
    allowed_models: tuple[str, ...]


@dataclass(frozen=True)
class UsageRecord:
    id: str
    key_id: str
    provider: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    latency_ms: int
    fallback_used: bool
    status_code: int
    created_at: str


_SCHEMA = """
CREATE TABLE IF NOT EXISTS api_keys (
    id TEXT PRIMARY KEY,
    key_hash TEXT UNIQUE NOT NULL,
    daily_token_limit INTEGER NOT NULL,
    allowed_models TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS usage_logs (
    id TEXT PRIMARY KEY,
    key_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    fallback_used BOOLEAN NOT NULL DEFAULT 0,
    status_code INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_usage_key_day ON usage_logs(key_id, created_at);
"""

# allowed_models is stored as a JSON array in a TEXT column (the contract's
# TEXT[] shape, portably). Empty list == any model allowed.


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


class Ledger:
    def __init__(self, db_path: str = "gateway.db") -> None:
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.executescript(_SCHEMA)
            # WAL + NORMAL: a ledger write must not fsync-stall the request
            # path (matters most on slow filesystems, e.g. WSL2 /mnt/d).
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.commit()

    # -- sync internals (called via to_thread from async code) -------------
    def _create_key_sync(
        self, key_hash: str, daily_token_limit: int, allowed_models: tuple[str, ...]
    ) -> str:
        key_id = str(uuid.uuid4())
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO api_keys(id, key_hash, daily_token_limit, allowed_models)"
                " VALUES (?, ?, ?, ?)",
                (key_id, key_hash, daily_token_limit, json.dumps(list(allowed_models))),
            )
        return key_id

    def _get_by_hash_sync(self, key_hash: str) -> ApiKeyRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, key_hash, daily_token_limit, allowed_models"
                " FROM api_keys WHERE key_hash = ?",
                (key_hash,),
            ).fetchone()
        if row is None:
            return None
        return ApiKeyRecord(
            id=row["id"],
            key_hash=row["key_hash"],
            daily_token_limit=row["daily_token_limit"],
            allowed_models=tuple(json.loads(row["allowed_models"])),
        )

    def _record_sync(
        self,
        key_id: str,
        provider: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        latency_ms: int,
        fallback_used: bool,
        status_code: int,
    ) -> str:
        log_id = str(uuid.uuid4())
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO usage_logs(id, key_id, provider, model, prompt_tokens,"
                " completion_tokens, latency_ms, fallback_used, status_code, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    log_id,
                    key_id,
                    provider,
                    model,
                    prompt_tokens,
                    completion_tokens,
                    latency_ms,
                    1 if fallback_used else 0,
                    status_code,
                    _now_iso(),
                ),
            )
        return log_id

    def _daily_usage_sync(self, key_id: str) -> int:
        day = datetime.now(UTC).date().isoformat()
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(SUM(prompt_tokens + completion_tokens), 0) AS total"
                " FROM usage_logs WHERE key_id = ? AND date(created_at) = ?",
                (key_id, day),
            ).fetchone()
        return int(row["total"])

    def _logs_sync(self, key_id: str | None = None) -> list[UsageRecord]:
        with self._lock:
            if key_id is None:
                rows = self._conn.execute(
                    "SELECT * FROM usage_logs ORDER BY created_at, rowid"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM usage_logs WHERE key_id = ? ORDER BY created_at, rowid",
                    (key_id,),
                ).fetchall()
        return [
            UsageRecord(
                id=r["id"],
                key_id=r["key_id"],
                provider=r["provider"],
                model=r["model"],
                prompt_tokens=r["prompt_tokens"],
                completion_tokens=r["completion_tokens"],
                latency_ms=r["latency_ms"],
                fallback_used=bool(r["fallback_used"]),
                status_code=r["status_code"],
                created_at=r["created_at"],
            )
            for r in rows
        ]

    # -- async API ----------------------------------------------------------
    async def create_key(
        self,
        key_hash: str,
        daily_token_limit: int = 100_000,
        allowed_models: tuple[str, ...] = (),
    ) -> str:
        return await asyncio.to_thread(
            self._create_key_sync, key_hash, daily_token_limit, allowed_models
        )

    async def get_by_hash(self, key_hash: str) -> ApiKeyRecord | None:
        return await asyncio.to_thread(self._get_by_hash_sync, key_hash)

    async def record_usage(
        self,
        *,
        key_id: str,
        provider: str,
        model: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        latency_ms: int = 0,
        fallback_used: bool = False,
        status_code: int = 200,
    ) -> str:
        return await asyncio.to_thread(
            self._record_sync,
            key_id,
            provider,
            model,
            prompt_tokens,
            completion_tokens,
            latency_ms,
            fallback_used,
            status_code,
        )

    async def daily_usage(self, key_id: str) -> int:
        return await asyncio.to_thread(self._daily_usage_sync, key_id)

    async def list_logs(self, key_id: str | None = None) -> list[UsageRecord]:
        return await asyncio.to_thread(self._logs_sync, key_id)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

"""Async SQLite connection manager with WAL, secure_delete, and atomic transactions."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite

SCHEMA_PATH = Path(__file__).with_name("schema.sql")


class Database:
    """Manages an async SQLite connection with explicit atomic transactions and WAL checkpoints."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._conn: aiosqlite.Connection | None = None
        self.write_lock = asyncio.Lock()
        self._tx_depth = 0
        self._tx_owner_task: asyncio.Task[object] | None = None
        self._savepoint_seq = 0

    @property
    def db_path(self) -> Path:
        return self._db_path

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database not initialized. Call await db.connect() first.")
        return self._conn

    @property
    def in_transaction(self) -> bool:
        return self._tx_depth > 0

    async def connect(self, *, initialize_schema: bool = True) -> None:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None puts sqlite3 in explicit-transaction mode so BEGIN IMMEDIATE,
        # COMMIT, ROLLBACK, and SAVEPOINT behave deterministically without hidden auto-commits.
        conn = await aiosqlite.connect(self._db_path, isolation_level=None)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode = WAL;")
        await conn.execute("PRAGMA synchronous = NORMAL;")
        await conn.execute("PRAGMA foreign_keys = ON;")
        await conn.execute("PRAGMA secure_delete = ON;")
        await conn.execute("PRAGMA busy_timeout = 5000;")
        if initialize_schema:
            schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
            await conn.executescript(schema_sql)
        self._conn = conn

    @asynccontextmanager
    async def transaction(self) -> AsyncGenerator[aiosqlite.Connection, None]:
        """Execute a serialized atomic transaction; rolls back on ANY BaseException/cancellation.

        Supports nested re-entry via SQLite SAVEPOINTs so repository helpers can run both
        standalone and composed inside larger multi-step transactions without deadlocking.
        """
        current_task = asyncio.current_task()
        if self._tx_depth > 0 and self._tx_owner_task is current_task:
            self._savepoint_seq += 1
            sp_name = f"sp_{self._savepoint_seq}"
            await self.conn.execute(f"SAVEPOINT {sp_name}")
            self._tx_depth += 1
            try:
                yield self.conn
            except BaseException:
                await self.conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                await self.conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                raise
            else:
                await self.conn.execute(f"RELEASE SAVEPOINT {sp_name}")
            finally:
                self._tx_depth -= 1
            return

        async with self.write_lock:
            await self.conn.execute("BEGIN IMMEDIATE")
            self._tx_owner_task = current_task
            self._tx_depth = 1
            try:
                yield self.conn
            except BaseException:
                with contextlib.suppress(Exception):
                    await self.conn.execute("ROLLBACK")
                raise
            else:
                await self.conn.execute("COMMIT")
            finally:
                self._tx_depth = 0
                self._tx_owner_task = None

    async def wal_checkpoint(self, mode: str = "PASSIVE") -> tuple[bool, str | None]:
        """Attempt a best-effort SQLite WAL checkpoint after commit (RET1).

        Returns (succeeded, warning_message). Never claims forensic erasure of external
        backups, filesystem snapshots, or residual physical media bytes.
        """
        allowed = {"PASSIVE", "FULL", "RESTART", "TRUNCATE"}
        resolved = mode.upper()
        if resolved not in allowed:
            return False, f"Unsupported WAL checkpoint mode: {mode}"
        try:
            async with self.write_lock:
                cursor = await self.conn.execute(f"PRAGMA wal_checkpoint({resolved});")
                row = await cursor.fetchone()
            if row is None:
                return False, "WAL checkpoint returned no status row."
            busy = int(row[0])
            log_frames = int(row[1])
            checkpointed = int(row[2])
            if busy != 0 or (log_frames > 0 and checkpointed < log_frames):
                return (
                    False,
                    f"WAL checkpoint incomplete (busy={busy}, "
                    f"checkpointed={checkpointed}/{log_frames}); "
                    "active database rows are scrubbed logically.",
                )
            return True, None
        except Exception as exc:
            return False, f"WAL checkpoint warning: {exc}"

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

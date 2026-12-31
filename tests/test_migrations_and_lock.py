"""Tests for versioned migrations (v1->v2), idempotent retry, fail-closed startup, and lock."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import aiosqlite
import pytest

from agento.api.app import AppContainer
from agento.config import Settings
from agento.domain.errors import MigrationError, ProcessLockError
from agento.domain.models import AuditEventType
from agento.storage.db import Database
from agento.storage.lock import DataDirectoryLock
from agento.storage.migrations import (
    DEFAULT_MIGRATIONS,
    MigrationStep,
    get_applied_versions,
    run_migrations,
)
from agento.storage.repository import Repository


async def test_legacy_milestone1_db_upgrades_to_v2_preserving_audit_chain(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_m1.db"
    # Create an authentic Milestone 1 database (no schema_migrations, no runs.trigger, old CHECK)
    conn = await aiosqlite.connect(db_path)
    await conn.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            taint_level TEXT NOT NULL CHECK (taint_level IN ('CLOUD_OK', 'LOCAL_ONLY')),
            default_budget_microusd INTEGER NOT NULL DEFAULT 50000,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE runs (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL REFERENCES sessions(id),
            user_prompt TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN (
                'RUNNING', 'WAITING_APPROVAL', 'COMPLETED',
                'FAILED', 'CANCELLED', 'BUDGET_EXCEEDED'
            )),
            active_tier TEXT NOT NULL,
            step_count INTEGER NOT NULL DEFAULT 0,
            max_steps INTEGER NOT NULL DEFAULT 12,
            budget_microusd INTEGER NOT NULL,
            spent_microusd INTEGER NOT NULL DEFAULT 0,
            messages_json TEXT NOT NULL DEFAULT '[]',
            allow_tier2 INTEGER NOT NULL DEFAULT 0 CHECK (allow_tier2 IN (0, 1)),
            final_response TEXT,
            error_message TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE audit_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL REFERENCES runs(id),
            session_id TEXT NOT NULL REFERENCES sessions(id),
            step_num INTEGER NOT NULL,
            event_type TEXT NOT NULL CHECK (event_type IN (
                'RUN_STARTED', 'MODEL_CALL', 'VERIFIER_RESULT', 'ESCALATION',
                'TOOL_CALL', 'TOOL_RESULT', 'QUARANTINE_EXTRACT', 'POLICY_DECISION',
                'TAINT_CHANGE', 'COMPACTION', 'APPROVAL_REQUESTED',
                'APPROVAL_DECIDED', 'RUN_FINISHED'
            )),
            payload_json TEXT NOT NULL,
            prev_hash TEXT NOT NULL,
            event_hash TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE model_calls (
            id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES runs(id),
            step_num INTEGER NOT NULL,
            tier TEXT NOT NULL,
            provider TEXT NOT NULL,
            model_id TEXT NOT NULL,
            is_local INTEGER NOT NULL CHECK (is_local IN (0, 1)),
            input_tokens INTEGER NOT NULL DEFAULT 0,
            cached_input_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0,
            latency_ms INTEGER NOT NULL,
            cost_microusd INTEGER NOT NULL DEFAULT 0,
            verifier_status TEXT NOT NULL,
            escalation_reason TEXT,
            created_at TEXT NOT NULL
        );
        CREATE TABLE egress_ledger (
            id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES runs(id),
            session_id TEXT NOT NULL REFERENCES sessions(id),
            destination_host TEXT NOT NULL,
            provider TEXT NOT NULL,
            model_id TEXT NOT NULL,
            request_payload_json TEXT NOT NULL,
            request_bytes INTEGER NOT NULL,
            http_status INTEGER,
            cost_microusd INTEGER NOT NULL DEFAULT 0,
            sent_at TEXT NOT NULL,
            completed_at TEXT
        );
        CREATE TABLE approvals (
            id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES runs(id),
            step_num INTEGER NOT NULL,
            tool_call_id TEXT NOT NULL,
            tool_name TEXT NOT NULL,
            args_json TEXT NOT NULL,
            args_sha256 TEXT NOT NULL,
            risk_tier TEXT NOT NULL,
            diff_preview TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN (
                'PENDING', 'APPROVED', 'EXECUTING', 'EXECUTED', 'REJECTED', 'EXPIRED'
            )),
            decision_note TEXT,
            created_at TEXT NOT NULL,
            decided_at TEXT
        );
        CREATE TABLE blobs (
            id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES runs(id),
            content_type TEXT NOT NULL,
            trust_level TEXT NOT NULL,
            sensitivity TEXT NOT NULL,
            body TEXT NOT NULL,
            byte_size INTEGER NOT NULL,
            created_at TEXT NOT NULL
        );
        """
    )
    await conn.commit()
    await conn.close()

    # Seed an authentic Milestone 1 session, run, and hash-chained audit event
    db_seed = Database(db_path)
    await db_seed.connect(initialize_schema=False)
    repo_seed = Repository(db_seed)
    sess = await repo_seed.create_session(title="Legacy Session")
    async with db_seed.transaction() as c:
        await c.execute(
            """
            INSERT INTO runs (
                id, session_id, user_prompt, status, active_tier, step_count, max_steps,
                budget_microusd, spent_microusd, messages_json, allow_tier2, created_at, updated_at
            )
            VALUES ('run_legacy', ?, 'hello', 'COMPLETED', 'T0_FAST', 1, 12,
                    50000, 0, '[]', 0, '2026-12-24T00:00:00+00:00', '2026-12-24T00:00:00+00:00')
            """,
            (sess.id,),
        )
    await repo_seed.append_audit_event(
        run_id="run_legacy",
        session_id=sess.id,
        step_num=0,
        event_type=AuditEventType.RUN_STARTED,
        payload={"prompt": "hello"},
    )
    await db_seed.close()

    # Run v1->v2 upgrade
    db = Database(db_path)
    await db.connect(initialize_schema=False)
    try:
        applied = await run_migrations(db)
        assert applied == [1, 2, 3, 4, 5]
        assert await get_applied_versions(db) == [1, 2, 3, 4, 5]

        # Re-running migrations is idempotent
        assert await run_migrations(db) == []

        repo = Repository(db)
        legacy_run = await repo.get_run("run_legacy")
        assert legacy_run.trigger == "user"
        assert await repo.verify_audit_chain() is True

        # New v2 audit event type is accepted after audit_events table rebuild
        await repo.append_audit_event(
            run_id="run_legacy",
            session_id=sess.id,
            step_num=1,
            event_type=AuditEventType.PROPOSAL_CREATED,
            payload={"proposal_id": "prop_1"},
        )
        assert await repo.verify_audit_chain() is True
    finally:
        await db.close()


async def test_interrupted_migration_fails_closed_and_retries_cleanly(tmp_path: Path) -> None:
    attempts = {"count": 0}

    async def flaky_v2(conn: aiosqlite.Connection) -> None:
        attempts["count"] += 1
        await conn.execute("CREATE TABLE IF NOT EXISTS temp_flaky (id INTEGER PRIMARY KEY);")
        if attempts["count"] == 1:
            raise RuntimeError("simulated power loss")
        await DEFAULT_MIGRATIONS[1].apply(conn)

    flaky_migrations = (
        DEFAULT_MIGRATIONS[0],
        MigrationStep(version=2, name="coordinator_foundation", apply=flaky_v2),
    )

    settings = Settings(workspace_dir=tmp_path / "ws", data_dir=tmp_path / "data")
    container = AppContainer(settings=settings, migrations=flaky_migrations)

    # First startup fails closed and releases lock
    with pytest.raises(MigrationError, match="simulated power loss"):
        await container.start()
    assert container.process_lock.is_held is False

    # Verify flaky DDL rolled back cleanly and retry succeeds
    container2 = AppContainer(settings=settings, migrations=flaky_migrations)
    await container2.start()
    try:
        assert await get_applied_versions(container2.db) == [1, 2]
        cur = await container2.db.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='coordinator_sources'"
        )
        assert await cur.fetchone() is not None
    finally:
        await container2.stop()


def test_second_process_is_refused_by_exclusive_lock(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    lock = DataDirectoryLock(data_dir)
    lock.acquire()
    try:
        # Spawn a real second Python subprocess attempting to acquire the same lock
        proc = subprocess.run(  # noqa: S603
            [
                sys.executable,
                "-c",
                (
                    "from pathlib import Path; "
                    "from agento.storage.lock import DataDirectoryLock; "
                    "from agento.domain.errors import ProcessLockError; "
                    f"lock = DataDirectoryLock(Path({str(data_dir)!r})); "
                    "lock.acquire()"
                ),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode != 0
        assert "ProcessLockError" in proc.stderr
        assert "already running" in proc.stderr

        # Also refused in-process with a separate DataDirectoryLock instance
        second = DataDirectoryLock(data_dir)
        with pytest.raises(ProcessLockError, match="already running"):
            second.acquire()
    finally:
        lock.release()

    # Once released, another acquirer succeeds immediately
    reacquire = DataDirectoryLock(data_dir)
    reacquire.acquire()
    try:
        assert reacquire.is_held is True
    finally:
        reacquire.release()

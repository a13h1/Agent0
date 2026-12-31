"""Tests for atomic SQLite transactions, rollback on error/cancellation, and query indexes."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from agento.domain.models import AuditEventType, VerifierStatus
from agento.domain.security import ModelTier, Sensitivity
from agento.storage.db import Database
from agento.storage.migrations import run_migrations
from agento.storage.repository import Repository


async def test_transaction_rolls_back_on_error(tmp_path: Path) -> None:
    db = Database(tmp_path / "tx_error.db")
    await db.connect(initialize_schema=False)
    await run_migrations(db)
    repo = Repository(db)

    try:
        with pytest.raises(RuntimeError, match="boom"):
            async with db.transaction():
                sess = await repo.create_session(title="Should Roll Back")
                await repo.create_run(
                    session_id=sess.id,
                    user_prompt="trigger fail",
                    budget_microusd=10_000,
                    max_steps=4,
                    trigger="coordinator",
                )
                raise RuntimeError("boom")

        # Neither session nor run may persist, and subsequent unrelated write succeeds cleanly
        assert await repo.list_sessions() == []
        assert await repo.list_runs() == []

        ok_sess = await repo.create_session(title="Committed Later")
        sessions = await repo.list_sessions()
        assert len(sessions) == 1
        assert sessions[0].id == ok_sess.id
    finally:
        await db.close()


async def test_transaction_rolls_back_on_cancellation(tmp_path: Path) -> None:
    db = Database(tmp_path / "tx_cancel.db")
    await db.connect(initialize_schema=False)
    await run_migrations(db)
    repo = Repository(db)
    entered = asyncio.Event()

    async def worker() -> None:
        async with db.transaction():
            await repo.create_session(title="Cancelled Write")
            entered.set()
            await asyncio.sleep(10)

    try:
        task = asyncio.create_task(worker())
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert await repo.list_sessions() == []
    finally:
        await db.close()


async def test_nested_savepoint_rollback_preserves_outer_tx(tmp_path: Path) -> None:
    db = Database(tmp_path / "tx_nested.db")
    await db.connect(initialize_schema=False)
    await run_migrations(db)
    repo = Repository(db)

    try:
        async with db.transaction():
            outer = await repo.create_session(title="Outer Kept")
            with pytest.raises(ValueError, match="inner fail"):
                async with db.transaction():
                    await repo.create_session(title="Inner Discarded")
                    raise ValueError("inner fail")

        sessions = await repo.list_sessions()
        assert [s.id for s in sessions] == [outer.id]
    finally:
        await db.close()


async def test_secure_delete_and_query_plan_indexes(tmp_path: Path) -> None:
    db = Database(tmp_path / "indexes.db")
    await db.connect(initialize_schema=False)
    await run_migrations(db)
    repo = Repository(db)

    try:
        cur = await db.conn.execute("PRAGMA secure_delete;")
        row = await cur.fetchone()
        assert row is not None and int(row[0]) == 1

        # Verify due-work and event-window queries use dedicated indexes
        cur_work = await db.conn.execute(
            "EXPLAIN QUERY PLAN "
            "SELECT id FROM coordinator_work_items "
            "WHERE status = 'PENDING' ORDER BY created_at ASC LIMIT 1"
        )
        work_plan = " ".join(str(r["detail"]) for r in await cur_work.fetchall())
        assert "idx_work_due" in work_plan

        cur_events = await db.conn.execute(
            "EXPLAIN QUERY PLAN "
            "SELECT id FROM coordinator_events "
            "WHERE source_id = 'src_1' AND start_utc >= '2027-01-01T00:00:00Z' "
            "AND end_utc <= '2027-01-15T00:00:00Z'"
        )
        events_plan = " ".join(str(r["detail"]) for r in await cur_events.fetchall())
        assert "idx_coord_events_window" in events_plan

        # Verify runs.trigger and record_quarantine_model_call
        sess = await repo.create_session(title="Coord", taint_level=Sensitivity.LOCAL_ONLY)
        run = await repo.create_run(
            session_id=sess.id,
            user_prompt="coordinator:batch:test",
            budget_microusd=0,
            max_steps=4,
            trigger="coordinator",
        )
        assert run.trigger == "coordinator"
        mc = await repo.record_quarantine_model_call(
            run_id=run.id,
            step_num=1,
            provider="local",
            model_id="qwen3.6:35b-a3b",
            input_tokens=120,
            output_tokens=40,
            latency_ms=85,
            verifier_status=VerifierStatus.OK,
            tier=ModelTier.T0_FAST,
        )
        assert mc.is_local is True
        assert mc.cost_microusd == 0
        calls = await repo.list_model_calls(run.id)
        assert len(calls) == 1

        ev = await repo.append_audit_event(
            run_id=run.id,
            session_id=sess.id,
            step_num=1,
            event_type=AuditEventType.SYNC_TRANSITION,
            payload={"source_id": "src_1", "phase": "sync", "outcome": "ok"},
        )
        assert ev.event_type == AuditEventType.SYNC_TRANSITION
        assert await repo.verify_audit_chain() is True
    finally:
        await db.close()

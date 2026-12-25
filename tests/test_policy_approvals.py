"""Tests for L0/L1/L2 policy enforcement, durable restart-resume, and SHA-256 approval binding."""

from __future__ import annotations

import pytest

from agento.api.app import AppContainer
from agento.config import Settings
from agento.domain.errors import ApprovalIntegrityError
from agento.domain.models import ApprovalStatus, ModelResponse, RunStatus, ToolCallRequest
from tests.conftest import FakeLocalProvider


async def test_l2_approval_pauses_survives_restart_and_executes_on_approve(
    tmp_settings: Settings,
) -> None:
    target = tmp_settings.resolved_workspace_dir / "old_draft.txt"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("draft content to delete", encoding="utf-8")

    # Process 1: proposes L2 delete -> pauses in SQLite
    local1 = FakeLocalProvider(
        [
            ModelResponse(
                provider="local",
                model_id="t0",
                is_local=True,
                tool_calls=[
                    ToolCallRequest(
                        id="tc_del",
                        name="workspace_delete",
                        arguments={"path": "old_draft.txt", "reason": "User asked to clean up"},
                    )
                ],
            )
        ]
    )
    c1 = AppContainer(settings=tmp_settings, local_provider=local1, cloud_provider=None)
    await c1.start()
    try:
        session = await c1.repo.create_session(title="Cleanup")
        run = await c1.orchestrator.create_and_start_run(
            session_id=session.id, user_prompt="Delete old_draft.txt", background=False
        )
        assert run.status == RunStatus.WAITING_APPROVAL
        assert target.exists()  # MUST NOT be deleted before approval

        pending = await c1.repo.list_approvals(status=ApprovalStatus.PENDING)
        assert len(pending) == 1
        approval_id = pending[0].id
        assert "DELETE FILE: old_draft.txt" in pending[0].diff_preview
    finally:
        await c1.stop()

    # Process 2 (simulated daemon restart): approve and resume from SQLite
    local2 = FakeLocalProvider(
        [
            ModelResponse(
                provider="local",
                model_id="t0",
                is_local=True,
                content="Deleted old_draft.txt after your approval.",
            )
        ]
    )
    c2 = AppContainer(settings=tmp_settings, local_provider=local2, cloud_provider=None)
    await c2.start()
    try:
        approval, resumed_run = await c2.orchestrator.decide_approval(
            approval_id=approval_id,
            decision=ApprovalStatus.APPROVED,
            note="Looks safe",
        )
        assert approval.status == ApprovalStatus.EXECUTED
        assert resumed_run.status == RunStatus.COMPLETED
        assert not target.exists()
    finally:
        await c2.stop()


async def test_l2_approval_rejects_tampered_args_hash(tmp_settings: Settings) -> None:
    target = tmp_settings.resolved_workspace_dir / "keep.txt"
    victim = tmp_settings.resolved_workspace_dir / "important.txt"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("ok", encoding="utf-8")
    victim.write_text("DO NOT DELETE", encoding="utf-8")

    local = FakeLocalProvider(
        [
            ModelResponse(
                provider="local",
                model_id="t0",
                is_local=True,
                tool_calls=[
                    ToolCallRequest(
                        id="tc_del",
                        name="workspace_delete",
                        arguments={"path": "keep.txt", "reason": "cleanup"},
                    )
                ],
            )
        ]
    )
    container = AppContainer(settings=tmp_settings, local_provider=local, cloud_provider=None)
    await container.start()
    try:
        session = await container.repo.create_session(title="Tamper Test")
        await container.orchestrator.create_and_start_run(
            session_id=session.id, user_prompt="Delete keep.txt", background=False
        )
        pending = await container.repo.list_approvals(status=ApprovalStatus.PENDING)
        approval_id = pending[0].id

        # Tamper with stored args_json in SQLite to point at important.txt
        await container.db.conn.execute(
            """
            UPDATE approvals
            SET args_json = '{"path":"important.txt","reason":"cleanup"}'
            WHERE id = ?
            """,
            (approval_id,),
        )
        await container.db.conn.commit()

        with pytest.raises(ApprovalIntegrityError):
            await container.orchestrator.decide_approval(
                approval_id=approval_id,
                decision=ApprovalStatus.APPROVED,
            )

        assert victim.exists()
        assert target.exists()
    finally:
        await container.stop()


async def test_l2_rejection_feeds_back_without_deleting(tmp_settings: Settings) -> None:
    target = tmp_settings.resolved_workspace_dir / "keep.txt"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("precious", encoding="utf-8")

    local = FakeLocalProvider(
        [
            ModelResponse(
                provider="local",
                model_id="t0",
                is_local=True,
                tool_calls=[
                    ToolCallRequest(
                        id="tc_del",
                        name="workspace_delete",
                        arguments={"path": "keep.txt", "reason": "cleanup"},
                    )
                ],
            ),
            ModelResponse(
                provider="local",
                model_id="t0",
                is_local=True,
                content="Understood, I kept keep.txt intact.",
            ),
        ]
    )
    container = AppContainer(settings=tmp_settings, local_provider=local, cloud_provider=None)
    await container.start()
    try:
        session = await container.repo.create_session(title="Reject Test")
        await container.orchestrator.create_and_start_run(
            session_id=session.id, user_prompt="Delete keep.txt", background=False
        )
        pending = await container.repo.list_approvals(status=ApprovalStatus.PENDING)
        approval, resumed = await container.orchestrator.decide_approval(
            approval_id=pending[0].id,
            decision=ApprovalStatus.REJECTED,
            note="Still need it",
        )
        assert approval.status == ApprovalStatus.REJECTED
        assert resumed.status == RunStatus.COMPLETED
        assert target.exists()
    finally:
        await container.stop()

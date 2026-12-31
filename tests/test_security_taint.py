"""Security invariant tests: LOCAL_ONLY taint tracking, CloudEgressGate, and audit hash chain."""

from __future__ import annotations

import pytest

from agento.api.app import AppContainer
from agento.config import Settings
from agento.domain.errors import TaintViolationError
from agento.domain.models import ChatMessage, ModelResponse, RunStatus, ToolCallRequest
from agento.domain.security import Sensitivity
from tests.conftest import FakeCloudProvider, FakeLocalProvider


async def test_reading_local_file_taints_session_and_blocks_cloud_escalation(
    tmp_settings: Settings,
) -> None:
    tmp_settings.resolved_workspace_dir.mkdir(parents=True, exist_ok=True)
    (tmp_settings.resolved_workspace_dir / "secret.txt").write_text(
        "TOP SECRET TAX INFO", encoding="utf-8"
    )

    local = FakeLocalProvider(
        [
            # Step 1 (T0_FAST): reads LOCAL_ONLY file -> taints session!
            ModelResponse(
                provider="local",
                model_id="t0",
                is_local=True,
                tool_calls=[
                    ToolCallRequest(
                        id="tc1", name="workspace_read", arguments={"path": "secret.txt"}
                    )
                ],
            ),
            # Step 2 (T0_FAST): returns malformed JSON
            ModelResponse(
                provider="local",
                model_id="t0",
                is_local=True,
                raw_parse_error="Malformed JSON",
            ),
            # Step 2 retry (T0_FAST): still malformed -> MUST escalate to T0_STRONG, NOT Gemini!
            ModelResponse(
                provider="local",
                model_id="t0",
                is_local=True,
                raw_parse_error="Still malformed",
            ),
            # Step 2 escalated (T0_STRONG): succeeds locally
            ModelResponse(
                provider="local",
                model_id="t0-strong",
                is_local=True,
                content="Summarized your secret file completely locally.",
            ),
        ]
    )
    cloud = FakeCloudProvider()

    container = AppContainer(settings=tmp_settings, local_provider=local, cloud_provider=cloud)
    await container.start()
    try:
        session = await container.repo.create_session(
            title="Private Test", taint_level=Sensitivity.CLOUD_OK
        )
        run = await container.orchestrator.create_and_start_run(
            session_id=session.id,
            user_prompt="Read secret.txt and summarize it.",
            background=False,
        )

        assert run.status == RunStatus.COMPLETED
        assert run.final_response == "Summarized your secret file completely locally."

        # Session must be permanently latched to LOCAL_ONLY
        updated_session = await container.repo.get_session(session.id)
        assert updated_session.taint_level == Sensitivity.LOCAL_ONLY

        # Cloud provider MUST NEVER have been contacted; egress ledger MUST be empty
        assert len(cloud.sent_bodies) == 0
        assert await container.repo.list_egress() == []

        # Last local call must have used tier0_strong_model
        assert local.calls[-1].model_id == tmp_settings.tier0_strong_model

        # Hash chain must verify cleanly
        assert await container.repo.verify_audit_chain() is True
    finally:
        await container.stop()


async def test_egress_gate_blocks_direct_call_on_tainted_session(tmp_settings: Settings) -> None:
    local = FakeLocalProvider()
    cloud = FakeCloudProvider()
    container = AppContainer(settings=tmp_settings, local_provider=local, cloud_provider=cloud)
    await container.start()
    try:
        session = await container.repo.create_session(
            title="Already Private", taint_level=Sensitivity.LOCAL_ONLY
        )
        run = await container.repo.create_run(
            session_id=session.id,
            user_prompt="test",
            budget_microusd=50_000,
            max_steps=5,
        )
        assert container.cloud_gate is not None
        with pytest.raises(TaintViolationError):
            await container.cloud_gate.complete_checked(
                session_id=session.id,
                run_id=run.id,
                step_num=1,
                model_id=tmp_settings.tier1_model,
                messages=[ChatMessage(role="user", content="leak me")],
                tools=[],
            )
        assert len(cloud.sent_bodies) == 0
        assert await container.repo.list_egress() == []
    finally:
        await container.stop()


async def test_audit_chain_detects_tampering(tmp_settings: Settings) -> None:
    local = FakeLocalProvider(
        [ModelResponse(provider="local", model_id="t0", is_local=True, content="Hello!")]
    )
    container = AppContainer(settings=tmp_settings, local_provider=local, cloud_provider=None)
    await container.start()
    try:
        session = await container.repo.create_session(title="Chain Test")
        await container.orchestrator.create_and_start_run(
            session_id=session.id, user_prompt="Hi", background=False
        )
        assert await container.repo.verify_audit_chain() is True

        # Tamper directly with an audit row payload
        await container.db.conn.execute(
            "UPDATE audit_events SET payload_json = '{\"tampered\":true}' WHERE seq = 1"
        )
        await container.db.conn.commit()
        assert await container.repo.verify_audit_chain() is False
    finally:
        await container.stop()


async def test_one_use_cloud_consent_never_clears_or_weakens_local_only_taint(
    tmp_settings: Settings,
) -> None:
    """T048: Explicit one-use consent dispatches once while session stays LOCAL_ONLY forever."""
    local = FakeLocalProvider()
    cloud = FakeCloudProvider()
    container = AppContainer(settings=tmp_settings, local_provider=local, cloud_provider=cloud)
    await container.start()
    try:
        assert container.cloud_gate is not None
        session = await container.repo.create_session(
            title="Monotonic Taint Test", taint_level=Sensitivity.LOCAL_ONLY
        )
        run = await container.repo.create_run(
            session_id=session.id,
            user_prompt="Ambiguous private meeting",
            budget_microusd=50_000,
            max_steps=5,
            trigger="coordinator",
        )

        consent = await container.cloud_gate.prepare_cloud_consent(
            session_id=session.id,
            run_id=run.id,
            proposal_id=None,
            messages=[ChatMessage(role="user", content="Minimal sanitized scheduling excerpt")],
            model_id="gemini-2.5-flash-lite",
        )
        decision_resp, model_resp = await container.cloud_gate.complete_with_consent(
            consent_id=consent.id,
            decision="APPROVE",
            expected_payload_sha256=consent.payload_sha256,
            expected_provider=consent.provider,
            expected_model_id=consent.model_id,
            expected_quoted_max_microusd=consent.quoted_max_microusd,
        )
        assert decision_resp.dispatch_state.value == "COMPLETED"
        assert model_resp is not None
        assert len(cloud.sent_bodies) == 1

        # Monotonicity invariant: session taint MUST remain LOCAL_ONLY
        after = await container.repo.get_session(session.id)
        assert after.taint_level == Sensitivity.LOCAL_ONLY

        # Ordinary CloudEgressGate path (used by HybridRouter) STILL blocks LOCAL_ONLY!
        with pytest.raises(TaintViolationError):
            await container.cloud_gate.complete_checked(
                session_id=session.id,
                run_id=run.id,
                step_num=2,
                model_id=tmp_settings.tier1_model,
                messages=[ChatMessage(role="user", content="ordinary unconsented call")],
                tools=[],
            )
        assert len(cloud.sent_bodies) == 1
        assert await container.repo.verify_audit_chain() is True
    finally:
        await container.stop()

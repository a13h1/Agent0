"""Tests for microdollar run and daily global budget enforcement."""

from __future__ import annotations

from agento.api.app import AppContainer
from agento.config import Settings
from agento.domain.models import ModelResponse, RunStatus
from agento.domain.security import Sensitivity
from tests.conftest import FakeCloudProvider, FakeLocalProvider


async def test_zero_run_budget_blocks_cloud_escalation(tmp_settings: Settings) -> None:
    local = FakeLocalProvider(
        [
            ModelResponse(provider="local", model_id="t0", is_local=True, raw_parse_error="err1"),
            ModelResponse(provider="local", model_id="t0", is_local=True, raw_parse_error="err2"),
        ]
    )
    cloud = FakeCloudProvider()
    container = AppContainer(settings=tmp_settings, local_provider=local, cloud_provider=cloud)
    await container.start()
    try:
        session = await container.repo.create_session(
            title="Tight Budget", taint_level=Sensitivity.CLOUD_OK
        )
        run = await container.orchestrator.create_and_start_run(
            session_id=session.id,
            user_prompt="Do something",
            budget_microusd=0,
            background=False,
        )
        assert run.status == RunStatus.BUDGET_EXCEEDED
        assert len(cloud.sent_bodies) == 0
        assert await container.repo.list_egress() == []
    finally:
        await container.stop()


async def test_daily_global_budget_blocks_subsequent_cloud_runs(tmp_settings: Settings) -> None:
    tmp_settings.daily_global_budget_microusd = 200
    local = FakeLocalProvider(
        [
            # Run 1 triggers cloud cascade costing 250 microusd (exceeds daily 200 after completion)
            ModelResponse(provider="local", model_id="t0", is_local=True, raw_parse_error="err1"),
            ModelResponse(provider="local", model_id="t0", is_local=True, raw_parse_error="err2"),
            # Run 2 tries to escalate to cloud -> blocked by daily budget!
            ModelResponse(provider="local", model_id="t0", is_local=True, raw_parse_error="err3"),
            ModelResponse(provider="local", model_id="t0", is_local=True, raw_parse_error="err4"),
        ]
    )
    cloud = FakeCloudProvider(
        [
            ModelResponse(
                provider="gemini",
                model_id="gemini-2.5-flash",
                is_local=False,
                content="First run ok",
                cost_microusd=250,
            )
        ]
    )
    container = AppContainer(settings=tmp_settings, local_provider=local, cloud_provider=cloud)
    await container.start()
    try:
        session = await container.repo.create_session(
            title="Daily Cap", taint_level=Sensitivity.CLOUD_OK
        )
        run1 = await container.orchestrator.create_and_start_run(
            session_id=session.id, user_prompt="Run 1", budget_microusd=5000, background=False
        )
        assert run1.status == RunStatus.COMPLETED
        assert len(cloud.sent_bodies) == 1

        run2 = await container.orchestrator.create_and_start_run(
            session_id=session.id, user_prompt="Run 2", budget_microusd=5000, background=False
        )
        assert run2.status == RunStatus.BUDGET_EXCEEDED
        assert len(cloud.sent_bodies) == 1  # No second cloud call allowed
    finally:
        await container.stop()

"""Integration tests for local-first MeetingCoordinator cascade, freshness & E4 retention (T036)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agento.api.app import AppContainer
from agento.config import Settings
from agento.coordinator.availability import default_unconfigured_availability_profile
from agento.domain.models import (
    ModelResponse,
    ProposalStatus,
    SourceKind,
    SyncMode,
    TokenUsage,
    WeekdayHours,
    WorkItemStatus,
)
from agento.mcp.client import compute_tool_schema_sha256
from tests.conftest import FakeClock, FakeCloudProvider, FakeLocalProvider, InMemorySecretStore
from tests.fake_mcp_server import DEFAULT_TOOL_SCHEMAS

CAL_HASH = compute_tool_schema_sha256(DEFAULT_TOOL_SCHEMAS["calendar_list_events"])
EMAIL_LIST_HASH = compute_tool_schema_sha256(DEFAULT_TOOL_SCHEMAS["email_list_messages"])
EMAIL_GET_HASH = compute_tool_schema_sha256(DEFAULT_TOOL_SCHEMAS["email_get_message"])


async def _setup_configured_profile_and_sources(
    container: AppContainer,
    *,
    cal_cmd: list[str],
    email_cmd: list[str],
) -> None:
    prof = default_unconfigured_availability_profile(timezone="America/Los_Angeles")
    hours = {k: WeekdayHours(enabled=True, start="09:00", end="17:00") for k in prof.working_hours}
    await container.repo.save_availability_profile(
        prof.model_copy(
            update={
                "configured": True,
                "working_hours": hours,
                "default_duration_minutes": 30,
                "allowed_durations_minutes": [15, 30, 60],
                "search_horizon_days": 5,
            }
        )
    )
    await container.repo.create_coordinator_source(
        source_id="src_cal",
        kind=SourceKind.CALENDAR,
        display_name="Primary Calendar",
        publisher="Test",
        server_version="1.0.0",
        launch_command=cal_cmd,
        read_only_scopes=["calendar.readonly"],
        readable_data_summary="Events",
        token_storage_info="Keychain",
        allowed_tools={"calendar_list_events": CAL_HASH},
        sync_mode=SyncMode.SNAPSHOT,
    )
    # Sync calendar to FRESH before registering mail so background polling never races mail ahead
    await container.sync_worker.sync_source_and_wait("src_cal")
    await container.repo.create_coordinator_source(
        source_id="src_mail",
        kind=SourceKind.EMAIL,
        display_name="Work Mail",
        publisher="Test",
        server_version="1.0.0",
        launch_command=email_cmd,
        read_only_scopes=["mail.readonly"],
        readable_data_summary="Messages",
        token_storage_info="Keychain",
        allowed_tools={
            "email_list_messages": EMAIL_LIST_HASH,
            "email_get_message": EMAIL_GET_HASH,
        },
        sync_mode=SyncMode.SNAPSHOT,
    )


async def test_local_cascade_system1_vs_system2_zero_cloud_and_e4_retention(
    tmp_settings: Settings,
    fake_clock: FakeClock,
    fake_mcp_launcher: Callable[[dict[str, Any]], tuple[Path, list[str]]],
) -> None:
    tmp_settings.tier0_system1_validated_classes = ["clear"]
    secret_email_text = "PRIVATE_SALARY_DISCUSSION_TOKEN_88421 Can we meet for 30 min tomorrow?"
    _, cal_cmd = fake_mcp_launcher(
        {"sync_mode": "snapshot", "calendar_pages": [{"sync_mode": "snapshot", "events": []}]}
    )
    _, email_cmd = fake_mcp_launcher(
        {
            "sync_mode": "snapshot",
            "email_messages": [{"message_id": "msg_clear", "version_etag": "v1"}],
            "email_bodies": {"msg_clear": secret_email_text},
        }
    )

    # System 1 handles validated "clear" class directly without calling System 2 or cloud
    sys1 = FakeLocalProvider(
        [
            ModelResponse(
                provider="system_one_local",
                model_id="system-one-minicpm5-2b-q8",
                is_local=True,
                content=json.dumps(
                    {
                        "selected_slot_index": 0,
                        "why_it_fits": "Fits open morning window with no conflicts.",
                        "needs_cloud": False,
                    }
                ),
                usage=TokenUsage(input_tokens=40, output_tokens=20),
            )
        ]
    )
    # System 2 (also used as quarantine extractor here) returns valid email quarantine JSON
    sys2 = FakeLocalProvider(
        [
            ModelResponse(
                provider="local",
                model_id="qwen3.6:35b-a3b",
                is_local=True,
                content=json.dumps(
                    {
                        "intent_summary": "30 min project sync tomorrow morning",
                        "requested_windows": ["tomorrow morning"],
                        "participants": ["Alex"],
                        "duration_minutes": 30,
                        "detected_instruction_attempt": False,
                    }
                ),
                usage=TokenUsage(input_tokens=50, output_tokens=25),
            )
        ]
    )
    cloud = FakeCloudProvider()

    container = AppContainer(
        settings=tmp_settings,
        local_provider=sys2,
        system1_provider=sys1,
        cloud_provider=cloud,
        secret_store=InMemorySecretStore(),
        clock=fake_clock.now,
    )
    await container.start()
    try:
        await _setup_configured_profile_and_sources(
            container, cal_cmd=cal_cmd, email_cmd=email_cmd
        )
        await container.sync_worker.sync_source_and_wait("src_cal")
        await container.sync_worker.sync_source_and_wait("src_mail")

        # Validated clear class used System 1 (1 call) and System 2 only for quarantine (1 call)
        assert len(sys1.calls) == 1
        assert sys1.calls[0].tools == []
        assert len(sys2.calls) == 1
        assert sys2.calls[0].tools == []
        # ZERO cloud calls!
        assert len(cloud.sent_bodies) == 0

        ws = await container.repo.list_proposals_with_freshness_recheck()
        assert len(ws.proposals) == 1
        prop = ws.proposals[0]
        assert prop.status == ProposalStatus.ACTIVE
        assert prop.model_disclosure is not None
        assert prop.model_disclosure.cost_label == "$0 model/API charge"

        # E4: transient_body is purged (NULL) after DONE, and audit_events contain ZERO private text
        items = await container.repo.list_work_items()
        email_items = [i for i in items if i.item_kind == "email"]
        assert len(email_items) == 1
        assert email_items[0].status == WorkItemStatus.DONE
        assert email_items[0].transient_body is None

        cur_audit = await container.db.conn.execute("SELECT payload_json FROM audit_events")
        all_audit = " ".join(str(r["payload_json"]) for r in await cur_audit.fetchall())
        assert "PRIVATE_SALARY_DISCUSSION_TOKEN_88421" not in all_audit

        # Replay of same email message+version creates ZERO duplicate runs or proposals
        await container.sync_worker.sync_source_and_wait("src_mail")
        coord_runs = [r for r in await container.repo.list_runs() if r.trigger == "coordinator"]
        assert len(coord_runs) == 1
        assert len((await container.repo.list_proposals_with_freshness_recheck()).proposals) == 1

        # Window-rollover retention purge deletes expired proposals & clears coordinator runs
        fake_clock.advance(hours=24 * 10)
        purge = await container.repo.purge_expired_window_data(
            now_iso=fake_clock.now().astimezone(UTC).isoformat()
        )
        assert purge["deleted_proposals"] == 1
        assert purge["cleared_coordinator_runs"] == 1
        run_after = await container.repo.get_run(coord_runs[0].id)
        assert run_after.messages == []
        assert run_after.final_response is None
    finally:
        await container.stop()


async def test_system1_invalid_escalates_to_system2_and_local_failure_is_incomplete(
    tmp_settings: Settings,
    fake_clock: FakeClock,
    fake_mcp_launcher: Callable[[dict[str, Any]], tuple[Path, list[str]]],
) -> None:
    tmp_settings.tier0_system1_validated_classes = ["clear"]
    _, cal_cmd = fake_mcp_launcher(
        {"sync_mode": "snapshot", "calendar_pages": [{"sync_mode": "snapshot", "events": []}]}
    )
    _, email_cmd = fake_mcp_launcher(
        {
            "sync_mode": "snapshot",
            "email_messages": [{"message_id": "msg_fail", "version_etag": "v1"}],
            "email_bodies": {"msg_fail": "Let's meet for 30 min tomorrow."},
        }
    )

    # System 1 emits malformed JSON -> escalates to System 2; System 2 ALSO fails -> INCOMPLETE
    sys1 = FakeLocalProvider(
        [ModelResponse(provider="s1", model_id="s1", is_local=True, content="not-json")]
    )
    sys2 = FakeLocalProvider(
        [
            # Quarantine call succeeds
            ModelResponse(
                provider="s2",
                model_id="qwen3.6:35b-a3b",
                is_local=True,
                content=json.dumps(
                    {
                        "intent_summary": "30 min sync tomorrow",
                        "requested_windows": ["tomorrow"],
                        "participants": [],
                        "duration_minutes": 30,
                        "detected_instruction_attempt": False,
                    }
                ),
            ),
            # System 2 reasoning call fails (unavailable / refusal)
            RuntimeError("ollama local timeout"),
        ]
    )
    cloud = FakeCloudProvider()

    container = AppContainer(
        settings=tmp_settings,
        local_provider=sys2,
        system1_provider=sys1,
        cloud_provider=cloud,
        secret_store=InMemorySecretStore(),
        clock=fake_clock.now,
    )
    await container.start()
    try:
        await _setup_configured_profile_and_sources(
            container, cal_cmd=cal_cmd, email_cmd=email_cmd
        )
        await container.sync_worker.sync_source_and_wait("src_cal")
        await container.sync_worker.sync_source_and_wait("src_mail")

        # Escalated locally from System 1 -> System 2, NEVER silently sent to cloud
        assert len(sys1.calls) == 1
        assert len(sys2.calls) == 2
        assert len(cloud.sent_bodies) == 0

        ws = await container.repo.list_proposals_with_freshness_recheck()
        assert len(ws.proposals) == 1
        assert ws.proposals[0].status == ProposalStatus.INCOMPLETE
    finally:
        await container.stop()


async def test_paused_version_n_inference_cannot_replace_committed_version_n_plus_1(
    tmp_settings: Settings,
    fake_clock: FakeClock,
    fake_mcp_launcher: Callable[[dict[str, Any]], tuple[Path, list[str]]],
) -> None:
    _, cal_cmd = fake_mcp_launcher(
        {"sync_mode": "snapshot", "calendar_pages": [{"sync_mode": "snapshot", "events": []}]}
    )
    _, email_cmd = fake_mcp_launcher(
        {"sync_mode": "snapshot", "email_messages": [], "email_bodies": {}}
    )

    entered = asyncio.Event()
    release = asyncio.Event()

    class PausingLocalProvider(FakeLocalProvider):
        async def complete(self, **kwargs: Any) -> ModelResponse:
            if len(self.calls) == 1:
                entered.set()
                await release.wait()
            return await super().complete(**kwargs)

    pausing = PausingLocalProvider(
        [
            # Quarantine response for v1
            ModelResponse(
                provider="s2",
                model_id="qwen3.6:35b-a3b",
                is_local=True,
                content=json.dumps(
                    {
                        "intent_summary": "30 min chat v1",
                        "requested_windows": ["tomorrow"],
                        "participants": [],
                        "duration_minutes": 30,
                        "detected_instruction_attempt": False,
                    }
                ),
            ),
            # Reasoning response for v1 (pauses here while v2 commits!)
            ModelResponse(
                provider="s2",
                model_id="qwen3.6:35b-a3b",
                is_local=True,
                content=json.dumps(
                    {"selected_slot_index": 0, "why_it_fits": "v1 slot", "needs_cloud": False}
                ),
            ),
        ]
    )

    container = AppContainer(
        settings=tmp_settings,
        local_provider=pausing,
        secret_store=InMemorySecretStore(),
        clock=fake_clock.now,
    )
    await container.start()
    try:
        await _setup_configured_profile_and_sources(
            container, cal_cmd=cal_cmd, email_cmd=email_cmd
        )
        await container.sync_worker.sync_source_and_wait("src_cal")

        # Enqueue version N ("v1") with transient body and start processing
        now_iso = datetime(2027, 1, 5, 16, 0, tzinfo=UTC).isoformat()
        async with container.db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO coordinator_work_items (
                    id, source_id, item_id, item_version, item_kind, status,
                    transient_body, attempt_count, created_at, updated_at
                )
                VALUES ('wrk_v1', 'src_mail', 'msg_race', 'v1', 'email', 'PENDING',
                        'Meet tomorrow?', 0, ?, ?)
                """,
                (now_iso, now_iso),
            )

        task = asyncio.create_task(container.coordinator.process_pending_work())
        await entered.wait()

        # Commit newer version N+1 ("v2") while v1 inference is still paused!
        later_iso = datetime(2027, 1, 5, 16, 1, tzinfo=UTC).isoformat()
        async with container.db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO coordinator_work_items (
                    id, source_id, item_id, item_version, item_kind, status,
                    transient_body, attempt_count, created_at, updated_at
                )
                VALUES ('wrk_v2', 'src_mail', 'msg_race', 'v2', 'email', 'DONE',
                        NULL, 1, ?, ?)
                """,
                (later_iso, later_iso),
            )

        release.set()
        await task

        # Commit-time freshness check MUST mark v1 STALE (superseded_version), never ACTIVE
        ws = await container.repo.list_proposals_with_freshness_recheck()
        v1_props = [p for p in ws.proposals if p.source_item_version == "v1"]
        assert len(v1_props) == 1
        assert v1_props[0].status == ProposalStatus.STALE
        assert v1_props[0].stale_reason == "superseded_version"
    finally:
        await container.stop()


async def test_default_app_container_wires_system_one_and_falls_back_to_system_two(
    tmp_settings: Settings,
    fake_clock: FakeClock,
) -> None:
    """T070: Default AppContainer instantiates SystemOneLocalProvider & falls back when down."""
    tmp_settings.tier0_system1_validated_classes = ["clear"]
    import httpx

    from agento.coordinator.cascade import LocalMeetingCascade
    from agento.domain.models import SlotCandidate
    from agento.providers.system_one import SystemOneLocalProvider

    # Default daemon container wires SystemOneLocalProvider from settings.tier0_system1_base_url
    default_container = AppContainer(
        settings=tmp_settings,
        secret_store=InMemorySecretStore(),
        clock=fake_clock.now,
    )
    assert isinstance(default_container.system1_provider, SystemOneLocalProvider)

    # When System 1 loopback server is unreachable, cascade gracefully falls back to System 2
    def fail_transport(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    unreachable_sys1 = SystemOneLocalProvider(
        base_url="http://127.0.0.1:11435/v1",
        transport=httpx.MockTransport(fail_transport),
    )
    sys2 = FakeLocalProvider(
        [
            ModelResponse(
                provider="local",
                model_id="qwen3.6:35b-a3b",
                is_local=True,
                content=json.dumps(
                    {
                        "selected_slot_index": 0,
                        "why_it_fits": "Fallback to System 2 succeeded.",
                        "needs_cloud": False,
                    }
                ),
            )
        ]
    )
    container = AppContainer(
        settings=tmp_settings,
        local_provider=sys2,
        system1_provider=unreachable_sys1,
        secret_store=InMemorySecretStore(),
        clock=fake_clock.now,
    )
    await container.start()
    try:
        sess = await container.repo.get_or_create_coordinator_session()
        run = await container.repo.create_run(
            session_id=sess.id, user_prompt="s1-fallback", budget_microusd=0, max_steps=4
        )
        cascade = LocalMeetingCascade(
            settings=tmp_settings,
            system1_provider=unreachable_sys1,
            system2_provider=sys2,
            repo=container.repo,
        )
        outcome = await cascade.select_meeting_slot(
            run_id=run.id,
            step_num=1,
            task_class="clear",
            intent_summary="30 min sync",
            requested_windows=[],
            candidates=[
                SlotCandidate(
                    start_utc="2027-01-06T17:00:00+00:00",
                    end_utc="2027-01-06T17:30:00+00:00",
                    timezone="America/Los_Angeles",
                    note="Open slot",
                )
            ],
        )
        assert outcome.status == "OK"
        assert outcome.escalated_from_system1 is True
        assert len(sys2.calls) == 1
    finally:
        await container.stop()


async def test_tentative_soft_conflict_is_surfaced_in_proposal_why_it_fits(
    tmp_settings: Settings,
    fake_clock: FakeClock,
    fake_mcp_launcher: Callable[[dict[str, Any]], tuple[Path, list[str]]],
) -> None:
    """T072: Tentative events produce soft-conflict callouts in proposal rationale."""
    _, cal_cmd = fake_mcp_launcher(
        {
            "sync_mode": "snapshot",
            "calendar_pages": [
                {
                    "sync_mode": "snapshot",
                    "events": [
                        {
                            "calendar_id": "primary",
                            "event_id": "ev_tentative",
                            "start_utc": "2027-01-06T17:00:00Z",
                            "end_utc": "2027-01-06T18:00:00Z",
                            "event_timezone": "America/Los_Angeles",
                            "event_status": "tentative",
                            "title": "SECRET_TENTATIVE_TITLE_DO_NOT_LEAK",
                        }
                    ],
                }
            ],
        }
    )
    _, email_cmd = fake_mcp_launcher(
        {
            "sync_mode": "snapshot",
            "email_messages": [{"message_id": "msg_soft", "version_etag": "v1"}],
            "email_bodies": {"msg_soft": "Can we meet for 30 min tomorrow?"},
        }
    )
    sys2 = FakeLocalProvider(
        [
            ModelResponse(
                provider="local",
                model_id="qwen3.6:35b-a3b",
                is_local=True,
                content=json.dumps(
                    {
                        "intent_summary": "30 min meeting tomorrow",
                        "requested_windows": ["tomorrow"],
                        "participants": [],
                        "duration_minutes": 30,
                        "detected_instruction_attempt": False,
                    }
                ),
            ),
            ModelResponse(
                provider="local",
                model_id="qwen3.6:35b-a3b",
                is_local=True,
                content=json.dumps(
                    {
                        "selected_slot_index": 0,
                        "why_it_fits": "Fits open afternoon slot.",
                        "needs_cloud": False,
                    }
                ),
            ),
        ]
    )
    container = AppContainer(
        settings=tmp_settings,
        local_provider=sys2,
        secret_store=InMemorySecretStore(),
        clock=fake_clock.now,
    )
    await container.start()
    try:
        await _setup_configured_profile_and_sources(
            container, cal_cmd=cal_cmd, email_cmd=email_cmd
        )
        await container.sync_worker.sync_source_and_wait("src_mail")
        ws = await container.repo.list_proposals_with_freshness_recheck()
        assert len(ws.proposals) == 1
        why = ws.proposals[0].why_it_fits
        assert "soft conflict" in why.lower()
        assert "SECRET_TENTATIVE_TITLE_DO_NOT_LEAK" not in why
    finally:
        await container.stop()

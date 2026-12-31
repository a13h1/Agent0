"""Regression tests for coordinator defects that a frozen clock or happy path would hide."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from agento.config import Settings
from agento.coordinator.availability import (
    compute_available_slots,
    default_unconfigured_availability_profile,
)
from agento.coordinator.sync_worker import SyncWorker
from agento.domain.errors import (
    McpRateLimitError,
    McpSchemaDriftError,
    ProviderUncertainDeliveryError,
)
from agento.domain.models import (
    AvailabilityGateResult,
    ChatMessage,
    CloudConsentStatus,
    CoordinatorSourceRecord,
    EmailMessageMetadata,
    MeetingProposalRecord,
    ProposalStatus,
    SourceKind,
    SourceStatus,
    SyncMode,
    WorkItemStatus,
)
from agento.mcp.client import McpClientManager, McpSourceClient, compute_tool_schema_sha256
from agento.providers.egress_gate import CloudEgressGate
from agento.providers.gemini import GeminiProvider
from agento.storage.db import Database
from agento.storage.migrations import run_migrations
from agento.storage.repository import Repository
from tests.conftest import FakeClock
from tests.fake_mcp_server import DEFAULT_TOOL_SCHEMAS

CAL_HASH = compute_tool_schema_sha256(DEFAULT_TOOL_SCHEMAS["calendar_list_events"])


class StubClient:
    """In-process stand-in for McpSourceClient answering from a function."""

    def __init__(self, reply: Callable[[dict[str, Any]], dict[str, Any] | Exception]) -> None:
        self.reply = reply
        self.calls: list[dict[str, Any]] = []

    async def call_tool_text(self, tool_name: str, arguments: dict[str, Any]) -> tuple[str, int]:
        del tool_name
        self.calls.append(arguments)
        result = self.reply(arguments)
        if isinstance(result, Exception):
            raise result
        text = json.dumps(result)
        return text, len(text)


@pytest.fixture
async def repo(tmp_path: Path, fake_clock: FakeClock) -> AsyncGenerator[Repository, None]:
    db = Database(tmp_path / "review.db")
    await db.connect(initialize_schema=False)
    await run_migrations(db)
    yield Repository(db, clock=fake_clock.now)
    await db.close()


async def _add_source(
    repo: Repository, source_id: str, kind: SourceKind, cmd: list[str] | None = None
) -> None:
    await repo.create_coordinator_source(
        source_id=source_id,
        kind=kind,
        display_name=source_id,
        publisher="Test",
        server_version="1.0.0",
        launch_command=cmd or ["/bin/true"],
        read_only_scopes=["readonly"],
        readable_data_summary="Test",
        token_storage_info="Keychain",
        allowed_tools={"calendar_list_events": CAL_HASH},
    )


async def _setup(repo: Repository) -> None:
    await _add_source(repo, "cal", SourceKind.CALENDAR)
    await _add_source(repo, "mail", SourceKind.EMAIL)
    profile = default_unconfigured_availability_profile(timezone="UTC")
    await repo.save_availability_profile(profile.model_copy(update={"configured": True}))


def _worker(repo: Repository, clock: FakeClock, client: StubClient | McpSourceClient) -> SyncWorker:
    async def factory(_: CoordinatorSourceRecord) -> McpSourceClient:
        return cast(McpSourceClient, client)

    return SyncWorker(
        repo=repo, mcp_manager=McpClientManager(), client_factory=factory, clock=clock.now
    )


def _event(event_id: str, start: datetime, end: datetime) -> dict[str, Any]:
    return {
        "calendar_id": "primary",
        "event_id": event_id,
        "start_utc": start.isoformat(),
        "end_utc": end.isoformat(),
        "event_timezone": "UTC",
        "busy_status": "busy",
    }


async def _gate(repo: Repository, clock: FakeClock) -> AvailabilityGateResult:
    return compute_available_slots(
        profile=await repo.get_availability_profile(),
        sources=await repo.list_coordinator_sources(),
        events=await repo.list_coordinator_events(),
        now_utc=clock.now(),
        max_candidates=1000,
    )


async def _active_proposal(repo: Repository, clock: FakeClock) -> MeetingProposalRecord:
    await repo.apply_email_sync_atomic(
        source_id="mail",
        messages=[EmailMessageMetadata(message_id="m1", version_etag="1")],
        sync_mode=SyncMode.SNAPSHOT,
        next_cursor=None,
        window_start_utc=clock.now_iso(),
        next_due_at=clock.now_iso(),
    )
    item = next(w for w in await repo.list_work_items() if w.item_id == "m1")
    session = await repo.get_or_create_coordinator_session()
    run = await repo.create_run(
        session_id=session.id,
        user_prompt="test",
        budget_microusd=50_000,
        max_steps=4,
        trigger="coordinator",
    )
    return await repo.save_proposal_and_finish_work_atomic(
        work_item=item,
        run_id=run.id,
        status=ProposalStatus.ACTIVE,
        stale_reason=None,
        suggested_start_utc=None,
        suggested_end_utc=None,
        why_it_fits="fits",
        source_context=[],
        alternatives=[],
        calendar_snapshot_hash=(await _gate(repo, clock)).calendar_snapshot_hash,
        availability_updated_at=(await repo.get_availability_profile()).updated_at,
        model_disclosure=None,
        expires_at=(clock.now() + timedelta(days=14)).isoformat(),
        work_final_status=WorkItemStatus.DONE,
    )


async def test_proposals_stay_available_as_time_passes_after_sync(
    repo: Repository, fake_clock: FakeClock
) -> None:
    await _setup(repo)
    await _worker(repo, fake_clock, StubClient(lambda _: {"events": []})).sync_source_and_wait(
        "cal"
    )
    source = await repo.get_coordinator_source("cal")
    assert source is not None and source.window_end_utc is not None

    fake_clock.advance(minutes=10)
    gate = await _gate(repo, fake_clock)
    assert gate.reliable and gate.candidates
    covered_end = datetime.fromisoformat(source.window_end_utc)
    assert all(datetime.fromisoformat(c.end_utc) <= covered_end for c in gate.candidates)

    # Coverage far short of the horizon still fails closed
    await repo.update_coordinator_source_state(
        "cal", window_end_utc=(fake_clock.now() + timedelta(days=5)).isoformat()
    )
    assert (await _gate(repo, fake_clock)).blocked_reasons == ["cal:partial_window_coverage"]


async def test_failed_sync_with_dirty_flag_respects_backoff(
    repo: Repository, fake_clock: FakeClock
) -> None:
    await _setup(repo)
    await repo.update_coordinator_source_state("cal", dirty=True)

    def reply(_: dict[str, Any]) -> dict[str, Any] | Exception:
        # Bounded so a regression fails the assertion instead of hanging the suite
        if len(client.calls) > 5:
            return {"events": []}
        return McpRateLimitError("slow down", retry_after_seconds=300)

    client = StubClient(reply)
    await _worker(repo, fake_clock, client).sync_source_and_wait("cal")
    source = await repo.get_coordinator_source("cal")
    assert len(client.calls) == 1
    assert source is not None and source.dirty and source.consecutive_failures == 1


@pytest.mark.parametrize("action", ["disconnect", "purge"])
async def test_proposal_with_cloud_consent_can_be_deleted(
    repo: Repository, fake_clock: FakeClock, action: str
) -> None:
    await _setup(repo)
    proposal = await _active_proposal(repo, fake_clock)
    settings = Settings(gemini_api_key="test-key")
    gate = CloudEgressGate(
        provider=GeminiProvider(settings=settings),
        repo=repo,
        daily_budget_microusd=1_000_000,
        settings=settings,
    )
    consent = await gate.prepare_cloud_consent(
        session_id="sess_coordinator",
        run_id=proposal.run_id,
        proposal_id=proposal.id,
        messages=[ChatMessage(role="user", content="private excerpt")],
    )

    if action == "disconnect":
        assert await repo.delete_coordinator_source("mail")
    else:
        later = (fake_clock.now() + timedelta(days=15)).isoformat()
        assert (await repo.purge_expired_window_data(now_iso=later))["deleted_proposals"] == 1

    assert await repo.get_proposal(proposal.id) is None
    kept = await repo.get_cloud_consent(consent.id)
    assert kept is not None and kept.status == CloudConsentStatus.EXPIRED
    assert kept.prepared_body_json is None and kept.proposal_id is None


async def test_schema_drift_at_startup_disables_source(
    repo: Repository,
    fake_clock: FakeClock,
    fake_mcp_launcher: Callable[[dict[str, Any]], tuple[Path, list[str]]],
) -> None:
    _, cmd = fake_mcp_launcher({"schema_override": {"calendar_list_events": {"type": "object"}}})
    await _add_source(repo, "cal", SourceKind.CALENDAR, cmd)

    async def latch() -> None:
        return None

    client = McpSourceClient(
        source_id="cal",
        launch_command=cmd,
        allowed_tools={"calendar_list_events": CAL_HASH},
        max_page_bytes=65_536,
        taint_latch=latch,
    )
    with pytest.raises(McpSchemaDriftError):
        await client.start()
    await _worker(repo, fake_clock, client).sync_source_and_wait("cal")
    source = await repo.get_coordinator_source("cal")
    assert source is not None and source.status == SourceStatus.DISABLED_FOR_REVIEW


async def test_viewing_proposals_mid_sync_does_not_invalidate_them(
    repo: Repository, fake_clock: FakeClock
) -> None:
    await _setup(repo)
    worker = _worker(repo, fake_clock, StubClient(lambda _: {"events": []}))
    await worker.sync_source_and_wait("cal")
    await _active_proposal(repo, fake_clock)

    await repo.update_coordinator_source_state("cal", status=SourceStatus.SYNCING)
    during = (await repo.list_proposals_with_freshness_recheck()).proposals[0]
    assert (during.status, during.stale_reason) == (ProposalStatus.STALE, "source_stale")

    await worker.sync_source_and_wait("cal")
    after = (await repo.list_proposals_with_freshness_recheck()).proposals[0]
    assert after.status == ProposalStatus.ACTIVE


async def test_ended_events_expire_without_looking_like_calendar_changes(
    repo: Repository, fake_clock: FakeClock
) -> None:
    await _setup(repo)
    now = fake_clock.now()
    ended = _event("ended", now - timedelta(minutes=60), now - timedelta(minutes=10))
    worker = _worker(repo, fake_clock, StubClient(lambda _: {"events": [ended]}))
    assert await worker.sync_source_and_wait("cal") == 1
    await _active_proposal(repo, fake_clock)

    # Still inside the sync lookback, then aged out of it
    for minutes, remaining in ((5, 1), (60, 0)):
        fake_clock.advance(minutes=minutes)
        assert await worker.sync_source_and_wait("cal") == 0
        await repo.purge_expired_window_data(now_iso=fake_clock.now_iso())
        assert len(await repo.list_coordinator_events()) == remaining
        view = await repo.list_proposals_with_freshness_recheck()
        assert view.proposals[0].status == ProposalStatus.ACTIVE


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={"promptFeedback": {"blockReason": "SAFETY"}}),
        httpx.Response(200, text='{"candidates": ['),
    ],
    ids=["blocked", "truncated-json"],
)
async def test_unusable_accepted_cloud_response_keeps_charge_reserved(
    repo: Repository, response: httpx.Response
) -> None:
    session = await repo.create_session(title="t")
    run = await repo.create_run(
        session_id=session.id, user_prompt="x", budget_microusd=50_000, max_steps=4
    )
    settings = Settings(gemini_api_key="test-key")
    gate = CloudEgressGate(
        provider=GeminiProvider(
            settings=settings, transport=httpx.MockTransport(lambda _: response)
        ),
        repo=repo,
        daily_budget_microusd=1_000_000,
        settings=settings,
    )
    consent = await gate.prepare_cloud_consent(
        session_id=session.id,
        run_id=run.id,
        proposal_id=None,
        messages=[ChatMessage(role="user", content="hi")],
    )
    result, _ = await gate.complete_with_consent(
        consent_id=consent.id,
        decision="APPROVE",
        expected_payload_sha256=consent.payload_sha256,
        expected_provider=consent.provider,
        expected_model_id=consent.model_id,
        expected_quoted_max_microusd=consent.quoted_max_microusd,
    )
    assert result.dispatch_state == CloudConsentStatus.UNKNOWN
    spent = await repo.get_daily_spend_microusd()
    assert spent == consent.quoted_max_microusd > 0

    # The ordinary CLOUD_OK path must also count an uncertain charge
    with pytest.raises(ProviderUncertainDeliveryError):
        await gate.complete_checked(
            session_id=session.id,
            run_id=run.id,
            step_num=1,
            model_id="gemini-2.5-flash",
            messages=[ChatMessage(role="user", content="hi")],
            tools=[],
        )
    assert await repo.get_daily_spend_microusd() > spent


async def test_cursor_sync_refetches_full_window_before_claiming_new_days(
    repo: Repository, fake_clock: FakeClock
) -> None:
    await _setup(repo)
    first_end = fake_clock.now() + timedelta(days=14)
    late_start = datetime(2027, 1, 20, 9, tzinfo=UTC)
    late = _event("late", late_start, late_start + timedelta(hours=8))

    def reply(args: dict[str, Any]) -> dict[str, Any]:
        in_window = datetime.fromisoformat(args["window_end_utc"]) > late_start
        return {
            "sync_mode": "cursor",
            "next_cursor": "tok",
            # A delta omits `late`: it never changed, it only entered the window
            "events": [late] if args["cursor"] is None and in_window else [],
        }

    client = StubClient(reply)
    worker = _worker(repo, fake_clock, client)
    await worker.sync_source_and_wait("cal")

    fake_clock.advance(hours=2)
    await worker.sync_source_and_wait("cal")
    source = await repo.get_coordinator_source("cal")
    assert client.calls[-1]["cursor"] == "tok"
    assert source is not None and source.window_end_utc == first_end.isoformat()

    fake_clock.advance(hours=30)
    await worker.sync_source_and_wait("cal")
    assert client.calls[-1]["cursor"] is None
    assert [e.event_id for e in await repo.list_coordinator_events()] == ["late"]
    busy_day = late_start.date().isoformat()
    slots = (await _gate(repo, fake_clock)).candidates
    assert slots and not any(c.start_utc.startswith(busy_day) for c in slots)

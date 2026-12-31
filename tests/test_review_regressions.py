"""Regression tests for coordinator defects that a frozen clock or happy path would hide."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from agento.api.app import AppContainer, create_app
from agento.config import Settings
from agento.coordinator.availability import (
    compute_available_slots,
    default_unconfigured_availability_profile,
    is_slot_still_open,
)
from agento.coordinator.cascade import LocalMeetingCascade
from agento.coordinator.service import MeetingCoordinator
from agento.coordinator.sync_worker import SyncWorker
from agento.domain.errors import (
    BudgetExceededError,
    CloudConsentError,
    CloudQuoteUnavailableError,
    McpRateLimitError,
    McpSchemaDriftError,
    ProviderError,
    ProviderUncertainDeliveryError,
    SecretStoreError,
)
from agento.domain.models import (
    AvailabilityGateResult,
    ChatMessage,
    CloudConsentStatus,
    CoordinatorSourceRecord,
    EmailMessageMetadata,
    MeetingProposalRecord,
    ModelResponse,
    ProposalStatus,
    RunStatus,
    SourceKind,
    SourceStatus,
    SyncMode,
    WeekdayHours,
    WorkItemStatus,
)
from agento.domain.security import Sensitivity
from agento.mcp.client import McpClientManager, McpSourceClient, compute_tool_schema_sha256
from agento.policy.quarantine import QuarantineExtractor
from agento.providers.egress_gate import CloudEgressGate
from agento.providers.gemini import GeminiProvider
from agento.storage.db import Database
from agento.storage.migrations import run_migrations
from agento.storage.repository import Repository
from tests.conftest import FakeClock, FakeCloudProvider, FakeLocalProvider, InMemorySecretStore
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


# ── PR #1 Review Regression Tests ─────────────────────────────────────────────


async def test_c3_quote_overrun_blocks_already_prepared_consent_at_dispatch(
    repo: Repository,
) -> None:
    """C3 kill switch must block pre-prepared consents both via invalidation and dispatch check."""
    sess = await repo.create_session(title="c3", taint_level=Sensitivity.LOCAL_ONLY)
    run = await repo.create_run(
        session_id=sess.id, user_prompt="c3", budget_microusd=50_000, max_steps=4
    )
    cloud = FakeCloudProvider(
        [
            ModelResponse(
                provider="gemini",
                model_id="gemini-2.5-flash-lite",
                is_local=False,
                content="overrun",
                cost_microusd=9_999,
            ),
            ModelResponse(
                provider="gemini",
                model_id="gemini-2.5-flash-lite",
                is_local=False,
                content="must not send",
                cost_microusd=100,
            ),
        ]
    )
    gate = CloudEgressGate(
        provider=cloud,
        repo=repo,
        daily_budget_microusd=1_000_000,
        settings=Settings(gemini_api_key="test-key"),
    )
    c1 = await gate.prepare_cloud_consent(
        session_id=sess.id,
        run_id=run.id,
        proposal_id=None,
        messages=[ChatMessage(role="user", content="first")],
        model_id="gemini-2.5-flash-lite",
    )
    c2 = await gate.prepare_cloud_consent(
        session_id=sess.id,
        run_id=run.id,
        proposal_id=None,
        messages=[ChatMessage(role="user", content="second")],
        model_id="gemini-2.5-flash-lite",
    )

    # First consent overruns quote -> disables quote path and invalidates/scrubs c2
    resp, _ = await gate.complete_with_consent(
        consent_id=c1.id,
        decision="APPROVE",
        expected_payload_sha256=c1.payload_sha256,
        expected_provider=c1.provider,
        expected_model_id=c1.model_id,
        expected_quoted_max_microusd=c1.quoted_max_microusd,
    )
    assert resp.warning is not None and "exceeded" in resp.warning
    c2_after = await repo.get_cloud_consent(c2.id)
    assert c2_after is not None and c2_after.status == CloudConsentStatus.EXPIRED
    assert c2_after.prepared_body_json is None

    # Approving c2 fails with zero second dispatch
    with pytest.raises(CloudConsentError):
        await gate.complete_with_consent(
            consent_id=c2.id,
            decision="APPROVE",
            expected_payload_sha256=c2.payload_sha256,
            expected_provider=c2.provider,
            expected_model_id=c2.model_id,
            expected_quoted_max_microusd=c2.quoted_max_microusd,
        )
    assert len(cloud.sent_bodies) == 1

    # Even if a PREPARED consent already existed when disabled_quote_paths is set directly,
    # dispatch-time check inside consume_consent_and_reserve_dispatch_atomic still blocks it.
    c3 = await gate.prepare_cloud_consent(
        session_id=sess.id,
        run_id=run.id,
        proposal_id=None,
        messages=[ChatMessage(role="user", content="third")],
        model_id="gemini-2.5-flash",
    )
    async with repo.db.transaction() as conn:
        await conn.execute(
            "INSERT INTO disabled_quote_paths (model_key, reason, disabled_at) VALUES (?, ?, ?)",
            ("gemini:gemini-2.5-flash", "manual_disable", repo.now_iso()),
        )
    with pytest.raises(CloudQuoteUnavailableError, match="disabled"):
        await gate.complete_with_consent(
            consent_id=c3.id,
            decision="APPROVE",
            expected_payload_sha256=c3.payload_sha256,
            expected_provider=c3.provider,
            expected_model_id=c3.model_id,
            expected_quoted_max_microusd=c3.quoted_max_microusd,
        )
    assert len(cloud.sent_bodies) == 1


async def test_concurrent_complete_checked_respects_atomic_daily_budget(repo: Repository) -> None:
    """Two concurrent CLOUD_OK runs must not both slip past the daily budget cap."""

    class SlowCloud(FakeCloudProvider):
        async def send_prepared_request(
            self, *, model_id: str, body: dict[str, Any]
        ) -> tuple[int, ModelResponse]:
            await asyncio.sleep(0.05)
            return await super().send_prepared_request(model_id=model_id, body=body)

    sess = await repo.create_session(title="pub", taint_level=Sensitivity.CLOUD_OK)
    r1 = await repo.create_run(
        session_id=sess.id, user_prompt="1", budget_microusd=50_000, max_steps=4
    )
    r2 = await repo.create_run(
        session_id=sess.id, user_prompt="2", budget_microusd=50_000, max_steps=4
    )
    cloud = SlowCloud(
        [
            ModelResponse(
                provider="gemini",
                model_id="gemini-2.5-flash",
                is_local=False,
                content="ok1",
                cost_microusd=500,
            ),
            ModelResponse(
                provider="gemini",
                model_id="gemini-2.5-flash",
                is_local=False,
                content="ok2",
                cost_microusd=500,
            ),
        ]
    )
    gate = CloudEgressGate(
        provider=cloud,
        repo=repo,
        daily_budget_microusd=4000,
        settings=Settings(gemini_api_key="test-key"),
    )
    results = await asyncio.gather(
        gate.complete_checked(
            session_id=sess.id,
            run_id=r1.id,
            step_num=1,
            model_id="gemini-2.5-flash",
            messages=[ChatMessage(role="user", content="hello 1")],
            tools=[],
        ),
        gate.complete_checked(
            session_id=sess.id,
            run_id=r2.id,
            step_num=1,
            model_id="gemini-2.5-flash",
            messages=[ChatMessage(role="user", content="hello 2")],
            tools=[],
        ),
        return_exceptions=True,
    )
    assert sum(1 for r in results if not isinstance(r, BaseException)) == 1
    assert sum(1 for r in results if isinstance(r, BudgetExceededError)) == 1
    assert len(cloud.sent_bodies) == 1


@pytest.mark.parametrize("status_code", [500, 502, 503, 504])
async def test_gemini_5xx_and_write_error_classify_as_uncertain_delivery(
    repo: Repository, status_code: int
) -> None:
    settings = Settings(gemini_api_key="test-key")
    provider_5xx = GeminiProvider(
        settings=settings,
        transport=httpx.MockTransport(lambda _: httpx.Response(status_code, text="upstream err")),
    )
    with pytest.raises(ProviderUncertainDeliveryError):
        await provider_5xx.send_prepared_request(model_id="gemini-2.5-flash", body={"contents": []})

    def raise_write(_: httpx.Request) -> httpx.Response:
        raise httpx.WriteError("broken pipe mid-write")

    provider_write = GeminiProvider(
        settings=settings, transport=httpx.MockTransport(raise_write)
    )
    with pytest.raises(ProviderUncertainDeliveryError):
        await provider_write.send_prepared_request(
            model_id="gemini-2.5-flash", body={"contents": []}
        )

    # 4xx remains definitive pre-billing ProviderError
    provider_400 = GeminiProvider(
        settings=settings,
        transport=httpx.MockTransport(lambda _: httpx.Response(400, text="bad request")),
    )
    with pytest.raises(ProviderError) as exc_info:
        await provider_400.send_prepared_request(model_id="gemini-2.5-flash", body={"contents": []})
    assert not isinstance(exc_info.value, ProviderUncertainDeliveryError)


async def test_metrics_summary_includes_consented_and_unknown_egress_spend(
    repo: Repository,
) -> None:
    sess = await repo.create_session(title="priv", taint_level=Sensitivity.LOCAL_ONLY)
    run = await repo.create_run(
        session_id=sess.id, user_prompt="m", budget_microusd=50_000, max_steps=4
    )
    cloud = FakeCloudProvider(
        [
            ModelResponse(
                provider="gemini",
                model_id="gemini-2.5-flash-lite",
                is_local=False,
                content="ok",
                cost_microusd=125,
            ),
            ProviderUncertainDeliveryError("timeout"),
        ]
    )
    gate = CloudEgressGate(
        provider=cloud,
        repo=repo,
        daily_budget_microusd=100_000,
        settings=Settings(gemini_api_key="test-key"),
    )
    c1 = await gate.prepare_cloud_consent(
        session_id=sess.id,
        run_id=run.id,
        proposal_id=None,
        messages=[ChatMessage(role="user", content="case 1")],
        model_id="gemini-2.5-flash-lite",
    )
    await gate.complete_with_consent(
        consent_id=c1.id,
        decision="APPROVE",
        expected_payload_sha256=c1.payload_sha256,
        expected_provider=c1.provider,
        expected_model_id=c1.model_id,
        expected_quoted_max_microusd=c1.quoted_max_microusd,
    )
    c2 = await gate.prepare_cloud_consent(
        session_id=sess.id,
        run_id=run.id,
        proposal_id=None,
        messages=[ChatMessage(role="user", content="case 2")],
        model_id="gemini-2.5-flash-lite",
    )
    await gate.complete_with_consent(
        consent_id=c2.id,
        decision="APPROVE",
        expected_payload_sha256=c2.payload_sha256,
        expected_provider=c2.provider,
        expected_model_id=c2.model_id,
        expected_quoted_max_microusd=c2.quoted_max_microusd,
    )

    metrics = await repo.get_metrics_summary(daily_budget_microusd=100_000)
    expected = 125 + c2.quoted_max_microusd
    assert metrics.today_cost_microusd == expected
    assert metrics.total_cost_microusd == expected
    assert metrics.cloud_model_calls == 2
    assert metrics.total_egress_calls == 2


async def test_cancelled_cloud_dispatch_marks_unknown_and_scrubs_payload(repo: Repository) -> None:
    started = asyncio.Event()

    class HangingCloud(FakeCloudProvider):
        async def send_prepared_request(
            self, *, model_id: str, body: dict[str, Any]
        ) -> tuple[int, ModelResponse]:
            started.set()
            await asyncio.sleep(60)
            return await super().send_prepared_request(model_id=model_id, body=body)

    sess = await repo.create_session(title="cancel", taint_level=Sensitivity.LOCAL_ONLY)
    run = await repo.create_run(
        session_id=sess.id, user_prompt="c", budget_microusd=50_000, max_steps=4
    )
    gate = CloudEgressGate(
        provider=HangingCloud(),
        repo=repo,
        daily_budget_microusd=100_000,
        settings=Settings(gemini_api_key="test-key"),
    )
    consent = await gate.prepare_cloud_consent(
        session_id=sess.id,
        run_id=run.id,
        proposal_id=None,
        messages=[ChatMessage(role="user", content="SECRET_CANCEL_CANARY")],
        model_id="gemini-2.5-flash-lite",
    )
    task = asyncio.create_task(
        gate.complete_with_consent(
            consent_id=consent.id,
            decision="APPROVE",
            expected_payload_sha256=consent.payload_sha256,
            expected_provider=consent.provider,
            expected_model_id=consent.model_id,
            expected_quoted_max_microusd=consent.quoted_max_microusd,
        )
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    after = await repo.get_cloud_consent(consent.id)
    assert after is not None and after.status == CloudConsentStatus.UNKNOWN
    assert after.prepared_body_json is None
    views = await repo.list_egress_redacted(limit=10)
    assert len(views) == 1 and views[0].payload_state == "SCRUBBED"
    assert views[0].dispatch_state == CloudConsentStatus.UNKNOWN


async def test_connect_stores_secret_before_creating_source_or_launching_mcp(
    tmp_settings: Settings,
    fake_clock: FakeClock,
    secret_store: InMemorySecretStore,
    fake_mcp_launcher: Callable[[dict[str, Any]], tuple[Path, list[str]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = "test-secret-order-token-0123456789abcdef"
    app = create_app(
        settings=tmp_settings,
        auth_token=token,
        allow_testserver=True,
        secret_store=secret_store,
        clock=fake_clock.now,
    )
    _, cmd = fake_mcp_launcher({})
    source_existed_during_set_secret: list[bool] = []
    real_set = secret_store.set_secret

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            headers={"Authorization": f"Bearer {token}"},
        ) as client,
    ):
        container: AppContainer = app.state.container

        async def observing_set(service: str, account: str, secret: str) -> None:
            source_existed_during_set_secret.append(
                (await container.repo.get_coordinator_source(account)) is not None
            )
            await real_set(service, account, secret)

        monkeypatch.setattr(secret_store, "set_secret", observing_set)
        resp = await client.post(
            "/api/coordinator/sources",
            json={
                "source_id": "src_ordered",
                "kind": "calendar",
                "display_name": "Ordered Cal",
                "publisher": "Test",
                "server_version": "1.0.0",
                "launch_command": cmd,
                "read_only_scopes": ["calendar.readonly"],
                "readable_data_summary": "Events",
                "token_storage_info": "Keychain",
                "inspect_live_tools": True,
                "disclosure_accepted": True,
                "secret_token": "valid-secret",
            },
        )
        assert resp.status_code == 201
        assert source_existed_during_set_secret == [False]
        assert await secret_store.get_secret("agento.mcp", "src_ordered") == "valid-secret"

        # If set_secret fails, connector command is never even launched
        async def failing_set(service: str, account: str, secret: str) -> None:
            raise SecretStoreError("bad secret")

        monkeypatch.setattr(secret_store, "set_secret", failing_set)
        bad_resp = await client.post(
            "/api/coordinator/sources",
            json={
                "source_id": "src_never_launch",
                "kind": "calendar",
                "display_name": "Bad Secret",
                "publisher": "Test",
                "server_version": "1.0.0",
                "launch_command": ["/nonexistent/binary/would/fail/if/launched"],
                "read_only_scopes": ["calendar.readonly"],
                "readable_data_summary": "Events",
                "token_storage_info": "Keychain",
                "inspect_live_tools": True,
                "disclosure_accepted": True,
                "secret_token": "bad",
            },
        )
        assert bad_resp.status_code == 422
        assert "bad secret" in bad_resp.json()["detail"]


async def test_concurrent_build_mcp_client_returns_single_instance(
    tmp_settings: Settings, fake_clock: FakeClock, secret_store: InMemorySecretStore
) -> None:
    real_get = secret_store.get_secret

    async def slow_get(service: str, account: str) -> str | None:
        await asyncio.sleep(0.05)
        return await real_get(service, account)

    secret_store.get_secret = slow_get  # type: ignore[method-assign]
    container = AppContainer(
        settings=tmp_settings,
        local_provider=FakeLocalProvider(),
        secret_store=secret_store,
        clock=fake_clock.now,
    )
    await container.start()
    try:
        src = await container.repo.create_coordinator_source(
            source_id="src_race",
            kind=SourceKind.CALENDAR,
            display_name="Race Cal",
            publisher="Test",
            server_version="1.0.0",
            launch_command=["/bin/true"],
            read_only_scopes=["calendar.readonly"],
            readable_data_summary="Events",
            token_storage_info="Keychain",
            allowed_tools={"calendar_list_events": CAL_HASH},
            sync_mode=SyncMode.SNAPSHOT,
        )
        c1, c2 = await asyncio.gather(
            container.build_mcp_client(src), container.build_mcp_client(src)
        )
        assert c1 is c2
    finally:
        await container.stop()


async def test_sync_worker_recovers_crashed_syncing_and_dirty_sources_and_cancels_on_disconnect(
    repo: Repository, fake_clock: FakeClock
) -> None:
    await _setup(repo)
    future_due = (fake_clock.now() + timedelta(hours=12)).isoformat()
    # Mark mail as failing in backoff -> recover_abandoned_sources must NOT clear its backoff
    await repo.update_coordinator_source_state(
        "mail",
        status=SourceStatus.STALE,
        dirty=True,
        next_due_at=future_due,
        consecutive_failures=2,
    )
    await repo.update_coordinator_source_state(
        "cal",
        status=SourceStatus.SYNCING,
        dirty=True,
        next_due_at=future_due,
        consecutive_failures=0,
    )
    recovered = await repo.recover_abandoned_sources()
    assert recovered == 1
    src = await repo.get_coordinator_source("cal")
    assert src is not None and src.status == SourceStatus.STALE and src.next_due_at is None
    mail_backoff = await repo.get_coordinator_source("mail")
    assert mail_backoff is not None and mail_backoff.next_due_at == future_due

    # Cancel active sync cleanly via cancel_source
    entered = asyncio.Event()

    class BlockingClient:
        async def call_tool_text(
            self, tool_name: str, arguments: dict[str, Any]
        ) -> tuple[str, int]:
            del tool_name, arguments
            entered.set()
            await asyncio.sleep(60)
            return "{}", 2

    worker = _worker(repo, fake_clock, cast(Any, BlockingClient()))
    await worker.request_sync("cal")
    await entered.wait()
    await worker.cancel_source("cal")
    # Active sync was cancelled & removed, so a new request starts freshly instead of coalescing
    assert await worker.request_sync("cal") is True
    await worker.cancel_source("cal")


async def test_coordinator_closes_source_on_fetch_drift_and_completes_purge_runs(
    repo: Repository, fake_clock: FakeClock
) -> None:
    await _setup(repo)
    closed: list[str] = []

    async def close_cb(sid: str) -> None:
        closed.append(sid)

    class DriftingClient:
        async def call_tool_text(
            self, tool_name: str, arguments: dict[str, Any]
        ) -> tuple[str, int]:
            del tool_name, arguments
            raise McpSchemaDriftError("tool schema changed")

    async def client_factory(source: CoordinatorSourceRecord) -> McpSourceClient:
        del source
        return cast(McpSourceClient, DriftingClient())

    await repo.apply_email_sync_atomic(
        source_id="mail",
        messages=[EmailMessageMetadata(message_id="m1", version_etag="v1")],
        sync_mode=SyncMode.SNAPSHOT,
        next_cursor=None,
        window_start_utc=fake_clock.now_iso(),
        next_due_at=(fake_clock.now() + timedelta(minutes=5)).isoformat(),
    )
    # Also seed an expired proposal so retention_purge runs and creates a coordinator run
    sess = await repo.get_or_create_coordinator_session()
    old_run = await repo.create_run(
        session_id=sess.id, user_prompt="old", budget_microusd=0, max_steps=1, trigger="coordinator"
    )
    await repo.apply_calendar_sync_atomic(
        source_id="cal",
        events=[],
        deleted_event_ids=[],
        sync_mode=SyncMode.SNAPSHOT,
        next_cursor=None,
        window_start_utc=fake_clock.now_iso(),
        window_end_utc=(fake_clock.now() + timedelta(days=5)).isoformat(),
        next_due_at=(fake_clock.now() + timedelta(minutes=5)).isoformat(),
    )
    async with repo.db.transaction() as conn:
        await conn.execute(
            """
            INSERT INTO coordinator_work_items (
                id, source_id, item_id, item_version, item_kind, status,
                attempt_count, created_at, updated_at
            )
            VALUES ('wrk_old', 'mail', 'm_old', 'v1', 'email', 'DONE', 1, ?, ?)
            """,
            (fake_clock.now_iso(), fake_clock.now_iso()),
        )
        await conn.execute(
            """
            INSERT INTO coordinator_proposals (
                id, work_item_id, run_id, source_id, source_item_id, source_item_version,
                status, why_it_fits, calendar_snapshot_hash, availability_updated_at,
                expires_at, created_at, updated_at
            )
            VALUES (
                'prop_old', 'wrk_old', ?, 'mail', 'm_old', 'v1', 'STALE', 'old',
                'h', ?, '2026-01-01T00:00:00+00:00', ?, ?
            )
            """,
            (old_run.id, fake_clock.now_iso(), fake_clock.now_iso(), fake_clock.now_iso()),
        )

    settings = Settings()
    local = FakeLocalProvider()
    coord = MeetingCoordinator(
        settings=settings,
        repo=repo,
        quarantine=QuarantineExtractor(local_client=local, model_id=settings.tier0_fast_model),
        cascade=LocalMeetingCascade(settings=settings, system2_provider=local, repo=repo),
        client_factory=client_factory,
        close_source=close_cb,
        clock=fake_clock.now,
    )
    await coord.process_pending_work()
    assert closed == ["mail"]
    mail_src = await repo.get_coordinator_source("mail")
    assert mail_src is not None and mail_src.status == SourceStatus.DISABLED_FOR_REVIEW

    purge_runs = [
        r for r in await repo.list_runs() if r.user_prompt == "coordinator:retention_purge"
    ]
    assert len(purge_runs) == 1
    assert purge_runs[0].status == RunStatus.COMPLETED


def test_dst_crossing_slots_have_exact_utc_duration() -> None:
    """Slots crossing DST spring-forward or fall-back must still have exact requested UTC length."""
    base = default_unconfigured_availability_profile(timezone="America/Los_Angeles")
    profile = base.model_copy(
        update={
            "configured": True,
            "working_hours": {
                k: WeekdayHours(enabled=True, start="00:00", end="05:00")
                for k in base.working_hours
            },
            "default_duration_minutes": 120,
            "allowed_durations_minutes": [120],
            "search_horizon_days": 2,
        }
    )
    for now in (
        datetime(2027, 3, 14, 7, 0, tzinfo=UTC),  # Spring-forward day in America/Los_Angeles
        datetime(2027, 11, 7, 6, 0, tzinfo=UTC),  # Fall-back day in America/Los_Angeles
    ):
        src = CoordinatorSourceRecord(
            id="src_dst",
            kind=SourceKind.CALENDAR,
            display_name="DST Cal",
            publisher="Test",
            server_version="1.0.0",
            launch_command=["/bin/true"],
            read_only_scopes=["calendar.readonly"],
            readable_data_summary="Events",
            token_storage_info="Keychain",
            allowed_tools={"calendar_list_events": CAL_HASH},
            sync_mode=SyncMode.SNAPSHOT,
            reconcile_interval_seconds=300,
            max_staleness_seconds=900,
            max_page_bytes=65_536,
            max_snapshot_bytes=1_000_000,
            status=SourceStatus.FRESH,
            window_start_utc=(now - timedelta(hours=1)).isoformat(),
            window_end_utc=(now + timedelta(days=3)).isoformat(),
            last_success_at=now.isoformat(),
            disclosure_accepted_at=now.isoformat(),
            created_at=now.isoformat(),
            updated_at=now.isoformat(),
        )
        res = compute_available_slots(
            profile=profile,
            sources=[src],
            events=[],
            now_utc=now,
            duration_minutes=120,
            max_candidates=None,
        )
        assert res.reliable and len(res.candidates) > 0
        for cand in res.candidates:
            start = datetime.fromisoformat(cand.start_utc)
            end = datetime.fromisoformat(cand.end_utc)
            assert end - start == timedelta(minutes=120)
            assert is_slot_still_open(
                profile=profile, events=[], start_utc=cand.start_utc, end_utc=cand.end_utc
            )

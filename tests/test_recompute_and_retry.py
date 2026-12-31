"""Tests for deterministic proposal rechecks, recomputation, and bounded work-item retries."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest

from agento.config import Settings
from agento.coordinator.availability import default_unconfigured_availability_profile
from agento.coordinator.cascade import LocalMeetingCascade
from agento.coordinator.service import MAX_FETCH_ATTEMPTS, MeetingCoordinator
from agento.coordinator.sync_worker import SyncWorker
from agento.domain.errors import (
    BudgetExceededError,
    CloudConsentError,
    McpAuthError,
    McpBoundaryError,
    McpRateLimitError,
)
from agento.domain.models import (
    ChatMessage,
    CloudConsentStatus,
    CoordinationWorkItem,
    CoordinatorSourceRecord,
    MeetingProposalRecord,
    ModelResponse,
    ProposalStatus,
    SourceKind,
    SourceStatus,
    WorkItemStatus,
)
from agento.domain.security import Sensitivity
from agento.mcp.client import McpClientManager, McpSourceClient
from agento.policy.quarantine import QuarantineExtractor
from agento.providers.egress_gate import CloudEgressGate
from agento.storage.db import Database
from agento.storage.migrations import run_migrations
from agento.storage.repository import Repository
from tests.conftest import FakeClock, FakeCloudProvider


class FakeModel:
    """Answers extraction and slot-selection prompts, always picking the first open slot."""

    provider_name = "fake_local"
    is_local = True

    def __init__(self) -> None:
        self.calls = 0
        self.windows: list[str] = []
        self.needs_cloud = False
        self.last_prompt = ""
        self.before_select: Any = None

    async def complete(
        self, *, model_id: str, messages: list[ChatMessage], tools: list[dict[str, Any]]
    ) -> ModelResponse:
        assert tools == []
        self.calls += 1
        if "UNTRUSTED EMAIL" in messages[-1].content:
            content: dict[str, Any] = {
                "intent_summary": "30 min chat",
                "duration_minutes": 30,
                "requested_windows": self.windows,
            }
        else:
            if self.before_select is not None:
                hook, self.before_select = self.before_select, None
                await hook()
            self.last_prompt = messages[-1].content
            content = {
                "selected_slot_index": None if self.needs_cloud else 0,
                "why_it_fits": "First open slot",
                "needs_cloud": self.needs_cloud,
            }
        return ModelResponse(
            provider="local", model_id=model_id, is_local=True, content=json.dumps(content)
        )


class Harness:
    """Coordinator, sync worker, and controllable in-process mail and calendar servers."""

    def __init__(self, repo: Repository, clock: FakeClock) -> None:
        self.repo = repo
        self.clock = clock
        self.model = FakeModel()
        self.events: list[dict[str, Any]] = []
        self.email_window_start = ""
        self.emails: list[dict[str, Any]] = [{"message_id": "m1", "version_etag": "1"}]
        self.body_error: Exception | None = None
        self.body_fetches = 0
        settings = Settings()

        async def factory(_: CoordinatorSourceRecord) -> McpSourceClient:
            return cast(McpSourceClient, self)

        self.client_factory = factory
        self.coordinator = MeetingCoordinator(
            settings=settings,
            repo=repo,
            quarantine=QuarantineExtractor(local_client=cast(Any, self.model), model_id="m"),
            cascade=LocalMeetingCascade(
                settings=settings, system2_provider=self.model, repo=repo
            ),
            client_factory=factory,
            clock=clock.now,
        )
        self.worker = SyncWorker(
            repo=repo, mcp_manager=McpClientManager(), client_factory=factory, clock=clock.now
        )

    async def call_tool_text(self, tool_name: str, arguments: dict[str, Any]) -> tuple[str, int]:
        payload: dict[str, Any]
        if tool_name == "calendar_list_events":
            payload = {"events": self.events}
        elif tool_name == "email_list_messages":
            self.email_window_start = arguments["window_start_utc"]
            payload = {
                "messages": [
                    m
                    for m in self.emails
                    if m.get("received_at_utc", "9999") >= self.email_window_start
                ]
            }
        else:
            self.body_fetches += 1
            if self.body_error is not None:
                raise self.body_error
            payload = {"body": "Can we meet for 30 minutes?"}
        text = json.dumps(payload)
        return text, len(text)

    async def configure(self, **updates: Any) -> int:
        profile = default_unconfigured_availability_profile(timezone="UTC")
        _, checked = await self.repo.save_availability_profile(
            profile.model_copy(update={"configured": True, **updates})
        )
        return checked

    async def sync(self, source_id: str = "cal") -> None:
        await self.worker.sync_source_and_wait(source_id)

    async def process(self) -> None:
        await self.coordinator.process_pending_work()

    async def proposal(self) -> MeetingProposalRecord:
        proposals = (await self.repo.list_proposals_with_freshness_recheck()).proposals
        assert len(proposals) == 1
        return proposals[0]

    async def email_item(self) -> CoordinationWorkItem:
        items = [i for i in await self.repo.list_work_items() if i.item_kind == "email"]
        assert len(items) == 1
        return items[0]

    def busy(self, start: str, minutes: int = 30) -> dict[str, Any]:
        begin = datetime.fromisoformat(start)
        return {
            "calendar_id": "primary",
            "event_id": f"ev_{start}",
            "start_utc": begin.isoformat(),
            "end_utc": (begin + timedelta(minutes=minutes)).isoformat(),
            "event_timezone": "UTC",
            "busy_status": "busy",
        }


@pytest.fixture
async def h(tmp_path: Path, fake_clock: FakeClock) -> AsyncGenerator[Harness, None]:
    db = Database(tmp_path / "retry.db")
    await db.connect(initialize_schema=False)
    await run_migrations(db)
    repo = Repository(db, clock=fake_clock.now)
    for source_id, kind in (("cal", SourceKind.CALENDAR), ("mail", SourceKind.EMAIL)):
        await repo.create_coordinator_source(
            source_id=source_id,
            kind=kind,
            display_name=source_id,
            publisher="Test",
            server_version="1.0.0",
            launch_command=["/bin/true"],
            read_only_scopes=["readonly"],
            readable_data_summary="Test",
            token_storage_info="Keychain",
            allowed_tools={"t": "h"},
        )
    yield Harness(repo, fake_clock)
    await db.close()


async def _ready_proposal(h: Harness) -> MeetingProposalRecord:
    """The fake clock starts Tuesday 16:00 UTC, so the first open slot is 16:00-16:30."""
    await h.configure()
    await h.sync("cal")
    await h.sync("mail")
    await h.process()
    h.clock.set(datetime.fromisoformat("2027-01-05T15:59:00+00:00"))
    prop = await h.proposal()
    assert prop.status == ProposalStatus.ACTIVE
    assert prop.suggested_start_utc == "2027-01-05T16:00:00+00:00"
    return prop


async def test_unrelated_calendar_change_keeps_proposal_without_model_calls(h: Harness) -> None:
    await _ready_proposal(h)
    calls = h.model.calls
    h.events = [h.busy("2027-01-12T10:00:00+00:00")]
    await h.sync()
    await h.process()
    assert (await h.proposal()).status == ProposalStatus.ACTIVE
    assert h.model.calls == calls


async def test_conflicting_event_recomputes_same_proposal(h: Harness) -> None:
    before = await _ready_proposal(h)
    h.events = [h.busy("2027-01-05T16:00:00+00:00")]
    await h.sync()
    stale = await h.proposal()
    assert (stale.status, stale.stale_reason) == (ProposalStatus.STALE, "calendar_changed")

    await h.process()
    after = await h.proposal()
    assert after.status == ProposalStatus.ACTIVE
    assert after.suggested_start_utc == "2027-01-05T16:30:00+00:00"
    # Same proposal and run, and recomputing never extends retention
    assert (after.id, after.run_id, after.expires_at) == (
        before.id,
        before.run_id,
        before.expires_at,
    )
    assert h.body_fetches == 2


async def test_rule_change_only_invalidates_slots_that_no_longer_fit(h: Harness) -> None:
    await _ready_proposal(h)
    h.clock.set(datetime.fromisoformat("2027-01-05T15:59:30+00:00"))
    assert await h.configure(search_horizon_days=13) == 1
    assert (await h.proposal()).status == ProposalStatus.ACTIVE

    assert await h.configure(allowed_durations_minutes=[60], default_duration_minutes=60) == 1
    stale = await h.proposal()
    assert (stale.status, stale.stale_reason) == (ProposalStatus.STALE, "rules_updated")
    await h.process()
    assert (await h.proposal()).status == ProposalStatus.ACTIVE


async def test_calendar_change_during_model_call_is_rechecked_at_commit(h: Harness) -> None:
    async def conflict_arrives() -> None:
        h.events = [h.busy("2027-01-05T16:00:00+00:00")]
        await h.sync()

    h.model.before_select = conflict_arrives
    h.clock.set(datetime.fromisoformat("2027-01-05T15:59:00+00:00"))
    await h.configure(
        working_hours={
            day: hours.model_copy(update={"start": "16:00"})
            for day, hours in (await h.repo.get_availability_profile()).working_hours.items()
        }
    )
    await h.sync("cal")
    await h.sync("mail")
    await h.process()
    prop = await h.proposal()
    assert prop.status == ProposalStatus.ACTIVE
    assert prop.suggested_start_utc == "2027-01-05T16:30:00+00:00"


async def test_blocked_proposal_recovers_once_calendar_is_synced(h: Harness) -> None:
    await h.configure()
    await h.sync("mail")
    await h.process()
    assert (await h.proposal()).status == ProposalStatus.INCOMPLETE
    await h.sync("cal")
    await h.process()
    assert (await h.proposal()).status == ProposalStatus.ACTIVE


async def test_no_open_slots_is_not_retried_on_unchanged_syncs(h: Harness) -> None:
    h.events = [h.busy("2027-01-05T00:00:00+00:00", minutes=60 * 24 * 20)]
    await h.configure()
    await h.sync("cal")
    await h.sync("mail")
    await h.process()
    assert (await h.proposal()).stale_reason == "no_available_slots"
    calls = h.model.calls
    for _ in range(3):
        h.clock.advance(minutes=5)
        await h.sync("cal")
        await h.process()
    assert h.model.calls == calls

    h.events = []
    await h.sync("cal")
    await h.process()
    assert (await h.proposal()).status == ProposalStatus.ACTIVE


async def test_temporary_fetch_failure_retries_with_backoff_and_one_run(h: Harness) -> None:
    await h.configure()
    await h.sync("cal")
    await h.sync("mail")
    h.body_error = McpRateLimitError("slow down", retry_after_seconds=300)
    await h.process()
    await h.process()
    assert h.body_fetches == 1
    assert (await h.email_item()).status == WorkItemStatus.PENDING

    h.body_error = None
    h.clock.advance(seconds=299)
    await h.process()
    assert h.body_fetches == 1
    h.clock.advance(seconds=1)
    await h.process()
    assert (await h.proposal()).status == ProposalStatus.ACTIVE
    assert len(await h.repo.list_runs()) == 1


async def test_exhausted_fetch_retries_surface_incomplete_proposal(h: Harness) -> None:
    await h.configure()
    await h.sync("mail")
    h.body_error = McpBoundaryError("NOT_FOUND")
    for _ in range(MAX_FETCH_ATTEMPTS + 3):
        await h.process()
        h.clock.advance(hours=1)
    assert h.body_fetches == MAX_FETCH_ATTEMPTS
    prop = await h.proposal()
    assert prop.status == ProposalStatus.INCOMPLETE
    assert prop.stale_reason == "email_fetch_failed:McpBoundaryError"


async def test_auth_failure_during_fetch_holds_email_until_reconnect(h: Harness) -> None:
    await h.configure()
    await h.sync("cal")
    await h.sync("mail")
    h.body_error = McpAuthError("revoked")
    await h.process()
    source = await h.repo.get_coordinator_source("mail")
    assert source is not None and source.status == SourceStatus.AUTH_ERROR
    h.clock.advance(hours=5)
    await h.process()
    assert h.body_fetches == 1

    h.body_error = None
    await h.repo.update_coordinator_source_state("mail", status=SourceStatus.CONNECTING)
    await h.sync("cal")
    await h.process()
    assert (await h.email_item()).status == WorkItemStatus.DONE


async def test_unexpected_error_does_not_strand_item_or_block_queue(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    await h.configure()
    await h.sync("cal")
    h.emails.append({"message_id": "m2", "version_etag": "1"})
    await h.sync("mail")
    real = h.repo.append_audit_event

    async def fail_for_m1(**kwargs: Any) -> Any:
        if kwargs["payload"].get("item_id") == "m1":
            raise RuntimeError("bug")
        return await real(**kwargs)

    monkeypatch.setattr(h.repo, "append_audit_event", fail_for_m1)
    await h.process()
    status = {i.item_id: i.status for i in await h.repo.list_work_items()}
    assert status == {"m1": WorkItemStatus.PENDING, "m2": WorkItemStatus.DONE}

    for _ in range(4):
        h.clock.advance(hours=1)
        await h.process()
    items = {i.item_id: i for i in await h.repo.list_work_items()}
    assert items["m1"].status == WorkItemStatus.INCOMPLETE
    assert items["m1"].attempt_count == 3
    assert items["m1"].transient_body is None
    assert len(await h.repo.list_runs()) == 2


async def test_requested_day_beyond_first_slots_is_suggested(h: Harness) -> None:
    h.model.windows = ["Friday afternoon"]
    await h.configure()
    await h.sync("cal")
    await h.sync("mail")
    await h.process()
    prop = await h.proposal()
    assert prop.suggested_start_utc == "2027-01-08T12:00:00+00:00"
    assert all(a.start_utc.startswith("2027-01-08") for a in prop.alternatives)
    assert "Every slot below matches" in h.model.last_prompt


async def test_fully_booked_request_is_disclosed_as_alternative(h: Harness) -> None:
    h.model.windows = ["Friday"]
    h.events = [h.busy("2027-01-08T00:00:00+00:00", minutes=60 * 24)]
    await h.configure()
    await h.sync("cal")
    await h.sync("mail")
    await h.process()
    prop = await h.proposal()
    assert prop.status == ProposalStatus.ACTIVE
    assert prop.why_it_fits.startswith("No open slot was found at the requested time")


async def test_mail_from_a_long_gap_is_found_and_read_as_of_its_arrival(h: Harness) -> None:
    h.emails = []
    await h.configure()
    await h.sync("mail")
    assert h.email_window_start == "2027-01-05T15:00:00+00:00"

    # Written on Wednesday while the Mac was off until Thursday: "tomorrow" is Thursday
    h.model.windows = ["tomorrow"]
    h.emails = [
        {"message_id": "m1", "version_etag": "1", "received_at_utc": "2027-01-06T09:00:00+00:00"}
    ]
    h.clock.set(datetime.fromisoformat("2027-01-07T08:00:00+00:00"))
    await h.sync("cal")
    await h.sync("mail")
    assert h.email_window_start == "2027-01-05T15:00:00+00:00"
    await h.process()
    prop = await h.proposal()
    assert prop.suggested_start_utc is not None
    assert prop.suggested_start_utc.startswith("2027-01-07")
    assert "Email received: Wednesday 2027-01-06" in h.model.last_prompt


async def test_email_catch_up_survives_failures_and_is_bounded(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    await h.configure()
    await h.sync("mail")
    real = h.call_tool_text

    async def fail(tool_name: str, arguments: dict[str, Any]) -> tuple[str, int]:
        raise McpBoundaryError("offline")

    monkeypatch.setattr(h, "call_tool_text", fail)
    h.clock.advance(hours=6)
    await h.sync("mail")
    monkeypatch.setattr(h, "call_tool_text", real)
    h.clock.advance(hours=6)
    await h.sync("mail")
    assert h.email_window_start == "2027-01-05T15:00:00+00:00"

    h.clock.advance(hours=24 * 60)
    await h.sync("mail")
    expected = h.clock.now() - timedelta(days=14)
    assert datetime.fromisoformat(h.email_window_start) == expected


async def test_suggestion_whose_time_passed_becomes_stale(h: Harness) -> None:
    before = await _ready_proposal(h)
    calls = h.model.calls
    h.clock.set(datetime.fromisoformat("2027-01-05T16:00:00+00:00"))
    assert (await h.proposal()).status == ProposalStatus.ACTIVE
    h.clock.set(datetime.fromisoformat("2027-01-05T16:00:01+00:00"))
    prop = await h.proposal()
    assert (prop.status, prop.stale_reason) == (ProposalStatus.STALE, "suggested_time_passed")
    # Not moved to the top of the list, and nothing to recompute
    assert prop.updated_at == before.updated_at
    await h.process()
    assert h.model.calls == calls


async def test_other_times_drop_slots_that_became_busy_or_passed(h: Harness) -> None:
    before = await _ready_proposal(h)
    busy = before.alternatives[0].start_utc
    h.events = [h.busy(busy)]
    await h.sync()
    after = await h.proposal()
    assert after.status == ProposalStatus.ACTIVE
    assert [a.start_utc for a in after.alternatives] == [
        a.start_utc for a in before.alternatives[1:]
    ]


async def _needs_cloud_proposal(h: Harness) -> MeetingProposalRecord:
    h.model.needs_cloud = True
    await h.configure()
    await h.sync("cal")
    await h.sync("mail")
    await h.process()
    prop = await h.proposal()
    assert prop.status == ProposalStatus.NEEDS_CLOUD_CONSENT
    assert len(prop.alternatives) == 3
    return prop


async def _prepare_consent(h: Harness, prop: MeetingProposalRecord) -> str:
    gate = CloudEgressGate(
        provider=FakeCloudProvider([]),
        repo=h.repo,
        daily_budget_microusd=1_000_000,
        settings=Settings(gemini_api_key="test-key"),
    )
    consent = await gate.prepare_cloud_consent(
        session_id=(await h.repo.get_or_create_coordinator_session()).id,
        run_id=prop.run_id,
        proposal_id=prop.id,
        messages=[ChatMessage(role="user", content="options")],
    )
    return consent.id


async def test_cloud_options_follow_the_calendar_and_expire_old_previews(h: Harness) -> None:
    prop = await _needs_cloud_proposal(h)
    consent_id = await _prepare_consent(h, prop)
    calls = h.model.calls

    h.events = [h.busy("2027-01-18T03:00:00+00:00")]
    await h.sync()
    consent = await h.repo.get_cloud_consent(consent_id)
    assert consent is not None and consent.status == CloudConsentStatus.PREPARED

    h.events = [h.busy(prop.alternatives[1].start_utc)]
    await h.sync()
    await h.process()
    after = await h.proposal()
    assert after.status == ProposalStatus.NEEDS_CLOUD_CONSENT
    assert after.alternatives == [prop.alternatives[0], prop.alternatives[2]]
    consent = await h.repo.get_cloud_consent(consent_id)
    assert consent is not None
    assert (consent.status, consent.prepared_body_json) == (CloudConsentStatus.EXPIRED, None)
    assert h.model.calls == calls


async def test_cloud_proposal_is_recomputed_when_every_option_is_gone(h: Harness) -> None:
    prop = await _needs_cloud_proposal(h)
    h.model.needs_cloud = False
    h.events = [h.busy(a.start_utc) for a in prop.alternatives]
    await h.sync()
    assert (await h.proposal()).status == ProposalStatus.STALE
    await h.process()
    assert (await h.proposal()).status == ProposalStatus.ACTIVE


@pytest.mark.parametrize(("run_budget", "daily_budget"), [(100, 1_000_000), (50_000, 100)])
async def test_first_cloud_call_must_fit_the_budget(
    h: Harness, run_budget: int, daily_budget: int
) -> None:
    session = await h.repo.create_session(title="x", taint_level=Sensitivity.CLOUD_OK)
    run = await h.repo.create_run(
        session_id=session.id, user_prompt="x", budget_microusd=run_budget, max_steps=1
    )
    cloud = FakeCloudProvider([])
    gate = CloudEgressGate(
        provider=cloud,
        repo=h.repo,
        daily_budget_microusd=daily_budget,
        settings=Settings(gemini_api_key="test-key"),
    )
    with pytest.raises(BudgetExceededError):
        await gate.complete_checked(
            session_id=session.id,
            run_id=run.id,
            step_num=1,
            model_id="gemini-2.5-flash",
            messages=[ChatMessage(role="user", content="hello")],
            tools=[],
        )
    assert cloud.sent_bodies == []
    assert await h.repo.list_egress() == []


async def test_stop_ends_email_processing_started_by_a_sync(h: Harness) -> None:
    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def processor() -> int:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
        return 0

    worker = SyncWorker(
        repo=h.repo,
        mcp_manager=McpClientManager(),
        client_factory=h.client_factory,
        clock=h.clock.now,
        work_processor=processor,
    )
    await worker.request_sync("mail")
    await entered.wait()
    await worker.stop()
    assert cancelled.is_set()


@pytest.mark.parametrize(
    ("day", "mentioned"), [("2027-01-05", True), ("2027-01-15", False)]
)
async def test_only_same_day_soft_conflicts_are_mentioned(
    h: Harness, day: str, mentioned: bool
) -> None:
    h.events = [{**h.busy(f"{day}T16:30:00+00:00"), "event_status": "tentative"}]
    await h.configure()
    await h.sync("cal")
    await h.sync("mail")
    await h.process()
    prop = await h.proposal()
    assert prop.suggested_start_utc == "2027-01-05T16:00:00+00:00"
    assert ("soft conflict" in prop.why_it_fits) is mentioned


def _gate(h: Harness, cloud: FakeCloudProvider) -> CloudEgressGate:
    return CloudEgressGate(
        provider=cloud,
        repo=h.repo,
        daily_budget_microusd=1_000_000,
        settings=Settings(gemini_api_key="test-key"),
    )


async def _approve(h: Harness, consent_id: str, cloud: FakeCloudProvider) -> None:
    consent = await h.repo.get_cloud_consent(consent_id)
    assert consent is not None
    await _gate(h, cloud).complete_with_consent(
        consent_id=consent_id,
        decision="APPROVE",
        expected_payload_sha256=consent.payload_sha256,
        expected_provider=consent.provider,
        expected_model_id=consent.model_id,
        expected_quoted_max_microusd=consent.quoted_max_microusd,
    )


async def test_updated_email_retires_its_old_cloud_proposal_and_preview(h: Harness) -> None:
    prop = await _needs_cloud_proposal(h)
    consent_id = await _prepare_consent(h, prop)
    h.emails = [{"message_id": "m1", "version_etag": "2"}]
    await h.sync("mail")

    old = await h.proposal()
    assert (old.status, old.stale_reason) == (ProposalStatus.STALE, "superseded_version")
    consent = await h.repo.get_cloud_consent(consent_id)
    assert consent is not None
    assert (consent.status, consent.prepared_body_json) == (CloudConsentStatus.EXPIRED, None)
    assert await h.repo.cloud_release_blocker(prop.id) == "superseded_version"


async def test_email_updated_during_model_call_never_offers_cloud_help(h: Harness) -> None:
    async def update_arrives() -> None:
        h.emails = [{"message_id": "m1", "version_etag": "2"}]
        await h.sync("mail")

    h.model.needs_cloud = True
    h.model.before_select = update_arrives
    await h.configure()
    await h.sync("cal")
    await h.sync("mail")
    await h.process()
    proposals = (await h.repo.list_proposals_with_freshness_recheck()).proposals
    assert {p.source_item_version: p.status for p in proposals}["1"] == ProposalStatus.STALE


@pytest.mark.parametrize("outage", ["disconnected", "too_old"])
async def test_cloud_help_pauses_while_the_calendar_is_not_current(
    h: Harness, outage: str
) -> None:
    prop = await _needs_cloud_proposal(h)
    if outage == "disconnected":
        consent_id = await _prepare_consent(h, prop)
        await h.repo.update_coordinator_source_state("cal", status=SourceStatus.AUTH_ERROR)
    else:
        h.clock.advance(minutes=10)
        consent_id = await _prepare_consent(h, prop)
        h.clock.advance(minutes=6)

    shown = await h.proposal()
    assert (shown.status, shown.stale_reason) == (ProposalStatus.STALE, "source_stale")
    cloud = FakeCloudProvider([])
    with pytest.raises(CloudConsentError, match="source_stale"):
        await _approve(h, consent_id, cloud)
    assert cloud.sent_bodies == []

    if outage == "disconnected":  # Reconnecting moves the source back to CONNECTING
        await h.repo.update_coordinator_source_state("cal", status=SourceStatus.CONNECTING)
    await h.sync("cal")
    assert (await h.proposal()).status == ProposalStatus.NEEDS_CLOUD_CONSENT
    assert await h.repo.cloud_release_blocker(prop.id) is None


async def test_routine_sync_in_progress_does_not_block_cloud_help(h: Harness) -> None:
    prop = await _needs_cloud_proposal(h)
    await h.repo.update_coordinator_source_state("cal", status=SourceStatus.SYNCING)
    assert await h.repo.cloud_release_blocker(prop.id) is None


async def test_expired_preview_is_scrubbed_even_if_the_calendar_is_stale(h: Harness) -> None:
    consent_id = await _prepare_consent(h, await _needs_cloud_proposal(h))
    h.clock.advance(minutes=16)
    cloud = FakeCloudProvider([])
    with pytest.raises(CloudConsentError, match="expired"):
        await _approve(h, consent_id, cloud)
    consent = await h.repo.get_cloud_consent(consent_id)
    assert consent is not None
    assert (consent.status, consent.prepared_body_json) == (CloudConsentStatus.EXPIRED, None)
    assert cloud.sent_bodies == []


async def test_viewing_passed_cloud_options_does_not_stop_a_new_suggestion(h: Harness) -> None:
    prop = await _needs_cloud_proposal(h)
    h.clock.set(datetime.fromisoformat(prop.alternatives[-1].start_utc) + timedelta(minutes=1))
    shown = await h.proposal()
    assert (shown.status, shown.stale_reason) == (ProposalStatus.STALE, "suggested_time_passed")

    h.model.needs_cloud = False
    h.events = [h.busy("2027-01-18T03:00:00+00:00")]
    await h.sync()
    await h.process()
    assert (await h.proposal()).status == ProposalStatus.ACTIVE


async def test_usable_suggestions_are_listed_before_newer_unusable_ones(h: Harness) -> None:
    h.model.windows = ["tomorrow"]
    await h.configure()
    await h.sync("cal")
    await h.sync("mail")
    await h.process()
    h.clock.advance(seconds=30)
    h.model.windows = ["today"]
    h.emails.append({"message_id": "m2", "version_etag": "1"})
    await h.sync("mail")
    await h.process()
    h.clock.advance(minutes=40)
    await h.sync("cal")
    for _ in range(2):
        proposals = (await h.repo.list_proposals_with_freshness_recheck()).proposals
        assert [(p.source_item_id, p.status) for p in proposals] == [
            ("m1", ProposalStatus.ACTIVE),
            ("m2", ProposalStatus.STALE),
        ]


async def test_system_one_handles_nothing_until_a_class_is_validated() -> None:
    assert Settings(_env_file=None).tier0_system1_validated_classes == []  # pyright: ignore[reportCallIssue]

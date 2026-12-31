"""Grouped MeetingCoordinator orchestrating work items, quarantine, availability & cascade."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from agento.config import Settings
from agento.coordinator.availability import compute_available_slots, soft_conflicts_on_slot_day
from agento.coordinator.cascade import LocalMeetingCascade
from agento.coordinator.requested_time import shortlist_slots
from agento.domain.errors import (
    McpAuthError,
    McpRateLimitError,
    McpSchemaDriftError,
    McpSizeLimitError,
)
from agento.domain.models import (
    AuditEventType,
    CoordinationWorkItem,
    CoordinatorSourceRecord,
    MeetingProposalRecord,
    ModelDisclosure,
    ProposalStatus,
    RunStatus,
    SourceContextRef,
    SourceStatus,
    WorkItemStatus,
)
from agento.domain.security import ModelTier
from agento.mcp.adapters import EmailMcpAdapter
from agento.mcp.client import McpSourceClient
from agento.policy.quarantine import QuarantineExtractor
from agento.storage.repository import Repository

logger = logging.getLogger("agento.coordinator")

RETRY_BASE_SECONDS = 30
RETRY_MAX_SECONDS = 3600
MAX_FETCH_ATTEMPTS = 10  # Spans about three hours, enough to outlast a normal outage
MAX_PROCESSING_ATTEMPTS = 3

ClientFactory = Callable[[CoordinatorSourceRecord], Awaitable[McpSourceClient]]


def _classify_email_task_class(
    *,
    requested_windows: list[str],
    detected_instruction_attempt: bool,
    intent_summary: str,
) -> str:
    """Deterministically classify task complexity before invoking System 1 vs System 2."""
    lower = intent_summary.lower()
    if detected_instruction_attempt:
        return "injection"
    if any(w in lower for w in ("maybe", "unsure", "tentative", "either", "depends", "ambiguous")):
        return "ambiguous"
    if len(requested_windows) > 2:
        return "ambiguous"
    return "clear"


_TIMING_CONTEXT = {
    "matched": "Every slot below matches the requested time.",
    "no_open_match": "No open slot matches the requested time; pick the closest alternative.",
    "not_understood": "The requested time was not checked; compare it with each slot yourself.",
    "not_requested": "No specific time was requested.",
}


def _requested_at(item: CoordinationWorkItem) -> datetime:
    """When the email arrived, so "tomorrow" in an older email keeps its original meaning."""
    for value in (item.source_received_at, item.created_at):
        try:
            parsed = datetime.fromisoformat(value) if value else None
        except ValueError:
            continue
        if parsed is not None and parsed.tzinfo is not None:
            return parsed
    raise ValueError("Work item has no valid timestamp.")


class MeetingCoordinator:
    """Grouped coordinator (Shape B / D10) processing changed work items sequentially."""

    def __init__(
        self,
        *,
        settings: Settings,
        repo: Repository,
        quarantine: QuarantineExtractor,
        cascade: LocalMeetingCascade,
        client_factory: ClientFactory,
        close_source: Callable[[str], Awaitable[None]] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._settings = settings
        self._repo = repo
        self._quarantine = quarantine
        self._cascade = cascade
        self._client_factory = client_factory
        self._close_source = close_source
        self._clock: Callable[[], datetime] = clock or (lambda: datetime.now(UTC))
        self._process_lock = asyncio.Lock()

    async def process_pending_work(self) -> int:
        """Process all pending work items sequentially (one at a time, C1)."""
        processed = 0
        async with self._process_lock:
            while True:
                item = await self._repo.claim_next_pending_work_item()
                if item is None:
                    break
                try:
                    await self._handle_work_item(item)
                except Exception as exc:
                    # One bad item must not stay PROCESSING or block the rest of the queue
                    logger.warning(
                        "work_item_transition work_item_id=%s outcome=error error_category=%s",
                        item.id,
                        type(exc).__name__,
                    )
                    await self._retry_or_give_up(
                        item,
                        error_category=f"processing_failed:{type(exc).__name__}",
                        max_attempts=MAX_PROCESSING_ATTEMPTS,
                    )
                processed += 1

            purge_stats = await self._repo.purge_expired_window_data(
                now_iso=self._clock().astimezone(UTC).isoformat()
            )
            if sum(purge_stats.values()) > 0:
                sess = await self._repo.get_or_create_coordinator_session(
                    default_budget_microusd=self._settings.default_run_budget_microusd
                )
                run = await self._repo.create_run(
                    session_id=sess.id,
                    user_prompt="coordinator:retention_purge",
                    budget_microusd=0,
                    max_steps=1,
                    trigger="coordinator",
                )
                await self._repo.append_audit_event(
                    run_id=run.id,
                    session_id=sess.id,
                    step_num=0,
                    event_type=AuditEventType.RETENTION_PURGE,
                    payload=purge_stats,
                )
                await self._repo.save_run_state(
                    run.id,
                    status=RunStatus.COMPLETED,
                    final_response="coordinator:retention_purge:done",
                )
        return processed

    async def _retry_or_give_up(
        self,
        item: CoordinationWorkItem,
        *,
        error_category: str,
        max_attempts: int,
        min_delay_seconds: int = 0,
    ) -> None:
        """Schedule a bounded retry, or surface an explicit INCOMPLETE proposal when exhausted."""
        if item.attempt_count < max_attempts:
            backoff = RETRY_BASE_SECONDS * 2 ** max(0, item.attempt_count - 1)
            await self._repo.defer_work_item(
                item.id,
                error_category=error_category,
                delay_seconds=min(RETRY_MAX_SECONDS, max(backoff, min_delay_seconds)),
            )
            return

        current = await self._repo.get_work_item(item.id)
        run_id = current.run_id if current is not None else None
        if item.item_kind != "email" or run_id is None:
            await self._repo.finish_work_item(
                item.id, status=WorkItemStatus.INCOMPLETE, error_category=error_category
            )
            return
        now = self._clock().astimezone(UTC)
        profile = await self._repo.get_availability_profile()
        await self._repo.save_proposal_and_finish_work_atomic(
            work_item=item,
            run_id=run_id,
            status=ProposalStatus.INCOMPLETE,
            stale_reason=error_category,
            suggested_start_utc=None,
            suggested_end_utc=None,
            why_it_fits=(
                f"This email could not be processed after {item.attempt_count} attempt(s) "
                f"({error_category})."
            ),
            source_context=[
                SourceContextRef(
                    kind="email",
                    source_id=item.source_id,
                    item_id=item.item_id,
                    label=f"Email {item.item_id} (v{item.item_version})",
                )
            ],
            alternatives=[],
            calendar_snapshot_hash="",
            availability_updated_at=profile.updated_at,
            model_disclosure=None,
            expires_at=(now + timedelta(days=profile.search_horizon_days)).isoformat(),
            work_final_status=WorkItemStatus.INCOMPLETE,
            work_error_category=error_category,
        )

    async def _handle_fetch_failure(
        self, item: CoordinationWorkItem, source: CoordinatorSourceRecord, exc: Exception
    ) -> None:
        """Apply the same stop, backoff, and size rules to body fetches as to source syncs."""
        category = f"email_fetch_failed:{type(exc).__name__}"
        if isinstance(exc, (McpAuthError, McpSchemaDriftError)):
            # Halt the source and shut down its subprocess; the claim query holds this item
            if self._close_source is not None:
                await self._close_source(source.id)
            is_auth = isinstance(exc, McpAuthError)
            err_cat = "auth_error" if is_auth else "tool_schema_changed"
            await self._repo.update_coordinator_source_state(
                source.id,
                status=SourceStatus.AUTH_ERROR if is_auth else SourceStatus.DISABLED_FOR_REVIEW,
                last_error_category=err_cat,
            )
            await self._repo.record_sync_transition_audit(
                source_id=source.id,
                phase="email_fetch",
                outcome="auth_halted" if is_auth else "disabled_for_review",
                error_category=err_cat,
                attempt=item.attempt_count,
                run_id=item.run_id,
            )
            await self._repo.defer_work_item(item.id, error_category=category, delay_seconds=0)
            return
        retry_after = exc.retry_after_seconds if isinstance(exc, McpRateLimitError) else None
        await self._retry_or_give_up(
            item,
            error_category=category,
            max_attempts=1 if isinstance(exc, McpSizeLimitError) else MAX_FETCH_ATTEMPTS,
            min_delay_seconds=retry_after or 0,
        )

    async def _handle_work_item(self, item: CoordinationWorkItem) -> MeetingProposalRecord | None:
        # Calendar deltas already invalidated stale proposals atomically in SyncWorker;
        # no model call is needed for standalone calendar change items (FR-006).
        if item.item_kind == "calendar":
            await self._repo.finish_work_item(item.id, status=WorkItemStatus.DONE)
            return None

        sess = await self._repo.get_or_create_coordinator_session(
            default_budget_microusd=self._settings.default_run_budget_microusd
        )
        # Reuse existing run on replay so replaying an item creates at most one run (C1/E5)
        if item.run_id is not None:
            run_id = item.run_id
        else:
            run = await self._repo.create_run(
                session_id=sess.id,
                user_prompt=f"coordinator:work:{item.id}",
                budget_microusd=self._settings.default_run_budget_microusd,
                max_steps=4,
                initial_tier=ModelTier.T0_FAST,
                trigger="coordinator",
            )
            run_id = run.id
            await self._repo.link_work_item_run(item.id, run_id)

        # 1. Fetch transient email body on demand if not preloaded (E4)
        raw_body = item.transient_body
        if raw_body is None:
            src = await self._repo.get_coordinator_source(item.source_id)
            if src is None:
                await self._repo.finish_work_item(
                    item.id,
                    status=WorkItemStatus.INCOMPLETE,
                    run_id=run_id,
                    error_category="source_missing",
                )
                return None
            try:
                client = await self._client_factory(src)
                adapter = EmailMcpAdapter(
                    client=client, max_snapshot_bytes=src.max_snapshot_bytes
                )
                raw_body = await adapter.fetch_message_body(item.item_id)
                await self._repo.set_work_item_transient_body(item.id, raw_body)
            except Exception as exc:
                await self._handle_fetch_failure(item, src, exc)
                return None

        # 2. Tool-less typed email quarantine (records model_calls; never success-shaped fallback)
        extracted = await self._quarantine.extract_email(
            source_id=item.source_id,
            message_id=item.item_id,
            message_version=item.item_version,
            raw_text=raw_body,
            repo=self._repo,
            run_id=run_id,
            step_num=1,
        )
        # Content-free audit event (IDs, status, flags only — ZERO private text)
        await self._repo.append_audit_event(
            run_id=run_id,
            session_id=sess.id,
            step_num=1,
            event_type=AuditEventType.QUARANTINE_EXTRACT,
            payload={
                "source_id": item.source_id,
                "item_id": item.item_id,
                "item_version": item.item_version,
                "status": extracted.status,
                "detected_instruction_attempt": extracted.detected_instruction_attempt,
                "incomplete_reason": extracted.incomplete_reason,
            },
        )

        # 3. Deterministic C4 availability gate (always runs before proposal generation).
        # State is read after extraction so a sync that finished meanwhile is taken into account.
        now = self._clock().astimezone(UTC)
        profile = await self._repo.get_availability_profile()
        expires_at = (now + timedelta(days=profile.search_horizon_days)).isoformat()
        sources = await self._repo.list_coordinator_sources()
        events = await self._repo.list_coordinator_events()
        avail = compute_available_slots(
            profile=profile,
            sources=sources,
            events=events,
            now_utc=now,
            duration_minutes=extracted.duration_minutes,
            max_candidates=None,
        )

        source_refs = [
            SourceContextRef(
                kind="email",
                source_id=item.source_id,
                item_id=item.item_id,
                label=f"Email {item.item_id} (v{item.item_version})",
            )
        ]

        if extracted.status != "OK":
            prop = await self._repo.save_proposal_and_finish_work_atomic(
                work_item=item,
                run_id=run_id,
                status=ProposalStatus.INCOMPLETE,
                stale_reason=(
                    extracted.incomplete_reason or f"quarantine_{extracted.status.lower()}"
                ),
                suggested_start_utc=None,
                suggested_end_utc=None,
                why_it_fits=(
                    f"Unable to extract reliable scheduling facts ({extracted.incomplete_reason})."
                ),
                source_context=source_refs,
                alternatives=[],
                calendar_snapshot_hash=avail.calendar_snapshot_hash,
                availability_updated_at=profile.updated_at,
                model_disclosure=ModelDisclosure(
                    tier=ModelTier.T0_FAST.value,
                    provider="local",
                    model_id=self._settings.tier0_fast_model,
                    cost_label="$0 model/API charge",
                ),
                expires_at=expires_at,
                work_final_status=WorkItemStatus.INCOMPLETE,
                work_error_category=extracted.incomplete_reason or "quarantine_incomplete",
            )
            await self._emit_proposal_audit(sess.id, run_id, prop)
            return prop

        if not avail.reliable or not avail.candidates:
            reason = (
                ",".join(avail.blocked_reasons)
                if avail.blocked_reasons
                else "no_available_slots"
            )
            why = (
                f"No reliable proposal: {', '.join(avail.blocked_reasons)}."
                if avail.blocked_reasons
                else "No open slots fit within your configured working hours."
            )
            prop = await self._repo.save_proposal_and_finish_work_atomic(
                work_item=item,
                run_id=run_id,
                status=ProposalStatus.INCOMPLETE,
                stale_reason=reason,
                suggested_start_utc=None,
                suggested_end_utc=None,
                why_it_fits=why,
                source_context=source_refs,
                alternatives=[],
                calendar_snapshot_hash=avail.calendar_snapshot_hash,
                availability_updated_at=profile.updated_at,
                model_disclosure=ModelDisclosure(
                    tier="DETERMINISTIC",
                    provider="local",
                    model_id="c4_availability_gate",
                    cost_label="$0 model/API charge",
                ),
                expires_at=expires_at,
                work_final_status=WorkItemStatus.INCOMPLETE,
                work_error_category=reason,
            )
            await self._emit_proposal_audit(sess.id, run_id, prop)
            return prop

        # Honor the requested time before capping how many slots the model sees
        requested_at = _requested_at(item)
        shortlist = shortlist_slots(
            slots=avail.candidates,
            requested_windows=extracted.requested_windows,
            requested_at=requested_at,
            timezone=profile.timezone,
        )
        candidates = shortlist.candidates
        sent_on = requested_at.astimezone(ZoneInfo(profile.timezone)).strftime("%A %Y-%m-%d")

        # 4. Local System 1 -> System 2 cascade (strictly tool-less, zero silent cloud fallback)
        task_class = _classify_email_task_class(
            requested_windows=extracted.requested_windows,
            detected_instruction_attempt=extracted.detected_instruction_attempt,
            intent_summary=extracted.intent_summary,
        )
        outcome = await self._cascade.select_meeting_slot(
            run_id=run_id,
            step_num=2,
            task_class=task_class,
            intent_summary=extracted.intent_summary,
            requested_windows=extracted.requested_windows,
            candidates=candidates,
            timing_context=f"Email received: {sent_on}\n{_TIMING_CONTEXT[shortlist.match]}\n",
        )

        if outcome.status == "OK" and outcome.selected_slot_index is not None:
            chosen = candidates[outcome.selected_slot_index]
            alts = [c for i, c in enumerate(candidates) if i != outcome.selected_slot_index][:3]
            why = outcome.why_it_fits
            if shortlist.match == "no_open_match":
                # Stated by AgentO, never left to the model's rationale
                why = f"No open slot was found at the requested time; this is an alternative. {why}"
            nearby = soft_conflicts_on_slot_day(avail.soft_conflicts, chosen)
            if nearby:
                callout = "; ".join(c.label for c in nearby[:2])
                why = f"{why} Avoids {len(nearby)} soft conflict(s) that day: {callout}."
            prop = await self._repo.save_proposal_and_finish_work_atomic(
                work_item=item,
                run_id=run_id,
                status=ProposalStatus.ACTIVE,
                stale_reason=None,
                suggested_start_utc=chosen.start_utc,
                suggested_end_utc=chosen.end_utc,
                why_it_fits=why,
                source_context=source_refs,
                alternatives=alts,
                calendar_snapshot_hash=avail.calendar_snapshot_hash,
                availability_updated_at=profile.updated_at,
                model_disclosure=outcome.disclosure,
                expires_at=expires_at,
                work_final_status=WorkItemStatus.DONE,
            )
        elif outcome.status == "NEEDS_CLOUD":
            prop = await self._repo.save_proposal_and_finish_work_atomic(
                work_item=item,
                run_id=run_id,
                status=ProposalStatus.NEEDS_CLOUD_CONSENT,
                stale_reason="local_ambiguous_cloud_optional",
                suggested_start_utc=None,
                suggested_end_utc=None,
                why_it_fits=outcome.why_it_fits,
                source_context=source_refs,
                alternatives=candidates[:3],
                calendar_snapshot_hash=avail.calendar_snapshot_hash,
                availability_updated_at=profile.updated_at,
                model_disclosure=outcome.disclosure,
                expires_at=expires_at,
                work_final_status=WorkItemStatus.DONE,
            )
        else:
            prop = await self._repo.save_proposal_and_finish_work_atomic(
                work_item=item,
                run_id=run_id,
                status=ProposalStatus.INCOMPLETE,
                stale_reason=outcome.incomplete_reason or "local_cascade_incomplete",
                suggested_start_utc=None,
                suggested_end_utc=None,
                why_it_fits=(
                    f"Local reasoning could not produce a valid suggestion "
                    f"({outcome.incomplete_reason}); cloud was not called automatically."
                ),
                source_context=source_refs,
                alternatives=[],
                calendar_snapshot_hash=avail.calendar_snapshot_hash,
                availability_updated_at=profile.updated_at,
                model_disclosure=outcome.disclosure,
                expires_at=expires_at,
                work_final_status=WorkItemStatus.INCOMPLETE,
                work_error_category=outcome.incomplete_reason or "local_cascade_incomplete",
            )

        await self._emit_proposal_audit(sess.id, run_id, prop)
        return prop

    async def _emit_proposal_audit(
        self, session_id: str, run_id: str, prop: MeetingProposalRecord
    ) -> None:
        """Record strictly content-free proposal transition event (C7/E4)."""
        event_type = (
            AuditEventType.PROPOSAL_STALE
            if prop.status == ProposalStatus.STALE
            else AuditEventType.PROPOSAL_CREATED
        )
        await self._repo.append_audit_event(
            run_id=run_id,
            session_id=session_id,
            step_num=3,
            event_type=event_type,
            payload={
                "proposal_id": prop.id,
                "work_item_id": prop.work_item_id,
                "source_id": prop.source_id,
                "status": prop.status.value,
                "stale_reason": prop.stale_reason,
                "tier": prop.model_disclosure.tier if prop.model_disclosure else None,
            },
        )

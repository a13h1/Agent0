"""Durable single-process asyncio SyncWorker with HINT1 coalescing and backoff (C1, E2)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from agento.coordinator.availability import (
    coverage_lag_tolerance,
    normalize_calendar_event,
)
from agento.domain.errors import (
    McpAuthError,
    McpBoundaryError,
    McpInvalidCursorError,
    McpRateLimitError,
    McpSchemaDriftError,
    McpSizeLimitError,
)
from agento.domain.models import (
    CoordinatorSourceRecord,
    SourceKind,
    SourceStatus,
    SyncMode,
)
from agento.mcp.adapters import CalendarMcpAdapter, EmailMcpAdapter
from agento.mcp.client import McpClientManager, McpSourceClient
from agento.storage.repository import EVENT_RETENTION_LOOKBACK, Repository

# Sync windows start this far in the past; retention keeps ended events for the same period.
SYNC_LOOKBACK = EVENT_RETENTION_LOOKBACK
# After a long gap, email listing reaches back to the last successful sync, up to this limit.
MAX_EMAIL_CATCH_UP = timedelta(days=14)

logger = logging.getLogger("agento.sync_worker")

ClientFactory = Callable[[CoordinatorSourceRecord], Awaitable[McpSourceClient]]
WorkProcessor = Callable[[], Awaitable[int]]


class SyncWorker:
    """Single-process durable sync scheduler enforcing C1/E2/HINT1 invariants.

    Invariants:
    - At most one sync per source runs at any time.
    - Mid-sync hints latch `dirty=1` and trigger exactly ONE coalesced follow-up sync
      after the active sync finishes; proposals remain blocked while dirty or stale.
    - Wall-clock due checks run at least once every `poll_interval_seconds` (default 60s)
      so laptop sleep/wake gaps recover reliably.
    - Unchanged snapshots create zero work items, zero runs, and zero model calls.
    - Auth errors halt retries until explicit user reconnect; schema drift disables source.
    """

    def __init__(
        self,
        *,
        repo: Repository,
        mcp_manager: McpClientManager,
        client_factory: ClientFactory,
        clock: Callable[[], datetime] | None = None,
        work_processor: WorkProcessor | None = None,
        poll_interval_seconds: float = 30.0,
        base_backoff_seconds: int = 30,
        max_backoff_seconds: int = 3600,
    ) -> None:
        self._repo = repo
        self._mcp_manager = mcp_manager
        self._client_factory = client_factory
        self._clock: Callable[[], datetime] = clock or (lambda: datetime.now(UTC))
        self._work_processor = work_processor
        self._poll_interval = poll_interval_seconds
        self._base_backoff = base_backoff_seconds
        self._max_backoff = max_backoff_seconds

        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._loop_task: asyncio.Task[None] | None = None
        self._active_tasks: dict[str, asyncio.Task[int]] = {}
        # Includes tasks past their sync and now processing emails, so stop() can await them
        self._running_tasks: set[asyncio.Task[int]] = set()
        self._followup_needed: set[str] = set()
        self._sync_count_by_source: dict[str, int] = {}

    @property
    def is_running(self) -> bool:
        return self._loop_task is not None and not self._loop_task.done()

    def sync_runs_for(self, source_id: str) -> int:
        return self._sync_count_by_source.get(source_id, 0)

    async def start(self) -> None:
        if self.is_running:
            return
        await self._repo.recover_abandoned_sources()
        await self._repo.recover_abandoned_work_items()
        self._stop_event.clear()
        self._loop_task = asyncio.create_task(self._run_loop(), name="agento-sync-worker")

    async def cancel_source(self, source_id: str) -> None:
        """Cancel and await any active sync task for `source_id` before reconnect/disconnect."""
        self._followup_needed.discard(source_id)
        task = self._active_tasks.pop(source_id, None)
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(BaseException):
                await task

    async def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._loop_task is not None:
            self._loop_task.cancel()
            with contextlib.suppress(BaseException):
                await self._loop_task
            self._loop_task = None
        for task in list(self._running_tasks):
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
        self._active_tasks.clear()
        self._followup_needed.clear()

    async def request_sync(self, source_id: str) -> bool:
        """Single coalescing sync entry point (push hint, timer, app start, manual refresh).

        Returns True if a new sync task was started, or False if coalesced onto an active sync.
        """
        existing = self._active_tasks.get(source_id)
        if existing is not None and not existing.done():
            # HINT1: latch per-source dirty flag and schedule at most ONE follow-up
            self._followup_needed.add(source_id)
            await self._repo.update_coordinator_source_state(source_id, dirty=True)
            logger.info(
                "sync_transition source_id=%s phase=hint_coalesced outcome=dirty_latched",
                source_id,
            )
            return False

        task = asyncio.create_task(
            self._sync_with_followup_loop(source_id),
            name=f"sync-source-{source_id}",
        )
        self._active_tasks[source_id] = task
        self._running_tasks.add(task)
        task.add_done_callback(self._running_tasks.discard)
        self._wake_event.set()
        return True

    async def sync_source_and_wait(self, source_id: str) -> int:
        """Request sync (coalescing if already active) and await completion incl. any follow-up."""
        await self.request_sync(source_id)
        task = self._active_tasks.get(source_id)
        if task is None:
            return 0
        return await task

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self._dispatch_due_sources()
                if self._work_processor is not None:
                    await self._work_processor()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "sync_transition phase=poll_tick outcome=error error_category=%s",
                    type(exc).__name__,
                )

            self._wake_event.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake_event.wait(), timeout=self._poll_interval)

    async def _dispatch_due_sources(self) -> None:
        now = self._clock().astimezone(UTC)
        sources = await self._repo.list_coordinator_sources()
        for src in sources:
            if src.status in (
                SourceStatus.DISCONNECTED,
                SourceStatus.AUTH_ERROR,
                SourceStatus.DISABLED_FOR_REVIEW,
            ):
                continue
            if src.id in self._active_tasks and not self._active_tasks[src.id].done():
                continue
            if src.next_due_at is None:
                await self.request_sync(src.id)
                continue
            if src.consecutive_failures == 0 and (
                src.dirty or src.status in (SourceStatus.SYNCING, SourceStatus.CONNECTING)
            ):
                await self.request_sync(src.id)
                continue
            try:
                due_dt = datetime.fromisoformat(src.next_due_at).astimezone(UTC)
            except ValueError:
                await self.request_sync(src.id)
                continue
            if now >= due_dt:
                await self.request_sync(src.id)

    async def _sync_with_followup_loop(self, source_id: str) -> int:
        total_changes = 0
        try:
            while True:
                self._followup_needed.discard(source_id)
                changes = await self._sync_once(source_id)
                total_changes += changes

                src = await self._repo.get_coordinator_source(source_id)
                # A failed sync leaves `dirty` latched; retry only when next_due_at backoff allows
                if src is None or src.consecutive_failures > 0:
                    break
                # If a hint arrived during the sync (HINT1), run exactly one follow-up
                if source_id in self._followup_needed or src.dirty:
                    if src.status in (
                        SourceStatus.AUTH_ERROR,
                        SourceStatus.DISABLED_FOR_REVIEW,
                        SourceStatus.DISCONNECTED,
                    ):
                        break
                    continue
                break
        finally:
            self._active_tasks.pop(source_id, None)
            self._followup_needed.discard(source_id)

        if total_changes > 0 and self._work_processor is not None:
            await self._work_processor()
        return total_changes

    def _compute_backoff_seconds(
        self, consecutive_failures: int, *, retry_after_seconds: int | None = None
    ) -> int:
        exp_delay = min(
            self._max_backoff,
            self._base_backoff * (2 ** max(0, consecutive_failures - 1)),
        )
        if retry_after_seconds is not None and retry_after_seconds > 0:
            return min(self._max_backoff, max(retry_after_seconds, exp_delay))
        return exp_delay

    async def _sync_once(self, source_id: str) -> int:
        started = time.monotonic()
        src = await self._repo.get_coordinator_source(source_id)
        if src is None:
            return 0
        if src.status in (
            SourceStatus.AUTH_ERROR,
            SourceStatus.DISABLED_FOR_REVIEW,
            SourceStatus.DISCONNECTED,
        ):
            return 0

        self._sync_count_by_source[source_id] = self._sync_count_by_source.get(source_id, 0) + 1
        attempt_num = src.consecutive_failures + 1
        now = self._clock().astimezone(UTC)
        await self._repo.update_coordinator_source_state(
            source_id,
            status=SourceStatus.SYNCING,
            last_attempt_at=now.isoformat(),
        )

        profile = await self._repo.get_availability_profile()
        horizon_days = profile.search_horizon_days
        window_start = now - SYNC_LOOKBACK
        if src.kind == SourceKind.EMAIL and src.last_success_at is not None:
            # Mail that arrived while the app was off, asleep, or failing must still be listed
            last_success = datetime.fromisoformat(src.last_success_at).astimezone(UTC)
            window_start = max(
                now - MAX_EMAIL_CATCH_UP, min(window_start, last_success - SYNC_LOOKBACK)
            )
        window_end = now + timedelta(days=horizon_days)
        window_start_iso = window_start.isoformat()
        window_end_iso = window_end.isoformat()

        # Deltas omit unchanged events that newly entered the window, so refetch the full window
        # once real coverage trails the moving horizon too far.
        cursor = src.cursor
        if src.kind == SourceKind.CALENDAR and cursor is not None:
            covered_end = (
                datetime.fromisoformat(src.window_end_utc) if src.window_end_utc else None
            )
            if covered_end is None or window_end - covered_end > coverage_lag_tolerance(
                horizon_days
            ):
                cursor = None

        try:
            client = await self._client_factory(src)
            changes = await self._execute_adapter_sync(
                src=src,
                client=client,
                window_start_iso=window_start_iso,
                window_end_iso=window_end_iso,
                cursor=cursor,
            )
        except McpInvalidCursorError:
            # Invalid/expired cursor -> clear cursor and perform bounded full-window resync (C1)
            await self._repo.update_coordinator_source_state(
                source_id,
                status=SourceStatus.STALE,
                clear_cursor=True,
                last_error_category="invalid_cursor_resync",
            )
            await self._repo.record_sync_transition_audit(
                source_id=source_id,
                phase="sync",
                outcome="resync",
                error_category="invalid_cursor_resync",
                attempt=attempt_num,
            )
            try:
                client = await self._client_factory(src)
                changes = await self._execute_adapter_sync(
                    src=src,
                    client=client,
                    window_start_iso=window_start_iso,
                    window_end_iso=window_end_iso,
                    cursor=None,
                )
            except Exception as resync_exc:
                await self._handle_sync_failure(
                    src=src,
                    exc=resync_exc,
                    attempt_num=attempt_num,
                    started=started,
                )
                return 0
        except Exception as exc:
            await self._handle_sync_failure(
                src=src,
                exc=exc,
                attempt_num=attempt_num,
                started=started,
            )
            return 0

        duration_ms = int((time.monotonic() - started) * 1000)
        logger.info(
            "sync_transition source_id=%s phase=sync attempt=%d duration_ms=%d "
            "outcome=ok changes=%d",
            source_id,
            attempt_num,
            duration_ms,
            changes,
        )
        return changes

    async def _execute_adapter_sync(
        self,
        *,
        src: CoordinatorSourceRecord,
        client: McpSourceClient,
        window_start_iso: str,
        window_end_iso: str,
        cursor: str | None,
    ) -> int:
        now = self._clock().astimezone(UTC)
        next_due = (now + timedelta(seconds=src.reconcile_interval_seconds)).isoformat()
        # Keep dirty=True if another hint arrived while fetch was in flight (HINT1)
        if src.kind == SourceKind.CALENDAR:
            adapter = CalendarMcpAdapter(
                client=client,
                max_snapshot_bytes=src.max_snapshot_bytes,
            )
            fetched = await adapter.fetch_events(
                window_start_utc=window_start_iso,
                window_end_utc=window_end_iso,
                cursor=cursor,
            )
            synced_at = self._clock().astimezone(UTC).isoformat()
            normalized = [
                normalize_calendar_event(source_id=src.id, raw=raw_ev, synced_at=synced_at)
                for raw_ev in fetched.events
            ]
            is_delta = cursor is not None and fetched.sync_mode == SyncMode.CURSOR
            # A delta proves nothing about newly entered days: keep the last full coverage end
            covered_end_iso = (src.window_end_utc or window_end_iso) if is_delta else window_end_iso
            clear_dirty = src.id not in self._followup_needed
            return await self._repo.apply_calendar_sync_atomic(
                source_id=src.id,
                events=normalized,
                deleted_event_ids=fetched.deleted_event_ids,
                sync_mode=fetched.sync_mode,
                next_cursor=fetched.next_cursor,
                window_start_utc=window_start_iso,
                window_end_utc=covered_end_iso,
                full_window=not is_delta,
                next_due_at=next_due,
                clear_dirty=clear_dirty,
            )

        email_adapter = EmailMcpAdapter(
            client=client,
            max_snapshot_bytes=src.max_snapshot_bytes,
        )
        fetched_email = await email_adapter.fetch_changes(
            window_start_utc=window_start_iso,
            cursor=cursor,
        )
        clear_dirty = src.id not in self._followup_needed
        return await self._repo.apply_email_sync_atomic(
            source_id=src.id,
            messages=fetched_email.changed_messages,
            sync_mode=fetched_email.sync_mode,
            next_cursor=fetched_email.next_cursor,
            window_start_utc=window_start_iso,
            next_due_at=next_due,
            clear_dirty=clear_dirty,
        )

    async def _handle_sync_failure(
        self,
        *,
        src: CoordinatorSourceRecord,
        exc: Exception,
        attempt_num: int,
        started: float,
    ) -> None:
        duration_ms = int((time.monotonic() - started) * 1000)
        now = self._clock().astimezone(UTC)

        if isinstance(exc, McpSchemaDriftError):
            await self._mcp_manager.close_source(src.id)
            await self._repo.update_coordinator_source_state(
                src.id,
                status=SourceStatus.DISABLED_FOR_REVIEW,
                consecutive_failures=attempt_num,
                last_error_category="tool_schema_changed",
            )
            await self._repo.record_sync_transition_audit(
                source_id=src.id,
                phase="sync",
                outcome="disabled_for_review",
                error_category="tool_schema_changed",
                attempt=attempt_num,
            )
            logger.warning(
                "sync_transition source_id=%s phase=sync attempt=%d duration_ms=%d "
                "outcome=disabled error_category=tool_schema_changed",
                src.id,
                attempt_num,
                duration_ms,
            )
            return

        if isinstance(exc, McpAuthError):
            await self._mcp_manager.close_source(src.id)
            await self._repo.update_coordinator_source_state(
                src.id,
                status=SourceStatus.AUTH_ERROR,
                consecutive_failures=attempt_num,
                last_error_category="auth_error",
            )
            await self._repo.record_sync_transition_audit(
                source_id=src.id,
                phase="sync",
                outcome="auth_halted",
                error_category="auth_error",
                attempt=attempt_num,
            )
            logger.warning(
                "sync_transition source_id=%s phase=sync attempt=%d duration_ms=%d "
                "outcome=halted error_category=auth_error",
                src.id,
                attempt_num,
                duration_ms,
            )
            return

        if isinstance(exc, McpRateLimitError):
            backoff = self._compute_backoff_seconds(
                attempt_num, retry_after_seconds=exc.retry_after_seconds
            )
            next_due = (now + timedelta(seconds=backoff)).isoformat()
            await self._repo.update_coordinator_source_state(
                src.id,
                status=SourceStatus.STALE,
                consecutive_failures=attempt_num,
                last_error_category="rate_limit_429",
                next_due_at=next_due,
            )
            await self._repo.record_sync_transition_audit(
                source_id=src.id,
                phase="sync",
                outcome="backoff",
                error_category="rate_limit_429",
                attempt=attempt_num,
            )
            logger.warning(
                "sync_transition source_id=%s phase=sync attempt=%d duration_ms=%d "
                "outcome=backoff error_category=rate_limit_429 next_retry=%s",
                src.id,
                attempt_num,
                duration_ms,
                next_due,
            )
            return

        if isinstance(exc, McpSizeLimitError):
            error_cat = "response_size_exceeded"
        elif isinstance(exc, McpBoundaryError):
            error_cat = "mcp_boundary_error"
        else:
            error_cat = type(exc).__name__

        backoff = self._compute_backoff_seconds(attempt_num)
        next_due = (now + timedelta(seconds=backoff)).isoformat()
        await self._repo.update_coordinator_source_state(
            src.id,
            status=SourceStatus.STALE,
            consecutive_failures=attempt_num,
            last_error_category=error_cat,
            next_due_at=next_due,
        )
        await self._repo.record_sync_transition_audit(
            source_id=src.id,
            phase="sync",
            outcome="stale",
            error_category=error_cat,
            attempt=attempt_num,
        )
        logger.warning(
            "sync_transition source_id=%s phase=sync attempt=%d duration_ms=%d "
            "outcome=stale error_category=%s next_retry=%s",
            src.id,
            attempt_num,
            duration_ms,
            error_cat,
            next_due,
        )

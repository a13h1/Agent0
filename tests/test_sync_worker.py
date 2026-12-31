"""Integration tests for SyncWorker: zero-call unchanged sync, HINT1, 429, auth stop (T026)."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from agento.api.app import AppContainer
from agento.config import Settings
from agento.domain.models import SourceKind, SourceStatus, SyncMode
from agento.mcp.client import compute_tool_schema_sha256
from tests.conftest import FakeClock, FakeLocalProvider, InMemorySecretStore
from tests.fake_mcp_server import DEFAULT_TOOL_SCHEMAS

CAL_HASH = compute_tool_schema_sha256(DEFAULT_TOOL_SCHEMAS["calendar_list_events"])


async def _add_calendar_source(
    container: AppContainer,
    cmd: list[str],
    *,
    source_id: str = "src_cal",
    sync_mode: SyncMode = SyncMode.SNAPSHOT,
) -> None:
    await container.repo.create_coordinator_source(
        source_id=source_id,
        kind=SourceKind.CALENDAR,
        display_name="Primary Calendar",
        publisher="Test",
        server_version="1.0.0",
        launch_command=cmd,
        read_only_scopes=["calendar.readonly"],
        readable_data_summary="Events",
        token_storage_info="Keychain",
        allowed_tools={"calendar_list_events": CAL_HASH},
        sync_mode=sync_mode,
    )


async def test_unchanged_snapshot_triggers_zero_runs_zero_models_and_partial_never_deletes(
    tmp_settings: Settings,
    fake_clock: FakeClock,
    fake_mcp_launcher: Callable[[dict[str, Any]], tuple[Path, list[str]]],
) -> None:
    local = FakeLocalProvider()
    scenario_path, cmd = fake_mcp_launcher(
        {
            "sync_mode": "snapshot",
            "calendar_pages": [
                {
                    "sync_mode": "snapshot",
                    "events": [
                        {
                            "calendar_id": "primary",
                            "event_id": "ev_1",
                            "start_utc": "2027-01-06T17:00:00Z",
                            "end_utc": "2027-01-06T18:00:00Z",
                            "event_timezone": "America/Los_Angeles",
                            "title": "Standup",
                        }
                    ],
                }
            ],
        }
    )

    container = AppContainer(
        settings=tmp_settings,
        local_provider=local,
        secret_store=InMemorySecretStore(),
        clock=fake_clock.now,
    )
    await container.start()
    try:
        await _add_calendar_source(container, cmd)

        # First sync sees 1 new event
        changes1 = await container.sync_worker.sync_source_and_wait("src_cal")
        assert changes1 == 1
        assert len(await container.repo.list_coordinator_events(source_id="src_cal")) == 1
        work_before = await container.repo.list_work_items()
        assert len(work_before) == 1

        # Second sync with UNCHANGED snapshot -> 0 changes, 0 new work items, 0 runs, 0 model calls
        changes2 = await container.sync_worker.sync_source_and_wait("src_cal")
        assert changes2 == 0
        assert len(await container.repo.list_work_items()) == 1
        assert len(await container.repo.list_runs()) == 0
        assert len(local.calls) == 0

        # Partial multi-page failure MUST NOT delete ev_1 and MUST mark source STALE
        scenario_path.write_text(
            json.dumps(
                {
                    "sync_mode": "snapshot",
                    "fault": {"kind": "partial_page", "tool": "calendar_list_events"},
                    "calendar_pages": [
                        {"sync_mode": "snapshot", "events": [], "next_page_token": "1"},
                        {"sync_mode": "snapshot", "events": [], "next_page_token": None},
                    ],
                }
            ),
            encoding="utf-8",
        )
        changes3 = await container.sync_worker.sync_source_and_wait("src_cal")
        assert changes3 == 0
        assert len(await container.repo.list_coordinator_events(source_id="src_cal")) == 1
        src = await container.repo.get_coordinator_source("src_cal")
        assert src is not None and src.status == SourceStatus.STALE

        # Complete empty snapshot AFTER all pages succeed removes deleted event cleanly
        scenario_path.write_text(
            json.dumps(
                {
                    "sync_mode": "snapshot",
                    "calendar_pages": [
                        {"sync_mode": "snapshot", "events": [], "next_page_token": None}
                    ],
                }
            ),
            encoding="utf-8",
        )
        changes4 = await container.sync_worker.sync_source_and_wait("src_cal")
        assert changes4 == 1
        assert await container.repo.list_coordinator_events(source_id="src_cal") == []
    finally:
        await container.stop()


async def test_hint1_mid_sync_dirty_flag_triggers_single_coalesced_followup(
    tmp_path: Path,
    tmp_settings: Settings,
    fake_clock: FakeClock,
    fake_mcp_launcher: Callable[[dict[str, Any]], tuple[Path, list[str]]],
) -> None:
    entered_file = tmp_path / "entered.flag"
    release_file = tmp_path / "release.flag"
    scenario_path, cmd = fake_mcp_launcher(
        {
            "sync_mode": "snapshot",
            "pause": {
                "tool": "calendar_list_events",
                "entered_file": str(entered_file),
                "release_file": str(release_file),
            },
            "calendar_pages": [
                {
                    "sync_mode": "snapshot",
                    "events": [
                        {
                            "calendar_id": "primary",
                            "event_id": "ev_v1",
                            "start_utc": "2027-01-06T17:00:00Z",
                            "end_utc": "2027-01-06T18:00:00Z",
                            "event_timezone": "America/Los_Angeles",
                        }
                    ],
                }
            ],
        }
    )

    container = AppContainer(
        settings=tmp_settings,
        secret_store=InMemorySecretStore(),
        clock=fake_clock.now,
    )
    await container.start()
    try:
        await _add_calendar_source(container, cmd)

        # Start first sync and wait until fake MCP server is paused mid-fetch
        started = await container.sync_worker.request_sync("src_cal")
        assert started is True
        while not await asyncio.to_thread(entered_file.exists):  # noqa: ASYNC110
            await asyncio.sleep(0.02)

        # Burst of 3 mid-sync hints arrives BEFORE first sync commits -> all coalesce into dirty=1
        assert await container.sync_worker.request_sync("src_cal") is False
        assert await container.sync_worker.request_sync("src_cal") is False
        assert await container.sync_worker.request_sync("src_cal") is False

        dirty_src = await container.repo.get_coordinator_source("src_cal")
        assert dirty_src is not None and dirty_src.dirty is True

        # Update provider state for the follow-up sync and release the pause barrier
        scenario_path.write_text(
            json.dumps(
                {
                    "sync_mode": "snapshot",
                    "calendar_pages": [
                        {
                            "sync_mode": "snapshot",
                            "events": [
                                {
                                    "calendar_id": "primary",
                                    "event_id": "ev_v2",
                                    "start_utc": "2027-01-06T19:00:00Z",
                                    "end_utc": "2027-01-06T20:00:00Z",
                                    "event_timezone": "America/Los_Angeles",
                                }
                            ],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        await asyncio.to_thread(release_file.write_text, "go\n", "utf-8")

        # Wait for active sync + its single coalesced follow-up to complete
        await container.sync_worker.sync_source_and_wait("src_cal")
        # Exactly 2 runs total: the active sync + ONE coalesced follow-up (not 4!)
        assert container.sync_worker.sync_runs_for("src_cal") == 2
        final_src = await container.repo.get_coordinator_source("src_cal")
        assert final_src is not None
        assert final_src.status == SourceStatus.FRESH
        assert final_src.dirty is False
        events = await container.repo.list_coordinator_events(source_id="src_cal")
        assert [e.event_id for e in events] == ["ev_v2"]
    finally:
        await container.stop()


async def test_sync_worker_auth_stop_rate_limit_hint_and_invalid_cursor_resync(
    tmp_path: Path,
    tmp_settings: Settings,
    fake_clock: FakeClock,
    fake_mcp_launcher: Callable[[dict[str, Any]], tuple[Path, list[str]]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    call_log = tmp_path / "stop_calls.jsonl"
    scenario_path, cmd = fake_mcp_launcher(
        {
            "call_log_file": str(call_log),
            "fault": {"kind": "rate_limit", "retry_after": 120},
        }
    )
    container = AppContainer(
        settings=tmp_settings,
        secret_store=InMemorySecretStore(),
        clock=fake_clock.now,
    )
    await container.start()
    try:
        await _add_calendar_source(container, cmd, sync_mode=SyncMode.CURSOR)

        # 1. 429 rate limit honors retry_after=120 within bounded backoff
        await container.sync_worker.sync_source_and_wait("src_cal")
        src_429 = await container.repo.get_coordinator_source("src_cal")
        assert src_429 is not None
        assert src_429.status == SourceStatus.STALE
        assert src_429.last_error_category == "rate_limit_429"
        assert src_429.next_due_at is not None
        delta = (datetime.fromisoformat(src_429.next_due_at) - fake_clock.now()).total_seconds()
        assert delta >= 120

        # 2. Invalid cursor triggers bounded full resync with cursor=None and recovers FRESH
        now_dt = fake_clock.now()
        await container.repo.update_coordinator_source_state(
            "src_cal",
            cursor="expired_tok",
            window_start_utc=now_dt.isoformat(),
            window_end_utc=(now_dt + timedelta(days=14)).isoformat(),
        )
        scenario_path.write_text(
            json.dumps(
                {
                    "call_log_file": str(call_log),
                    "sync_mode": "cursor",
                    "fault": {"kind": "invalid_cursor"},
                    "calendar_pages": [
                        {
                            "sync_mode": "cursor",
                            "next_cursor": "fresh_tok",
                            "events": [
                                {
                                    "calendar_id": "primary",
                                    "event_id": "ev_resynced",
                                    "start_utc": "2027-01-06T17:00:00Z",
                                    "end_utc": "2027-01-06T18:00:00Z",
                                    "event_timezone": "America/Los_Angeles",
                                }
                            ],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        await container.sync_worker.sync_source_and_wait("src_cal")
        src_resync = await container.repo.get_coordinator_source("src_cal")
        assert src_resync is not None
        assert src_resync.status == SourceStatus.FRESH
        assert src_resync.cursor == "fresh_tok"

        # 3. Authentication failure sets AUTH_ERROR and halts ALL further retries
        scenario_path.write_text(
            json.dumps(
                {
                    "call_log_file": str(call_log),
                    "fault": {"kind": "auth_error"},
                }
            ),
            encoding="utf-8",
        )
        await container.sync_worker.sync_source_and_wait("src_cal")
        src_auth = await container.repo.get_coordinator_source("src_cal")
        assert src_auth is not None and src_auth.status == SourceStatus.AUTH_ERROR

        calls_after_auth = len(call_log.read_text(encoding="utf-8").splitlines())
        # Subsequent sync attempts make ZERO provider calls while AUTH_ERROR persists
        await container.sync_worker.sync_source_and_wait("src_cal")
        assert len(call_log.read_text(encoding="utf-8").splitlines()) == calls_after_auth
        assert "sync_transition" in caplog.text

        # T071: Content-free SYNC_TRANSITION audit events recorded with valid hash chain
        cur = await container.db.conn.execute(
            "SELECT payload_json FROM audit_events WHERE event_type = 'SYNC_TRANSITION'"
        )
        audit_payloads = [json.loads(str(r["payload_json"])) for r in await cur.fetchall()]
        outcomes = {p["outcome"] for p in audit_payloads}
        assert {"backoff", "resync", "auth_halted"}.issubset(outcomes)
        assert await container.repo.verify_audit_chain() is True
    finally:
        await container.stop()

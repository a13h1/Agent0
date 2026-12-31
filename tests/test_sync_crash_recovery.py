"""Real-subprocess crash-recovery tests across sync commit and work-item boundaries (T027)."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agento.api.app import AppContainer
from agento.config import Settings
from agento.domain.models import WorkItemStatus
from agento.mcp.client import compute_tool_schema_sha256
from tests.conftest import FakeClock, InMemorySecretStore
from tests.fake_mcp_server import DEFAULT_TOOL_SCHEMAS

CAL_HASH = compute_tool_schema_sha256(DEFAULT_TOOL_SCHEMAS["calendar_list_events"])


async def test_subprocess_kill_during_sync_and_processing_recovers_without_duplicates(
    tmp_path: Path,
    fake_clock: FakeClock,
    fake_mcp_launcher: Callable[[dict[str, Any]], tuple[Path, list[str]]],
) -> None:
    data_dir = tmp_path / "data"
    ws_dir = tmp_path / "ws"
    entered = tmp_path / "kill_entered.flag"
    release = tmp_path / "kill_release.flag"

    scenario_path, cmd = fake_mcp_launcher(
        {
            "sync_mode": "snapshot",
            "pause": {
                "tool": "calendar_list_events",
                "entered_file": str(entered),
                "release_file": str(release),
            },
            "calendar_pages": [
                {
                    "sync_mode": "snapshot",
                    "events": [
                        {
                            "calendar_id": "primary",
                            "event_id": "ev_crash_1",
                            "version_etag": "v1",
                            "start_utc": "2027-01-06T17:00:00Z",
                            "end_utc": "2027-01-06T18:00:00Z",
                            "event_timezone": "America/Los_Angeles",
                        }
                    ],
                }
            ],
        }
    )

    # 1. Spawn a real AgentO child subprocess that connects & pauses mid-sync, then SIGKILL it
    child_code = f"""
import asyncio
from pathlib import Path
from agento.api.app import AppContainer
from agento.config import Settings
from agento.domain.models import SourceKind, SyncMode
from agento.mcp.keychain import InMemorySecretStore

async def main():
    settings = Settings(workspace_dir=Path({str(ws_dir)!r}), data_dir=Path({str(data_dir)!r}))
    c = AppContainer(settings=settings, secret_store=InMemorySecretStore())
    await c.start()
    await c.repo.create_coordinator_source(
        source_id="src_cal",
        kind=SourceKind.CALENDAR,
        display_name="Primary Calendar",
        publisher="Test",
        server_version="1.0.0",
        launch_command={cmd!r},
        read_only_scopes=["calendar.readonly"],
        readable_data_summary="Events",
        token_storage_info="Keychain",
        allowed_tools={{"calendar_list_events": {CAL_HASH!r}}},
        sync_mode=SyncMode.SNAPSHOT,
    )
    await c.sync_worker.sync_source_and_wait("src_cal")
    await c.stop()

asyncio.run(main())
"""
    proc = await asyncio.create_subprocess_exec(sys.executable, "-c", child_code)
    deadline = time.monotonic() + 10.0
    while not await asyncio.to_thread(entered.exists) and time.monotonic() < deadline:  # noqa: ASYNC110, E501
        await asyncio.sleep(0.05)
    assert await asyncio.to_thread(entered.exists), "Child never reached mid-sync pause point"

    # Hard kill before commit! OS releases flock automatically.
    os.kill(proc.pid, signal.SIGKILL)
    await asyncio.wait_for(proc.wait(), timeout=5.0)

    # Remove pause so restart completes cleanly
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
                                "event_id": "ev_crash_1",
                                "version_etag": "v1",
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

    # 2. Restart cleanly in a new AppContainer: lock is free, no half-committed event exists
    settings = Settings(workspace_dir=ws_dir, data_dir=data_dir)
    restarted = AppContainer(
        settings=settings,
        secret_store=InMemorySecretStore(),
        clock=fake_clock.now,
    )
    await restarted.start()
    try:
        # Before replay, 0 partial events were committed
        assert await restarted.repo.list_coordinator_events(source_id="src_cal") == []

        # Catch-up sync commits event + exactly 1 work item
        changes = await restarted.sync_worker.sync_source_and_wait("src_cal")
        assert changes == 1
        events = await restarted.repo.list_coordinator_events(source_id="src_cal")
        assert [e.event_id for e in events] == ["ev_crash_1"]
        items = await restarted.repo.list_work_items()
        assert len(items) == 1

        # Simulate a work item left in PROCESSING at crash time -> restart resets it to PENDING
        now_iso = fake_clock.now_iso()
        async with restarted.db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO coordinator_work_items (
                    id, source_id, item_id, item_version, item_kind,
                    status, transient_body, attempt_count, created_at, updated_at
                )
                VALUES ('wrk_abandoned', 'src_cal', 'ev_abandoned', 'v1', 'email',
                        'PROCESSING', 'ephemeral body', 1, ?, ?)
                """,
                (now_iso, now_iso),
            )
    finally:
        await restarted.stop()

    # 3. Second restart recovers abandoned PROCESSING item -> PENDING and clears transient_body
    restarted2 = AppContainer(
        settings=settings,
        secret_store=InMemorySecretStore(),
        clock=fake_clock.now,
    )
    # Pause background work_processor so we can inspect the recovered PENDING state cleanly
    restarted2.sync_worker._work_processor = None  # type: ignore[attr-defined]
    await restarted2.start()
    try:
        items_after = await restarted2.repo.list_work_items()
        abandoned = [i for i in items_after if i.id == "wrk_abandoned"]
        assert len(abandoned) == 1
        assert abandoned[0].status == WorkItemStatus.PENDING
        assert abandoned[0].transient_body is None
    finally:
        await restarted2.stop()

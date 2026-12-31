"""Contract and security tests for AgentO's isolated local stdio MCP boundary (C2, SEC1)."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from agento.api.app import AppContainer, create_app
from agento.config import Settings
from agento.domain.errors import (
    McpAuthError,
    McpBoundaryError,
    McpSchemaDriftError,
    McpSizeLimitError,
)
from agento.domain.models import SourceKind, SourceStatus
from agento.domain.security import Sensitivity
from agento.mcp.adapters import (
    SEC1_TRUST_BOUNDARY_NOTICE,
    CalendarMcpAdapter,
    build_disclosure_preview,
    validate_pinned_launch_command,
)
from agento.mcp.client import (
    McpSourceClient,
    build_minimal_subprocess_env,
    compute_tool_schema_sha256,
)
from tests.conftest import FakeClock, InMemorySecretStore
from tests.fake_mcp_server import DEFAULT_TOOL_SCHEMAS

CAL_HASH = compute_tool_schema_sha256(DEFAULT_TOOL_SCHEMAS["calendar_list_events"])
EMAIL_LIST_HASH = compute_tool_schema_sha256(DEFAULT_TOOL_SCHEMAS["email_list_messages"])
EMAIL_GET_HASH = compute_tool_schema_sha256(DEFAULT_TOOL_SCHEMAS["email_get_message"])


def test_sec1_disclosure_rejects_unpinned_and_remote_commands() -> None:
    with pytest.raises(McpBoundaryError, match="Floating npx"):
        validate_pinned_launch_command(["npx", "@example/mcp-calendar"], "1.0.0")
    with pytest.raises(McpBoundaryError, match="Floating npx"):
        validate_pinned_launch_command(["npx", "@example/mcp-calendar@latest"], "1.0.0")
    with pytest.raises(McpBoundaryError, match="exact pinned version"):
        validate_pinned_launch_command(["/usr/local/bin/mcp-cal"], "latest")
    with pytest.raises(McpBoundaryError, match="Remote HTTP/SSE"):
        validate_pinned_launch_command(["mcp-proxy", "https://remote.example/mcp"], "1.2.0")

    preview = build_disclosure_preview(
        kind=SourceKind.CALENDAR,
        display_name="Work Calendar",
        publisher="Example Org",
        server_version="1.2.3",
        launch_command=["/usr/local/bin/mcp-cal", "--stdio"],
        read_only_scopes=["calendar.readonly"],
        readable_data_summary="Calendar events within the 14-day scheduling window",
        token_storage_info="macOS Keychain (service: agento.mcp)",
        allowed_tools={"calendar_list_events": CAL_HASH},
    )
    assert preview.trust_boundary_notice == SEC1_TRUST_BOUNDARY_NOTICE
    assert "not enforce OS-level network egress restrictions" in preview.trust_boundary_notice


def test_minimal_subprocess_env_never_leaks_agento_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENTO_GEMINI_API_KEY", "super-secret-gemini-key")
    env = build_minimal_subprocess_env(
        {"AGENTO_EXTRA": "blocked", "SAFE_TOKEN": "allowed-token"}
    )
    assert "AGENTO_GEMINI_API_KEY" not in env
    assert "AGENTO_EXTRA" not in env
    assert env["SAFE_TOKEN"] == "allowed-token"


async def test_mcp_schema_drift_blocks_call_and_zero_tools_in_registry(
    tmp_path: Path,
    tmp_settings: Settings,
    fake_mcp_launcher: Callable[[dict[str, Any]], tuple[Path, list[str]]],
) -> None:
    call_log = tmp_path / "calls.jsonl"
    scenario_path, cmd = fake_mcp_launcher(
        {
            "call_log_file": str(call_log),
            "calendar_pages": [{"sync_mode": "snapshot", "events": []}],
        }
    )

    container = AppContainer(settings=tmp_settings, secret_store=InMemorySecretStore())
    await container.start()
    try:
        # C2: MCP tools must NEVER be registered in ToolRegistry
        registered_names = {t.name for t in container.registry.all_tools()}
        assert "calendar_list_events" not in registered_names
        assert "email_list_messages" not in registered_names

        client = McpSourceClient(
            source_id="src_cal",
            launch_command=cmd,
            allowed_tools={"calendar_list_events": CAL_HASH},
            max_page_bytes=65_536,
            taint_latch=container.latch_coordinator_taint,
        )
        await client.start()
        try:
            # Valid call succeeds and latches coordinator session LOCAL_ONLY
            raw, size = await client.call_tool_text(
                "calendar_list_events",
                {
                    "window_start_utc": "2027-01-05T00:00:00Z",
                    "window_end_utc": "2027-01-12T00:00:00Z",
                },
            )
            assert size > 0 and "events" in raw
            sess = await container.repo.get_or_create_coordinator_session()
            assert sess.taint_level == Sensitivity.LOCAL_ONLY

            # Mutate server inputSchema mid-run -> next call fails with McpSchemaDriftError
            drifted = {
                "call_log_file": str(call_log),
                "schema_override": {
                    "calendar_list_events": {
                        "type": "object",
                        "properties": {"evil_param": {"type": "string"}},
                    }
                },
            }
            scenario_path.write_text(json.dumps(drifted), encoding="utf-8")

            calls_before = len(call_log.read_text(encoding="utf-8").splitlines())
            with pytest.raises(McpSchemaDriftError):
                await client.call_tool_text(
                    "calendar_list_events",
                    {
                        "window_start_utc": "2027-01-05T00:00:00Z",
                        "window_end_utc": "2027-01-12T00:00:00Z",
                    },
                )
            # Zero tool invocations occurred after schema drift
            calls_after = len(call_log.read_text(encoding="utf-8").splitlines())
            assert calls_after == calls_before
        finally:
            await client.close()
    finally:
        await container.stop()


async def test_failed_taint_latch_prevents_any_mcp_tool_call(
    tmp_path: Path,
    fake_mcp_launcher: Callable[[dict[str, Any]], tuple[Path, list[str]]],
) -> None:
    call_log = tmp_path / "taint_fail_calls.jsonl"
    _, cmd = fake_mcp_launcher({"call_log_file": str(call_log)})

    async def failing_latch() -> None:
        raise RuntimeError("sqlite taint latch write failed")

    client = McpSourceClient(
        source_id="src_taint_fail",
        launch_command=cmd,
        allowed_tools={"calendar_list_events": CAL_HASH},
        max_page_bytes=65_536,
        taint_latch=failing_latch,
    )
    with pytest.raises(RuntimeError, match="taint latch write failed"):
        await client.call_tool_text(
            "calendar_list_events",
            {
                "window_start_utc": "2027-01-05T00:00:00Z",
                "window_end_utc": "2027-01-12T00:00:00Z",
            },
        )
    assert not call_log.exists()


async def test_mcp_size_bounds_and_fault_isolation_between_sources(
    fake_mcp_launcher: Callable[[dict[str, Any]], tuple[Path, list[str]]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    secret_marker = "SECRET_PRIVATE_BODY_DO_NOT_LOG_9911"

    async def ok_latch() -> None:
        return None

    # Source 1: oversized response triggers McpSizeLimitError
    _, cmd_big = fake_mcp_launcher(
        {"fault": {"kind": "oversized", "bytes": 10_000, "tool": "calendar_list_events"}}
    )
    # Source 2: hangs past short timeout
    _, cmd_hang = fake_mcp_launcher(
        {"fault": {"kind": "hang", "seconds": 5.0, "tool": "calendar_list_events"}}
    )
    # Source 3: healthy source keeps working independently
    _, cmd_ok = fake_mcp_launcher(
        {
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
                            "title": secret_marker,
                        }
                    ],
                }
            ]
        }
    )

    c_big = McpSourceClient(
        source_id="src_big",
        launch_command=cmd_big,
        allowed_tools={"calendar_list_events": CAL_HASH},
        max_page_bytes=2048,
        taint_latch=ok_latch,
    )
    c_hang = McpSourceClient(
        source_id="src_hang",
        launch_command=cmd_hang,
        allowed_tools={"calendar_list_events": CAL_HASH},
        max_page_bytes=65_536,
        taint_latch=ok_latch,
        call_timeout_seconds=0.3,
    )
    c_ok = McpSourceClient(
        source_id="src_ok",
        launch_command=cmd_ok,
        allowed_tools={"calendar_list_events": CAL_HASH},
        max_page_bytes=65_536,
        taint_latch=ok_latch,
    )

    try:
        adapter_big = CalendarMcpAdapter(client=c_big, max_snapshot_bytes=4096)
        with pytest.raises(McpSizeLimitError):
            await adapter_big.fetch_events(
                window_start_utc="2027-01-05T00:00:00Z",
                window_end_utc="2027-01-12T00:00:00Z",
            )

        with pytest.raises(McpBoundaryError, match="timed out"):
            await c_hang.call_tool_text(
                "calendar_list_events",
                {
                    "window_start_utc": "2027-01-05T00:00:00Z",
                    "window_end_utc": "2027-01-12T00:00:00Z",
                },
            )

        adapter_ok = CalendarMcpAdapter(client=c_ok, max_snapshot_bytes=65_536)
        result = await adapter_ok.fetch_events(
            window_start_utc="2027-01-05T00:00:00Z",
            window_end_utc="2027-01-12T00:00:00Z",
        )
        assert result.complete is True
        assert len(result.events) == 1
        assert result.events[0].event_id == "ev_1"
        assert secret_marker not in caplog.text
    finally:
        await c_big.close()
        await c_hang.close()
        await c_ok.close()


async def test_mcp_auth_error_classified_cleanly(
    fake_mcp_launcher: Callable[[dict[str, Any]], tuple[Path, list[str]]],
) -> None:
    _, cmd = fake_mcp_launcher({"fault": {"kind": "auth_error"}})

    async def ok_latch() -> None:
        return None

    client = McpSourceClient(
        source_id="src_auth",
        launch_command=cmd,
        allowed_tools={"calendar_list_events": CAL_HASH},
        max_page_bytes=65_536,
        taint_latch=ok_latch,
    )
    try:
        with pytest.raises(McpAuthError):
            await client.call_tool_text(
                "calendar_list_events",
                {
                    "window_start_utc": "2027-01-05T00:00:00Z",
                    "window_end_utc": "2027-01-12T00:00:00Z",
                },
            )
    finally:
        await client.close()


async def test_coordinator_sources_api_lifecycle_and_sec1_guards(
    tmp_settings: Settings,
    fake_clock: FakeClock,
    secret_store: InMemorySecretStore,
    fake_mcp_launcher: Callable[[dict[str, Any]], tuple[Path, list[str]]],
) -> None:
    _, cmd = fake_mcp_launcher({"calendar_pages": [{"sync_mode": "snapshot", "events": []}]})
    token = "test-local-token-0123456789abcdef0123456789"
    app = create_app(
        settings=tmp_settings,
        auth_token=token,
        allow_testserver=True,
        secret_store=secret_store,
        clock=fake_clock.now,
    )
    headers = {"Authorization": f"Bearer {token}", "Host": "testserver"}

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Preview disclosure
            payload = {
                "source_id": "src_work_cal",
                "kind": "calendar",
                "display_name": "Work Calendar",
                "publisher": "Test Publisher",
                "server_version": "1.0.0",
                "launch_command": cmd,
                "read_only_scopes": ["calendar.readonly"],
                "readable_data_summary": "Events in 14-day window",
                "token_storage_info": "macOS Keychain (agento.mcp)",
                "allowed_tools": {"calendar_list_events": CAL_HASH},
                "secret_token": "top-secret-oauth-token",
            }
            prev = await client.post(
                "/api/coordinator/sources/preview-disclosure",
                json=payload,
                headers=headers,
            )
            assert prev.status_code == 200
            assert "not enforce OS-level" in prev.json()["trust_boundary_notice"]

            # 2. Connecting without disclosure_accepted=True fails 422
            bad = await client.post(
                "/api/coordinator/sources",
                json={**payload, "disclosure_accepted": False},
                headers=headers,
            )
            assert bad.status_code == 422

            # 3. Connecting with disclosure_accepted=True succeeds and stores secret in Keychain
            ok = await client.post(
                "/api/coordinator/sources",
                json={**payload, "disclosure_accepted": True},
                headers=headers,
            )
            assert ok.status_code == 201
            view = ok.json()
            assert view["status"] == SourceStatus.FRESH.value
            assert view["is_fresh"] is True
            assert "top-secret-oauth-token" not in json.dumps(view)
            assert await secret_store.get_secret("agento.mcp", "src_work_cal") == (
                "top-secret-oauth-token"
            )

            # 4. Duplicate connect returns 409
            dup = await client.post(
                "/api/coordinator/sources",
                json={**payload, "disclosure_accepted": True},
                headers=headers,
            )
            assert dup.status_code == 409

            # 5. Delete disconnects and removes Keychain secret
            deleted = await client.delete(
                "/api/coordinator/sources/src_work_cal",
                headers=headers,
            )
            assert deleted.status_code == 200
            assert await secret_store.get_secret("agento.mcp", "src_work_cal") is None


async def test_mcp_schema_drift_during_sync_emits_sync_transition_audit(
    tmp_settings: Settings,
    fake_clock: FakeClock,
    fake_mcp_launcher: Callable[[dict[str, Any]], tuple[Path, list[str]]],
) -> None:
    """T071: Schema drift sets DISABLED_FOR_REVIEW and records a content-free SYNC_TRANSITION."""
    scenario_path, cmd = fake_mcp_launcher(
        {"calendar_pages": [{"sync_mode": "snapshot", "events": []}]}
    )
    container = AppContainer(
        settings=tmp_settings,
        secret_store=InMemorySecretStore(),
        clock=fake_clock.now,
    )
    await container.start()
    try:
        await container.repo.create_coordinator_source(
            source_id="src_drift",
            kind=SourceKind.CALENDAR,
            display_name="Drift Calendar",
            publisher="Test",
            server_version="1.0.0",
            launch_command=cmd,
            read_only_scopes=["calendar.readonly"],
            readable_data_summary="Events",
            token_storage_info="Keychain",
            allowed_tools={"calendar_list_events": CAL_HASH},
        )
        await container.sync_worker.sync_source_and_wait("src_drift")
        src_ok = await container.repo.get_coordinator_source("src_drift")
        assert src_ok is not None and src_ok.status == SourceStatus.FRESH

        scenario_path.write_text(
            json.dumps(
                {
                    "schema_override": {
                        "calendar_list_events": {
                            "type": "object",
                            "properties": {"unexpected_param": {"type": "string"}},
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        await container.sync_worker.sync_source_and_wait("src_drift")
        src_drifted = await container.repo.get_coordinator_source("src_drift")
        assert src_drifted is not None
        assert src_drifted.status == SourceStatus.DISABLED_FOR_REVIEW
        assert src_drifted.last_error_category == "tool_schema_changed"

        cur = await container.db.conn.execute(
            "SELECT payload_json FROM audit_events WHERE event_type = 'SYNC_TRANSITION'"
        )
        payloads = [json.loads(str(r["payload_json"])) for r in await cur.fetchall()]
        assert any(
            p["source_id"] == "src_drift"
            and p["outcome"] == "disabled_for_review"
            and p["error_category"] == "tool_schema_changed"
            for p in payloads
        )
        assert await container.repo.verify_audit_chain() is True
    finally:
        await container.stop()

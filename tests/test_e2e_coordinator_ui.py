"""Playwright browser E2E tests for the Meeting Coordinator dashboard (T10 / E7)."""

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from playwright.sync_api import sync_playwright

from agento.api.app import AppContainer, create_app
from agento.config import Settings
from agento.domain.errors import ProviderUncertainDeliveryError
from agento.domain.models import ModelResponse, TokenUsage
from agento.mcp.client import compute_tool_schema_sha256
from tests.conftest import (
    FakeClock,
    FakeCloudProvider,
    FakeLocalProvider,
    InMemorySecretStore,
    secret_checking_command,
)
from tests.fake_mcp_server import DEFAULT_TOOL_SCHEMAS

CAL_HASH = compute_tool_schema_sha256(DEFAULT_TOOL_SCHEMAS["calendar_list_events"])


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextmanager
def run_live_server(
    *,
    settings: Settings,
    auth_token: str,
    local_provider: FakeLocalProvider | None = None,
    cloud_provider: FakeCloudProvider | None = None,
    secret_store: InMemorySecretStore | None = None,
    clock: FakeClock | None = None,
    container: AppContainer | None = None,
) -> Generator[str, None, None]:
    port = _free_port()
    app = create_app(
        settings=settings,
        local_provider=local_provider or FakeLocalProvider(),
        cloud_provider=cloud_provider,
        auth_token=auth_token,
        secret_store=secret_store or InMemorySecretStore(),
        clock=(clock.now if clock is not None else None),
        container=container,
    )
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.monotonic() + 10.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started, "Test uvicorn server failed to start"

    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10.0)


@pytest.mark.e2e
def test_e2e_connect_source_disclosure_and_error_states(
    tmp_path: Path,
    fake_mcp_launcher: Callable[[dict[str, Any]], tuple[Path, list[str]]],
) -> None:
    _, cmd = fake_mcp_launcher({"calendar_pages": [{"sync_mode": "snapshot", "events": []}]})
    token = "playwright-local-token-0123456789abcdef0123456789"
    settings = Settings(
        workspace_dir=tmp_path / "ws",
        data_dir=tmp_path / "data",
        gemini_api_key="",
    )

    with (
        run_live_server(settings=settings, auth_token=token) as base_url,
        sync_playwright() as p,
    ):
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        try:
            page.goto(f"{base_url}/?token={token}", wait_until="networkidle")

            # Empty state shown initially
            assert "No read-only email or calendar MCP provider is connected yet" in (
                page.locator("#mcpSourcesState").inner_text()
            )

            # Open setup form and verify floating/unsupported command shows error
            page.click("#toggleConnectSourceBtn")
            page.fill("#mcpDisplayName", "Bad Floating Server")
            page.fill("#mcpPublisher", "Example")
            page.fill("#mcpVersion", "latest")
            page.fill("#mcpLaunchCmd", json.dumps(["npx", "@example/cal"]))
            page.fill("#mcpScopes", "calendar.readonly")
            page.fill("#mcpReadableSummary", "Events")
            page.click("#previewDisclosureBtn")
            page.locator("#mcpConnectError").wait_for(state="visible")
            assert "exact pinned version" in page.locator("#mcpConnectError").inner_text()

            # Now enter a pinned valid local stdio server and review SEC1 disclosure
            page.fill("#mcpDisplayName", "Work Calendar")
            page.fill("#mcpPublisher", "Verified Calendar Org")
            page.fill("#mcpVersion", "1.2.0")
            page.fill("#mcpLaunchCmd", json.dumps(cmd))
            page.fill("#mcpScopes", "calendar.readonly")
            page.fill("#mcpReadableSummary", "14-day calendar events")
            page.fill("#mcpAllowedTools", json.dumps({"calendar_list_events": CAL_HASH}))
            page.click("#previewDisclosureBtn")

            disc = page.locator("#mcpDisclosureBox")
            disc.wait_for(state="visible")
            disc_text = disc.inner_text()
            assert "Verified Calendar Org" in disc_text
            assert "1.2.0" in disc_text
            assert "not enforce OS-level network egress restrictions" in disc_text

            # Confirm disclosure and connect
            page.click("#confirmConnectSourceBtn")
            page.locator(".coord-source-row").wait_for(state="visible")
            row_text = page.locator(".coord-source-row").inner_text()
            assert "Work Calendar" in row_text
            assert "FRESH" in row_text
            assert "calendar.readonly" in row_text

            # T073: Trigger AUTH_ERROR and verify in-app Reconnect flow restores FRESH
            cal_scenario_path_ok = Path(cmd[-1])
            cal_scenario_path_ok.write_text(
                json.dumps({"fault": {"kind": "auth_error"}}),
                encoding="utf-8",
            )
            page.locator("button[data-action='sync']").click()
            page.locator("[data-source-status='AUTH_ERROR']").wait_for(state="visible")
            cal_scenario_path_ok.write_text(
                json.dumps({"calendar_pages": [{"sync_mode": "snapshot", "events": []}]}),
                encoding="utf-8",
            )
            page.locator("button[data-action='reconnect']").click()
            page.locator("button[id^='confirmReconnectBtn-']").click()
            page.locator("[data-source-status='FRESH']").wait_for(state="visible")

            # A changed tool contract is shown for review, then pinned when accepted
            changed_schema = {
                "type": "object",
                "properties": {
                    "window_start_utc": {"type": "string"},
                    "window_end_utc": {"type": "string"},
                    "include_<b>holidays</b>": {"type": "boolean"},
                },
            }
            cal_scenario_path_ok.write_text(
                json.dumps(
                    {
                        "calendar_pages": [{"sync_mode": "snapshot", "events": []}],
                        "schema_override": {"calendar_list_events": changed_schema},
                    }
                ),
                encoding="utf-8",
            )
            page.locator("button[data-action='sync']").click()
            page.locator("[data-source-status='DISABLED_FOR_REVIEW']").wait_for(state="visible")
            page.locator("button[data-action='reconnect']").click()
            review = page.locator("[id^='reconnectTools-']")
            review.get_by_text("Changed", exact=True).wait_for(state="visible")
            assert "include_<b>holidays</b>" in review.inner_text()
            page.locator("button[id^='confirmReconnectBtn-']").click()
            page.locator("[data-source-status='FRESH']").wait_for(state="visible")
        finally:
            browser.close()


@pytest.mark.e2e
def test_e2e_availability_proposal_review_stale_update_responsive_and_a11y(
    tmp_path: Path,
    fake_mcp_launcher: Callable[[dict[str, Any]], tuple[Path, list[str]]],
) -> None:
    cal_scenario_path, cal_cmd = fake_mcp_launcher(
        {"sync_mode": "snapshot", "calendar_pages": [{"sync_mode": "snapshot", "events": []}]}
    )
    email_scenario_path, email_cmd = fake_mcp_launcher(
        {
            "sync_mode": "snapshot",
            "email_messages": [{"message_id": "msg_ui_1", "version_etag": "v1"}],
            "email_bodies": {
                "msg_ui_1": "SECRET_E2E_BODY_DO_NOT_ANNOUNCE Can we meet for 30 min tomorrow?"
            },
        }
    )
    email_list_hash = compute_tool_schema_sha256(DEFAULT_TOOL_SCHEMAS["email_list_messages"])
    email_get_hash = compute_tool_schema_sha256(DEFAULT_TOOL_SCHEMAS["email_get_message"])

    from agento.domain.models import ModelResponse, TokenUsage

    local = FakeLocalProvider(
        [
            ModelResponse(
                provider="local",
                model_id="qwen3.6:35b-a3b",
                is_local=True,
                content=json.dumps(
                    {
                        "intent_summary": "30-minute sync tomorrow",
                        "requested_windows": ["tomorrow morning"],
                        "participants": ["Alex"],
                        "duration_minutes": 30,
                        "detected_instruction_attempt": False,
                    }
                ),
                usage=TokenUsage(input_tokens=40, output_tokens=20),
            ),
            ModelResponse(
                provider="local",
                model_id="qwen3.6:35b-a3b",
                is_local=True,
                content=json.dumps(
                    {
                        "selected_slot_index": 0,
                        "why_it_fits": "Open 30m slot within configured PST working hours.",
                        "needs_cloud": False,
                    }
                ),
                usage=TokenUsage(input_tokens=60, output_tokens=25),
            ),
        ]
    )

    token = "playwright-m3-token-0123456789abcdef0123456789"
    settings = Settings(
        workspace_dir=tmp_path / "ws",
        data_dir=tmp_path / "data",
        gemini_api_key="",
    )
    clock = FakeClock()

    with (
        run_live_server(
            settings=settings,
            auth_token=token,
            local_provider=local,
            clock=clock,
        ) as base_url,
        sync_playwright() as p,
    ):
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        try:
            page.goto(f"{base_url}/?token={token}", wait_until="networkidle")

            # 1. Before configuring availability, workspace blocks proposals & links to settings
            ws_text = page.locator("#proposalWorkspaceState").inner_text()
            assert "Availability rules are not configured" in ws_text

            # Configure availability rules in UI
            page.fill("#availTimezone", "America/Los_Angeles")
            page.fill("#availStart", "09:00")
            page.fill("#availEnd", "17:00")
            page.click("#saveAvailabilityBtn")
            page.locator("#availStatusMsg").wait_for(state="visible")
            assert "Saved (America/Los_Angeles)" in page.locator("#availStatusMsg").inner_text()

            # Connect calendar + email sources via authenticated page fetch
            page.evaluate(
                """async ({calCmd, emailCmd, calHash, emailListHash, emailGetHash}) => {
                    await fetch('/api/coordinator/sources', {
                        method: 'POST',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({
                            source_id: 'src_cal',
                            kind: 'calendar',
                            display_name: 'Primary Calendar',
                            publisher: 'Test',
                            server_version: '1.0.0',
                            launch_command: calCmd,
                            read_only_scopes: ['calendar.readonly'],
                            readable_data_summary: 'Events',
                            token_storage_info: 'Keychain',
                            allowed_tools: {calendar_list_events: calHash},
                            disclosure_accepted: true,
                        }),
                    });
                    await fetch('/api/coordinator/sources', {
                        method: 'POST',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({
                            source_id: 'src_mail',
                            kind: 'email',
                            display_name: 'Work Mail',
                            publisher: 'Test',
                            server_version: '1.0.0',
                            launch_command: emailCmd,
                            read_only_scopes: ['mail.readonly'],
                            readable_data_summary: 'Messages',
                            token_storage_info: 'Keychain',
                            allowed_tools: {
                                email_list_messages: emailListHash,
                                email_get_message: emailGetHash,
                            },
                            disclosure_accepted: true,
                        }),
                    });
                }""",
                {
                    "calCmd": cal_cmd,
                    "emailCmd": email_cmd,
                    "calHash": CAL_HASH,
                    "emailListHash": email_list_hash,
                    "emailGetHash": email_get_hash,
                },
            )

            # 2. Refresh proposals and verify proposal-first D27 headings & zero RED1 feedback UI
            page.click("#refreshProposalsBtn")
            page.locator("[data-proposal-status='ACTIVE']").wait_for(state="visible")
            full_ws = page.locator("#proposalWorkspaceSection").inner_text()
            assert "Suggested meeting" in full_ws
            assert "Why it fits" in full_ws
            assert "Source context" in full_ws
            assert "Other times" in full_ws
            assert "$0 model/API charge" in full_ws
            assert "Not useful" not in full_ws  # RED1 excluded

            # Live status region must NOT announce private email body text
            live_text = page.locator("#coordLiveStatus").inner_text()
            assert "SECRET_E2E_BODY_DO_NOT_ANNOUNCE" not in live_text

            # 3. Calendar changes while review is open -> proposal is STALE until recomputed.
            # The mail server fails first, so the recompute has to wait for its retry time.
            email_scenario = json.loads(email_scenario_path.read_text(encoding="utf-8"))
            email_scenario_path.write_text(
                json.dumps(
                    {**email_scenario, "fault": {"tool": "email_get_message", "kind": "rate_limit"}}
                ),
                encoding="utf-8",
            )
            for content in (
                {
                    "intent_summary": "30 min sync",
                    "requested_windows": ["tomorrow morning"],
                    "duration_minutes": 30,
                },
                {"selected_slot_index": 0, "why_it_fits": "Next open time.", "needs_cloud": False},
            ):
                local.push(
                    ModelResponse(
                        provider="local",
                        model_id="qwen3.6:35b-a3b",
                        is_local=True,
                        content=json.dumps(content),
                    )
                )
            cal_scenario_path.write_text(
                json.dumps(
                    {
                        "sync_mode": "snapshot",
                        "calendar_pages": [
                            {
                                "sync_mode": "snapshot",
                                "events": [
                                    {
                                        "calendar_id": "primary",
                                        "event_id": "ev_new_conflict",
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
            page.evaluate(
                "async () => { await fetch("
                "'/api/coordinator/sources/src_cal/sync', {method: 'POST'}); }"
            )
            page.wait_for_timeout(800)
            page.click("#refreshProposalsBtn")
            page.locator("[data-proposal-status='STALE']").wait_for(state="visible")
            assert "Stale proposal" in page.locator("#proposalWorkspaceSection").inner_text()

            # Mail recovers and the retry is due -> a new time replaces the conflicting one
            email_scenario_path.write_text(json.dumps(email_scenario), encoding="utf-8")
            clock.advance(minutes=2)
            page.evaluate(
                "async () => { await fetch("
                "'/api/coordinator/sources/src_mail/sync', {method: 'POST'}); }"
            )
            page.wait_for_timeout(800)
            page.click("#refreshProposalsBtn")
            page.locator("[data-proposal-status='ACTIVE']").wait_for(state="visible")
            assert "2027-01-06T18:00:00+00:00" in page.locator(
                "#proposalWorkspaceSection"
            ).inner_text()

            # 4. Keyboard tablist navigation (ArrowRight, Home, End)
            page.locator("#tabBtn-run").focus()
            page.keyboard.press("ArrowRight")
            assert page.locator("#tabBtn-approvals").get_attribute("aria-selected") == "true"
            page.keyboard.press("End")
            assert page.locator("#tabBtn-metrics").get_attribute("aria-selected") == "true"
            page.keyboard.press("Home")
            assert page.locator("#tabBtn-run").get_attribute("aria-selected") == "true"

            # 5. Responsive layout (desktop 1280, tablet 768, phone 375) -> zero horizontal scroll
            for width in (1280, 768, 375):
                page.set_viewport_size({"width": width, "height": 844})
                page.click("#refreshProposalsBtn")
                page.wait_for_timeout(150)
                has_overflow = page.evaluate(
                    "() => document.documentElement.scrollWidth > window.innerWidth + 1"
                )
                assert has_overflow is False, f"Horizontal scroll overflow at width={width}"

            # 6. Verify >=16px workspace body font and >=44x44 touch targets
            metrics = page.evaluate(
                """() => {
                    const ws = document.getElementById('coordinatorWorkspace');
                    const fontSize = parseFloat(getComputedStyle(ws).fontSize);
                    const btn = document.getElementById('saveAvailabilityBtn');
                    const rect = btn.getBoundingClientRect();
                    return { fontSize, btnW: rect.width, btnH: rect.height };
                }"""
            )
            assert metrics["fontSize"] >= 16.0
            assert metrics["btnW"] >= 44.0 and metrics["btnH"] >= 44.0
        finally:
            browser.close()


@pytest.mark.e2e
def test_e2e_cloud_preview_consent_and_redacted_egress_history(
    tmp_path: Path,
    fake_mcp_launcher: Callable[[dict[str, Any]], tuple[Path, list[str]]],
) -> None:
    """T059 + T067: Cloud release preview, double-click/decline/expiry/back-nav/UNKNOWN & 503."""
    _, cal_cmd = fake_mcp_launcher(
        {"sync_mode": "snapshot", "calendar_pages": [{"sync_mode": "snapshot", "events": []}]}
    )
    _, email_cmd = fake_mcp_launcher(
        {
            "sync_mode": "snapshot",
            "email_messages": [{"message_id": "msg_ambig", "version_etag": "v1"}],
            "email_bodies": {
                "msg_ambig": "SECRET_CLOUD_E2E_CANARY Maybe next week or later depending on team?"
            },
        }
    )
    email_list_hash = compute_tool_schema_sha256(DEFAULT_TOOL_SCHEMAS["email_list_messages"])
    email_get_hash = compute_tool_schema_sha256(DEFAULT_TOOL_SCHEMAS["email_get_message"])

    local = FakeLocalProvider(
        [
            ModelResponse(
                provider="local",
                model_id="qwen3.6:35b-a3b",
                is_local=True,
                content=json.dumps(
                    {
                        "intent_summary": "Maybe meet next week or later depending on team",
                        "requested_windows": ["next week", "later", "flexible"],
                        "participants": ["Sam"],
                        "duration_minutes": 30,
                        "detected_instruction_attempt": False,
                    }
                ),
                usage=TokenUsage(input_tokens=40, output_tokens=20),
            ),
            ModelResponse(
                provider="local",
                model_id="qwen3.6:35b-a3b",
                is_local=True,
                content=json.dumps(
                    {
                        "selected_slot_index": None,
                        "why_it_fits": "Ambiguous multi-person timing requires review.",
                        "needs_cloud": True,
                    }
                ),
                usage=TokenUsage(input_tokens=50, output_tokens=20),
            ),
        ]
    )
    cloud = FakeCloudProvider(
        [
            ModelResponse(
                provider="gemini",
                model_id="gemini-2.5-flash-lite",
                is_local=False,
                content="Cloud recommends Tuesday 9am PT.",
                usage=TokenUsage(input_tokens=80, output_tokens=20),
                cost_microusd=90,
            ),
            ProviderUncertainDeliveryError("read timeout during cloud dispatch"),
        ]
    )

    token = "playwright-m4-token-0123456789abcdef0123456789"
    settings = Settings(
        workspace_dir=tmp_path / "ws",
        data_dir=tmp_path / "data",
        gemini_api_key="test-key",
    )
    clock = FakeClock()
    container = AppContainer(
        settings=settings,
        local_provider=local,
        cloud_provider=cloud,
        secret_store=InMemorySecretStore(),
        clock=clock.now,
    )

    with (
        run_live_server(settings=settings, auth_token=token, container=container) as base_url,
        sync_playwright() as p,
    ):
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        try:
            page.goto(f"{base_url}/?token={token}", wait_until="networkidle")

            # Configure availability and connect calendar + ambiguous email source
            page.fill("#availTimezone", "America/Los_Angeles")
            page.fill("#availStart", "09:00")
            page.fill("#availEnd", "17:00")
            page.click("#saveAvailabilityBtn")
            page.locator("#availStatusMsg").wait_for(state="visible")

            page.evaluate(
                """async ({calCmd, emailCmd, calHash, emailListHash, emailGetHash}) => {
                    await fetch('/api/coordinator/sources', {
                        method: 'POST',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({
                            source_id: 'src_cal',
                            kind: 'calendar',
                            display_name: 'Primary Calendar',
                            publisher: 'Test',
                            server_version: '1.0.0',
                            launch_command: calCmd,
                            read_only_scopes: ['calendar.readonly'],
                            readable_data_summary: 'Events',
                            token_storage_info: 'Keychain',
                            allowed_tools: {calendar_list_events: calHash},
                            disclosure_accepted: true,
                        }),
                    });
                    await fetch('/api/coordinator/sources', {
                        method: 'POST',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({
                            source_id: 'src_mail',
                            kind: 'email',
                            display_name: 'Work Mail',
                            publisher: 'Test',
                            server_version: '1.0.0',
                            launch_command: emailCmd,
                            read_only_scopes: ['mail.readonly'],
                            readable_data_summary: 'Messages',
                            token_storage_info: 'Keychain',
                            allowed_tools: {
                                email_list_messages: emailListHash,
                                email_get_message: emailGetHash,
                            },
                            disclosure_accepted: true,
                        }),
                    });
                }""",
                {
                    "calCmd": cal_cmd,
                    "emailCmd": email_cmd,
                    "calHash": CAL_HASH,
                    "emailListHash": email_list_hash,
                    "emailGetHash": email_get_hash,
                },
            )

            # Wait for NEEDS_CLOUD_CONSENT proposal and prepare exact cloud preview
            page.click("#refreshProposalsBtn")
            needs_loc = page.locator("[data-proposal-status='NEEDS_CLOUD_CONSENT']")
            needs_loc.wait_for(state="visible")
            proposal_id = needs_loc.get_attribute("data-proposal-id")
            assert proposal_id is not None

            # Nil/empty candidate via API returns 422 with zero egress
            empty_status = page.evaluate(
                """async (pid) => {
                    const r = await fetch(`/api/coordinator/proposals/${pid}/cloud-preview`, {
                        method: 'POST',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({prompt_excerpt: '   '}),
                    });
                    return r.status;
                }""",
                proposal_id,
            )
            assert empty_status == 422
            assert len(cloud.sent_bodies) == 0

            # Open inline Cloud release preview and verify exact payload JSON + live countdown
            page.click("#prepareCloudPreviewBtn")
            page.locator("#cloudExactPayloadPre").wait_for(state="visible")
            assert "remaining" in page.locator("#cloudExpiryCountdown").inner_text()
            preview_json_str = page.locator("#cloudExactPayloadPre").inner_text()

            # Rapid double-click Approve -> dispatches ONCE and matches preview byte-for-byte
            page.evaluate(
                """() => {
                    const btn = document.getElementById('approveCloudConsentBtn');
                    btn.click();
                    btn.click();
                }"""
            )
            page.locator("#cloudDecisionOutcome").get_by_text("COMPLETED").wait_for(state="visible")
            assert len(cloud.sent_bodies) == 1
            assert (
                json.dumps(cloud.sent_bodies[0], sort_keys=True, ensure_ascii=False)
                == preview_json_str
            )

            # Decline sends zero requests
            page.click("#refreshProposalsBtn")
            page.locator("#prepareCloudPreviewBtn").wait_for(state="visible")
            page.click("#prepareCloudPreviewBtn")
            page.locator("#denyCloudConsentBtn").wait_for(state="visible")
            page.click("#denyCloudConsentBtn")
            page.locator("#cloudDecisionOutcome").get_by_text("Declined").wait_for(state="visible")
            assert len(cloud.sent_bodies) == 1

            # Mutation mismatch returns 409 and sends zero requests
            mismatch_status = page.evaluate(
                """async (pid) => {
                    const p = await fetch(`/api/coordinator/proposals/${pid}/cloud-preview`, {
                        method: 'POST',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({}),
                    }).then(r => r.json());
                    const d = await fetch(`/api/cloud-consents/${p.consent_id}/decide`, {
                        method: 'POST',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({
                            decision: 'APPROVE',
                            expected_payload_sha256: '0'.repeat(64),
                            expected_provider: p.provider,
                            expected_model_id: p.model_id,
                            expected_quoted_max_microusd: p.quoted_max_microusd,
                        }),
                    });
                    return d.status;
                }""",
                proposal_id,
            )
            assert mismatch_status == 409
            assert len(cloud.sent_bodies) == 1

            # Expired preview cannot dispatch (server enforces 15m expiry with 409 & zero egress)
            page.click("#refreshProposalsBtn")
            page.locator("#prepareCloudPreviewBtn").wait_for(state="visible")
            page.click("#prepareCloudPreviewBtn")
            page.locator("#approveCloudConsentBtn").wait_for(state="visible")
            clock.advance(minutes=16)
            page.click("#approveCloudConsentBtn")
            page.locator("#cloudDecisionOutcome").get_by_text("expired").wait_for(state="visible")
            assert len(cloud.sent_bodies) == 1

            # The calendar is now older than its freshness limit; cloud help returns once synced
            page.evaluate(
                """async () => {
                    await fetch('/api/coordinator/sources/src_cal/sync', {method: 'POST'});
                }"""
            )
            page.wait_for_function(
                """async () => {
                    const r = await fetch('/api/coordinator/proposals');
                    return (await r.json()).sources_fresh;
                }"""
            )

            # Browser back/bfcache pageshow invalidates an open preview so it cannot dispatch
            page.click("#refreshProposalsBtn")
            page.locator("#prepareCloudPreviewBtn").wait_for(state="visible")
            page.click("#prepareCloudPreviewBtn")
            page.locator("#approveCloudConsentBtn").wait_for(state="visible")
            page.evaluate(
                "() => window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))"
            )
            page.locator("#cloudPreviewContainer").get_by_text("expired").wait_for(state="visible")
            assert len(cloud.sent_bodies) == 1

            # T075: Live client-side 15m expiry timer transitions UI to expired with zero egress
            page.click("#refreshProposalsBtn")
            page.locator("#prepareCloudPreviewBtn").wait_for(state="visible")
            page.click("#prepareCloudPreviewBtn")
            page.locator("#cloudExpiryCountdown").wait_for(state="visible")
            page.evaluate("() => { activeCloudDeadlineMs = Date.now() + 200; }")
            page.locator("#cloudPreviewContainer").get_by_text("15-minute limit reached").wait_for(
                state="visible"
            )
            assert len(cloud.sent_bodies) == 1

            # UNKNOWN timeout outcome renders clear warning and zero auto-retry
            page.click("#refreshProposalsBtn")
            page.locator("#prepareCloudPreviewBtn").wait_for(state="visible")
            page.click("#prepareCloudPreviewBtn")
            page.locator("#approveCloudConsentBtn").wait_for(state="visible")
            page.click("#approveCloudConsentBtn")
            page.locator("#cloudDecisionOutcome").get_by_text("UNKNOWN delivery").wait_for(
                state="visible"
            )
            assert len(cloud.sent_bodies) == 2

            # T067: Cloud Egress Ledger tab shows SCRUBBED, SHA-256, RET1 caveat & WAL warning
            container.wal_checkpoint_warning = "SQLite WAL checkpoint busy (log=3, checkpointed=1)"
            page.click("#tabBtn-egress")
            page.locator("#egressTableBody").get_by_text("SCRUBBED").first.wait_for(state="visible")
            egress_text = page.locator("#tab-egress").inner_text()
            assert "SCRUBBED" in egress_text
            assert "SHA-256:" in egress_text
            assert "UNKNOWN" in egress_text
            assert "SECRET_CLOUD_E2E_CANARY" not in egress_text
            assert "backups" in page.locator("#egressRetentionNotice").inner_text().lower()
            assert "SQLite WAL checkpoint busy" in page.locator("#egressWalWarning").inner_text()

            # T067: 503 scrub migration failure renders explicit error state (NOT empty history)
            container.scrub_migration_ready = False
            container.scrub_migration_error = "simulated v3 scrub error"
            page.click("#tabBtn-run")
            page.click("#tabBtn-egress")
            page.locator("#egressErrorBanner").wait_for(state="visible")
            err_text = page.locator("#egressErrorBanner").inner_text()
            assert "migration" in err_text.lower() or "scrub" in err_text.lower()
            assert "0 outbound cloud calls" not in page.locator("#egressTableBody").inner_text()
        finally:
            browser.close()


def test_e2e_usable_suggestion_first_and_review_retry_with_new_secret(
    tmp_path: Path,
    fake_mcp_launcher: Callable[[dict[str, Any]], tuple[Path, list[str]]],
) -> None:
    scenario_path, base_cmd = fake_mcp_launcher({})
    secret_file = tmp_path / "expected_secret"
    secret_file.write_text("old", encoding="utf-8")
    cmd = secret_checking_command(base_cmd, secret_file)
    token = "playwright-review-token-0123456789abcdef01234"
    settings = Settings(
        workspace_dir=tmp_path / "ws", data_dir=tmp_path / "data", gemini_api_key=""
    )

    def proposal(pid: str, status: str, reason: str | None) -> dict[str, Any]:
        return {
            "id": pid,
            "status": status,
            "stale_reason": reason,
            "suggested_start_utc": f"2027-01-06T17:00:00+00:00#{pid}",
            "suggested_end_utc": "2027-01-06T17:30:00+00:00",
            "why_it_fits": f"why {pid}",
            "source_context": [],
            "alternatives": [],
            "model_disclosure": None,
        }

    workspace = {
        "availability_configured": True,
        "sources_fresh": True,
        "stale_sources": [],
        "checked_at": "2027-01-05T16:00:00+00:00",
        "proposals": [
            proposal("good", "ACTIVE", None),
            proposal("passed", "STALE", "suggested_time_passed"),
            proposal("replaced", "STALE", "superseded_version"),
        ],
    }
    with run_live_server(settings=settings, auth_token=token) as base_url, sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        try:
            page.route(
                "**/api/coordinator/proposals",
                lambda route: route.fulfill(json=workspace),
            )
            page.goto(f"{base_url}/?token={token}", wait_until="networkidle")
            page.click("#refreshProposalsBtn")
            page.locator("[data-proposal-id='good']").wait_for(state="visible")
            assert page.locator("#otherProposals li").count() == 1
            page.click("[data-select-proposal='passed']")
            page.locator("[data-proposal-id='passed']").wait_for(state="visible")
            text = page.locator("#proposalWorkspaceState").inner_text()
            assert "already passed" in text and "refresh sync" not in text

            status = page.evaluate(
                """async (body) => (await fetch('/api/coordinator/sources', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify(body),
                })).status""",
                {
                    "source_id": "src_cal",
                    "kind": "calendar",
                    "display_name": "Calendar",
                    "publisher": "Test",
                    "server_version": "1.0.0",
                    "launch_command": cmd,
                    "read_only_scopes": ["calendar.readonly"],
                    "readable_data_summary": "Events",
                    "token_storage_info": "Keychain",
                    "allowed_tools": {"calendar_list_events": CAL_HASH},
                    "secret_token": "old",
                    "disclosure_accepted": True,
                },
            )
            assert status == 201
            # The tool changes, then the secret expires while the source awaits review
            scenario_path.write_text(
                json.dumps({"schema_override": {"calendar_list_events": {"type": "object"}}}),
                encoding="utf-8",
            )
            page.evaluate(
                """async () => { await fetch('/api/coordinator/sources/src_cal/reconnect', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: '{}',
                }); }"""
            )
            secret_file.write_text("new", encoding="utf-8")
            page.reload(wait_until="networkidle")
            page.click("[data-action='reconnect']")
            retry = page.locator("[data-action='retry-review']")
            retry.wait_for(state="visible")
            assert page.locator("#confirmReconnectBtn-src_cal").is_disabled()
            page.fill("#reconnectSecret-src_cal", "new")
            retry.click()
            page.locator("#reconnectTools-src_cal").get_by_text("Changed").wait_for()
            page.click("#confirmReconnectBtn-src_cal")
            page.locator("[data-action='reconnect']").wait_for(state="detached")
        finally:
            browser.close()

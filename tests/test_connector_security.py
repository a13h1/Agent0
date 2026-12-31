"""Connector security: no launch before consent, and no secrets in process arguments."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from collections.abc import AsyncGenerator, Callable, Generator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from agento.api.app import AppContainer, create_app
from agento.config import Settings
from agento.domain.errors import SecretStoreError
from agento.mcp.keychain import MAX_SECRET_LENGTH, MacOSKeychainSecretStore
from tests.conftest import FakeClock, InMemorySecretStore, secret_checking_command

TOKEN = "test-local-token-0123456789abcdef0123456789"
SOURCES = "/api/coordinator/sources"


@pytest.fixture
def app(
    tmp_settings: Settings, fake_clock: FakeClock, secret_store: InMemorySecretStore
) -> FastAPI:
    return create_app(
        settings=tmp_settings,
        auth_token=TOKEN,
        allow_testserver=True,
        secret_store=secret_store,
        clock=fake_clock.now,
    )


@pytest.fixture
async def client(app: FastAPI) -> AsyncGenerator[httpx.AsyncClient, None]:
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as http,
    ):
        yield http


def _payload(cmd: list[str], **extra: Any) -> dict[str, Any]:
    return {
        "source_id": "src_cal",
        "kind": "calendar",
        "display_name": "Calendar",
        "publisher": "Test",
        "server_version": "1.0.0",
        "launch_command": cmd,
        "read_only_scopes": ["calendar.readonly"],
        "readable_data_summary": "Events",
        "token_storage_info": "Keychain",
        "inspect_live_tools": True,
        **extra,
    }


async def test_server_is_not_launched_until_disclosure_is_accepted(
    client: httpx.AsyncClient, tmp_path: Path
) -> None:
    marker = tmp_path / "launched"
    cmd = [sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"]

    preview = await client.post(f"{SOURCES}/preview-disclosure", json=_payload(cmd))
    assert preview.status_code == 200
    assert preview.json()["tools_pinned_on_connect"] == ["calendar_list_events"]
    refused = await client.post(SOURCES, json=_payload(cmd))
    assert refused.status_code == 422
    invalid = await client.post(
        SOURCES, json=_payload(cmd, disclosure_accepted=True, read_only_scopes=[" "])
    )
    assert invalid.status_code == 422
    assert not marker.exists()

    # Control: acceptance does launch it (and this non-MCP command is then rejected)
    accepted = await client.post(SOURCES, json=_payload(cmd, disclosure_accepted=True))
    assert accepted.status_code == 422
    assert marker.exists()


async def test_only_required_tools_are_pinned_after_acceptance(
    app: FastAPI,
    client: httpx.AsyncClient,
    fake_mcp_launcher: Callable[[dict[str, Any]], tuple[Path, list[str]]],
) -> None:
    _, cmd = fake_mcp_launcher({"extra_tools": [{"name": "calendar_delete_event"}]})
    ok = await client.post(SOURCES, json=_payload(cmd, disclosure_accepted=True))
    assert ok.status_code == 201 and ok.json()["is_fresh"] is True
    container: AppContainer = app.state.container
    source = await container.repo.get_coordinator_source("src_cal")
    assert source is not None
    assert list(source.allowed_tools) == ["calendar_list_events"]

    _, bad_cmd = fake_mcp_launcher({"omit_tools": ["calendar_list_events"]})
    bad = await client.post(
        SOURCES, json=_payload(bad_cmd, source_id="src_bad", disclosure_accepted=True)
    )
    assert bad.status_code == 422 and "missing required tools" in bad.json()["detail"]


async def test_failed_secret_storage_leaves_no_source_behind(
    client: httpx.AsyncClient,
    secret_store: InMemorySecretStore,
    fake_mcp_launcher: Callable[[dict[str, Any]], tuple[Path, list[str]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fail(service: str, account: str, secret: str) -> None:
        raise SecretStoreError("cannot store")

    monkeypatch.setattr(secret_store, "set_secret", fail)
    _, cmd = fake_mcp_launcher({})
    resp = await client.post(
        SOURCES, json=_payload(cmd, disclosure_accepted=True, secret_token="s3cret")
    )
    assert resp.status_code == 422
    assert (await client.get(SOURCES)).json() == []


@pytest.fixture
def temp_keychain(tmp_path: Path) -> Generator[str, None, None]:
    path = str(tmp_path / "agento-test.keychain-db")
    security = MacOSKeychainSecretStore.SECURITY_BIN
    subprocess.run([security, "create-keychain", "-p", "test", path], check=True)  # noqa: S603
    try:
        subprocess.run([security, "unlock-keychain", "-p", "test", path], check=True)  # noqa: S603
        yield path
    finally:
        subprocess.run([security, "delete-keychain", path], check=True)  # noqa: S603


@pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS Keychain")
async def test_keychain_secret_roundtrips_without_process_arguments(
    temp_keychain: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    argv: list[str] = []
    real_exec = asyncio.create_subprocess_exec

    async def recording_exec(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        argv.extend(args)
        return await real_exec(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", recording_exec)
    store = MacOSKeychainSecretStore(keychain_path=temp_keychain)
    awkward = "tok \"quoted\" 'x' \\ $HOME"
    longest = "L" * MAX_SECRET_LENGTH
    for secret in (awkward, longest):  # The second write also covers updating an item
        await store.set_secret("agento.mcp", "src_cal", secret)
        assert await store.get_secret("agento.mcp", "src_cal") == secret
        assert not any(secret in arg or secret.encode().hex() in arg for arg in argv)

    await store.delete_secret("agento.mcp", "src_cal")
    assert await store.get_secret("agento.mcp", "src_cal") is None


@pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS Keychain")
async def test_keychain_rejects_unsafe_input_and_reports_failed_writes(tmp_path: Path) -> None:
    store = MacOSKeychainSecretStore(keychain_path=str(tmp_path / "missing.keychain-db"))
    for account, secret in (
        ("src", "x" * (MAX_SECRET_LENGTH + 1)),
        ("src", "line\nbreak"),
        ("src\ndelete-keychain", "secret"),
        ("src", "valid-but-keychain-is-missing"),
    ):
        with pytest.raises(SecretStoreError) as err:
            await store.set_secret("agento.mcp", account, secret)
        assert secret not in str(err.value)


async def test_duplicate_connect_keeps_the_first_requests_secret(
    client: httpx.AsyncClient,
    secret_store: InMemorySecretStore,
    fake_mcp_launcher: Callable[[dict[str, Any]], tuple[Path, list[str]]],
) -> None:
    _, cmd = fake_mcp_launcher({})
    responses = await asyncio.gather(
        *[
            client.post(SOURCES, json=_payload(cmd, disclosure_accepted=True, secret_token=token))
            for token in ("first", "second")
        ]
    )
    assert [r.status_code for r in responses] == [201, 409]
    assert await secret_store.get_secret("agento.mcp", "src_cal") == "first"


async def test_changed_tool_can_be_reviewed_and_repinned(
    client: httpx.AsyncClient,
    fake_mcp_launcher: Callable[[dict[str, Any]], tuple[Path, list[str]]],
) -> None:
    scenario_path, cmd = fake_mcp_launcher({})
    assert (
        await client.post(SOURCES, json=_payload(cmd, disclosure_accepted=True))
    ).status_code == 201
    review_url = f"{SOURCES}/src_cal/review-tools"
    assert (await client.post(review_url)).status_code == 409

    schema = {"type": "object", "properties": {"window_start_utc": {"type": "string"}}}
    scenario_path.write_text(
        json.dumps({"schema_override": {"calendar_list_events": schema}}), encoding="utf-8"
    )
    # Without a review, reconnecting keeps the old contract and stays disabled
    unreviewed = await client.post(f"{SOURCES}/src_cal/reconnect", json={})
    assert unreviewed.json()["status"] == "DISABLED_FOR_REVIEW"

    (tool,) = (await client.post(review_url)).json()
    assert (tool["name"], tool["changed"], tool["input_schema"]) == (
        "calendar_list_events",
        True,
        schema,
    )
    wrong = await client.post(
        f"{SOURCES}/src_cal/reconnect", json={"allowed_tools": {"calendar_delete_event": "x"}}
    )
    assert wrong.status_code == 422
    accepted = await client.post(
        f"{SOURCES}/src_cal/reconnect",
        json={"allowed_tools": {tool["name"]: tool["schema_sha256"]}},
    )
    assert accepted.json()["status"] == "FRESH"


async def test_review_accepts_a_new_secret_without_storing_it(
    client: httpx.AsyncClient,
    secret_store: InMemorySecretStore,
    tmp_path: Path,
    fake_mcp_launcher: Callable[[dict[str, Any]], tuple[Path, list[str]]],
) -> None:
    scenario_path, base_cmd = fake_mcp_launcher({})
    secret_file = tmp_path / "expected_secret"
    secret_file.write_text("old", encoding="utf-8")
    payload = _payload(
        secret_checking_command(base_cmd, secret_file),
        disclosure_accepted=True,
        secret_token="old",
    )
    assert (await client.post(SOURCES, json=payload)).status_code == 201
    scenario_path.write_text(
        json.dumps({"schema_override": {"calendar_list_events": {"type": "object"}}}),
        encoding="utf-8",
    )
    drifted = await client.post(f"{SOURCES}/src_cal/reconnect", json={})
    assert drifted.json()["status"] == "DISABLED_FOR_REVIEW"
    secret_file.write_text("new", encoding="utf-8")

    review_url = f"{SOURCES}/src_cal/review-tools"
    expired = await client.post(review_url)
    assert expired.status_code == 422 and "TaskGroup" not in expired.json()["detail"]
    reviewed = await client.post(review_url, json={"secret_token": "new"})
    assert reviewed.status_code == 200 and reviewed.json()[0]["changed"] is True
    assert await secret_store.get_secret("agento.mcp", "src_cal") == "old"

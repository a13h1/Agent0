"""Shared pytest fixtures, fake clock, in-memory secrets, and deterministic fake providers."""

from __future__ import annotations

import json
import sys
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from agento.config import Settings
from agento.domain.models import ChatMessage, ModelResponse, TokenUsage


class FakeClock:
    """Deterministic controllable UTC clock for expiry, staleness, and backoff tests."""

    def __init__(self, initial: datetime | None = None) -> None:
        self._now = initial or datetime(2027, 1, 5, 16, 0, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self._now

    def now_iso(self) -> str:
        return self._now.isoformat()

    def advance(self, *, seconds: float = 0, minutes: float = 0, hours: float = 0) -> datetime:
        self._now = self._now + timedelta(seconds=seconds, minutes=minutes, hours=hours)
        return self._now

    def set(self, dt: datetime) -> None:
        self._now = dt.astimezone(UTC)


class InMemorySecretStore:
    """Test double matching the Keychain SecretStore protocol."""

    def __init__(self) -> None:
        self._secrets: dict[tuple[str, str], str] = {}

    async def set_secret(self, service: str, account: str, secret: str) -> None:
        self._secrets[(service, account)] = secret

    async def get_secret(self, service: str, account: str) -> str | None:
        return self._secrets.get((service, account))

    async def delete_secret(self, service: str, account: str) -> None:
        self._secrets.pop((service, account), None)


@dataclass
class RecordedCall:
    model_id: str
    messages: list[ChatMessage]
    tools: list[dict[str, Any]]


class FakeLocalProvider:
    """Deterministic local Tier-0 provider backed by a queued response script."""

    provider_name = "fake_local"
    is_local = True

    def __init__(self, responses: list[ModelResponse | Exception] | None = None) -> None:
        self._queue: deque[ModelResponse | Exception] = deque(responses or [])
        self.calls: list[RecordedCall] = []

    def push(self, response: ModelResponse | Exception) -> None:
        self._queue.append(response)

    async def complete(
        self,
        *,
        model_id: str,
        messages: list[ChatMessage],
        tools: list[dict[str, Any]],
    ) -> ModelResponse:
        self.calls.append(
            RecordedCall(model_id=model_id, messages=list(messages), tools=list(tools))
        )
        if not self._queue:
            return ModelResponse(
                provider=self.provider_name,
                model_id=model_id,
                is_local=True,
                content="default local reply",
                usage=TokenUsage(input_tokens=20, output_tokens=10),
                cost_microusd=0,
            )
        item = self._queue.popleft()
        if isinstance(item, Exception):
            raise item
        return item.model_copy(
            update={"model_id": model_id, "provider": self.provider_name, "is_local": True}
        )


class FakeCloudProvider:
    """Deterministic cloud provider compatible with CloudEgressGate."""

    provider_name = "gemini"
    is_local = False
    destination_host = "generativelanguage.googleapis.com"

    def __init__(
        self,
        responses: list[ModelResponse | Exception] | None = None,
        *,
        http_status: int = 200,
    ) -> None:
        self._queue: deque[ModelResponse | Exception] = deque(responses or [])
        self._http_status = http_status
        self.calls: list[RecordedCall] = []
        self.sent_bodies: list[dict[str, Any]] = []

    def push(self, response: ModelResponse | Exception) -> None:
        self._queue.append(response)

    def build_request_body(
        self,
        *,
        model_id: str,
        messages: list[ChatMessage],
        tools: list[dict[str, Any]],
        max_output_tokens: int | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": model_id,
            "messages": [m.model_dump() for m in messages],
            "tool_names": [t["function"]["name"] for t in tools],
        }
        if max_output_tokens is not None:
            body["generationConfig"] = {"maxOutputTokens": max_output_tokens, "temperature": 0.1}
        return body

    async def send_prepared_request(
        self,
        *,
        model_id: str,
        body: dict[str, Any],
    ) -> tuple[int, ModelResponse]:
        self.sent_bodies.append(body)
        if not self._queue:
            resp = ModelResponse(
                provider=self.provider_name,
                model_id=model_id,
                is_local=False,
                content="default gemini reply",
                usage=TokenUsage(input_tokens=100, output_tokens=50),
                cost_microusd=150,
            )
            return self._http_status, resp
        item = self._queue.popleft()
        if isinstance(item, Exception):
            raise item
        resp = item.model_copy(
            update={"model_id": model_id, "provider": self.provider_name, "is_local": False}
        )
        return self._http_status, resp

    async def complete(
        self,
        *,
        model_id: str,
        messages: list[ChatMessage],
        tools: list[dict[str, Any]],
    ) -> ModelResponse:
        self.calls.append(
            RecordedCall(model_id=model_id, messages=list(messages), tools=list(tools))
        )
        body = self.build_request_body(model_id=model_id, messages=messages, tools=tools)
        _, resp = await self.send_prepared_request(model_id=model_id, body=body)
        return resp


@pytest.fixture
def fake_clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def secret_store() -> InMemorySecretStore:
    return InMemorySecretStore()


@pytest.fixture
def fake_mcp_launcher(tmp_path: Path) -> Callable[[dict[str, Any]], tuple[Path, list[str]]]:
    """Create a scenario JSON file and pinned launch command for tests/fake_mcp_server.py."""
    server_script = Path(__file__).with_name("fake_mcp_server.py").resolve()
    counter = 0

    def _make(scenario: dict[str, Any]) -> tuple[Path, list[str]]:
        nonlocal counter
        counter += 1
        scenario_path = tmp_path / f"mcp_scenario_{counter}.json"
        scenario_path.write_text(json.dumps(scenario, sort_keys=True), encoding="utf-8")
        cmd = [sys.executable, str(server_script), "--scenario", str(scenario_path)]
        return scenario_path, cmd

    return _make


@pytest.fixture
def tmp_settings(tmp_path: Path) -> Settings:
    return Settings(
        workspace_dir=tmp_path / "workspace",
        data_dir=tmp_path / "data",
        gemini_api_key="test-key-unused",
        default_run_budget_microusd=50_000,
        daily_global_budget_microusd=100_000,
    )


def secret_checking_command(base_cmd: list[str], secret_file: Path) -> list[str]:
    """Wrap a fake MCP launch command so it exits unless given the secret in secret_file."""
    code = (
        "import os, sys; "
        "os.environ.get('MCP_SOURCE_SECRET') == open(sys.argv[1]).read() or sys.exit(1); "
        "os.execv(sys.argv[2], sys.argv[2:])"
    )
    return [sys.executable, "-c", code, str(secret_file), *base_cmd]

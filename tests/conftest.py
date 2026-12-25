"""Shared pytest fixtures and deterministic fake LLM providers."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from agento.config import Settings
from agento.domain.models import ChatMessage, ModelResponse, TokenUsage


@dataclass
class RecordedCall:
    model_id: str
    messages: list[ChatMessage]
    tools: list[dict[str, Any]]


class FakeLocalProvider:
    """Deterministic local Tier-0 provider backed by a queued response script."""

    provider_name = "fake_local"
    is_local = True

    def __init__(self, responses: list[ModelResponse] | None = None) -> None:
        self._queue: deque[ModelResponse] = deque(responses or [])
        self.calls: list[RecordedCall] = []

    def push(self, response: ModelResponse) -> None:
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
        resp = self._queue.popleft()
        return resp.model_copy(
            update={"model_id": model_id, "provider": self.provider_name, "is_local": True}
        )


class FakeCloudProvider:
    """Deterministic cloud provider compatible with CloudEgressGate."""

    provider_name = "gemini"
    is_local = False
    destination_host = "generativelanguage.googleapis.com"

    def __init__(self, responses: list[ModelResponse] | None = None) -> None:
        self._queue: deque[ModelResponse] = deque(responses or [])
        self.calls: list[RecordedCall] = field(default_factory=list)  # type: ignore[assignment]
        self.calls = []
        self.sent_bodies: list[dict[str, Any]] = []

    def push(self, response: ModelResponse) -> None:
        self._queue.append(response)

    def build_request_body(
        self,
        *,
        model_id: str,
        messages: list[ChatMessage],
        tools: list[dict[str, Any]],
    ) -> dict[str, Any]:
        return {
            "model": model_id,
            "messages": [m.model_dump() for m in messages],
            "tool_names": [t["function"]["name"] for t in tools],
        }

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
        else:
            resp = self._queue.popleft().model_copy(
                update={"model_id": model_id, "provider": self.provider_name, "is_local": False}
            )
        return 200, resp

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
def tmp_settings(tmp_path: Path) -> Settings:
    return Settings(
        workspace_dir=tmp_path / "workspace",
        data_dir=tmp_path / "data",
        gemini_api_key="test-key-unused",
        default_run_budget_microusd=50_000,
        daily_global_budget_microusd=100_000,
    )

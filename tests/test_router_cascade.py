"""Tests for hybrid router cascading, loop breaking, and Gemini adapter accounting."""

from __future__ import annotations

import httpx

from agento.api.app import AppContainer
from agento.config import Settings
from agento.domain.models import (
    AuditEventType,
    ChatMessage,
    ModelResponse,
    RunStatus,
    TokenUsage,
    ToolCallRequest,
)
from agento.domain.security import Sensitivity
from agento.providers.gemini import GeminiProvider
from tests.conftest import FakeCloudProvider, FakeLocalProvider


async def test_cloud_ok_schema_failure_retries_locally_then_cascades_to_gemini(
    tmp_settings: Settings,
) -> None:
    local = FakeLocalProvider(
        [
            # Attempt 1: invalid schema
            ModelResponse(
                provider="local", model_id="t0", is_local=True, raw_parse_error="bad json 1"
            ),
            # Attempt 2 (1x local repair retry): still invalid
            ModelResponse(
                provider="local", model_id="t0", is_local=True, raw_parse_error="bad json 2"
            ),
        ]
    )
    cloud = FakeCloudProvider(
        [
            ModelResponse(
                provider="gemini",
                model_id="gemini-2.5-flash",
                is_local=False,
                content="Solved cleanly by Gemini Flash!",
                usage=TokenUsage(input_tokens=500, cached_input_tokens=100, output_tokens=80),
                cost_microusd=320,
            )
        ]
    )
    container = AppContainer(settings=tmp_settings, local_provider=local, cloud_provider=cloud)
    await container.start()
    try:
        session = await container.repo.create_session(
            title="Cascade Test", taint_level=Sensitivity.CLOUD_OK
        )
        run = await container.orchestrator.create_and_start_run(
            session_id=session.id, user_prompt="Answer a public question", background=False
        )
        assert run.status == RunStatus.COMPLETED
        assert run.final_response == "Solved cleanly by Gemini Flash!"
        assert run.spent_microusd == 320

        # 2 local attempts (initial + 1 retry) + 1 Gemini cascade
        assert len(local.calls) == 2
        assert len(cloud.sent_bodies) == 1

        egress = await container.repo.list_egress()
        assert len(egress) == 1
        assert egress[0].destination_host == "generativelanguage.googleapis.com"
        assert egress[0].cost_microusd == 320
        assert egress[0].http_status == 200

        events = await container.repo.list_audit_events(run.id)
        assert any(e.event_type == AuditEventType.ESCALATION for e in events)
    finally:
        await container.stop()


async def test_loop_circuit_breaker_escalates_repeated_tool_call(tmp_settings: Settings) -> None:
    tmp_settings.resolved_workspace_dir.mkdir(parents=True, exist_ok=True)
    local = FakeLocalProvider(
        [
            # Step 1: calls workspace_list -> taints session LOCAL_ONLY
            ModelResponse(
                provider="local",
                model_id="t0",
                is_local=True,
                tool_calls=[ToolCallRequest(id="c1", name="workspace_list", arguments={})],
            ),
            # Step 2: repeats identical workspace_list -> loop breaker escalates to T0_STRONG
            ModelResponse(
                provider="local",
                model_id="t0",
                is_local=True,
                tool_calls=[ToolCallRequest(id="c2", name="workspace_list", arguments={})],
            ),
            # Step 3 (on T0_STRONG): finishes cleanly
            ModelResponse(
                provider="local",
                model_id="t0-strong",
                is_local=True,
                content="The workspace is currently empty.",
            ),
        ]
    )
    container = AppContainer(settings=tmp_settings, local_provider=local, cloud_provider=None)
    await container.start()
    try:
        session = await container.repo.create_session(title="Loop Test")
        run = await container.orchestrator.create_and_start_run(
            session_id=session.id, user_prompt="List workspace", background=False
        )
        assert run.status == RunStatus.COMPLETED
        assert local.calls[-1].model_id == tmp_settings.tier0_strong_model
        events = await container.repo.list_audit_events(run.id)
        escalations = [e for e in events if e.event_type == AuditEventType.ESCALATION]
        assert len(escalations) == 1
        assert "Repeated identical tool call" in str(escalations[0].payload["reason"])
    finally:
        await container.stop()


async def test_gemini_adapter_parses_cached_and_thinking_tokens(tmp_settings: Settings) -> None:
    captured_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.update(dict(request.headers))
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [{"text": "Gemini reply"}],
                        }
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 1000,
                    "cachedContentTokenCount": 400,
                    "candidatesTokenCount": 100,
                    "thoughtsTokenCount": 50,
                },
            },
        )

    provider = GeminiProvider(settings=tmp_settings, transport=httpx.MockTransport(handler))
    resp = await provider.complete(
        model_id="gemini-2.5-flash",
        messages=[
            ChatMessage(role="system", content="Be concise."),
            ChatMessage(role="user", content="Hi"),
        ],
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "demo",
                    "description": "Demo tool",
                    "parameters": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {"q": {"type": "string"}},
                    },
                },
            }
        ],
    )
    assert captured_headers.get("x-goog-api-key") == "test-key-unused"
    assert resp.content == "Gemini reply"
    assert resp.usage.input_tokens == 1000
    assert resp.usage.cached_input_tokens == 400
    assert resp.usage.output_tokens == 150
    # 600 uncached * 0.30 + 400 cached * 0.075 + 150 out * 2.50 = 180 + 30 + 375 = 585 microusd
    assert resp.cost_microusd == 585

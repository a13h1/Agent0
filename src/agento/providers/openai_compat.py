"""Local OpenAI-compatible LLM adapter for Ollama (MLX) and mlx-lm servers."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, cast

import httpx

from agento.domain.errors import ProviderError
from agento.domain.models import ChatMessage, ModelResponse, TokenUsage, ToolCallRequest


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return cast(dict[str, Any], value)
    return {}


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return cast(list[Any], value)
    return []


class LocalOpenAICompatProvider:
    """Talks strictly to a local OpenAI-compatible server (Ollama or mlx-lm)."""

    provider_name = "local_openai_compat"
    is_local = True

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str = "local-unused",
        num_ctx: int = 12288,
        timeout_seconds: float = 120.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._num_ctx = num_ctx
        self._timeout = timeout_seconds
        self._transport = transport

    def _serialize_messages(self, messages: list[ChatMessage]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for msg in messages:
            if msg.role == "tool":
                out.append(
                    {
                        "role": "tool",
                        "tool_call_id": msg.tool_call_id or "call_unknown",
                        "content": msg.content,
                    }
                )
            elif msg.role == "assistant" and msg.tool_calls:
                out.append(
                    {
                        "role": "assistant",
                        "content": msg.content or None,
                        "tool_calls": [
                            {
                                "id": tc.id,
                                "type": "function",
                                "function": {
                                    "name": tc.name,
                                    "arguments": json.dumps(tc.arguments),
                                },
                            }
                            for tc in msg.tool_calls
                        ],
                    }
                )
            else:
                out.append({"role": msg.role, "content": msg.content})
        return out

    async def complete(
        self,
        *,
        model_id: str,
        messages: list[ChatMessage],
        tools: list[dict[str, Any]],
    ) -> ModelResponse:
        body: dict[str, Any] = {
            "model": model_id,
            "messages": self._serialize_messages(messages),
            "temperature": 0.1,
            "options": {"num_ctx": self._num_ctx},
        }
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"

        started = time.monotonic()
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout, transport=self._transport
            ) as client:
                resp = await client.post(
                    f"{self._base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {self._api_key}"},
                    json=body,
                )
                resp.raise_for_status()
                data = _as_dict(resp.json())
        except httpx.HTTPError as exc:
            raise ProviderError(f"Local LLM request failed ({self._base_url}): {exc}") from exc

        latency_ms = int((time.monotonic() - started) * 1000)
        return self._parse_response(model_id=model_id, data=data, latency_ms=latency_ms)

    def _parse_response(
        self, *, model_id: str, data: dict[str, Any], latency_ms: int
    ) -> ModelResponse:
        choices = _as_list(data.get("choices"))
        if not choices:
            raise ProviderError("Local LLM returned empty choices.")

        first = _as_dict(choices[0])
        message = _as_dict(first.get("message"))
        content = str(message.get("content") or "")
        raw_tool_calls = _as_list(message.get("tool_calls"))
        parsed_calls: list[ToolCallRequest] = []
        parse_error: str | None = None

        for raw_tc in raw_tool_calls:
            tc = _as_dict(raw_tc)
            fn = _as_dict(tc.get("function"))
            name = str(fn.get("name") or "")
            tc_id = str(tc.get("id") or f"call_{uuid.uuid4().hex[:8]}")
            raw_args = fn.get("arguments")
            if isinstance(raw_args, dict):
                parsed_calls.append(
                    ToolCallRequest(id=tc_id, name=name, arguments=_as_dict(raw_args))
                )
            elif isinstance(raw_args, str):
                try:
                    loaded: Any = json.loads(raw_args) if raw_args.strip() else {}
                    if not isinstance(loaded, dict):
                        parse_error = f"Tool {name} arguments must be a JSON object."
                        parsed_calls.append(
                            ToolCallRequest(
                                id=tc_id, name=name, arguments={}, raw_arguments=raw_args
                            )
                        )
                    else:
                        parsed_calls.append(
                            ToolCallRequest(
                                id=tc_id,
                                name=name,
                                arguments=_as_dict(loaded),
                                raw_arguments=raw_args,
                            )
                        )
                except json.JSONDecodeError as exc:
                    parse_error = f"Invalid JSON for tool {name}: {exc}"
                    parsed_calls.append(
                        ToolCallRequest(id=tc_id, name=name, arguments={}, raw_arguments=raw_args)
                    )
            else:
                parsed_calls.append(ToolCallRequest(id=tc_id, name=name, arguments={}))

        usage_raw = _as_dict(data.get("usage"))
        prompt_details = _as_dict(usage_raw.get("prompt_tokens_details"))
        usage = TokenUsage(
            input_tokens=int(usage_raw.get("prompt_tokens") or 0),
            cached_input_tokens=int(prompt_details.get("cached_tokens") or 0),
            output_tokens=int(usage_raw.get("completion_tokens") or 0),
        )

        return ModelResponse(
            provider=self.provider_name,
            model_id=model_id,
            is_local=True,
            content=content,
            tool_calls=parsed_calls,
            usage=usage,
            latency_ms=latency_ms,
            cost_microusd=0,
            raw_parse_error=parse_error,
        )

    async def health_check(self) -> tuple[bool, str]:
        """Check if the local OpenAI-compatible server responds to /models."""
        try:
            async with httpx.AsyncClient(timeout=3.0, transport=self._transport) as client:
                resp = await client.get(f"{self._base_url}/models")
                if resp.status_code == 200:
                    return True, "reachable"
                return False, f"HTTP {resp.status_code}"
        except httpx.HTTPError as exc:
            return False, str(exc)

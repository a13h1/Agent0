"""Loopback-only local adapter for the System 1 fast decision tier candidate (D24, D30)."""

from __future__ import annotations

import time
from typing import Any, cast
from urllib.parse import urlparse

import httpx

from agento.domain.errors import ProviderError
from agento.domain.models import ChatMessage, ModelResponse, TokenUsage

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


class SystemOneLocalProvider:
    """Tool-less loopback HTTP adapter for the System 1 local model (`system-one`/MiniCPM5)."""

    provider_name = "system_one_local"
    is_local = True

    def __init__(
        self,
        *,
        base_url: str = "http://127.0.0.1:11435/v1",
        timeout_seconds: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        parsed = urlparse(base_url.strip())
        hostname = (parsed.hostname or "").lower()
        if parsed.scheme not in ("http", "https") or hostname not in _LOOPBACK_HOSTS:
            raise ProviderError(
                f"System 1 endpoint must be loopback-only (got {base_url!r})."
            )
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout_seconds
        self._transport = transport

    async def complete(
        self,
        *,
        model_id: str,
        messages: list[ChatMessage],
        tools: list[dict[str, Any]],
    ) -> ModelResponse:
        # Coordinator System 1 tier is strictly tool-less (D30)
        del tools
        payload: dict[str, Any] = {
            "model": model_id,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "temperature": 0.0,
            "stream": False,
        }
        started = time.monotonic()
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout, transport=self._transport
            ) as client:
                resp = await client.post(
                    f"{self._base_url}/chat/completions",
                    json=payload,
                )
                resp.raise_for_status()
                data = cast(dict[str, Any], resp.json())
        except Exception as exc:
            raise ProviderError(f"System 1 local endpoint unavailable: {exc}") from exc

        latency_ms = int((time.monotonic() - started) * 1000)
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ProviderError("System 1 local endpoint returned no choices.")
        first = cast(dict[str, Any], choices[0])
        msg = cast(dict[str, Any], first.get("message") or {})
        content = str(msg.get("content") or "").strip()
        usage_raw = cast(dict[str, Any], data.get("usage") or {})
        usage = TokenUsage(
            input_tokens=int(usage_raw.get("prompt_tokens") or 0),
            output_tokens=int(usage_raw.get("completion_tokens") or 0),
        )
        return ModelResponse(
            provider=self.provider_name,
            model_id=model_id,
            is_local=True,
            content=content,
            tool_calls=[],
            usage=usage,
            latency_ms=latency_ms,
            cost_microusd=0,
        )

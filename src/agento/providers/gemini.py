"""Google AI Studio Gemini REST API adapter with exact cached & thinking token accounting."""

from __future__ import annotations

import time
import uuid
from typing import Any, cast
from urllib.parse import urlparse

import httpx

from agento.config import Settings
from agento.domain.errors import (
    CloudQuoteUnavailableError,
    ProviderError,
    ProviderUncertainDeliveryError,
)
from agento.domain.models import ChatMessage, ModelResponse, TokenUsage, ToolCallRequest
from agento.providers.base import calculate_cost_microusd


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return cast(dict[str, Any], value)
    return {}


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return cast(list[Any], value)
    return []


def _sanitize_gemini_schema(node: Any) -> Any:
    """Remove JSON Schema fields unsupported by Gemini functionDeclarations."""
    if isinstance(node, dict):
        typed = cast(dict[str, Any], node)
        cleaned: dict[str, Any] = {}
        for k, v in typed.items():
            if k in ("additionalProperties", "$schema", "title", "default"):
                continue
            cleaned[k] = _sanitize_gemini_schema(v)
        return cleaned
    if isinstance(node, list):
        items = cast(list[Any], node)
        return [_sanitize_gemini_schema(item) for item in items]
    return node


class GeminiProvider:
    """Thin httpx adapter for Google AI Studio (generativelanguage.googleapis.com)."""

    provider_name = "gemini"
    is_local = False

    def __init__(
        self,
        *,
        settings: Settings,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._base_url = settings.gemini_base_url.rstrip("/")
        self._api_key = settings.gemini_api_key
        self._timeout = settings.cloud_timeout_seconds
        self._transport = transport
        parsed = urlparse(self._base_url)
        self.destination_host = parsed.netloc or "generativelanguage.googleapis.com"

    @property
    def is_configured(self) -> bool:
        return bool(self._api_key.strip())

    def build_request_body(
        self,
        *,
        model_id: str,
        messages: list[ChatMessage],
        tools: list[dict[str, Any]],
        max_output_tokens: int | None = None,
    ) -> dict[str, Any]:
        del model_id  # model_id goes in the endpoint URL
        system_parts: list[dict[str, str]] = []
        contents: list[dict[str, Any]] = []

        for msg in messages:
            if msg.role == "system":
                if msg.content:
                    system_parts.append({"text": msg.content})
            elif msg.role == "user":
                contents.append({"role": "user", "parts": [{"text": msg.content}]})
            elif msg.role == "assistant":
                parts: list[dict[str, Any]] = []
                if msg.content:
                    parts.append({"text": msg.content})
                for tc in msg.tool_calls:
                    parts.append({"functionCall": {"name": tc.name, "args": tc.arguments}})
                if parts:
                    contents.append({"role": "model", "parts": parts})
            elif msg.role == "tool":
                contents.append(
                    {
                        "role": "user",
                        "parts": [
                            {
                                "functionResponse": {
                                    "name": msg.tool_name or "tool",
                                    "response": {"output": msg.content},
                                }
                            }
                        ],
                    }
                )

        gen_cfg: dict[str, Any] = {"temperature": 0.1}
        if max_output_tokens is not None:
            if max_output_tokens <= 0:
                raise CloudQuoteUnavailableError(
                    "maxOutputTokens must be a positive integer to bound cloud response cost."
                )
            gen_cfg["maxOutputTokens"] = int(max_output_tokens)
        body: dict[str, Any] = {
            "contents": contents,
            "generationConfig": gen_cfg,
        }
        if system_parts:
            body["systemInstruction"] = {"parts": system_parts}

        if tools:
            declarations: list[dict[str, Any]] = []
            for t in tools:
                fn = _as_dict(t.get("function"))
                declarations.append(
                    {
                        "name": str(fn.get("name") or ""),
                        "description": str(fn.get("description") or ""),
                        "parameters": _sanitize_gemini_schema(_as_dict(fn.get("parameters"))),
                    }
                )
            body["tools"] = [{"functionDeclarations": declarations}]

        return body

    async def send_prepared_request(
        self,
        *,
        model_id: str,
        body: dict[str, Any],
    ) -> tuple[int, ModelResponse]:
        if not self.is_configured:
            raise ProviderError(
                "Gemini API key not configured. Set AGENTO_GEMINI_API_KEY in .env."
            )

        url = f"{self._base_url}/models/{model_id}:generateContent"
        started = time.monotonic()
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout, transport=self._transport
            ) as client:
                resp = await client.post(
                    url,
                    headers={
                        "x-goog-api-key": self._api_key,
                        "Content-Type": "application/json",
                    },
                    json=body,
                )
                status_code = resp.status_code
                resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code >= 500:
                raise ProviderUncertainDeliveryError(
                    f"Gemini HTTP {exc.response.status_code} (delivery/billing uncertain): "
                    f"{exc.response.text[:400]}"
                ) from exc
            raise ProviderError(
                f"Gemini HTTP {exc.response.status_code}: {exc.response.text[:400]}"
            ) from exc
        except (
            httpx.TimeoutException,
            httpx.RemoteProtocolError,
            httpx.ReadError,
            httpx.WriteError,
            httpx.CloseError,
        ) as exc:
            # Delivery and billing are uncertain after request may have left localhost (C5)
            raise ProviderUncertainDeliveryError(
                f"Gemini delivery uncertain after transport interruption: {exc}"
            ) from exc
        except httpx.HTTPError as exc:
            raise ProviderError(f"Gemini request failed: {exc}") from exc

        latency_ms = int((time.monotonic() - started) * 1000)
        # Gemini accepted the request (2xx), so an unusable body may still have been billed (C5)
        try:
            data = _as_dict(resp.json())
            parsed = self._parse_response(model_id=model_id, data=data, latency_ms=latency_ms)
        except (ProviderError, ValueError, TypeError) as exc:
            raise ProviderUncertainDeliveryError(
                f"Gemini accepted the request (HTTP {status_code}) but returned an unusable "
                f"response; billing is uncertain: {type(exc).__name__}"
            ) from exc
        return status_code, parsed

    async def complete(
        self,
        *,
        model_id: str,
        messages: list[ChatMessage],
        tools: list[dict[str, Any]],
    ) -> ModelResponse:
        body = self.build_request_body(model_id=model_id, messages=messages, tools=tools)
        _, response = await self.send_prepared_request(model_id=model_id, body=body)
        return response

    def _parse_response(
        self, *, model_id: str, data: dict[str, Any], latency_ms: int
    ) -> ModelResponse:
        candidates = _as_list(data.get("candidates"))
        if not candidates:
            raise ProviderError("Gemini returned no candidates.")

        first = _as_dict(candidates[0])
        content_obj = _as_dict(first.get("content"))
        parts = _as_list(content_obj.get("parts"))
        text_chunks: list[str] = []
        tool_calls: list[ToolCallRequest] = []

        for raw_part in parts:
            part = _as_dict(raw_part)
            text_val = part.get("text")
            if isinstance(text_val, str) and text_val:
                text_chunks.append(text_val)
            elif "functionCall" in part:
                fc = _as_dict(part.get("functionCall"))
                args = _as_dict(fc.get("args"))
                tool_calls.append(
                    ToolCallRequest(
                        id=f"gem_{uuid.uuid4().hex[:10]}",
                        name=str(fc.get("name") or ""),
                        arguments=args,
                    )
                )

        meta = _as_dict(data.get("usageMetadata"))
        input_tokens = int(meta.get("promptTokenCount") or 0)
        cached_tokens = int(meta.get("cachedContentTokenCount") or 0)
        candidates_tokens = int(meta.get("candidatesTokenCount") or 0)
        thoughts_tokens = int(meta.get("thoughtsTokenCount") or 0)
        usage = TokenUsage(
            input_tokens=input_tokens,
            cached_input_tokens=cached_tokens,
            output_tokens=candidates_tokens + thoughts_tokens,
        )

        pricing = self._settings.get_pricing(model_id, is_local=False)
        cost_microusd = calculate_cost_microusd(usage, pricing)

        return ModelResponse(
            provider=self.provider_name,
            model_id=model_id,
            is_local=False,
            content="\n".join(text_chunks).strip(),
            tool_calls=tool_calls,
            usage=usage,
            latency_ms=latency_ms,
            cost_microusd=cost_microusd,
        )

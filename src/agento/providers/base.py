"""Base LLM provider protocol and exact integer microdollar cost calculation."""

from __future__ import annotations

from typing import Any, Protocol

from agento.config import ModelPricing
from agento.domain.models import ChatMessage, ModelResponse, TokenUsage


def calculate_cost_microusd(usage: TokenUsage, pricing: ModelPricing) -> int:
    """Compute exact cost in integer microdollars (1 USD = 1_000_000 microusd)."""
    uncached_in = max(0, usage.input_tokens - usage.cached_input_tokens)
    cached_in = max(0, usage.cached_input_tokens)
    out_tok = max(0, usage.output_tokens)

    total_scaled = (
        uncached_in * pricing.input_per_1m_microusd
        + cached_in * pricing.cached_input_per_1m_microusd
        + out_tok * pricing.output_per_1m_microusd
    )
    # Round up to nearest microdollar if non-zero so tiny calls aren't lost to floor division
    if total_scaled == 0:
        return 0
    return (total_scaled + 999_999) // 1_000_000


class LLMProvider(Protocol):
    """Protocol implemented by local and cloud LLM adapters."""

    provider_name: str
    is_local: bool

    async def complete(
        self,
        *,
        model_id: str,
        messages: list[ChatMessage],
        tools: list[dict[str, Any]],
    ) -> ModelResponse: ...


class CloudLLMProvider(LLMProvider, Protocol):
    """Extended protocol for cloud providers routed through CloudEgressGate."""

    destination_host: str

    def build_request_body(
        self,
        *,
        model_id: str,
        messages: list[ChatMessage],
        tools: list[dict[str, Any]],
    ) -> dict[str, Any]: ...

    async def send_prepared_request(
        self,
        *,
        model_id: str,
        body: dict[str, Any],
    ) -> tuple[int, ModelResponse]: ...

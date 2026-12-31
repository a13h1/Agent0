"""Base LLM provider protocol and exact integer microdollar cost calculation."""

from __future__ import annotations

import math
from typing import Any, Protocol

from agento.config import ModelPricing
from agento.domain.models import ChatMessage, ModelResponse, TokenUsage, VerifiedModelPricing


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


def estimate_max_input_tokens_local(
    serialized_body_json: str,
    *,
    overhead_factor: float = 1.15,
    fixed_overhead_tokens: int = 64,
) -> int:
    """Compute a provably conservative local input-token upper bound from UTF-8 bytes (C3).

    Never invokes any external provider token-counting endpoint prior to user consent.
    """
    utf8_bytes = len(serialized_body_json.encode("utf-8"))
    if utf8_bytes <= 0:
        return 0
    return math.ceil(utf8_bytes * overhead_factor) + fixed_overhead_tokens


def calculate_max_quote_microusd(
    *,
    max_input_tokens: int,
    max_output_tokens: int,
    pricing: VerifiedModelPricing | ModelPricing,
) -> int:
    """Compute worst-case uncached charge in integer microdollars, rounded up (C3)."""
    total_scaled = (
        max(0, max_input_tokens) * pricing.input_per_1m_microusd
        + max(0, max_output_tokens) * pricing.output_per_1m_microusd
    )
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
        max_output_tokens: int | None = None,
    ) -> dict[str, Any]: ...

    async def send_prepared_request(
        self,
        *,
        model_id: str,
        body: dict[str, Any],
    ) -> tuple[int, ModelResponse]: ...

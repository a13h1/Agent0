"""Deterministic verifiers for tool schemas, loop detection, and context token estimation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from agento.domain.models import ChatMessage, ModelResponse, VerifierStatus
from agento.domain.security import canonical_tool_call_hash
from agento.tools.registry import ToolRegistry


def _empty_validated_args() -> dict[str, dict[str, Any]]:
    return {}


@dataclass(frozen=True)
class VerificationResult:
    status: VerifierStatus
    reason: str | None = None
    validated_args: dict[str, dict[str, Any]] = field(default_factory=_empty_validated_args)


def verify_model_response(response: ModelResponse, registry: ToolRegistry) -> VerificationResult:
    """Validate provider JSON parsing and Pydantic schemas for all emitted tool calls."""
    if response.raw_parse_error is not None:
        return VerificationResult(
            status=VerifierStatus.SCHEMA_ERROR,
            reason=response.raw_parse_error,
        )

    if not response.tool_calls and not response.content.strip():
        return VerificationResult(
            status=VerifierStatus.SCHEMA_ERROR,
            reason="Model returned neither text content nor tool calls.",
        )

    validated: dict[str, dict[str, Any]] = {}
    for tc in response.tool_calls:
        tool = registry.get(tc.name)
        if tool is None:
            return VerificationResult(
                status=VerifierStatus.SCHEMA_ERROR,
                reason=f"Unknown tool requested: {tc.name!r}",
            )
        try:
            model_obj = registry.validate_args(tc.name, tc.arguments)
            validated[tc.id] = model_obj.model_dump()
        except ValidationError as exc:
            return VerificationResult(
                status=VerifierStatus.SCHEMA_ERROR,
                reason=f"Invalid arguments for tool {tc.name!r}: {exc.errors()}",
            )

    return VerificationResult(status=VerifierStatus.OK, validated_args=validated)


class LoopTracker:
    """Detects identical repeated tool calls or consecutive tool execution errors."""

    def __init__(self) -> None:
        self._last_call_hash: str | None = None
        self._repeat_count: int = 0
        self._consecutive_errors: int = 0

    def record_tool_call(self, tool_name: str, args: dict[str, Any]) -> str | None:
        call_hash = canonical_tool_call_hash(tool_name, args)
        if call_hash == self._last_call_hash:
            self._repeat_count += 1
        else:
            self._last_call_hash = call_hash
            self._repeat_count = 1

        if self._repeat_count >= 2:
            return f"Repeated identical tool call `{tool_name}` ({self._repeat_count}x)"
        return None

    def record_tool_outcome(self, *, is_error: bool) -> str | None:
        if is_error:
            self._consecutive_errors += 1
        else:
            self._consecutive_errors = 0
        if self._consecutive_errors >= 2:
            return f"Consecutive tool errors ({self._consecutive_errors}x)"
        return None


def estimate_messages_tokens(messages: list[ChatMessage]) -> int:
    """Fast heuristic token estimator (~4 chars per token) for compaction triggers."""
    total_chars = 0
    for msg in messages:
        total_chars += len(msg.content) + 16
        for tc in msg.tool_calls:
            total_chars += len(tc.name) + len(str(tc.arguments)) + 16
    return total_chars // 4

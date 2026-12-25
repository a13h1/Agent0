"""Hybrid cost-reliability router with taint-safe cascading and context compaction."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from agento.config import Settings
from agento.domain.models import (
    AuditEventType,
    ChatMessage,
    ModelResponse,
    VerifierStatus,
)
from agento.domain.security import ModelTier, Sensitivity, TrustLevel
from agento.providers.base import LLMProvider
from agento.providers.egress_gate import CloudEgressGate
from agento.router.verifiers import (
    VerificationResult,
    estimate_messages_tokens,
    verify_model_response,
)
from agento.storage.repository import Repository
from agento.tools.registry import ToolRegistry

AuditPublisher = Callable[[AuditEventType, dict[str, Any]], Awaitable[None]]


@dataclass(frozen=True)
class StepInferenceResult:
    response: ModelResponse
    tier_used: ModelTier
    verification: VerificationResult


class HybridRouter:
    """Routes each agent step across T0_FAST / T0_STRONG / T1_CHEAP / T2_FRONTIER."""

    def __init__(
        self,
        *,
        settings: Settings,
        local_provider: LLMProvider,
        cloud_gate: CloudEgressGate | None,
        repo: Repository,
        registry: ToolRegistry,
    ) -> None:
        self._settings = settings
        self._local = local_provider
        self._cloud_gate = cloud_gate
        self._repo = repo
        self._registry = registry

    def model_for_tier(self, tier: ModelTier) -> str:
        if tier == ModelTier.T0_FAST:
            return self._settings.tier0_fast_model
        if tier == ModelTier.T0_STRONG:
            return self._settings.tier0_strong_model
        if tier == ModelTier.T1_CHEAP:
            return self._settings.tier1_model
        return self._settings.tier2_model

    def next_escalation_tier(
        self,
        current: ModelTier,
        *,
        taint: Sensitivity,
        allow_tier2: bool,
    ) -> ModelTier | None:
        """Compute next allowed escalation tier while strictly respecting LOCAL_ONLY taint."""
        if taint == Sensitivity.LOCAL_ONLY:
            if current == ModelTier.T0_FAST:
                return ModelTier.T0_STRONG
            return None

        # CLOUD_OK session
        cloud_available = self._cloud_gate is not None
        if current == ModelTier.T0_FAST:
            return ModelTier.T1_CHEAP if cloud_available else ModelTier.T0_STRONG
        if current == ModelTier.T0_STRONG:
            return ModelTier.T1_CHEAP if cloud_available else None
        if current == ModelTier.T1_CHEAP:
            if cloud_available and (allow_tier2 or self._settings.enable_tier2):
                return ModelTier.T2_FRONTIER
            return None
        return None

    async def compact_messages_if_needed(
        self,
        *,
        run_id: str,
        taint: Sensitivity,
        messages: list[ChatMessage],
        publish_audit: AuditPublisher,
    ) -> list[ChatMessage]:
        """Offload older large tool outputs into SQLite blobs before hitting context limits."""
        est_tokens = estimate_messages_tokens(messages)
        if est_tokens <= self._settings.compaction_token_threshold:
            return messages

        compacted: list[ChatMessage] = []
        offloaded_count = 0
        # Keep the last 4 messages intact for immediate working memory
        cutoff = max(1, len(messages) - 4)
        for idx, msg in enumerate(messages):
            if idx < cutoff and msg.role == "tool" and len(msg.content) > 600:
                blob = await self._repo.store_blob(
                    run_id=run_id,
                    content_type="text/plain",
                    trust_level=TrustLevel.TRUSTED_USER,
                    sensitivity=taint,
                    body=msg.content,
                )
                preview = msg.content[:240].replace("\n", " ")
                compacted.append(
                    msg.model_copy(
                        update={
                            "content": (
                                f"[Compacted tool output offloaded to {blob.id} "
                                f"({blob.byte_size} bytes)] Preview: {preview}..."
                            )
                        }
                    )
                )
                offloaded_count += 1
            else:
                compacted.append(msg)

        if offloaded_count > 0:
            new_tokens = estimate_messages_tokens(compacted)
            await publish_audit(
                AuditEventType.COMPACTION,
                {
                    "offloaded_messages": offloaded_count,
                    "estimated_tokens_before": est_tokens,
                    "estimated_tokens_after": new_tokens,
                },
            )
        return compacted

    async def _invoke_tier(
        self,
        *,
        session_id: str,
        run_id: str,
        step_num: int,
        tier: ModelTier,
        messages: list[ChatMessage],
        tool_schemas: list[dict[str, Any]],
    ) -> ModelResponse:
        model_id = self.model_for_tier(tier)
        if tier.is_local:
            return await self._local.complete(
                model_id=model_id,
                messages=messages,
                tools=tool_schemas,
            )
        if self._cloud_gate is None:
            raise RuntimeError("CloudEgressGate is not configured for cloud tier.")
        return await self._cloud_gate.complete_checked(
            session_id=session_id,
            run_id=run_id,
            step_num=step_num,
            model_id=model_id,
            messages=messages,
            tools=tool_schemas,
        )

    async def infer_step(
        self,
        *,
        session_id: str,
        run_id: str,
        step_num: int,
        active_tier: ModelTier,
        taint: Sensitivity,
        allow_tier2: bool,
        messages: list[ChatMessage],
        tool_schemas: list[dict[str, Any]],
        publish_audit: AuditPublisher,
    ) -> StepInferenceResult:
        """Execute inference with 1x local schema-repair retry and taint-safe tier cascade."""
        tier = active_tier
        # Never allow starting a step on a cloud tier if session became tainted
        if taint == Sensitivity.LOCAL_ONLY and not tier.is_local:
            tier = ModelTier.T0_STRONG

        working_messages = list(messages)
        escalation_reason: str | None = None
        local_retry_used = False

        while True:
            response = await self._invoke_tier(
                session_id=session_id,
                run_id=run_id,
                step_num=step_num,
                tier=tier,
                messages=working_messages,
                tool_schemas=tool_schemas,
            )
            verification = verify_model_response(response, self._registry)

            await self._repo.record_model_call(
                run_id=run_id,
                step_num=step_num,
                tier=tier,
                provider=response.provider,
                model_id=response.model_id,
                is_local=response.is_local,
                input_tokens=response.usage.input_tokens,
                cached_input_tokens=response.usage.cached_input_tokens,
                output_tokens=response.usage.output_tokens,
                latency_ms=response.latency_ms,
                cost_microusd=response.cost_microusd,
                verifier_status=verification.status,
                escalation_reason=escalation_reason,
            )
            if response.cost_microusd > 0:
                await self._repo.add_run_spend(run_id, response.cost_microusd)

            await publish_audit(
                AuditEventType.MODEL_CALL,
                {
                    "tier": tier.value,
                    "provider": response.provider,
                    "model_id": response.model_id,
                    "is_local": response.is_local,
                    "input_tokens": response.usage.input_tokens,
                    "cached_input_tokens": response.usage.cached_input_tokens,
                    "output_tokens": response.usage.output_tokens,
                    "latency_ms": response.latency_ms,
                    "cost_microusd": response.cost_microusd,
                    "tool_calls": [tc.name for tc in response.tool_calls],
                },
            )
            await publish_audit(
                AuditEventType.VERIFIER_RESULT,
                {
                    "tier": tier.value,
                    "status": verification.status.value,
                    "reason": verification.reason,
                },
            )

            if verification.status == VerifierStatus.OK:
                return StepInferenceResult(
                    response=response,
                    tier_used=tier,
                    verification=verification,
                )

            # 1x cheap local schema-repair retry before escalating
            if tier == ModelTier.T0_FAST and not local_retry_used:
                local_retry_used = True
                working_messages.append(
                    ChatMessage(
                        role="user",
                        content=(
                            "Your previous output failed strict schema validation: "
                            f"{verification.reason}. Please emit a valid response or tool call."
                        ),
                    )
                )
                continue

            # Escalate along the taint-respecting ladder
            next_tier = self.next_escalation_tier(
                tier,
                taint=taint,
                allow_tier2=allow_tier2,
            )
            if next_tier is None:
                return StepInferenceResult(
                    response=response,
                    tier_used=tier,
                    verification=verification,
                )

            escalation_reason = f"schema_error:{tier.value}->{next_tier.value}"
            await publish_audit(
                AuditEventType.ESCALATION,
                {
                    "from_tier": tier.value,
                    "to_tier": next_tier.value,
                    "reason": verification.reason or "verifier_failed",
                    "taint_level": taint.value,
                },
            )
            tier = next_tier
            # Reset working messages so escalated model gets clean history without local retry noise
            working_messages = list(messages)

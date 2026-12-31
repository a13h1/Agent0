"""Two-tier tool-less local inference cascade: System 1 -> System 2 (D24, D29, D30)."""

from __future__ import annotations

import json
from typing import Any, Literal, cast

from pydantic import BaseModel

from agento.config import Settings
from agento.domain.models import (
    ChatMessage,
    ModelDisclosure,
    SlotCandidate,
    TokenUsage,
    VerifierStatus,
)
from agento.domain.security import ModelTier
from agento.providers.base import LLMProvider
from agento.storage.repository import Repository

_PROPOSAL_SYSTEM_PROMPT = """You are AgentO's local, tool-less meeting scheduling reasoner.
Given a sanitized scheduling intent and deterministically verified open slots, choose the best
slot index and explain concisely why it fits.
Return ONLY valid JSON matching:
{
  "selected_slot_index": 0,
  "why_it_fits": "concise rationale referencing availability and requested timing",
  "needs_cloud": false
}
If the request is genuinely ambiguous and cannot be resolved locally, set "needs_cloud": true and
"selected_slot_index": null."""


class LocalCascadeOutcome(BaseModel):
    """Result of local System 1 -> System 2 meeting slot selection."""

    status: Literal["OK", "INCOMPLETE", "NEEDS_CLOUD"]
    selected_slot_index: int | None = None
    why_it_fits: str = ""
    disclosure: ModelDisclosure
    escalated_from_system1: bool = False
    incomplete_reason: str | None = None
    usage: TokenUsage | None = None
    cost_microusd: int = 0


def _extract_json(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if len(lines) >= 3:
            stripped = "\n".join(lines[1:-1]).strip()
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start != -1 and end != -1 and end > start:
        return stripped[start : end + 1]
    return stripped


def _validate_slot_selection(
    raw_content: str, *, num_candidates: int
) -> tuple[Literal["OK", "NEEDS_CLOUD", "INVALID"], int | None, str, str | None]:
    """Deterministic output validator — never relies on uncalibrated self-confidence."""
    stripped = raw_content.strip()
    if not stripped:
        return "INVALID", None, "", "empty_local_model_response"
    try:
        parsed: Any = json.loads(_extract_json(stripped))
    except ValueError:
        return "INVALID", None, "", "malformed_local_model_json"
    if not isinstance(parsed, dict):
        return "INVALID", None, "", "non_object_local_model_json"
    obj = cast(dict[str, Any], parsed)

    needs_cloud = bool(obj.get("needs_cloud", False))
    why = str(obj.get("why_it_fits") or "").strip()
    if needs_cloud:
        return "NEEDS_CLOUD", None, why or "Local reasoning marked case ambiguous.", None

    idx: Any = obj.get("selected_slot_index")
    if not isinstance(idx, int) or isinstance(idx, bool) or idx < 0 or idx >= num_candidates:
        return "INVALID", None, "", "invalid_slot_index"
    if not why:
        return "INVALID", None, "", "missing_rationale"
    return "OK", idx, why, None


class LocalMeetingCascade:
    """Runs deterministic-validated System 1 -> loopback System 2 local cascade (zero tools)."""

    def __init__(
        self,
        *,
        settings: Settings,
        system2_provider: LLMProvider,
        repo: Repository,
        system1_provider: LLMProvider | None = None,
    ) -> None:
        self._settings = settings
        self._system1 = system1_provider
        self._system2 = system2_provider
        self._repo = repo

    async def select_meeting_slot(
        self,
        *,
        run_id: str,
        step_num: int,
        task_class: str,
        intent_summary: str,
        requested_windows: list[str],
        candidates: list[SlotCandidate],
        timing_context: str = "",
        force_tier: Literal["system1_only", "system2_only", "routed_local"] = "routed_local",
    ) -> LocalCascadeOutcome:
        if not candidates:
            return LocalCascadeOutcome(
                status="INCOMPLETE",
                disclosure=ModelDisclosure(
                    tier=ModelTier.T0_FAST.value,
                    provider="deterministic",
                    model_id="availability_gate",
                    cost_label="$0 model/API charge",
                ),
                incomplete_reason="no_available_slots",
            )

        slot_lines = "\n".join(
            f"[{i}] {c.start_utc} to {c.end_utc} ({c.timezone}) — {c.note}"
            for i, c in enumerate(candidates)
        )
        messages = [
            ChatMessage(role="system", content=_PROPOSAL_SYSTEM_PROMPT),
            ChatMessage(
                role="user",
                content=(
                    f"Task class: {task_class}\n"
                    f"Sanitized intent: {intent_summary}\n"
                    f"Requested windows: {requested_windows}\n"
                    f"{timing_context}"
                    f"Verified open slots:\n{slot_lines}"
                ),
            ),
        ]

        use_system1 = (
            self._system1 is not None
            and force_tier != "system2_only"
            and (
                force_tier == "system1_only"
                or task_class in self._settings.tier0_system1_validated_classes
            )
        )

        escalated_from_system1 = False
        if use_system1 and self._system1 is not None:
            s1_outcome = await self._invoke_local_tier(
                provider=self._system1,
                tier=ModelTier.T0_FAST,
                model_id=self._settings.tier0_system1_model,
                run_id=run_id,
                step_num=step_num,
                messages=messages,
                num_candidates=len(candidates),
                escalation_reason=None,
            )
            if s1_outcome.status in ("OK", "NEEDS_CLOUD") or force_tier == "system1_only":
                return s1_outcome
            # Deterministic validation or System 1 failure -> escalate locally to System 2
            escalated_from_system1 = True

        # System 2 (loopback Ollama/Qwen) — strictly tool-less; NEVER silently falls back to cloud
        s2_reason = (
            "system1_validation_or_unavailable"
            if escalated_from_system1
            else f"out_of_profile:{task_class}"
        )
        s2_outcome = await self._invoke_local_tier(
            provider=self._system2,
            tier=ModelTier.T0_STRONG,
            model_id=self._settings.tier0_strong_model,
            run_id=run_id,
            step_num=step_num + (1 if escalated_from_system1 else 0),
            messages=messages,
            num_candidates=len(candidates),
            escalation_reason=s2_reason,
        )
        return s2_outcome.model_copy(
            update={"escalated_from_system1": escalated_from_system1}
        )

    async def _invoke_local_tier(
        self,
        *,
        provider: LLMProvider,
        tier: ModelTier,
        model_id: str,
        run_id: str,
        step_num: int,
        messages: list[ChatMessage],
        num_candidates: int,
        escalation_reason: str | None,
    ) -> LocalCascadeOutcome:
        disclosure = ModelDisclosure(
            tier=tier.value,
            provider=provider.provider_name,
            model_id=model_id,
            cost_label="$0 model/API charge",
        )
        try:
            resp = await provider.complete(model_id=model_id, messages=messages, tools=[])
        except Exception as exc:
            await self._repo.record_model_call(
                run_id=run_id,
                step_num=step_num,
                tier=tier,
                provider=provider.provider_name,
                model_id=model_id,
                is_local=True,
                input_tokens=0,
                cached_input_tokens=0,
                output_tokens=0,
                latency_ms=0,
                cost_microusd=0,
                verifier_status=VerifierStatus.ERROR,
                escalation_reason=escalation_reason,
            )
            return LocalCascadeOutcome(
                status="INCOMPLETE",
                disclosure=disclosure,
                incomplete_reason=f"local_tier_unavailable:{type(exc).__name__}",
            )

        verdict, idx, why, err_reason = _validate_slot_selection(
            resp.content, num_candidates=num_candidates
        )
        v_status = VerifierStatus.OK if verdict != "INVALID" else VerifierStatus.SCHEMA_ERROR
        await self._repo.record_model_call(
            run_id=run_id,
            step_num=step_num,
            tier=tier,
            provider=resp.provider,
            model_id=resp.model_id,
            is_local=True,
            input_tokens=resp.usage.input_tokens,
            cached_input_tokens=resp.usage.cached_input_tokens,
            output_tokens=resp.usage.output_tokens,
            latency_ms=resp.latency_ms,
            cost_microusd=0,
            verifier_status=v_status,
            escalation_reason=escalation_reason,
        )

        if verdict == "OK" and idx is not None:
            return LocalCascadeOutcome(
                status="OK",
                selected_slot_index=idx,
                why_it_fits=why,
                disclosure=disclosure.model_copy(
                    update={"provider": resp.provider, "model_id": resp.model_id}
                ),
                usage=resp.usage,
                cost_microusd=resp.cost_microusd,
            )
        if verdict == "NEEDS_CLOUD":
            return LocalCascadeOutcome(
                status="NEEDS_CLOUD",
                why_it_fits=why,
                disclosure=disclosure.model_copy(
                    update={"provider": resp.provider, "model_id": resp.model_id}
                ),
                usage=resp.usage,
                cost_microusd=resp.cost_microusd,
            )
        return LocalCascadeOutcome(
            status="INCOMPLETE",
            disclosure=disclosure.model_copy(
                update={"provider": resp.provider, "model_id": resp.model_id}
            ),
            incomplete_reason=err_reason or "invalid_local_output",
            usage=resp.usage,
            cost_microusd=resp.cost_microusd,
        )

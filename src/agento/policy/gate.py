"""Deterministic L0/L1/L2 approval gate and SHA-256 approval integrity verification."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from pydantic import BaseModel

from agento.domain.errors import ApprovalIntegrityError
from agento.domain.models import ApprovalRecord
from agento.domain.security import RiskTier, canonical_tool_call_hash
from agento.tools.registry import ToolDefinition


class PolicyAction(StrEnum):
    ALLOW = "ALLOW"
    REQUIRE_APPROVAL = "REQUIRE_APPROVAL"
    DENY = "DENY"


@dataclass(frozen=True)
class PolicyEvaluation:
    action: PolicyAction
    risk_tier: RiskTier
    reason: str
    diff_preview: str = ""


class PolicyGate:
    """Evaluates tool risk deterministically outside the LLM."""

    def evaluate(self, tool: ToolDefinition, validated_args: BaseModel) -> PolicyEvaluation:
        if tool.risk_tier == RiskTier.L0_READ:
            return PolicyEvaluation(
                action=PolicyAction.ALLOW,
                risk_tier=tool.risk_tier,
                reason="L0_READ tools execute automatically and are logged.",
            )
        if tool.risk_tier == RiskTier.L1_WORKSPACE_WRITE:
            return PolicyEvaluation(
                action=PolicyAction.ALLOW,
                risk_tier=tool.risk_tier,
                reason="L1_WORKSPACE_WRITE allowed inside jailed workspace.",
            )
        if tool.risk_tier == RiskTier.L2_HIGH_IMPACT:
            return PolicyEvaluation(
                action=PolicyAction.REQUIRE_APPROVAL,
                risk_tier=tool.risk_tier,
                reason="L2_HIGH_IMPACT tool requires explicit human approval.",
                diff_preview=tool.render_preview(validated_args),
            )
        return PolicyEvaluation(
            action=PolicyAction.DENY,
            risk_tier=tool.risk_tier,
            reason=f"Unhandled risk tier: {tool.risk_tier}",
        )

    @staticmethod
    def verify_approval_integrity(approval: ApprovalRecord) -> None:
        """Ensure stored approval args match the SHA-256 hash recorded at request time."""
        recomputed = canonical_tool_call_hash(approval.tool_name, approval.args)
        if recomputed != approval.args_sha256:
            raise ApprovalIntegrityError(
                f"Approval {approval.id} failed SHA-256 integrity check: "
                f"expected {approval.args_sha256}, got {recomputed}"
            )

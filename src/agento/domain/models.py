"""Core Pydantic v2 domain models for AgentO."""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field

from agento.domain.security import ModelTier, RiskTier, Sensitivity, TrustLevel


class RunStatus(StrEnum):
    RUNNING = "RUNNING"
    WAITING_APPROVAL = "WAITING_APPROVAL"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    BUDGET_EXCEEDED = "BUDGET_EXCEEDED"


class ApprovalStatus(StrEnum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    EXECUTING = "EXECUTING"
    EXECUTED = "EXECUTED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"


class AuditEventType(StrEnum):
    RUN_STARTED = "RUN_STARTED"
    MODEL_CALL = "MODEL_CALL"
    VERIFIER_RESULT = "VERIFIER_RESULT"
    ESCALATION = "ESCALATION"
    TOOL_CALL = "TOOL_CALL"
    TOOL_RESULT = "TOOL_RESULT"
    QUARANTINE_EXTRACT = "QUARANTINE_EXTRACT"
    POLICY_DECISION = "POLICY_DECISION"
    TAINT_CHANGE = "TAINT_CHANGE"
    COMPACTION = "COMPACTION"
    APPROVAL_REQUESTED = "APPROVAL_REQUESTED"
    APPROVAL_DECIDED = "APPROVAL_DECIDED"
    RUN_FINISHED = "RUN_FINISHED"


class VerifierStatus(StrEnum):
    OK = "OK"
    SCHEMA_ERROR = "SCHEMA_ERROR"
    LOOP_DETECTED = "LOOP_DETECTED"
    ERROR = "ERROR"


class ToolCallRequest(BaseModel):
    """Normalized tool call emitted by any LLM provider."""

    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    raw_arguments: str | None = None


def _empty_tool_calls() -> list[ToolCallRequest]:
    return []


def _empty_messages() -> list[ChatMessage]:
    return []


class ChatMessage(BaseModel):
    """Provider-agnostic conversation message persisted across pause/resume."""

    role: Literal["system", "user", "assistant", "tool"]
    content: str = ""
    tool_calls: list[ToolCallRequest] = Field(default_factory=_empty_tool_calls)
    tool_call_id: str | None = None
    tool_name: str | None = None


class TokenUsage(BaseModel):
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0


class ModelResponse(BaseModel):
    """Normalized response returned by a local or cloud LLM adapter."""

    provider: str
    model_id: str
    is_local: bool
    content: str = ""
    tool_calls: list[ToolCallRequest] = Field(default_factory=_empty_tool_calls)
    usage: TokenUsage = Field(default_factory=TokenUsage)
    latency_ms: int = 0
    cost_microusd: int = 0
    raw_parse_error: str | None = None


class UntrustedExtract(BaseModel):
    """Strict schema produced by the tool-less quarantine extractor."""

    source_url: str
    factual_summary: str
    key_facts: list[str] = Field(default_factory=list)
    detected_instruction_attempt: bool = False


class SessionRecord(BaseModel):
    id: str
    title: str
    taint_level: Sensitivity
    default_budget_microusd: int
    created_at: str
    updated_at: str


class RunRecord(BaseModel):
    id: str
    session_id: str
    user_prompt: str
    status: RunStatus
    active_tier: ModelTier
    step_count: int
    max_steps: int
    budget_microusd: int
    spent_microusd: int
    messages: list[ChatMessage] = Field(default_factory=_empty_messages)
    allow_tier2: bool = False
    final_response: str | None = None
    error_message: str | None = None
    created_at: str
    updated_at: str


class AuditEventRecord(BaseModel):
    seq: int
    run_id: str
    session_id: str
    step_num: int
    event_type: AuditEventType
    payload: dict[str, Any]
    prev_hash: str
    event_hash: str
    created_at: str


class ModelCallRecord(BaseModel):
    id: str
    run_id: str
    step_num: int
    tier: ModelTier
    provider: str
    model_id: str
    is_local: bool
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    latency_ms: int
    cost_microusd: int
    verifier_status: VerifierStatus
    escalation_reason: str | None = None
    created_at: str


class EgressLedgerRecord(BaseModel):
    id: str
    run_id: str
    session_id: str
    destination_host: str
    provider: str
    model_id: str
    request_payload_json: str
    request_bytes: int
    http_status: int | None = None
    cost_microusd: int
    sent_at: str
    completed_at: str | None = None


class ApprovalRecord(BaseModel):
    id: str
    run_id: str
    step_num: int
    tool_call_id: str
    tool_name: str
    args: dict[str, Any]
    args_sha256: str
    risk_tier: RiskTier
    diff_preview: str
    status: ApprovalStatus
    decision_note: str | None = None
    created_at: str
    decided_at: str | None = None


class BlobRecord(BaseModel):
    id: str
    run_id: str
    content_type: str
    trust_level: TrustLevel
    sensitivity: Sensitivity
    body: str
    byte_size: int
    created_at: str


class MetricsSummary(BaseModel):
    total_runs: int
    completed_runs: int
    waiting_approvals: int
    total_model_calls: int
    local_model_calls: int
    cloud_model_calls: int
    local_call_ratio: float
    total_cost_microusd: int
    today_cost_microusd: int
    daily_budget_microusd: int
    total_egress_calls: int
    escalations_by_reason: dict[str, int]
    verifier_counts: dict[str, int]

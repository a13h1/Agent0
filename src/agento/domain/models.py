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
    SYNC_TRANSITION = "SYNC_TRANSITION"
    PROPOSAL_CREATED = "PROPOSAL_CREATED"
    PROPOSAL_STALE = "PROPOSAL_STALE"
    CLOUD_CONSENT_PREPARED = "CLOUD_CONSENT_PREPARED"
    CLOUD_CONSENT_DECIDED = "CLOUD_CONSENT_DECIDED"
    EGRESS_SCRUBBED = "EGRESS_SCRUBBED"
    RETENTION_PURGE = "RETENTION_PURGE"
    QUOTE_OVERRUN = "QUOTE_OVERRUN"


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
    trigger: Literal["user", "coordinator"] = "user"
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
    request_payload_json: str | None = None
    payload_sha256: str = ""
    request_bytes: int
    consent_id: str | None = None
    dispatch_state: str = "COMPLETED"
    charge_certainty: str = "SETTLED"
    reserved_microusd: int = 0
    max_output_tokens: int = 0
    price_version: str | None = None
    http_status: int | None = None
    cost_microusd: int
    sent_at: str
    completed_at: str | None = None
    scrubbed_at: str | None = None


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


# ── Coordinator Sources & MCP Boundary Models (US1) ─────────────────────────────


class SourceKind(StrEnum):
    EMAIL = "email"
    CALENDAR = "calendar"


class SyncMode(StrEnum):
    CURSOR = "cursor"
    SNAPSHOT = "snapshot"


class SourceStatus(StrEnum):
    DISCONNECTED = "DISCONNECTED"
    CONNECTING = "CONNECTING"
    SYNCING = "SYNCING"
    FRESH = "FRESH"
    STALE = "STALE"
    AUTH_ERROR = "AUTH_ERROR"
    DISABLED_FOR_REVIEW = "DISABLED_FOR_REVIEW"


class McpDisclosurePreview(BaseModel):
    """Upfront SEC1 trust disclosure shown to the user before connecting a local MCP server."""

    kind: SourceKind
    display_name: str
    publisher: str
    server_version: str
    launch_command: list[str]
    read_only_scopes: list[str]
    readable_data_summary: str
    token_storage_info: str
    allowed_tools: dict[str, str]
    # Read-only tools to pin after acceptance, when their schemas are not known yet
    tools_pinned_on_connect: list[str] = Field(default_factory=list)
    trust_boundary_notice: str


class CoordinatorSourceRecord(BaseModel):
    """Durable configuration and sync status for one pinned local stdio MCP source."""

    id: str
    kind: SourceKind
    display_name: str
    publisher: str
    server_version: str
    launch_command: list[str]
    read_only_scopes: list[str]
    readable_data_summary: str
    token_storage_info: str
    allowed_tools: dict[str, str]
    sync_mode: SyncMode
    reconcile_interval_seconds: int = Field(ge=60)
    max_staleness_seconds: int = Field(ge=60)
    max_page_bytes: int = Field(gt=0)
    max_snapshot_bytes: int = Field(gt=0)
    status: SourceStatus = SourceStatus.DISCONNECTED
    dirty: bool = False
    cursor: str | None = None
    window_start_utc: str | None = None
    window_end_utc: str | None = None
    last_attempt_at: str | None = None
    last_success_at: str | None = None
    next_due_at: str | None = None
    consecutive_failures: int = 0
    last_error_category: str | None = None
    disclosure_accepted_at: str
    created_at: str
    updated_at: str


class CoordinatorSourceView(BaseModel):
    """Safe API view of a connected MCP source (never exposes credentials, counts, or content)."""

    id: str
    kind: SourceKind
    display_name: str
    publisher: str
    server_version: str
    launch_command: list[str]
    read_only_scopes: list[str]
    readable_data_summary: str
    token_storage_info: str
    sync_mode: SyncMode
    status: SourceStatus
    dirty: bool
    last_attempt_at: str | None = None
    last_success_at: str | None = None
    next_due_at: str | None = None
    consecutive_failures: int = 0
    last_error_category: str | None = None
    is_fresh: bool = False


class NormalizedCalendarEventInput(BaseModel):
    """Provider-neutral calendar event payload emitted by CalendarMcpAdapter."""

    calendar_id: str
    event_id: str
    recurring_series_id: str | None = None
    original_start_utc: str | None = None
    version_etag: str = ""
    start_utc: str | None = None
    end_utc: str | None = None
    is_all_day: bool = False
    event_timezone: str | None = None
    event_status: str = "confirmed"
    response_status: str = "accepted"
    busy_status: str | None = None
    recurrence_expanded: bool = True
    title: str = ""
    organizer: str = ""
    last_modified_at: str | None = None


def _empty_calendar_events() -> list[NormalizedCalendarEventInput]:
    return []


def _empty_email_metadata() -> list[EmailMessageMetadata]:
    return []


class CalendarFetchResult(BaseModel):
    """Bounded provider-neutral calendar sync result from CalendarMcpAdapter."""

    sync_mode: SyncMode
    complete: bool
    next_cursor: str | None = None
    window_start_utc: str
    window_end_utc: str
    events: list[NormalizedCalendarEventInput] = Field(default_factory=_empty_calendar_events)
    deleted_event_ids: list[str] = Field(default_factory=list)
    total_bytes: int = 0


class EmailMessageMetadata(BaseModel):
    """Bounded provider-neutral email metadata emitted by EmailMcpAdapter."""

    message_id: str
    version_etag: str
    received_at_utc: str | None = None
    subject_hint: str = ""
    sender_hint: str = ""


class EmailFetchResult(BaseModel):
    """Bounded provider-neutral email change listing from EmailMcpAdapter."""

    sync_mode: SyncMode
    complete: bool
    next_cursor: str | None = None
    changed_messages: list[EmailMessageMetadata] = Field(default_factory=_empty_email_metadata)
    total_bytes: int = 0


# ── Availability, C4 Events & Durable Sync Work Items (US2) ────────────────────

WeekdayKey = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


class WeekdayHours(BaseModel):
    """Per-weekday local working-hours window."""

    enabled: bool = True
    start: str = "09:00"
    end: str = "17:00"


class AvailabilityProfile(BaseModel):
    """User-configured scheduling rules (U4 / D23 / T11)."""

    configured: bool = False
    timezone: str = "UTC"
    working_hours: dict[WeekdayKey, WeekdayHours]
    default_duration_minutes: int = Field(default=30, ge=15, le=480)
    allowed_durations_minutes: list[int] = Field(default_factory=lambda: [15, 30, 45, 60])
    buffer_minutes: int = Field(default=0, ge=0, le=120)
    treat_tentative_as_busy: bool = True
    search_horizon_days: int = Field(default=14, ge=1, le=60)
    updated_at: str = ""


class NormalizedCalendarEvent(BaseModel):
    """Canonical C4 calendar event stored in SQLite."""

    id: str
    source_id: str
    calendar_id: str
    event_id: str
    recurring_series_id: str | None = None
    original_start_utc: str | None = None
    version_etag: str
    canonical_hash: str
    start_utc: str
    end_utc: str
    is_all_day: bool = False
    event_timezone: str | None = None
    event_status: Literal["confirmed", "tentative", "cancelled", "unknown"] = "confirmed"
    response_status: Literal["accepted", "declined", "tentative", "needs_action", "unknown"] = (
        "accepted"
    )
    busy_status: Literal["busy", "free", "missing"] = "busy"
    is_incomplete: bool = False
    incomplete_reason: str | None = None
    title: str = ""
    organizer: str = ""
    last_modified_at: str | None = None
    synced_at: str


class WorkItemStatus(StrEnum):
    PENDING = "PENDING"
    PROCESSING = "PROCESSING"
    DONE = "DONE"
    INCOMPLETE = "INCOMPLETE"


class CoordinationWorkItem(BaseModel):
    """Durable work item keyed uniquely by (source_id, item_id, item_version)."""

    id: str
    source_id: str
    item_id: str
    item_version: str
    item_kind: Literal["email", "calendar"]
    status: WorkItemStatus = WorkItemStatus.PENDING
    transient_body: str | None = None
    run_id: str | None = None
    proposal_id: str | None = None
    error_category: str | None = None
    attempt_count: int = 0
    source_received_at: str | None = None
    created_at: str
    updated_at: str


class SlotCandidate(BaseModel):
    """Deterministically verified open meeting slot candidate."""

    start_utc: str
    end_utc: str
    timezone: str
    note: str = ""
    soft_conflicts: list[str] = Field(default_factory=list)


def _empty_slot_candidates() -> list[SlotCandidate]:
    return []


class SoftConflict(BaseModel):
    """Tentative or unanswered event treated as busy."""

    start_utc: str
    end_utc: str
    label: str


def _empty_soft_conflicts() -> list[SoftConflict]:
    return []


class AvailabilityGateResult(BaseModel):
    """Outcome of C4 deterministic availability evaluation and proposal gate."""

    reliable: bool
    blocked_reasons: list[str] = Field(default_factory=list)
    affected_calendars: list[str] = Field(default_factory=list)
    candidates: list[SlotCandidate] = Field(default_factory=_empty_slot_candidates)
    soft_conflicts: list[SoftConflict] = Field(default_factory=_empty_soft_conflicts)
    calendar_snapshot_hash: str = ""


# ── Typed Quarantine & Meeting Proposals (US3) ─────────────────────────────────


class EmailQuarantineResult(BaseModel):
    """Tool-less typed quarantine output for untrusted email text (T4)."""

    status: Literal["OK", "EMPTY", "INCOMPLETE"]
    source_id: str
    message_id: str
    message_version: str
    intent_summary: str = ""
    requested_windows: list[str] = Field(default_factory=list)
    participants: list[str] = Field(default_factory=list)
    duration_minutes: int | None = None
    detected_instruction_attempt: bool = False
    incomplete_reason: str | None = None


class EventQuarantineResult(BaseModel):
    """Tool-less typed quarantine output for untrusted calendar event text (T4)."""

    status: Literal["OK", "EMPTY", "INCOMPLETE"]
    source_id: str
    calendar_id: str
    event_id: str
    version_etag: str
    factual_notes: str = ""
    detected_instruction_attempt: bool = False
    incomplete_reason: str | None = None


class ProposalStatus(StrEnum):
    ACTIVE = "ACTIVE"
    STALE = "STALE"
    INCOMPLETE = "INCOMPLETE"
    NEEDS_CLOUD_CONSENT = "NEEDS_CLOUD_CONSENT"


class SourceContextRef(BaseModel):
    kind: Literal["email", "calendar"]
    source_id: str
    item_id: str
    label: str


class ModelDisclosure(BaseModel):
    tier: str
    provider: str
    model_id: str
    cost_label: str = "$0 model/API charge"


def _empty_source_refs() -> list[SourceContextRef]:
    return []


class MeetingProposalRecord(BaseModel):
    """Source-linked scheduling proposal persisted in coordinator_proposals."""

    id: str
    work_item_id: str
    run_id: str
    source_id: str
    source_item_id: str
    source_item_version: str
    status: ProposalStatus
    stale_reason: str | None = None
    suggested_start_utc: str | None = None
    suggested_end_utc: str | None = None
    why_it_fits: str = ""
    source_context: list[SourceContextRef] = Field(default_factory=_empty_source_refs)
    alternatives: list[SlotCandidate] = Field(default_factory=_empty_slot_candidates)
    calendar_snapshot_hash: str
    availability_updated_at: str
    model_disclosure: ModelDisclosure | None = None
    cloud_consent_id: str | None = None
    expires_at: str
    created_at: str
    updated_at: str


def _empty_proposals() -> list[MeetingProposalRecord]:
    return []


class ProposalWorkspaceView(BaseModel):
    """Display-time freshness-checked response for GET /api/coordinator/proposals."""

    availability_configured: bool
    sources_fresh: bool
    stale_sources: list[str] = Field(default_factory=list)
    checked_at: str
    proposals: list[MeetingProposalRecord] = Field(default_factory=_empty_proposals)


# ── Cloud Release Consent, Verified Pricing & Redacted History (US4 / US5) ─────


class CloudConsentStatus(StrEnum):
    PREPARED = "PREPARED"
    DISPATCHING = "DISPATCHING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"
    DENIED = "DENIED"
    EXPIRED = "EXPIRED"


class ChargeCertainty(StrEnum):
    NONE = "NONE"
    SETTLED = "SETTLED"
    UNCERTAIN = "UNCERTAIN"


class VerifiedModelPricing(BaseModel):
    """Explicit verified catalog or user-override cloud pricing (never guessed fallback)."""

    provider: str
    model_id: str
    input_per_1m_microusd: int = Field(ge=0)
    cached_input_per_1m_microusd: int = Field(ge=0)
    output_per_1m_microusd: int = Field(ge=0)
    price_version: str
    source: str
    effective_date: str


class PreparedCloudRequest(BaseModel):
    """Single immutable prepared request driving preview, SHA-256 digest, and dispatch."""

    provider: str
    model_id: str
    destination_host: str
    body_json: str
    payload_sha256: str
    request_bytes: int
    max_input_tokens: int = Field(gt=0)
    max_output_tokens: int = Field(gt=0)
    price_version: str
    quoted_max_microusd: int = Field(ge=0)


class CloudConsentRecord(BaseModel):
    """One-use, 15-minute, session-bound cloud release authorization (D8, D14, C5)."""

    id: str
    session_id: str
    run_id: str
    proposal_id: str | None = None
    provider: str
    model_id: str
    destination_host: str
    prepared_body_json: str | None = None
    payload_sha256: str
    request_bytes: int
    max_input_tokens: int
    max_output_tokens: int
    price_version: str
    quoted_max_microusd: int
    status: CloudConsentStatus
    egress_id: str | None = None
    created_at: str
    expires_at: str
    decided_at: str | None = None
    scrubbed_at: str | None = None


class CloudPreviewResponse(BaseModel):
    """Exact preview returned to the UI before any cloud request is sent."""

    consent_id: str
    status: CloudConsentStatus
    session_id: str
    provider: str
    model_id: str
    destination_host: str
    exact_payload_json: str
    payload_sha256: str
    request_bytes: int
    max_input_tokens: int
    max_output_tokens: int
    price_version: str
    quoted_max_microusd: int
    created_at: str
    expires_at: str


class CloudConsentDecisionRequest(BaseModel):
    decision: Literal["APPROVE", "DENY"]
    expected_payload_sha256: str
    expected_provider: str
    expected_model_id: str
    expected_quoted_max_microusd: int = Field(ge=0)


class CloudConsentDecisionResponse(BaseModel):
    consent_id: str
    dispatch_state: CloudConsentStatus
    charge_certainty: ChargeCertainty
    settled_microusd: int
    reserved_microusd: int
    response_summary: str | None = None
    warning: str | None = None


class EgressLedgerView(BaseModel):
    """Redacted API view of an egress record (never exposes raw private request payloads)."""

    id: str
    run_id: str
    session_id: str
    destination_host: str
    provider: str
    model_id: str
    payload_state: Literal["SCRUBBED", "IN_FLIGHT"]
    payload_sha256: str
    request_bytes: int
    dispatch_state: CloudConsentStatus
    charge_certainty: ChargeCertainty
    reserved_microusd: int
    cost_microusd: int
    http_status: int | None = None
    sent_at: str
    completed_at: str | None = None
    scrubbed_at: str | None = None


def _empty_egress_views() -> list[EgressLedgerView]:
    return []


class EgressHistoryResponse(BaseModel):
    """Response for GET /api/egress with explicit RET1 retention scope and WAL warning."""

    retention_notice: str
    wal_checkpoint_warning: str | None = None
    records: list[EgressLedgerView] = Field(default_factory=_empty_egress_views)


class TaskOutcomeRecord(BaseModel):
    """Local task-level reliability evaluation record separate from verifier_status (T5)."""

    id: str
    run_id: str | None = None
    proposal_id: str | None = None
    fixture_id: str | None = None
    scenario_class: Literal["clear", "ambiguous", "conflict", "injection", "incomplete"]
    route_mode: Literal["system1_only", "system2_only", "routed_local", "approved_cloud"]
    tier_used: str
    expected_outcome: str
    actual_outcome: str
    task_correct: bool
    escalation_class: Literal[
        "correct_stay", "correct_escalate", "missed_escalation", "unnecessary_escalation"
    ]
    latency_ms: int
    peak_memory_mb: int | None = None
    cost_microusd: int = 0
    created_at: str


def _empty_task_outcomes() -> list[TaskOutcomeRecord]:
    return []


class TaskOutcomeSummary(BaseModel):
    """Aggregate local evaluation metrics grouped by route_mode and scenario_class."""

    total_evaluated: int
    overall_accuracy: float
    by_route_mode: dict[str, dict[str, float | int]]
    records: list[TaskOutcomeRecord] = Field(default_factory=_empty_task_outcomes)

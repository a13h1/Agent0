"""FastAPI routes for sessions, runs, SSE live trace, approvals, egress ledger, and metrics."""

from __future__ import annotations

import json
import secrets
import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field

from agento.api.auth import AUTH_COOKIE_NAME
from agento.domain.errors import (
    ApprovalIntegrityError,
    ApprovalNotFoundError,
    BudgetExceededError,
    CloudConsentError,
    CloudQuoteUnavailableError,
    InvalidAvailabilityError,
    McpBoundaryError,
    RunNotFoundError,
    SecretStoreError,
)
from agento.domain.models import (
    ApprovalRecord,
    ApprovalStatus,
    AuditEventRecord,
    AvailabilityProfile,
    ChatMessage,
    CloudConsentDecisionRequest,
    CloudConsentDecisionResponse,
    CloudPreviewResponse,
    CoordinatorSourceView,
    EgressHistoryResponse,
    McpDisclosurePreview,
    MetricsSummary,
    ModelCallRecord,
    ProposalWorkspaceView,
    RunRecord,
    RunStatus,
    SessionRecord,
    SourceKind,
    SourceStatus,
    SyncMode,
    TaskOutcomeSummary,
    WeekdayHours,
    WeekdayKey,
)
from agento.domain.security import Sensitivity
from agento.mcp.adapters import build_disclosure_preview, select_required_tools
from agento.mcp.client import (
    compute_tool_schema_sha256,
    inspect_stdio_server_tool_hashes,
    inspect_stdio_server_tool_schemas,
)

if TYPE_CHECKING:
    from agento.api.app import AppContainer

STATIC_INDEX = Path(__file__).with_name("static") / "index.html"


class LoginRequest(BaseModel):
    token: str = Field(..., min_length=1, max_length=512)


class CreateSessionRequest(BaseModel):
    title: str = Field(default="New Session", min_length=1, max_length=200)
    taint_level: Sensitivity = Sensitivity.CLOUD_OK
    default_budget_microusd: int | None = Field(default=None, ge=0)


class CreateRunRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=20_000)
    budget_microusd: int | None = Field(default=None, ge=0)
    allow_tier2: bool = False
    wait: bool = False


class ApprovalDecisionRequest(BaseModel):
    decision: ApprovalStatus
    note: str | None = Field(default=None, max_length=1000)


class RunDetailResponse(BaseModel):
    run: RunRecord
    session: SessionRecord
    audit_events: list[AuditEventRecord]
    model_calls: list[ModelCallRecord]


class SourceDisclosureRequest(BaseModel):
    kind: SourceKind
    display_name: str = Field(..., min_length=1, max_length=120)
    publisher: str = Field(..., min_length=1, max_length=120)
    server_version: str = Field(..., min_length=1, max_length=64)
    launch_command: list[str] = Field(..., min_length=1)
    read_only_scopes: list[str] = Field(..., min_length=1)
    readable_data_summary: str = Field(..., min_length=1, max_length=500)
    token_storage_info: str = Field(..., min_length=1, max_length=300)
    allowed_tools: dict[str, str] = Field(default_factory=dict)
    inspect_live_tools: bool = False


class ConnectSourceRequest(SourceDisclosureRequest):
    source_id: str | None = Field(
        default=None, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$"
    )
    sync_mode: SyncMode = SyncMode.SNAPSHOT
    reconcile_interval_seconds: int = Field(default=300, ge=60, le=86_400)
    max_staleness_seconds: int = Field(default=900, ge=60, le=86_400)
    max_page_bytes: int = Field(default=262_144, ge=1024, le=10_000_000)
    max_snapshot_bytes: int = Field(default=2_000_000, ge=1024, le=50_000_000)
    disclosure_accepted: bool = False
    secret_token: str | None = Field(default=None, max_length=4096)


class ReconnectSourceRequest(BaseModel):
    allowed_tools: dict[str, str] | None = None
    secret_token: str | None = Field(default=None, max_length=4096)
    disclosure_accepted: bool = True


class ReviewToolsRequest(BaseModel):
    secret_token: str | None = Field(default=None, max_length=4096)


class ToolReviewItem(BaseModel):
    name: str
    schema_sha256: str
    changed: bool
    input_schema: dict[str, Any]


class UpdateAvailabilityRequest(BaseModel):
    timezone: str = Field(..., min_length=1, max_length=100)
    working_hours: dict[WeekdayKey, WeekdayHours]
    default_duration_minutes: int = Field(..., ge=15, le=480)
    allowed_durations_minutes: list[int] = Field(..., min_length=1)
    buffer_minutes: int = Field(default=0, ge=0, le=120)
    treat_tentative_as_busy: bool = True
    search_horizon_days: int = Field(default=14, ge=1, le=60)


class AvailabilityUpdateResponse(AvailabilityProfile):
    rechecked_proposals: int = 0


class PrepareCloudPreviewRequest(BaseModel):
    model_id: str | None = None
    prompt_excerpt: str | None = Field(default=None, max_length=20_000)


RET1_RETENTION_NOTICE = (
    "Scrubbed means logical removal from AgentO's active database and UI; "
    "external backups, filesystem snapshots, and residual storage bytes are excluded."
)


def _set_auth_cookie(response: Response, auth_token: str) -> None:
    response.set_cookie(
        key=AUTH_COOKIE_NAME,
        value=auth_token,
        httponly=True,
        samesite="strict",
        secure=False,  # localhost HTTP
    )


async def _register_source(container: AppContainer, body: ConnectSourceRequest) -> str:
    """Validate, pin tools, store the secret, and save a new source. Returns its id."""
    if body.source_id is not None:
        existing = await container.repo.get_coordinator_source(body.source_id)
        if existing is not None:
            raise HTTPException(
                status_code=409,
                detail=f"Source '{body.source_id}' is already connected.",
            )

    try:
        preview = build_disclosure_preview(
            kind=body.kind,
            display_name=body.display_name,
            publisher=body.publisher,
            server_version=body.server_version,
            launch_command=body.launch_command,
            read_only_scopes=body.read_only_scopes,
            readable_data_summary=body.readable_data_summary,
            token_storage_info=body.token_storage_info,
            allowed_tools=body.allowed_tools,
            pin_tools_on_connect=body.inspect_live_tools,
        )
    except McpBoundaryError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    # C2: Latch coordinator session LOCAL_ONLY prior to first MCP connection
    await container.latch_coordinator_taint()

    # Pre-allocate source_id and persist/validate secret BEFORE launching the connector or
    # exposing the DB row to SyncWorker (prevents secret-less sync races & invalid-secret exec).
    source_id = body.source_id or f"src_{uuid.uuid4().hex[:16]}"
    stored_secret = False
    if body.secret_token:
        try:
            await container.secret_store.set_secret(
                "agento.mcp", source_id, body.secret_token
            )
            stored_secret = True
        except SecretStoreError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    # Disclosure accepted and validated: the server may now start so its tools can be pinned
    tools = preview.allowed_tools
    if not tools:
        try:
            live_tools = await inspect_stdio_server_tool_hashes(
                launch_command=preview.launch_command,
                extra_env=(
                    {"MCP_SOURCE_SECRET": body.secret_token} if body.secret_token else None
                ),
            )
            tools = select_required_tools(preview.kind, live_tools)
        except McpBoundaryError as exc:
            if stored_secret:
                await container.secret_store.delete_secret("agento.mcp", source_id)
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    try:
        rec = await container.repo.create_coordinator_source(
            source_id=source_id,
            kind=preview.kind,
            display_name=preview.display_name,
            publisher=preview.publisher,
            server_version=preview.server_version,
            launch_command=preview.launch_command,
            read_only_scopes=preview.read_only_scopes,
            readable_data_summary=preview.readable_data_summary,
            token_storage_info=preview.token_storage_info,
            allowed_tools=tools,
            sync_mode=body.sync_mode,
            reconcile_interval_seconds=body.reconcile_interval_seconds,
            max_staleness_seconds=body.max_staleness_seconds,
            max_page_bytes=body.max_page_bytes,
            max_snapshot_bytes=body.max_snapshot_bytes,
        )
    except Exception:
        if stored_secret:
            await container.secret_store.delete_secret("agento.mcp", source_id)
        raise
    return rec.id


def build_router() -> APIRouter:
    router = APIRouter()

    @router.get("/", response_class=HTMLResponse)
    async def index(request: Request, token: str | None = Query(default=None)) -> Any:
        auth_token: str = request.app.state.auth_token
        if token is not None and secrets.compare_digest(token, auth_token):
            resp = RedirectResponse(url="/", status_code=302)
            _set_auth_cookie(resp, auth_token)
            return resp
        return HTMLResponse(STATIC_INDEX.read_text(encoding="utf-8"))

    @router.post("/auth/login")
    async def login(request: Request, body: LoginRequest) -> Response:
        auth_token: str = request.app.state.auth_token
        if not secrets.compare_digest(body.token.strip(), auth_token):
            raise HTTPException(status_code=401, detail="Invalid local auth token.")
        resp = JSONResponse({"status": "authenticated"})
        _set_auth_cookie(resp, auth_token)
        return resp

    @router.get("/health")
    async def health(request: Request) -> dict[str, Any]:
        container = request.app.state.container
        local_ok, local_detail = await container.check_local_health()
        daily_spent = await container.repo.get_daily_spend_microusd()
        chain_ok = await container.repo.verify_audit_chain()
        return {
            "status": "ok",
            "local_llm_reachable": local_ok,
            "local_llm_detail": local_detail,
            "tier0_fast_model": container.settings.tier0_fast_model,
            "gemini_configured": bool(container.settings.gemini_api_key.strip()),
            "tier1_model": container.settings.tier1_model,
            "daily_spent_microusd": daily_spent,
            "daily_budget_microusd": container.settings.daily_global_budget_microusd,
            "audit_chain_valid": chain_ok,
            "workspace_dir": str(container.settings.resolved_workspace_dir),
        }

    # ── Sessions ────────────────────────────────────────────────────────────────

    @router.post("/api/sessions", response_model=SessionRecord)
    async def create_session(request: Request, body: CreateSessionRequest) -> SessionRecord:
        container = request.app.state.container
        budget = (
            body.default_budget_microusd
            if body.default_budget_microusd is not None
            else container.settings.default_run_budget_microusd
        )
        return await container.repo.create_session(
            title=body.title,
            taint_level=body.taint_level,
            default_budget_microusd=budget,
        )

    @router.get("/api/sessions", response_model=list[SessionRecord])
    async def list_sessions(
        request: Request, limit: int = Query(default=50, ge=1, le=200)
    ) -> list[SessionRecord]:
        container = request.app.state.container
        return await container.repo.list_sessions(limit=limit)

    # ── Runs & Live SSE ─────────────────────────────────────────────────────────

    @router.post("/api/sessions/{session_id}/runs", response_model=RunRecord)
    async def start_run(
        request: Request, session_id: str, body: CreateRunRequest
    ) -> RunRecord:
        container = request.app.state.container
        try:
            return await container.orchestrator.create_and_start_run(
                session_id=session_id,
                user_prompt=body.prompt,
                budget_microusd=body.budget_microusd,
                allow_tier2=body.allow_tier2,
                background=not body.wait,
            )
        except RunNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/api/runs", response_model=list[RunRecord])
    async def list_runs(
        request: Request,
        session_id: str | None = None,
        limit: int = Query(default=50, ge=1, le=200),
    ) -> list[RunRecord]:
        container = request.app.state.container
        return await container.repo.list_runs(session_id=session_id, limit=limit)

    @router.get("/api/runs/{run_id}", response_model=RunDetailResponse)
    async def get_run(request: Request, run_id: str) -> RunDetailResponse:
        container = request.app.state.container
        try:
            run = await container.repo.get_run(run_id)
            session = await container.repo.get_session(run.session_id)
        except RunNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        events = await container.repo.list_audit_events(run_id)
        calls = await container.repo.list_model_calls(run_id)
        return RunDetailResponse(
            run=run,
            session=session,
            audit_events=events,
            model_calls=calls,
        )

    @router.get("/api/runs/{run_id}/events")
    async def stream_run_events(request: Request, run_id: str) -> StreamingResponse:
        container = request.app.state.container
        try:
            run = await container.repo.get_run(run_id)
        except RunNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        async def event_generator() -> AsyncIterator[str]:
            # Replay existing audit events first
            existing = await container.repo.list_audit_events(run_id)
            last_seq = 0
            for ev in existing:
                last_seq = ev.seq
                yield f"id: {ev.seq}\nevent: audit\ndata: {ev.model_dump_json()}\n\n"

            current = await container.repo.get_run(run_id)
            if current.status not in (RunStatus.RUNNING, RunStatus.WAITING_APPROVAL):
                yield f"event: done\ndata: {json.dumps({'status': current.status.value})}\n\n"
                return

            async for ev in container.orchestrator.event_bus.subscribe(run_id):
                if ev.seq <= last_seq:
                    continue
                last_seq = ev.seq
                yield f"id: {ev.seq}\nevent: audit\ndata: {ev.model_dump_json()}\n\n"
                if ev.event_type.value in ("RUN_FINISHED", "APPROVAL_REQUESTED"):
                    break

            final_run = await container.repo.get_run(run_id)
            yield f"event: done\ndata: {json.dumps({'status': final_run.status.value})}\n\n"

        del run
        return StreamingResponse(event_generator(), media_type="text/event-stream")

    @router.post("/api/runs/{run_id}/cancel", response_model=RunRecord)
    async def cancel_run(request: Request, run_id: str) -> RunRecord:
        container = request.app.state.container
        try:
            return await container.orchestrator.cancel_run(run_id)
        except RunNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    # ── Approvals ───────────────────────────────────────────────────────────────

    @router.get("/api/approvals", response_model=list[ApprovalRecord])
    async def list_approvals(
        request: Request,
        status: ApprovalStatus | None = None,
        limit: int = Query(default=50, ge=1, le=200),
    ) -> list[ApprovalRecord]:
        container = request.app.state.container
        return await container.repo.list_approvals(status=status, limit=limit)

    @router.post("/api/approvals/{approval_id}/decide")
    async def decide_approval(
        request: Request, approval_id: str, body: ApprovalDecisionRequest
    ) -> dict[str, Any]:
        container = request.app.state.container
        try:
            approval, run = await container.orchestrator.decide_approval(
                approval_id=approval_id,
                decision=body.decision,
                note=body.note,
                resume_in_background=False,
            )
        except ApprovalNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ApprovalIntegrityError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"approval": approval.model_dump(), "run": run.model_dump()}

    # ── Cloud Egress Ledger & Metrics (Redacted D11/D13/RET1 Contract) ─────────

    @router.get("/api/egress", response_model=EgressHistoryResponse)
    async def list_egress(
        request: Request, limit: int = Query(default=50, ge=1, le=200)
    ) -> EgressHistoryResponse:
        container = request.app.state.container
        if not container.scrub_migration_ready:
            raise HTTPException(
                status_code=503,
                detail=(
                    "Cloud egress history unavailable: required payload scrub migration "
                    f"did not complete ({container.scrub_migration_error or 'incomplete'})."
                ),
            )
        records = await container.repo.list_egress_redacted(limit=limit)
        wal_warn = (
            container.cloud_gate.last_wal_checkpoint_warning
            if container.cloud_gate is not None
            and container.cloud_gate.last_wal_checkpoint_warning
            else container.wal_checkpoint_warning
        )
        return EgressHistoryResponse(
            retention_notice=RET1_RETENTION_NOTICE,
            wal_checkpoint_warning=wal_warn,
            records=records,
        )

    @router.get("/api/metrics/summary", response_model=MetricsSummary)
    async def metrics_summary(request: Request) -> MetricsSummary:
        container = request.app.state.container
        return await container.repo.get_metrics_summary(
            daily_budget_microusd=container.settings.daily_global_budget_microusd
        )

    # ── Read-Only MCP Sources (US1) ────────────────────────────────────────────

    @router.get("/api/coordinator/sources", response_model=list[CoordinatorSourceView])
    async def list_coordinator_sources(request: Request) -> list[CoordinatorSourceView]:
        container = request.app.state.container
        records = await container.repo.list_coordinator_sources()
        return [container.repo.source_to_view(r) for r in records]

    @router.post(
        "/api/coordinator/sources/preview-disclosure",
        response_model=McpDisclosurePreview,
    )
    async def preview_source_disclosure(
        body: SourceDisclosureRequest,
    ) -> McpDisclosurePreview:
        # Must never launch the server: the user has not accepted the disclosure yet
        try:
            return build_disclosure_preview(
                kind=body.kind,
                display_name=body.display_name,
                publisher=body.publisher,
                server_version=body.server_version,
                launch_command=body.launch_command,
                read_only_scopes=body.read_only_scopes,
                readable_data_summary=body.readable_data_summary,
                token_storage_info=body.token_storage_info,
                allowed_tools=body.allowed_tools,
                pin_tools_on_connect=body.inspect_live_tools,
            )
        except McpBoundaryError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.post(
        "/api/coordinator/sources",
        response_model=CoordinatorSourceView,
        status_code=201,
    )
    async def connect_coordinator_source(
        request: Request,
        body: ConnectSourceRequest,
    ) -> CoordinatorSourceView:
        container = request.app.state.container
        if not body.disclosure_accepted:
            raise HTTPException(
                status_code=422,
                detail="SEC1 trust disclosure must be explicitly accepted before connecting.",
            )
        # Serialize so a duplicate request gets 409 instead of overwriting the first one's secret
        async with container.source_connect_lock:
            source_id = await _register_source(container, body)

        connected = await container.run_initial_source_connect(source_id)
        return container.repo.source_to_view(connected)

    @router.post(
        "/api/coordinator/sources/{source_id}/review-tools",
        response_model=list[ToolReviewItem],
    )
    async def review_source_tools(
        request: Request, source_id: str, body: ReviewToolsRequest | None = None
    ) -> list[ToolReviewItem]:
        """Show the changed tool contracts of a disabled source without pinning or calling them.

        A refreshed secret may be supplied for this check; it is stored only on reconnect.
        """
        container = request.app.state.container
        rec = await container.repo.get_coordinator_source(source_id)
        if rec is None:
            raise HTTPException(status_code=404, detail=f"Source not found: {source_id}")
        if rec.status != SourceStatus.DISABLED_FOR_REVIEW:
            raise HTTPException(status_code=409, detail="Source is not awaiting a tool review.")

        await container.latch_coordinator_taint()
        secret = body.secret_token if body is not None else None
        if not secret:
            secret = await container.secret_store.get_secret("agento.mcp", source_id)
        try:
            schemas = await inspect_stdio_server_tool_schemas(
                launch_command=rec.launch_command,
                extra_env={"MCP_SOURCE_SECRET": secret} if secret else None,
            )
            hashes = select_required_tools(
                rec.kind, {n: compute_tool_schema_sha256(s) for n, s in schemas.items()}
            )
        except McpBoundaryError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return [
            ToolReviewItem(
                name=name,
                schema_sha256=digest,
                changed=rec.allowed_tools.get(name) != digest,
                input_schema=schemas[name],
            )
            for name, digest in hashes.items()
        ]

    @router.post(
        "/api/coordinator/sources/{source_id}/reconnect",
        response_model=CoordinatorSourceView,
    )
    async def reconnect_coordinator_source(
        request: Request,
        source_id: str,
        body: ReconnectSourceRequest,
    ) -> CoordinatorSourceView:
        container = request.app.state.container
        if not body.disclosure_accepted:
            raise HTTPException(
                status_code=422,
                detail="Disclosure confirmation required to reconnect source.",
            )
        rec = await container.repo.get_coordinator_source(source_id)
        if rec is None:
            raise HTTPException(status_code=404, detail=f"Source not found: {source_id}")

        new_tools: dict[str, str] | None = None
        if body.allowed_tools is not None:
            try:
                new_tools = select_required_tools(rec.kind, body.allowed_tools)
            except McpBoundaryError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc

        await container.sync_worker.cancel_source(source_id)
        await container.mcp_manager.close_source(source_id)
        if body.secret_token:
            try:
                await container.secret_store.set_secret("agento.mcp", source_id, body.secret_token)
            except SecretStoreError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc

        await container.repo.update_coordinator_source_state(
            source_id,
            status=SourceStatus.CONNECTING,
            allowed_tools=new_tools,
            consecutive_failures=0,
            clear_error=True,
        )
        connected = await container.run_initial_source_connect(source_id)
        return container.repo.source_to_view(connected)

    @router.post(
        "/api/coordinator/sources/{source_id}/sync",
        status_code=202,
    )
    async def trigger_source_sync(request: Request, source_id: str) -> dict[str, Any]:
        container = request.app.state.container
        rec = await container.repo.get_coordinator_source(source_id)
        if rec is None:
            raise HTTPException(status_code=404, detail=f"Source not found: {source_id}")
        started = await container.sync_worker.request_sync(source_id)
        updated = await container.repo.get_coordinator_source(source_id)
        return {
            "source_id": source_id,
            "started": started,
            "status": updated.status.value if updated else rec.status.value,
            "dirty": updated.dirty if updated else rec.dirty,
        }

    # ── Availability Settings (US2 / T11 / A2) ─────────────────────────────────

    @router.get("/api/coordinator/availability", response_model=AvailabilityProfile)
    async def get_availability(request: Request) -> AvailabilityProfile:
        container = request.app.state.container
        return await container.repo.get_availability_profile()

    @router.put("/api/coordinator/availability", response_model=AvailabilityUpdateResponse)
    async def update_availability(
        request: Request,
        body: UpdateAvailabilityRequest,
    ) -> AvailabilityUpdateResponse:
        container = request.app.state.container
        candidate = AvailabilityProfile(
            configured=True,
            timezone=body.timezone,
            working_hours=body.working_hours,
            default_duration_minutes=body.default_duration_minutes,
            allowed_durations_minutes=body.allowed_durations_minutes,
            buffer_minutes=body.buffer_minutes,
            treat_tentative_as_busy=body.treat_tentative_as_busy,
            search_horizon_days=body.search_horizon_days,
        )
        try:
            saved, rechecked = await container.repo.save_availability_profile(candidate)
        except InvalidAvailabilityError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return AvailabilityUpdateResponse(
            **saved.model_dump(),
            rechecked_proposals=rechecked,
        )

    @router.get("/api/coordinator/proposals", response_model=ProposalWorkspaceView)
    async def list_coordinator_proposals(request: Request) -> ProposalWorkspaceView:
        container = request.app.state.container
        return await container.repo.list_proposals_with_freshness_recheck()

    # ── One-Use Cloud Release Consent (US4 / D8 / D14 / C3 / C5) ──────────────

    @router.post(
        "/api/coordinator/proposals/{proposal_id}/cloud-preview",
        response_model=CloudPreviewResponse,
        status_code=201,
    )
    async def prepare_proposal_cloud_preview(
        request: Request,
        proposal_id: str,
        body: PrepareCloudPreviewRequest | None = None,
    ) -> CloudPreviewResponse:
        container = request.app.state.container
        if container.cloud_gate is None:
            raise HTTPException(
                status_code=409,
                detail="Cloud provider is not configured; cloud escalation is unavailable.",
            )
        prop = await container.repo.get_proposal(proposal_id)
        if prop is None:
            raise HTTPException(status_code=404, detail=f"Proposal not found: {proposal_id}")
        blocker = await container.repo.cloud_release_blocker(prop.id)
        if blocker is not None:
            raise HTTPException(
                status_code=409,
                detail=f"This suggestion is not current ({blocker}); cloud help is unavailable.",
            )
        now = container.clock()
        alternatives = [
            a for a in prop.alternatives if datetime.fromisoformat(a.start_utc) >= now
        ]

        excerpt = body.prompt_excerpt if body is not None else None
        if excerpt is None:
            # Build minimal structured scheduling excerpt from proposal rationale & alternatives
            alt_lines = "\n".join(
                f"- {a.start_utc} to {a.end_utc} ({a.timezone})" for a in alternatives
            )
            excerpt = f"Proposal {prop.id} rationale: {prop.why_it_fits}\nOptions:\n{alt_lines}"

        if not excerpt.strip():
            raise HTTPException(
                status_code=422,
                detail="Cloud request candidate is empty; cannot prepare preview.",
            )

        sess = await container.repo.get_or_create_coordinator_session(
            default_budget_microusd=container.settings.default_run_budget_microusd
        )
        messages = [
            ChatMessage(
                role="system",
                content=(
                    "Resolve this ambiguous meeting scheduling case using only the provided "
                    "sanitized excerpt and verified open slots. Return concise slot advice."
                ),
            ),
            ChatMessage(role="user", content=excerpt.strip()),
        ]
        try:
            consent = await container.cloud_gate.prepare_cloud_consent(
                session_id=sess.id,
                run_id=prop.run_id,
                proposal_id=prop.id,
                messages=messages,
                model_id=(body.model_id if body is not None else None),
            )
        except CloudConsentError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except (CloudQuoteUnavailableError, BudgetExceededError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        return CloudPreviewResponse(
            consent_id=consent.id,
            status=consent.status,
            session_id=consent.session_id,
            provider=consent.provider,
            model_id=consent.model_id,
            destination_host=consent.destination_host,
            exact_payload_json=consent.prepared_body_json or "",
            payload_sha256=consent.payload_sha256,
            request_bytes=consent.request_bytes,
            max_input_tokens=consent.max_input_tokens,
            max_output_tokens=consent.max_output_tokens,
            price_version=consent.price_version,
            quoted_max_microusd=consent.quoted_max_microusd,
            created_at=consent.created_at,
            expires_at=consent.expires_at,
        )

    @router.post(
        "/api/cloud-consents/{consent_id}/decide",
        response_model=CloudConsentDecisionResponse,
    )
    async def decide_cloud_consent(
        request: Request,
        consent_id: str,
        body: CloudConsentDecisionRequest,
    ) -> CloudConsentDecisionResponse:
        container = request.app.state.container
        if container.cloud_gate is None:
            raise HTTPException(status_code=409, detail="Cloud provider is not configured.")
        try:
            decision_resp, _ = await container.cloud_gate.complete_with_consent(
                consent_id=consent_id,
                decision=body.decision,
                expected_payload_sha256=body.expected_payload_sha256,
                expected_provider=body.expected_provider,
                expected_model_id=body.expected_model_id,
                expected_quoted_max_microusd=body.expected_quoted_max_microusd,
            )
        except (CloudConsentError, BudgetExceededError, CloudQuoteUnavailableError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return decision_resp

    # ── Task Outcome Evaluation Summary (US5 / T5) ────────────────────────────

    @router.get("/api/coordinator/outcomes", response_model=TaskOutcomeSummary)
    async def get_coordinator_outcomes(
        request: Request,
        limit: int = Query(default=200, ge=1, le=500),
    ) -> TaskOutcomeSummary:
        container = request.app.state.container
        return await container.repo.get_task_outcomes_summary(limit=limit)

    @router.delete("/api/coordinator/sources/{source_id}")
    async def disconnect_coordinator_source(
        request: Request,
        source_id: str,
    ) -> dict[str, Any]:
        container = request.app.state.container
        await container.sync_worker.cancel_source(source_id)
        await container.mcp_manager.close_source(source_id)
        await container.secret_store.delete_secret("agento.mcp", source_id)
        deleted = await container.repo.delete_coordinator_source(source_id)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"Source not found: {source_id}")
        return {"deleted": True, "source_id": source_id}

    return router

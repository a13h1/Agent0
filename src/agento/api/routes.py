"""FastAPI routes for sessions, runs, SSE live trace, approvals, egress ledger, and metrics."""

from __future__ import annotations

import json
import secrets
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field

from agento.api.auth import AUTH_COOKIE_NAME
from agento.domain.errors import (
    ApprovalIntegrityError,
    ApprovalNotFoundError,
    RunNotFoundError,
)
from agento.domain.models import (
    ApprovalRecord,
    ApprovalStatus,
    AuditEventRecord,
    EgressLedgerRecord,
    MetricsSummary,
    ModelCallRecord,
    RunRecord,
    RunStatus,
    SessionRecord,
)
from agento.domain.security import Sensitivity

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


def _set_auth_cookie(response: Response, auth_token: str) -> None:
    response.set_cookie(
        key=AUTH_COOKIE_NAME,
        value=auth_token,
        httponly=True,
        samesite="strict",
        secure=False,  # localhost HTTP
    )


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

    # ── Cloud Egress Ledger & Metrics ───────────────────────────────────────────

    @router.get("/api/egress", response_model=list[EgressLedgerRecord])
    async def list_egress(
        request: Request, limit: int = Query(default=50, ge=1, le=200)
    ) -> list[EgressLedgerRecord]:
        container = request.app.state.container
        return await container.repo.list_egress(limit=limit)

    @router.get("/api/metrics/summary", response_model=MetricsSummary)
    async def metrics_summary(request: Request) -> MetricsSummary:
        container = request.app.state.container
        return await container.repo.get_metrics_summary(
            daily_budget_microusd=container.settings.daily_global_budget_microusd
        )

    return router

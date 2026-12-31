"""Typed SQLite repository for sessions, runs, hash-chained audit logs, approvals, and egress."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast

import aiosqlite
from pydantic import TypeAdapter

from agento.coordinator.availability import (
    compute_available_slots,
    compute_calendar_snapshot_hash,
    default_unconfigured_availability_profile,
    is_slot_still_open,
    validate_availability_profile,
)
from agento.domain.errors import (
    ApprovalIntegrityError,
    ApprovalNotFoundError,
    BudgetExceededError,
    CloudConsentError,
    CloudQuoteUnavailableError,
    RunNotFoundError,
    TaintViolationError,
)
from agento.domain.models import (
    ApprovalRecord,
    ApprovalStatus,
    AuditEventRecord,
    AuditEventType,
    AvailabilityProfile,
    BlobRecord,
    ChargeCertainty,
    ChatMessage,
    CloudConsentRecord,
    CloudConsentStatus,
    CoordinationWorkItem,
    CoordinatorSourceRecord,
    CoordinatorSourceView,
    EgressLedgerRecord,
    EgressLedgerView,
    EmailMessageMetadata,
    MeetingProposalRecord,
    MetricsSummary,
    ModelCallRecord,
    ModelDisclosure,
    NormalizedCalendarEvent,
    PreparedCloudRequest,
    ProposalStatus,
    ProposalWorkspaceView,
    RunRecord,
    RunStatus,
    SessionRecord,
    SlotCandidate,
    SourceContextRef,
    SourceKind,
    SourceStatus,
    SyncMode,
    TaskOutcomeRecord,
    TaskOutcomeSummary,
    VerifierStatus,
    WeekdayHours,
    WeekdayKey,
    WorkItemStatus,
)
from agento.domain.security import (
    ModelTier,
    RiskTier,
    Sensitivity,
    TrustLevel,
    canonical_json,
    canonical_tool_call_hash,
    combine_sensitivity,
    compute_audit_event_hash,
)

_MESSAGES_ADAPTER = TypeAdapter(list[ChatMessage])
GENESIS_HASH = "0" * 64


# Ended events stay cached as long as sync windows still return them; purging them sooner
# makes every sync re-add them as false calendar changes.
EVENT_RETENTION_LOOKBACK = timedelta(hours=1)


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


_OPEN_PROPOSAL_STATUSES = (ProposalStatus.ACTIVE, ProposalStatus.NEEDS_CLOUD_CONSENT)
_PROPOSAL_DISPLAY_ORDER = {
    ProposalStatus.ACTIVE: 0,
    ProposalStatus.NEEDS_CLOUD_CONSENT: 1,
    ProposalStatus.INCOMPLETE: 2,
    ProposalStatus.STALE: 2,
}


def _has_started(start_utc: str | None, now: datetime) -> bool:
    return start_utc is not None and datetime.fromisoformat(start_utc) < now


class Repository:
    """Data access layer for AgentO's SQLite flight recorder and state machine."""

    def __init__(
        self,
        db: Any,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        # Typed against Database protocol-like interface to keep imports clean
        self._db = db
        self._clock: Callable[[], datetime] = clock or (lambda: datetime.now(UTC))

    @property
    def db(self) -> Any:
        return self._db

    @property
    def _conn(self) -> aiosqlite.Connection:
        return self._db.conn

    def now_iso(self) -> str:
        return self._clock().astimezone(UTC).isoformat()

    # ── Sessions ────────────────────────────────────────────────────────────────

    async def create_session(
        self,
        *,
        title: str,
        taint_level: Sensitivity = Sensitivity.CLOUD_OK,
        default_budget_microusd: int = 50_000,
    ) -> SessionRecord:
        now = self.now_iso()
        session_id = _new_id("sess")
        async with self._db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO sessions (
                    id, title, taint_level, default_budget_microusd, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (session_id, title, taint_level.value, default_budget_microusd, now, now),
            )
        return SessionRecord(
            id=session_id,
            title=title,
            taint_level=taint_level,
            default_budget_microusd=default_budget_microusd,
            created_at=now,
            updated_at=now,
        )

    async def get_session(self, session_id: str) -> SessionRecord:
        cursor = await self._conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,))
        row = await cursor.fetchone()
        if row is None:
            raise RunNotFoundError(f"Session not found: {session_id}")
        return self._row_to_session(row)

    async def list_sessions(self, limit: int = 50) -> list[SessionRecord]:
        cursor = await self._conn.execute(
            "SELECT * FROM sessions ORDER BY updated_at DESC LIMIT ?", (limit,)
        )
        rows = await cursor.fetchall()
        return [self._row_to_session(row) for row in rows]

    async def latch_session_taint(
        self, session_id: str, incoming: Sensitivity
    ) -> tuple[Sensitivity, bool]:
        """Monotonically upgrade session taint. Never downgrades LOCAL_ONLY -> CLOUD_OK."""
        async with self._db.transaction() as conn:
            cursor = await conn.execute(
                "SELECT taint_level FROM sessions WHERE id = ?", (session_id,)
            )
            row = await cursor.fetchone()
            if row is None:
                raise RunNotFoundError(f"Session not found: {session_id}")
            current = Sensitivity(str(row["taint_level"]))
            combined = combine_sensitivity(current, incoming)
            changed = combined != current
            if changed:
                await conn.execute(
                    "UPDATE sessions SET taint_level = ?, updated_at = ? WHERE id = ?",
                    (combined.value, self.now_iso(), session_id),
                )
            return combined, changed

    # ── Runs ────────────────────────────────────────────────────────────────────

    async def create_run(
        self,
        *,
        session_id: str,
        user_prompt: str,
        budget_microusd: int,
        max_steps: int,
        allow_tier2: bool = False,
        initial_tier: ModelTier = ModelTier.T0_FAST,
        trigger: Literal["user", "coordinator"] = "user",
    ) -> RunRecord:
        now = self.now_iso()
        run_id = _new_id("run")
        async with self._db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO runs (
                    id, session_id, user_prompt, trigger, status, active_tier,
                    step_count, max_steps, budget_microusd, spent_microusd,
                    messages_json, allow_tier2, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, 0, '[]', ?, ?, ?)
                """,
                (
                    run_id,
                    session_id,
                    user_prompt,
                    trigger,
                    RunStatus.RUNNING.value,
                    initial_tier.value,
                    max_steps,
                    budget_microusd,
                    1 if allow_tier2 else 0,
                    now,
                    now,
                ),
            )
            await conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?", (now, session_id)
            )
        return await self.get_run(run_id)

    async def get_run(self, run_id: str) -> RunRecord:
        cursor = await self._conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,))
        row = await cursor.fetchone()
        if row is None:
            raise RunNotFoundError(f"Run not found: {run_id}")
        return self._row_to_run(row)

    async def list_runs(self, session_id: str | None = None, limit: int = 50) -> list[RunRecord]:
        if session_id is not None:
            cursor = await self._conn.execute(
                "SELECT * FROM runs WHERE session_id = ? ORDER BY created_at DESC LIMIT ?",
                (session_id, limit),
            )
        else:
            cursor = await self._conn.execute(
                "SELECT * FROM runs ORDER BY created_at DESC LIMIT ?", (limit,)
            )
        rows = await cursor.fetchall()
        return [self._row_to_run(row) for row in rows]

    async def save_run_state(
        self,
        run_id: str,
        *,
        status: RunStatus | None = None,
        active_tier: ModelTier | None = None,
        step_count: int | None = None,
        spent_microusd: int | None = None,
        messages: list[ChatMessage] | None = None,
        final_response: str | None = None,
        error_message: str | None = None,
    ) -> RunRecord:
        now = utc_now_iso()
        updates: list[str] = ["updated_at = ?"]
        params: list[Any] = [now]

        if status is not None:
            updates.append("status = ?")
            params.append(status.value)
        if active_tier is not None:
            updates.append("active_tier = ?")
            params.append(active_tier.value)
        if step_count is not None:
            updates.append("step_count = ?")
            params.append(step_count)
        if spent_microusd is not None:
            updates.append("spent_microusd = ?")
            params.append(spent_microusd)
        if messages is not None:
            updates.append("messages_json = ?")
            params.append(_MESSAGES_ADAPTER.dump_json(messages).decode("utf-8"))
        if final_response is not None:
            updates.append("final_response = ?")
            params.append(final_response)
        if error_message is not None:
            updates.append("error_message = ?")
            params.append(error_message)

        params.append(run_id)
        sql = f"UPDATE runs SET {', '.join(updates)} WHERE id = ?"  # noqa: S608
        async with self._db.transaction() as conn:
            await conn.execute(sql, tuple(params))
        return await self.get_run(run_id)

    async def add_run_spend(self, run_id: str, delta_microusd: int) -> int:
        if delta_microusd <= 0:
            run = await self.get_run(run_id)
            return run.spent_microusd
        async with self._db.transaction() as conn:
            await conn.execute(
                "UPDATE runs SET spent_microusd = spent_microusd + ?, updated_at = ? WHERE id = ?",
                (delta_microusd, self.now_iso(), run_id),
            )
            cursor = await conn.execute(
                "SELECT spent_microusd FROM runs WHERE id = ?", (run_id,)
            )
            row = await cursor.fetchone()
            if row is None:
                raise RunNotFoundError(f"Run not found: {run_id}")
            return int(row["spent_microusd"])

    # ── Append-Only Hash-Chained Audit Log ──────────────────────────────────────

    async def append_audit_event(
        self,
        *,
        run_id: str,
        session_id: str,
        step_num: int,
        event_type: AuditEventType,
        payload: dict[str, Any],
    ) -> AuditEventRecord:
        now = self.now_iso()
        payload_json = canonical_json(payload)
        async with self._db.transaction() as conn:
            cursor = await conn.execute(
                "SELECT event_hash FROM audit_events ORDER BY seq DESC LIMIT 1"
            )
            last = await cursor.fetchone()
            prev_hash = str(last["event_hash"]) if last is not None else GENESIS_HASH
            event_hash = compute_audit_event_hash(
                prev_hash=prev_hash,
                run_id=run_id,
                step_num=step_num,
                event_type=event_type.value,
                payload_json=payload_json,
                created_at=now,
            )
            insert_cur = await conn.execute(
                """
                INSERT INTO audit_events (
                    run_id, session_id, step_num, event_type,
                    payload_json, prev_hash, event_hash, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    session_id,
                    step_num,
                    event_type.value,
                    payload_json,
                    prev_hash,
                    event_hash,
                    now,
                ),
            )
            seq = int(insert_cur.lastrowid or 0)
        return AuditEventRecord(
            seq=seq,
            run_id=run_id,
            session_id=session_id,
            step_num=step_num,
            event_type=event_type,
            payload=payload,
            prev_hash=prev_hash,
            event_hash=event_hash,
            created_at=now,
        )

    async def list_audit_events(self, run_id: str) -> list[AuditEventRecord]:
        cursor = await self._conn.execute(
            "SELECT * FROM audit_events WHERE run_id = ? ORDER BY seq ASC", (run_id,)
        )
        rows = await cursor.fetchall()
        return [self._row_to_audit(row) for row in rows]

    async def verify_audit_chain(self) -> bool:
        """Verify cryptographic continuity of the entire append-only audit log."""
        cursor = await self._conn.execute("SELECT * FROM audit_events ORDER BY seq ASC")
        rows = await cursor.fetchall()
        expected_prev = GENESIS_HASH
        for row in rows:
            prev_hash = str(row["prev_hash"])
            if prev_hash != expected_prev:
                return False
            recomputed = compute_audit_event_hash(
                prev_hash=prev_hash,
                run_id=str(row["run_id"]),
                step_num=int(row["step_num"]),
                event_type=str(row["event_type"]),
                payload_json=str(row["payload_json"]),
                created_at=str(row["created_at"]),
            )
            if recomputed != str(row["event_hash"]):
                return False
            expected_prev = recomputed
        return True

    # ── Model Calls & Spend Accounting ──────────────────────────────────────────

    async def record_model_call(
        self,
        *,
        run_id: str,
        step_num: int,
        tier: ModelTier,
        provider: str,
        model_id: str,
        is_local: bool,
        input_tokens: int,
        cached_input_tokens: int,
        output_tokens: int,
        latency_ms: int,
        cost_microusd: int,
        verifier_status: VerifierStatus,
        escalation_reason: str | None = None,
    ) -> ModelCallRecord:
        now = self.now_iso()
        call_id = _new_id("mc")
        async with self._db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO model_calls (
                    id, run_id, step_num, tier, provider, model_id, is_local,
                    input_tokens, cached_input_tokens, output_tokens, latency_ms,
                    cost_microusd, verifier_status, escalation_reason, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    call_id,
                    run_id,
                    step_num,
                    tier.value,
                    provider,
                    model_id,
                    1 if is_local else 0,
                    input_tokens,
                    cached_input_tokens,
                    output_tokens,
                    latency_ms,
                    cost_microusd,
                    verifier_status.value,
                    escalation_reason,
                    now,
                ),
            )
        return ModelCallRecord(
            id=call_id,
            run_id=run_id,
            step_num=step_num,
            tier=tier,
            provider=provider,
            model_id=model_id,
            is_local=is_local,
            input_tokens=input_tokens,
            cached_input_tokens=cached_input_tokens,
            output_tokens=output_tokens,
            latency_ms=latency_ms,
            cost_microusd=cost_microusd,
            verifier_status=verifier_status,
            escalation_reason=escalation_reason,
            created_at=now,
        )

    async def record_quarantine_model_call(
        self,
        *,
        run_id: str,
        step_num: int,
        provider: str,
        model_id: str,
        input_tokens: int,
        output_tokens: int,
        latency_ms: int,
        verifier_status: VerifierStatus,
        tier: ModelTier = ModelTier.T0_FAST,
    ) -> ModelCallRecord:
        """Record a local tool-less quarantine extraction call in model_calls (C7)."""
        return await self.record_model_call(
            run_id=run_id,
            step_num=step_num,
            tier=tier,
            provider=provider,
            model_id=model_id,
            is_local=True,
            input_tokens=input_tokens,
            cached_input_tokens=0,
            output_tokens=output_tokens,
            latency_ms=latency_ms,
            cost_microusd=0,
            verifier_status=verifier_status,
            escalation_reason="quarantine_extract",
        )

    async def list_model_calls(self, run_id: str) -> list[ModelCallRecord]:
        cursor = await self._conn.execute(
            "SELECT * FROM model_calls WHERE run_id = ? ORDER BY created_at ASC", (run_id,)
        )
        rows = await cursor.fetchall()
        return [self._row_to_model_call(row) for row in rows]

    async def get_daily_spend_microusd(self) -> int:
        """Authoritative daily cloud spend from egress_ledger (settled + reserved + UNKNOWN, E8)."""
        today_prefix = self._clock().astimezone(UTC).strftime("%Y-%m-%d")
        cursor = await self._conn.execute(
            """
            SELECT COALESCE(SUM(
                CASE
                    WHEN dispatch_state = 'COMPLETED' THEN cost_microusd
                    WHEN dispatch_state IN ('DISPATCHING', 'UNKNOWN') THEN reserved_microusd
                    WHEN dispatch_state = 'FAILED' AND charge_certainty = 'SETTLED'
                        THEN cost_microusd
                    WHEN dispatch_state = 'FAILED' AND charge_certainty = 'UNCERTAIN'
                        THEN reserved_microusd
                    ELSE 0
                END
            ), 0) AS total
            FROM egress_ledger
            WHERE sent_at >= ?
            """,
            (today_prefix,),
        )
        row = await cursor.fetchone()
        return int(row["total"]) if row is not None else 0

    async def get_run_spend_microusd(self, run_id: str) -> int:
        """Authoritative per-run cloud spend from egress_ledger (E8)."""
        cursor = await self._conn.execute(
            """
            SELECT COALESCE(SUM(
                CASE
                    WHEN dispatch_state = 'COMPLETED' THEN cost_microusd
                    WHEN dispatch_state IN ('DISPATCHING', 'UNKNOWN') THEN reserved_microusd
                    WHEN dispatch_state = 'FAILED' AND charge_certainty = 'SETTLED'
                        THEN cost_microusd
                    WHEN dispatch_state = 'FAILED' AND charge_certainty = 'UNCERTAIN'
                        THEN reserved_microusd
                    ELSE 0
                END
            ), 0) AS total
            FROM egress_ledger
            WHERE run_id = ?
            """,
            (run_id,),
        )
        row = await cursor.fetchone()
        return int(row["total"]) if row is not None else 0

    # ── Cloud Egress Ledger ─────────────────────────────────────────────────────

    async def record_egress_preflight(
        self,
        *,
        run_id: str,
        session_id: str,
        destination_host: str,
        provider: str,
        model_id: str,
        request_payload_json: str,
        consent_id: str | None = None,
        reserved_microusd: int = 0,
        max_output_tokens: int = 0,
        price_version: str | None = None,
    ) -> EgressLedgerRecord:
        now = self.now_iso()
        egress_id = _new_id("egr")
        payload_bytes = request_payload_json.encode("utf-8")
        request_bytes = len(payload_bytes)
        payload_sha256 = hashlib.sha256(payload_bytes).hexdigest()
        async with self._db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO egress_ledger (
                    id, run_id, session_id, destination_host, provider, model_id,
                    request_payload_json, payload_sha256, request_bytes, consent_id,
                    dispatch_state, charge_certainty, reserved_microusd, max_output_tokens,
                    price_version, http_status, cost_microusd, sent_at, completed_at, scrubbed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'DISPATCHING', 'UNCERTAIN',
                        ?, ?, ?, NULL, 0, ?, NULL, NULL)
                """,
                (
                    egress_id,
                    run_id,
                    session_id,
                    destination_host,
                    provider,
                    model_id,
                    request_payload_json,
                    payload_sha256,
                    request_bytes,
                    consent_id,
                    reserved_microusd,
                    max_output_tokens,
                    price_version,
                    now,
                ),
            )
        return EgressLedgerRecord(
            id=egress_id,
            run_id=run_id,
            session_id=session_id,
            destination_host=destination_host,
            provider=provider,
            model_id=model_id,
            request_payload_json=request_payload_json,
            payload_sha256=payload_sha256,
            request_bytes=request_bytes,
            consent_id=consent_id,
            dispatch_state=CloudConsentStatus.DISPATCHING.value,
            charge_certainty=ChargeCertainty.UNCERTAIN.value,
            reserved_microusd=reserved_microusd,
            max_output_tokens=max_output_tokens,
            price_version=price_version,
            http_status=None,
            cost_microusd=0,
            sent_at=now,
            completed_at=None,
            scrubbed_at=None,
        )

    async def reserve_ordinary_egress_atomic(
        self,
        *,
        session_id: str,
        run_id: str,
        destination_host: str,
        provider: str,
        model_id: str,
        request_payload_json: str,
        reserved_microusd: int,
        max_output_tokens: int,
        daily_budget_microusd: int,
    ) -> EgressLedgerRecord:
        """Atomically verify CLOUD_OK taint + budgets and reserve DISPATCHING egress row."""
        now_dt = self._clock().astimezone(UTC)
        now = now_dt.isoformat()
        today_prefix = now_dt.strftime("%Y-%m-%d")
        egress_id = _new_id("egr")
        payload_bytes = request_payload_json.encode("utf-8")
        request_bytes = len(payload_bytes)
        payload_sha256 = hashlib.sha256(payload_bytes).hexdigest()

        async with self._db.transaction() as conn:
            sess_cur = await conn.execute(
                "SELECT taint_level FROM sessions WHERE id = ?", (session_id,)
            )
            sess_row = await sess_cur.fetchone()
            if sess_row is None:
                raise RunNotFoundError(f"Session not found: {session_id}")
            if str(sess_row["taint_level"]) != Sensitivity.CLOUD_OK.value:
                raise TaintViolationError(
                    f"Blocked cloud egress to {provider}/{model_id}: "
                    f"session {session_id} is tainted LOCAL_ONLY."
                )

            run_cur = await conn.execute(
                "SELECT budget_microusd FROM runs WHERE id = ?", (run_id,)
            )
            run_row = await run_cur.fetchone()
            if run_row is None:
                raise RunNotFoundError(f"Run not found: {run_id}")
            run_budget = int(run_row["budget_microusd"])

            run_spent_cur = await conn.execute(
                """
                SELECT COALESCE(SUM(
                    CASE
                        WHEN dispatch_state = 'COMPLETED' THEN cost_microusd
                        WHEN dispatch_state IN ('DISPATCHING', 'UNKNOWN') THEN reserved_microusd
                        WHEN dispatch_state = 'FAILED' AND charge_certainty = 'SETTLED'
                            THEN cost_microusd
                        WHEN dispatch_state = 'FAILED' AND charge_certainty = 'UNCERTAIN'
                            THEN reserved_microusd
                        ELSE 0
                    END
                ), 0) AS total
                FROM egress_ledger WHERE run_id = ?
                """,
                (run_id,),
            )
            run_spent_row = await run_spent_cur.fetchone()
            run_spent = int(run_spent_row["total"]) if run_spent_row else 0
            if run_spent >= run_budget or run_spent + reserved_microusd > run_budget:
                raise BudgetExceededError(
                    f"Run {run_id} cannot reserve {reserved_microusd} microusd "
                    f"({run_spent} / {run_budget} already used)."
                )

            daily_cur = await conn.execute(
                """
                SELECT COALESCE(SUM(
                    CASE
                        WHEN dispatch_state = 'COMPLETED' THEN cost_microusd
                        WHEN dispatch_state IN ('DISPATCHING', 'UNKNOWN') THEN reserved_microusd
                        WHEN dispatch_state = 'FAILED' AND charge_certainty = 'SETTLED'
                            THEN cost_microusd
                        WHEN dispatch_state = 'FAILED' AND charge_certainty = 'UNCERTAIN'
                            THEN reserved_microusd
                        ELSE 0
                    END
                ), 0) AS total
                FROM egress_ledger WHERE sent_at >= ?
                """,
                (today_prefix,),
            )
            daily_row = await daily_cur.fetchone()
            daily_spent = int(daily_row["total"]) if daily_row else 0
            if (
                daily_spent >= daily_budget_microusd
                or daily_spent + reserved_microusd > daily_budget_microusd
            ):
                raise BudgetExceededError(
                    f"Daily global budget cannot reserve {reserved_microusd} microusd "
                    f"({daily_spent} / {daily_budget_microusd} already used)."
                )

            await conn.execute(
                """
                INSERT INTO egress_ledger (
                    id, run_id, session_id, destination_host, provider, model_id,
                    request_payload_json, payload_sha256, request_bytes, consent_id,
                    dispatch_state, charge_certainty, reserved_microusd, max_output_tokens,
                    price_version, http_status, cost_microusd, sent_at, completed_at, scrubbed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'DISPATCHING', 'UNCERTAIN',
                        ?, ?, NULL, NULL, 0, ?, NULL, NULL)
                """,
                (
                    egress_id,
                    run_id,
                    session_id,
                    destination_host,
                    provider,
                    model_id,
                    request_payload_json,
                    payload_sha256,
                    request_bytes,
                    reserved_microusd,
                    max_output_tokens,
                    now,
                ),
            )

        return EgressLedgerRecord(
            id=egress_id,
            run_id=run_id,
            session_id=session_id,
            destination_host=destination_host,
            provider=provider,
            model_id=model_id,
            request_payload_json=request_payload_json,
            payload_sha256=payload_sha256,
            request_bytes=request_bytes,
            consent_id=None,
            dispatch_state=CloudConsentStatus.DISPATCHING.value,
            charge_certainty=ChargeCertainty.UNCERTAIN.value,
            reserved_microusd=reserved_microusd,
            max_output_tokens=max_output_tokens,
            price_version=None,
            http_status=None,
            cost_microusd=0,
            sent_at=now,
            completed_at=None,
            scrubbed_at=None,
        )

    async def complete_egress_record(
        self,
        egress_id: str,
        *,
        http_status: int | None,
        cost_microusd: int,
        dispatch_state: CloudConsentStatus = CloudConsentStatus.COMPLETED,
        charge_certainty: ChargeCertainty = ChargeCertainty.SETTLED,
        scrub_payload: bool = True,
    ) -> None:
        """Finalize egress state and atomically scrub raw payload to digest+metadata (D11/C5)."""
        now = self.now_iso()
        async with self._db.transaction() as conn:
            if scrub_payload:
                await conn.execute(
                    """
                    UPDATE egress_ledger
                    SET http_status = ?, cost_microusd = ?, dispatch_state = ?,
                        charge_certainty = ?, completed_at = ?,
                        request_payload_json = NULL, scrubbed_at = ?
                    WHERE id = ?
                    """,
                    (
                        http_status,
                        cost_microusd,
                        dispatch_state.value,
                        charge_certainty.value,
                        now,
                        now,
                        egress_id,
                    ),
                )
            else:
                await conn.execute(
                    """
                    UPDATE egress_ledger
                    SET http_status = ?, cost_microusd = ?, dispatch_state = ?,
                        charge_certainty = ?, completed_at = ?
                    WHERE id = ?
                    """,
                    (
                        http_status,
                        cost_microusd,
                        dispatch_state.value,
                        charge_certainty.value,
                        now,
                        egress_id,
                    ),
                )

    async def list_egress(self, limit: int = 50) -> list[EgressLedgerRecord]:
        cursor = await self._conn.execute(
            "SELECT * FROM egress_ledger ORDER BY sent_at DESC LIMIT ?", (limit,)
        )
        rows = await cursor.fetchall()
        return [self._row_to_egress(row) for row in rows]

    async def list_egress_redacted(self, limit: int = 50) -> list[EgressLedgerView]:
        """Return redacted egress views without ever exposing raw private request JSON (D11)."""
        records = await self.list_egress(limit=limit)
        return [
            EgressLedgerView(
                id=r.id,
                run_id=r.run_id,
                session_id=r.session_id,
                destination_host=r.destination_host,
                provider=r.provider,
                model_id=r.model_id,
                payload_state=(
                    "SCRUBBED" if r.request_payload_json is None else "IN_FLIGHT"
                ),
                payload_sha256=r.payload_sha256,
                request_bytes=r.request_bytes,
                dispatch_state=CloudConsentStatus(r.dispatch_state),
                charge_certainty=ChargeCertainty(r.charge_certainty),
                reserved_microusd=r.reserved_microusd,
                cost_microusd=r.cost_microusd,
                http_status=r.http_status,
                sent_at=r.sent_at,
                completed_at=r.completed_at,
                scrubbed_at=r.scrubbed_at,
            )
            for r in records
        ]

    # ── Approvals (Tamper-Proof L2 Gate) ────────────────────────────────────────

    async def create_approval(
        self,
        *,
        run_id: str,
        step_num: int,
        tool_call_id: str,
        tool_name: str,
        args: dict[str, Any],
        risk_tier: RiskTier,
        diff_preview: str,
    ) -> ApprovalRecord:
        now = self.now_iso()
        approval_id = _new_id("apr")
        args_json = canonical_json(args)
        args_sha256 = canonical_tool_call_hash(tool_name, args)
        async with self._db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO approvals (
                    id, run_id, step_num, tool_call_id, tool_name, args_json,
                    args_sha256, risk_tier, diff_preview, status, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    approval_id,
                    run_id,
                    step_num,
                    tool_call_id,
                    tool_name,
                    args_json,
                    args_sha256,
                    risk_tier.value,
                    diff_preview,
                    ApprovalStatus.PENDING.value,
                    now,
                ),
            )
        return await self.get_approval(approval_id)

    async def get_approval(self, approval_id: str) -> ApprovalRecord:
        cursor = await self._conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,))
        row = await cursor.fetchone()
        if row is None:
            raise ApprovalNotFoundError(f"Approval not found: {approval_id}")
        return self._row_to_approval(row)

    async def list_approvals(
        self, *, status: ApprovalStatus | None = None, limit: int = 50
    ) -> list[ApprovalRecord]:
        if status is not None:
            cursor = await self._conn.execute(
                "SELECT * FROM approvals WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                (status.value, limit),
            )
        else:
            cursor = await self._conn.execute(
                "SELECT * FROM approvals ORDER BY created_at DESC LIMIT ?", (limit,)
            )
        rows = await cursor.fetchall()
        return [self._row_to_approval(row) for row in rows]

    async def transition_approval(
        self,
        approval_id: str,
        *,
        expected_status: ApprovalStatus,
        new_status: ApprovalStatus,
        decision_note: str | None = None,
    ) -> ApprovalRecord:
        now = self.now_iso()
        async with self._db.transaction() as conn:
            cursor = await conn.execute(
                "SELECT * FROM approvals WHERE id = ?", (approval_id,)
            )
            row = await cursor.fetchone()
            if row is None:
                raise ApprovalNotFoundError(f"Approval not found: {approval_id}")
            current_status = ApprovalStatus(str(row["status"]))
            if current_status != expected_status:
                raise ApprovalIntegrityError(
                    f"Approval {approval_id} is {current_status.value}, "
                    f"expected {expected_status.value}"
                )
            decided_at = (
                now
                if new_status in (ApprovalStatus.APPROVED, ApprovalStatus.REJECTED)
                else row["decided_at"]
            )
            note = decision_note if decision_note is not None else row["decision_note"]
            await conn.execute(
                """
                UPDATE approvals
                SET status = ?, decision_note = ?, decided_at = ?
                WHERE id = ?
                """,
                (new_status.value, note, decided_at, approval_id),
            )
        return await self.get_approval(approval_id)

    # ── Offloaded Blobs ─────────────────────────────────────────────────────────

    async def store_blob(
        self,
        *,
        run_id: str,
        content_type: str,
        trust_level: TrustLevel,
        sensitivity: Sensitivity,
        body: str,
    ) -> BlobRecord:
        now = self.now_iso()
        blob_id = _new_id("blob")
        byte_size = len(body.encode("utf-8"))
        async with self._db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO blobs (
                    id, run_id, content_type, trust_level, sensitivity, body, byte_size, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    blob_id,
                    run_id,
                    content_type,
                    trust_level.value,
                    sensitivity.value,
                    body,
                    byte_size,
                    now,
                ),
            )
        return BlobRecord(
            id=blob_id,
            run_id=run_id,
            content_type=content_type,
            trust_level=trust_level,
            sensitivity=sensitivity,
            body=body,
            byte_size=byte_size,
            created_at=now,
        )

    async def get_blob(self, blob_id: str) -> BlobRecord | None:
        cursor = await self._conn.execute("SELECT * FROM blobs WHERE id = ?", (blob_id,))
        row = await cursor.fetchone()
        if row is None:
            return None
        return BlobRecord(
            id=str(row["id"]),
            run_id=str(row["run_id"]),
            content_type=str(row["content_type"]),
            trust_level=TrustLevel(str(row["trust_level"])),
            sensitivity=Sensitivity(str(row["sensitivity"])),
            body=str(row["body"]),
            byte_size=int(row["byte_size"]),
            created_at=str(row["created_at"]),
        )

    # ── Metrics ─────────────────────────────────────────────────────────────────

    async def get_metrics_summary(self, *, daily_budget_microusd: int) -> MetricsSummary:
        cur = await self._conn.execute(
            """
            SELECT
                COUNT(*) AS total_runs,
                COALESCE(SUM(CASE WHEN status = 'COMPLETED' THEN 1 ELSE 0 END), 0) AS completed_runs
            FROM runs
            """
        )
        run_row = await cur.fetchone()
        total_runs = int(run_row["total_runs"]) if run_row else 0
        completed_runs = int(run_row["completed_runs"]) if run_row else 0

        cur = await self._conn.execute(
            "SELECT COUNT(*) AS cnt FROM approvals WHERE status = 'PENDING'"
        )
        apr_row = await cur.fetchone()
        waiting_approvals = int(apr_row["cnt"]) if apr_row else 0

        cur = await self._conn.execute(
            """
            SELECT
                COUNT(*) AS total_calls,
                COALESCE(SUM(CASE WHEN is_local = 1 THEN 1 ELSE 0 END), 0) AS local_calls,
                COALESCE(SUM(CASE WHEN is_local = 0 THEN 1 ELSE 0 END), 0) AS cloud_calls
            FROM model_calls
            """
        )
        mc_row = await cur.fetchone()
        local_model_calls = int(mc_row["local_calls"]) if mc_row else 0
        cloud_model_calls = int(mc_row["cloud_calls"]) if mc_row else 0

        today_cost = await self.get_daily_spend_microusd()

        cur = await self._conn.execute(
            """
            SELECT
                COUNT(*) AS cnt,
                COALESCE(SUM(CASE WHEN consent_id IS NOT NULL THEN 1 ELSE 0 END), 0)
                    AS consented_calls,
                COALESCE(SUM(
                    CASE
                        WHEN dispatch_state = 'COMPLETED' THEN cost_microusd
                        WHEN dispatch_state IN ('DISPATCHING', 'UNKNOWN') THEN reserved_microusd
                        WHEN dispatch_state = 'FAILED' AND charge_certainty = 'SETTLED'
                            THEN cost_microusd
                        WHEN dispatch_state = 'FAILED' AND charge_certainty = 'UNCERTAIN'
                            THEN reserved_microusd
                        ELSE 0
                    END
                ), 0) AS total_egress_cost
            FROM egress_ledger
            """
        )
        egr_row = await cur.fetchone()
        total_egress_calls = int(egr_row["cnt"]) if egr_row else 0
        consented_cloud_calls = int(egr_row["consented_calls"]) if egr_row else 0
        total_cost_microusd = int(egr_row["total_egress_cost"]) if egr_row else 0
        cloud_model_calls += consented_cloud_calls
        total_model_calls = local_model_calls + cloud_model_calls

        cur = await self._conn.execute(
            """
            SELECT escalation_reason, COUNT(*) AS cnt
            FROM model_calls
            WHERE escalation_reason IS NOT NULL
            GROUP BY escalation_reason
            """
        )
        escalations = {str(r["escalation_reason"]): int(r["cnt"]) for r in await cur.fetchall()}

        cur = await self._conn.execute(
            """
            SELECT verifier_status, COUNT(*) AS cnt
            FROM model_calls
            GROUP BY verifier_status
            """
        )
        verifiers = {str(r["verifier_status"]): int(r["cnt"]) for r in await cur.fetchall()}

        ratio = (local_model_calls / total_model_calls) if total_model_calls > 0 else 1.0

        return MetricsSummary(
            total_runs=total_runs,
            completed_runs=completed_runs,
            waiting_approvals=waiting_approvals,
            total_model_calls=total_model_calls,
            local_model_calls=local_model_calls,
            cloud_model_calls=cloud_model_calls,
            local_call_ratio=round(ratio, 4),
            total_cost_microusd=total_cost_microusd,
            today_cost_microusd=today_cost,
            daily_budget_microusd=daily_budget_microusd,
            total_egress_calls=total_egress_calls,
            escalations_by_reason=escalations,
            verifier_counts=verifiers,
        )

    # ── Row Mappers ─────────────────────────────────────────────────────────────

    def _row_to_session(self, row: aiosqlite.Row) -> SessionRecord:
        return SessionRecord(
            id=str(row["id"]),
            title=str(row["title"]),
            taint_level=Sensitivity(str(row["taint_level"])),
            default_budget_microusd=int(row["default_budget_microusd"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def _row_to_run(self, row: aiosqlite.Row) -> RunRecord:
        raw_msgs = str(row["messages_json"])
        messages = _MESSAGES_ADAPTER.validate_json(raw_msgs) if raw_msgs else []
        raw_trigger = str(row["trigger"]) if "trigger" in row.keys() else "user"  # noqa: SIM118
        trigger: Literal["user", "coordinator"] = (
            "coordinator" if raw_trigger == "coordinator" else "user"
        )
        return RunRecord(
            id=str(row["id"]),
            session_id=str(row["session_id"]),
            user_prompt=str(row["user_prompt"]),
            trigger=trigger,
            status=RunStatus(str(row["status"])),
            active_tier=ModelTier(str(row["active_tier"])),
            step_count=int(row["step_count"]),
            max_steps=int(row["max_steps"]),
            budget_microusd=int(row["budget_microusd"]),
            spent_microusd=int(row["spent_microusd"]),
            messages=messages,
            allow_tier2=bool(row["allow_tier2"]),
            final_response=(
                str(row["final_response"]) if row["final_response"] is not None else None
            ),
            error_message=(
                str(row["error_message"]) if row["error_message"] is not None else None
            ),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def _row_to_audit(self, row: aiosqlite.Row) -> AuditEventRecord:
        return AuditEventRecord(
            seq=int(row["seq"]),
            run_id=str(row["run_id"]),
            session_id=str(row["session_id"]),
            step_num=int(row["step_num"]),
            event_type=AuditEventType(str(row["event_type"])),
            payload=json.loads(str(row["payload_json"])),
            prev_hash=str(row["prev_hash"]),
            event_hash=str(row["event_hash"]),
            created_at=str(row["created_at"]),
        )

    def _row_to_model_call(self, row: aiosqlite.Row) -> ModelCallRecord:
        return ModelCallRecord(
            id=str(row["id"]),
            run_id=str(row["run_id"]),
            step_num=int(row["step_num"]),
            tier=ModelTier(str(row["tier"])),
            provider=str(row["provider"]),
            model_id=str(row["model_id"]),
            is_local=bool(row["is_local"]),
            input_tokens=int(row["input_tokens"]),
            cached_input_tokens=int(row["cached_input_tokens"]),
            output_tokens=int(row["output_tokens"]),
            latency_ms=int(row["latency_ms"]),
            cost_microusd=int(row["cost_microusd"]),
            verifier_status=VerifierStatus(str(row["verifier_status"])),
            escalation_reason=(
                str(row["escalation_reason"]) if row["escalation_reason"] is not None else None
            ),
            created_at=str(row["created_at"]),
        )

    def _row_to_egress(self, row: aiosqlite.Row) -> EgressLedgerRecord:
        keys = set(row.keys())
        return EgressLedgerRecord(
            id=str(row["id"]),
            run_id=str(row["run_id"]),
            session_id=str(row["session_id"]),
            destination_host=str(row["destination_host"]),
            provider=str(row["provider"]),
            model_id=str(row["model_id"]),
            request_payload_json=(
                str(row["request_payload_json"])
                if row["request_payload_json"] is not None
                else None
            ),
            payload_sha256=str(row["payload_sha256"]) if "payload_sha256" in keys else "",
            request_bytes=int(row["request_bytes"]),
            consent_id=(
                str(row["consent_id"])
                if "consent_id" in keys and row["consent_id"] is not None
                else None
            ),
            dispatch_state=(
                str(row["dispatch_state"]) if "dispatch_state" in keys else "COMPLETED"
            ),
            charge_certainty=(
                str(row["charge_certainty"]) if "charge_certainty" in keys else "SETTLED"
            ),
            reserved_microusd=(
                int(row["reserved_microusd"]) if "reserved_microusd" in keys else 0
            ),
            max_output_tokens=(
                int(row["max_output_tokens"]) if "max_output_tokens" in keys else 0
            ),
            price_version=(
                str(row["price_version"])
                if "price_version" in keys and row["price_version"] is not None
                else None
            ),
            http_status=int(row["http_status"]) if row["http_status"] is not None else None,
            cost_microusd=int(row["cost_microusd"]),
            sent_at=str(row["sent_at"]),
            completed_at=str(row["completed_at"]) if row["completed_at"] is not None else None,
            scrubbed_at=(
                str(row["scrubbed_at"])
                if "scrubbed_at" in keys and row["scrubbed_at"] is not None
                else None
            ),
        )

    def _row_to_approval(self, row: aiosqlite.Row) -> ApprovalRecord:
        return ApprovalRecord(
            id=str(row["id"]),
            run_id=str(row["run_id"]),
            step_num=int(row["step_num"]),
            tool_call_id=str(row["tool_call_id"]),
            tool_name=str(row["tool_name"]),
            args=json.loads(str(row["args_json"])),
            args_sha256=str(row["args_sha256"]),
            risk_tier=RiskTier(str(row["risk_tier"])),
            diff_preview=str(row["diff_preview"]),
            status=ApprovalStatus(str(row["status"])),
            decision_note=(
                str(row["decision_note"]) if row["decision_note"] is not None else None
            ),
            created_at=str(row["created_at"]),
            decided_at=str(row["decided_at"]) if row["decided_at"] is not None else None,
        )

    # ── Coordinator Session & Read-Only MCP Sources (US1) ──────────────────────

    async def get_or_create_coordinator_session(
        self, *, default_budget_microusd: int = 50_000
    ) -> SessionRecord:
        """Return the dedicated coordinator session, always latched LOCAL_ONLY (C2/E5)."""
        coord_id = "sess_coordinator"
        now = self.now_iso()
        async with self._db.transaction() as conn:
            cur = await conn.execute("SELECT * FROM sessions WHERE id = ?", (coord_id,))
            row = await cur.fetchone()
            if row is not None:
                if str(row["taint_level"]) != Sensitivity.LOCAL_ONLY.value:
                    await conn.execute(
                        "UPDATE sessions SET taint_level = ?, updated_at = ? WHERE id = ?",
                        (Sensitivity.LOCAL_ONLY.value, now, coord_id),
                    )
                    cur2 = await conn.execute("SELECT * FROM sessions WHERE id = ?", (coord_id,))
                    row2 = await cur2.fetchone()
                    if row2 is not None:
                        return self._row_to_session(row2)
                return self._row_to_session(row)

            await conn.execute(
                """
                INSERT INTO sessions (
                    id, title, taint_level, default_budget_microusd, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    coord_id,
                    "Meeting Coordinator (Local-Only)",
                    Sensitivity.LOCAL_ONLY.value,
                    default_budget_microusd,
                    now,
                    now,
                ),
            )
        return await self.get_session(coord_id)

    async def create_coordinator_source(
        self,
        *,
        source_id: str | None = None,
        kind: SourceKind,
        display_name: str,
        publisher: str,
        server_version: str,
        launch_command: list[str],
        read_only_scopes: list[str],
        readable_data_summary: str,
        token_storage_info: str,
        allowed_tools: dict[str, str],
        sync_mode: SyncMode = SyncMode.SNAPSHOT,
        reconcile_interval_seconds: int = 300,
        max_staleness_seconds: int = 900,
        max_page_bytes: int = 262_144,
        max_snapshot_bytes: int = 2_000_000,
    ) -> CoordinatorSourceRecord:
        now = self.now_iso()
        sid = source_id or _new_id("src")
        async with self._db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO coordinator_sources (
                    id, kind, display_name, publisher, server_version,
                    launch_command_json, read_only_scopes_json, readable_data_summary,
                    token_storage_info, allowed_tools_json, sync_mode,
                    reconcile_interval_seconds, max_staleness_seconds,
                    max_page_bytes, max_snapshot_bytes, status, dirty,
                    consecutive_failures, disclosure_accepted_at, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?)
                """,
                (
                    sid,
                    kind.value,
                    display_name,
                    publisher,
                    server_version,
                    json.dumps(launch_command),
                    json.dumps(read_only_scopes),
                    readable_data_summary,
                    token_storage_info,
                    canonical_json(allowed_tools),
                    sync_mode.value,
                    reconcile_interval_seconds,
                    max_staleness_seconds,
                    max_page_bytes,
                    max_snapshot_bytes,
                    SourceStatus.CONNECTING.value,
                    now,
                    now,
                    now,
                ),
            )
        rec = await self.get_coordinator_source(sid)
        if rec is None:
            raise RunNotFoundError(f"Failed to load created source: {sid}")
        return rec

    async def get_coordinator_source(self, source_id: str) -> CoordinatorSourceRecord | None:
        cur = await self._conn.execute(
            "SELECT * FROM coordinator_sources WHERE id = ?", (source_id,)
        )
        row = await cur.fetchone()
        return self._row_to_source(row) if row is not None else None

    async def list_coordinator_sources(
        self, *, kind: SourceKind | None = None
    ) -> list[CoordinatorSourceRecord]:
        if kind is not None:
            cur = await self._conn.execute(
                "SELECT * FROM coordinator_sources WHERE kind = ? ORDER BY created_at ASC",
                (kind.value,),
            )
        else:
            cur = await self._conn.execute(
                "SELECT * FROM coordinator_sources ORDER BY created_at ASC"
            )
        rows = await cur.fetchall()
        return [self._row_to_source(r) for r in rows]

    async def update_coordinator_source_state(
        self,
        source_id: str,
        *,
        status: SourceStatus | None = None,
        dirty: bool | None = None,
        sync_mode: SyncMode | None = None,
        cursor: str | None = None,
        clear_cursor: bool = False,
        window_start_utc: str | None = None,
        window_end_utc: str | None = None,
        last_attempt_at: str | None = None,
        last_success_at: str | None = None,
        next_due_at: str | None = None,
        consecutive_failures: int | None = None,
        last_error_category: str | None = None,
        clear_error: bool = False,
        allowed_tools: dict[str, str] | None = None,
    ) -> CoordinatorSourceRecord:
        now = self.now_iso()
        updates: list[str] = ["updated_at = ?"]
        params: list[Any] = [now]

        if status is not None:
            updates.append("status = ?")
            params.append(status.value)
        if dirty is not None:
            updates.append("dirty = ?")
            params.append(1 if dirty else 0)
        if sync_mode is not None:
            updates.append("sync_mode = ?")
            params.append(sync_mode.value)
        if clear_cursor:
            updates.append("cursor = NULL")
        elif cursor is not None:
            updates.append("cursor = ?")
            params.append(cursor)
        if window_start_utc is not None:
            updates.append("window_start_utc = ?")
            params.append(window_start_utc)
        if window_end_utc is not None:
            updates.append("window_end_utc = ?")
            params.append(window_end_utc)
        if last_attempt_at is not None:
            updates.append("last_attempt_at = ?")
            params.append(last_attempt_at)
        if last_success_at is not None:
            updates.append("last_success_at = ?")
            params.append(last_success_at)
        if next_due_at is not None:
            updates.append("next_due_at = ?")
            params.append(next_due_at)
        if consecutive_failures is not None:
            updates.append("consecutive_failures = ?")
            params.append(consecutive_failures)
        if clear_error:
            updates.append("last_error_category = NULL")
        elif last_error_category is not None:
            updates.append("last_error_category = ?")
            params.append(last_error_category)
        if allowed_tools is not None:
            updates.append("allowed_tools_json = ?")
            params.append(canonical_json(allowed_tools))

        params.append(source_id)
        sql = f"UPDATE coordinator_sources SET {', '.join(updates)} WHERE id = ?"  # noqa: S608
        async with self._db.transaction() as conn:
            cur = await conn.execute(sql, tuple(params))
            if cur.rowcount == 0:
                raise RunNotFoundError(f"Source not found: {source_id}")
        rec = await self.get_coordinator_source(source_id)
        if rec is None:
            raise RunNotFoundError(f"Source not found: {source_id}")
        return rec

    async def delete_coordinator_source(self, source_id: str) -> bool:
        """Delete a source and cascade-purge its cached events and work items atomically."""
        async with self._db.transaction() as conn:
            await self._detach_proposal_references(
                conn, proposal_filter="source_id = ?", param=source_id
            )
            await conn.execute(
                "DELETE FROM coordinator_events WHERE source_id = ?", (source_id,)
            )
            await conn.execute(
                "DELETE FROM coordinator_work_items WHERE source_id = ?", (source_id,)
            )
            cur = await conn.execute(
                "DELETE FROM coordinator_sources WHERE id = ?", (source_id,)
            )
            await self._recheck_active_proposals(conn, reason="calendar_changed")
            return cur.rowcount > 0

    async def _detach_proposal_references(
        self,
        conn: aiosqlite.Connection,
        *,
        proposal_filter: Literal["source_id = ?", "expires_at < ?"],
        param: str,
    ) -> None:
        """Unlink consent/outcome history from proposals about to be deleted.

        The content-free rows are kept for cost auditing; an undecided consent is expired and
        its private payload scrubbed because its proposal no longer exists.
        """
        now = self.now_iso()
        doomed = f"SELECT id FROM coordinator_proposals WHERE {proposal_filter}"  # noqa: S608
        await conn.execute(
            f"""
            UPDATE cloud_consents
            SET status = 'EXPIRED', prepared_body_json = NULL, scrubbed_at = ?
            WHERE status = 'PREPARED' AND proposal_id IN ({doomed})
            """,  # noqa: S608
            (now, param),
        )
        for table in ("cloud_consents", "task_outcomes"):
            await conn.execute(
                f"UPDATE {table} SET proposal_id = NULL "  # noqa: S608
                f"WHERE proposal_id IN ({doomed})",
                (param,),
            )

    def source_to_view(self, rec: CoordinatorSourceRecord) -> CoordinatorSourceView:
        is_fresh = False
        if (
            rec.status == SourceStatus.FRESH
            and not rec.dirty
            and rec.last_success_at is not None
        ):
            try:
                last_ok = datetime.fromisoformat(rec.last_success_at)
                now_dt = self._clock().astimezone(UTC)
                is_fresh = (now_dt - last_ok) <= timedelta(seconds=rec.max_staleness_seconds)
            except ValueError:
                is_fresh = False
        return CoordinatorSourceView(
            id=rec.id,
            kind=rec.kind,
            display_name=rec.display_name,
            publisher=rec.publisher,
            server_version=rec.server_version,
            launch_command=rec.launch_command,
            read_only_scopes=rec.read_only_scopes,
            readable_data_summary=rec.readable_data_summary,
            token_storage_info=rec.token_storage_info,
            sync_mode=rec.sync_mode,
            status=rec.status,
            dirty=rec.dirty,
            last_attempt_at=rec.last_attempt_at,
            last_success_at=rec.last_success_at,
            next_due_at=rec.next_due_at,
            consecutive_failures=rec.consecutive_failures,
            last_error_category=rec.last_error_category,
            is_fresh=is_fresh,
        )

    def _row_to_source(self, row: aiosqlite.Row) -> CoordinatorSourceRecord:
        return CoordinatorSourceRecord(
            id=str(row["id"]),
            kind=SourceKind(str(row["kind"])),
            display_name=str(row["display_name"]),
            publisher=str(row["publisher"]),
            server_version=str(row["server_version"]),
            launch_command=cast(list[str], json.loads(str(row["launch_command_json"]))),
            read_only_scopes=cast(list[str], json.loads(str(row["read_only_scopes_json"]))),
            readable_data_summary=str(row["readable_data_summary"]),
            token_storage_info=str(row["token_storage_info"]),
            allowed_tools=cast(dict[str, str], json.loads(str(row["allowed_tools_json"]))),
            sync_mode=SyncMode(str(row["sync_mode"])),
            reconcile_interval_seconds=int(row["reconcile_interval_seconds"]),
            max_staleness_seconds=int(row["max_staleness_seconds"]),
            max_page_bytes=int(row["max_page_bytes"]),
            max_snapshot_bytes=int(row["max_snapshot_bytes"]),
            status=SourceStatus(str(row["status"])),
            dirty=bool(row["dirty"]),
            cursor=str(row["cursor"]) if row["cursor"] is not None else None,
            window_start_utc=(
                str(row["window_start_utc"]) if row["window_start_utc"] is not None else None
            ),
            window_end_utc=(
                str(row["window_end_utc"]) if row["window_end_utc"] is not None else None
            ),
            last_attempt_at=(
                str(row["last_attempt_at"]) if row["last_attempt_at"] is not None else None
            ),
            last_success_at=(
                str(row["last_success_at"]) if row["last_success_at"] is not None else None
            ),
            next_due_at=str(row["next_due_at"]) if row["next_due_at"] is not None else None,
            consecutive_failures=int(row["consecutive_failures"]),
            last_error_category=(
                str(row["last_error_category"])
                if row["last_error_category"] is not None
                else None
            ),
            disclosure_accepted_at=str(row["disclosure_accepted_at"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    # ── Availability Settings, C4 Events & Durable Work Items (US2) ────────────

    async def get_availability_profile(self) -> AvailabilityProfile:
        cur = await self._conn.execute("SELECT * FROM availability_settings WHERE id = 1")
        row = await cur.fetchone()
        if row is None:
            return default_unconfigured_availability_profile()
        raw_hours = cast(dict[str, dict[str, Any]], json.loads(str(row["working_hours_json"])))
        hours: dict[WeekdayKey, WeekdayHours] = {
            cast(WeekdayKey, k): WeekdayHours.model_validate(v) for k, v in raw_hours.items()
        }
        return AvailabilityProfile(
            configured=bool(row["configured"]),
            timezone=str(row["timezone"]),
            working_hours=hours,
            default_duration_minutes=int(row["default_duration_minutes"]),
            allowed_durations_minutes=cast(
                list[int], json.loads(str(row["allowed_durations_json"]))
            ),
            buffer_minutes=int(row["buffer_minutes"]),
            treat_tentative_as_busy=bool(row["treat_tentative_as_busy"]),
            search_horizon_days=int(row["search_horizon_days"]),
            updated_at=str(row["updated_at"]),
        )

    async def save_availability_profile(
        self, profile: AvailabilityProfile
    ) -> tuple[AvailabilityProfile, int]:
        """Validate, save availability rules, and recheck ACTIVE proposals against them (T11)."""
        validated = validate_availability_profile(profile)
        now = self.now_iso()
        hours_json = canonical_json(
            {k: v.model_dump() for k, v in validated.working_hours.items()}
        )
        durations_json = json.dumps(validated.allowed_durations_minutes)
        async with self._db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO availability_settings (
                    id, timezone, working_hours_json, default_duration_minutes,
                    allowed_durations_json, buffer_minutes, treat_tentative_as_busy,
                    search_horizon_days, configured, updated_at
                )
                VALUES (1, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(id) DO UPDATE SET
                    timezone = excluded.timezone,
                    working_hours_json = excluded.working_hours_json,
                    default_duration_minutes = excluded.default_duration_minutes,
                    allowed_durations_json = excluded.allowed_durations_json,
                    buffer_minutes = excluded.buffer_minutes,
                    treat_tentative_as_busy = excluded.treat_tentative_as_busy,
                    search_horizon_days = excluded.search_horizon_days,
                    configured = 1,
                    updated_at = excluded.updated_at
                """,
                (
                    validated.timezone,
                    hours_json,
                    validated.default_duration_minutes,
                    durations_json,
                    validated.buffer_minutes,
                    1 if validated.treat_tentative_as_busy else 0,
                    validated.search_horizon_days,
                    now,
                ),
            )
            rechecked = await self._recheck_active_proposals(conn, reason="rules_updated")
            await self._requeue_unblocked_proposals(conn, inputs_changed=True)
        saved = await self.get_availability_profile()
        return saved, rechecked

    async def _requeue_work_item(self, conn: aiosqlite.Connection, work_item_id: str) -> None:
        """Queue a finished work item again; it keeps its run and proposal (C1 replay rule)."""
        await conn.execute(
            """
            UPDATE coordinator_work_items
            SET status = 'PENDING', attempt_count = 0, error_category = NULL,
                next_attempt_at = NULL, transient_body = NULL, updated_at = ?
            WHERE id = ? AND status IN ('DONE', 'INCOMPLETE')
            """,
            (self.now_iso(), work_item_id),
        )

    async def _is_superseded(self, prop: MeetingProposalRecord) -> bool:
        latest = await self.get_latest_work_item_version(
            source_id=prop.source_id, item_id=prop.source_item_id
        )
        return latest is not None and latest != prop.source_item_version

    async def _recheck_active_proposals(
        self,
        conn: aiosqlite.Connection,
        *,
        reason: Literal["calendar_changed", "rules_updated"],
        proposal_id: str | None = None,
    ) -> int:
        """Deterministically recheck open proposals after calendar or rule changes.

        Covers ACTIVE and NEEDS_CLOUD_CONSENT. Alternatives that no longer fit are dropped, and
        an undecided cloud preview listing one is expired. If the suggested slot is gone (or, when
        awaiting consent, every option is), the proposal becomes STALE and its email is queued
        again for a new suggestion. Returns the number of proposals checked.
        """
        cur = await conn.execute(
            """
            SELECT * FROM coordinator_proposals
            WHERE status IN ('ACTIVE', 'NEEDS_CLOUD_CONSENT') AND (? IS NULL OR id = ?)
            """,
            (proposal_id, proposal_id),
        )
        proposals = [self._row_to_proposal(r) for r in await cur.fetchall()]
        if not proposals:
            return 0

        now_dt = self._clock().astimezone(UTC)
        now = now_dt.isoformat()
        profile = await self.get_availability_profile()
        events = await self.list_coordinator_events()
        snapshot_hash = compute_calendar_snapshot_hash(events)

        def still_open(start_utc: str | None, end_utc: str | None) -> bool:
            return is_slot_still_open(
                profile=profile, events=events, start_utc=start_utc, end_utc=end_utc
            )

        for prop in proposals:
            stale_reason: str = reason
            requeue = False
            alternatives = [
                a
                for a in prop.alternatives
                if not _has_started(a.start_utc, now_dt) and still_open(a.start_utc, a.end_utc)
            ]
            if prop.status == ProposalStatus.NEEDS_CLOUD_CONSENT:
                usable = bool(alternatives)
            else:
                usable = still_open(prop.suggested_start_utc, prop.suggested_end_utc)

            if await self._is_superseded(prop):
                stale_reason = "superseded_version"
            elif _has_started(prop.suggested_start_utc, now_dt):
                stale_reason = "suggested_time_passed"  # Nothing useful to recompute
            elif usable:
                if len(alternatives) < len(prop.alternatives):
                    await self._expire_undecided_consents(conn, prop.id)
                await conn.execute(
                    """
                    UPDATE coordinator_proposals
                    SET calendar_snapshot_hash = ?, availability_updated_at = ?,
                        alternatives_json = ?
                    WHERE id = ?
                    """,
                    (
                        snapshot_hash,
                        profile.updated_at,
                        json.dumps([a.model_dump() for a in alternatives]),
                        prop.id,
                    ),
                )
                continue
            else:
                requeue = prop.expires_at > now
            await conn.execute(
                """
                UPDATE coordinator_proposals
                SET status = 'STALE', stale_reason = ?, updated_at = ?
                WHERE id = ?
                """,
                (stale_reason, now, prop.id),
            )
            await self._expire_undecided_consents(conn, prop.id)
            if requeue:
                await self._requeue_work_item(conn, prop.work_item_id)
        return len(proposals)

    async def _expire_undecided_consents(
        self, conn: aiosqlite.Connection, proposal_id: str
    ) -> None:
        """Expire and scrub previews whose payload no longer matches the calendar."""
        await conn.execute(
            """
            UPDATE cloud_consents
            SET status = 'EXPIRED', prepared_body_json = NULL, scrubbed_at = ?
            WHERE status = 'PREPARED' AND proposal_id = ?
            """,
            (self.now_iso(), proposal_id),
        )

    async def _requeue_unblocked_proposals(
        self, conn: aiosqlite.Connection, *, inputs_changed: bool
    ) -> None:
        """Queue proposals the availability gate blocked once it can produce slots again.

        `no_available_slots` is a real answer, so it is only retried when inputs changed;
        otherwise every unchanged sync would trigger model calls (FR-006).
        """
        now_dt = self._clock().astimezone(UTC)
        cur = await conn.execute(
            """
            SELECT * FROM coordinator_proposals
            WHERE status = 'INCOMPLETE' AND expires_at > ?
              AND json_extract(model_disclosure_json, '$.model_id') = 'c4_availability_gate'
              AND (? OR stale_reason != 'no_available_slots')
            """,
            (now_dt.isoformat(), inputs_changed),
        )
        blocked = [self._row_to_proposal(r) for r in await cur.fetchall()]
        if not blocked:
            return
        gate = compute_available_slots(
            profile=await self.get_availability_profile(),
            sources=await self.list_coordinator_sources(),
            events=await self.list_coordinator_events(),
            now_utc=now_dt,
        )
        if not gate.reliable or not gate.candidates:
            return
        for prop in blocked:
            if not await self._is_superseded(prop):
                await self._requeue_work_item(conn, prop.work_item_id)

    async def list_coordinator_events(
        self, *, source_id: str | None = None
    ) -> list[NormalizedCalendarEvent]:
        if source_id is not None:
            cur = await self._conn.execute(
                "SELECT * FROM coordinator_events WHERE source_id = ? ORDER BY start_utc ASC",
                (source_id,),
            )
        else:
            cur = await self._conn.execute(
                "SELECT * FROM coordinator_events ORDER BY start_utc ASC"
            )
        rows = await cur.fetchall()
        return [self._row_to_event(r) for r in rows]

    async def apply_calendar_sync_atomic(
        self,
        *,
        source_id: str,
        events: list[NormalizedCalendarEvent],
        deleted_event_ids: list[str],
        sync_mode: SyncMode,
        next_cursor: str | None,
        window_start_utc: str,
        window_end_utc: str,
        next_due_at: str,
        clear_dirty: bool = True,
        full_window: bool | None = None,
    ) -> int:
        """Atomically reconcile calendar events, enqueue work items on delta, and advance state.

        `full_window` means `events` is the complete window, so absent events were deleted.
        Events that merely aged out are left for `purge_expired_window_data`, not reported.
        """
        now = self.now_iso()
        reconcile_missing = (
            sync_mode == SyncMode.SNAPSHOT if full_window is None else full_window
        )

        def aged_out(ev: NormalizedCalendarEvent) -> bool:
            return not ev.is_incomplete and ev.end_utc < window_start_utc

        changed_count = 0
        async with self._db.transaction() as conn:
            cur = await conn.execute(
                "SELECT * FROM coordinator_events WHERE source_id = ?",
                (source_id,),
            )
            existing_rows = await cur.fetchall()
            existing_by_id: dict[str, NormalizedCalendarEvent] = {
                str(r["id"]): self._row_to_event(r) for r in existing_rows
            }
            incoming_ids: set[str] = set()

            for ev in events:
                incoming_ids.add(ev.id)
                prev = existing_by_id.get(ev.id)
                if prev is None and aged_out(ev):
                    continue
                if prev is None or prev.canonical_hash != ev.canonical_hash:
                    changed_count += 1
                    await conn.execute(
                        """
                        INSERT INTO coordinator_events (
                            id, source_id, calendar_id, event_id, recurring_series_id,
                            original_start_utc, version_etag, canonical_hash,
                            start_utc, end_utc, is_all_day, event_timezone,
                            event_status, response_status, busy_status,
                            is_incomplete, incomplete_reason, title, organizer,
                            last_modified_at, synced_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(id) DO UPDATE SET
                            recurring_series_id = excluded.recurring_series_id,
                            original_start_utc = excluded.original_start_utc,
                            version_etag = excluded.version_etag,
                            canonical_hash = excluded.canonical_hash,
                            start_utc = excluded.start_utc,
                            end_utc = excluded.end_utc,
                            is_all_day = excluded.is_all_day,
                            event_timezone = excluded.event_timezone,
                            event_status = excluded.event_status,
                            response_status = excluded.response_status,
                            busy_status = excluded.busy_status,
                            is_incomplete = excluded.is_incomplete,
                            incomplete_reason = excluded.incomplete_reason,
                            title = excluded.title,
                            organizer = excluded.organizer,
                            last_modified_at = excluded.last_modified_at,
                            synced_at = excluded.synced_at
                        """,
                        (
                            ev.id,
                            ev.source_id,
                            ev.calendar_id,
                            ev.event_id,
                            ev.recurring_series_id,
                            ev.original_start_utc,
                            ev.version_etag,
                            ev.canonical_hash,
                            ev.start_utc,
                            ev.end_utc,
                            1 if ev.is_all_day else 0,
                            ev.event_timezone,
                            ev.event_status,
                            ev.response_status,
                            ev.busy_status,
                            1 if ev.is_incomplete else 0,
                            ev.incomplete_reason,
                            ev.title,
                            ev.organizer,
                            ev.last_modified_at,
                            ev.synced_at,
                        ),
                    )
                    await conn.execute(
                        """
                        INSERT OR IGNORE INTO coordinator_work_items (
                            id, source_id, item_id, item_version, item_kind,
                            status, attempt_count, created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, 'calendar', 'PENDING', 0, ?, ?)
                        """,
                        (_new_id("wrk"), source_id, ev.event_id, ev.version_etag, now, now),
                    )

            if reconcile_missing:
                # Complete window fetched: remove in-window events missing from it (E2)
                for old_id, old_ev in existing_by_id.items():
                    if old_id in incoming_ids or aged_out(old_ev):
                        continue
                    await conn.execute("DELETE FROM coordinator_events WHERE id = ?", (old_id,))
                    changed_count += 1
                    await conn.execute(
                        """
                        INSERT OR IGNORE INTO coordinator_work_items (
                            id, source_id, item_id, item_version, item_kind,
                            status, attempt_count, created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, 'calendar', 'PENDING', 0, ?, ?)
                        """,
                        (
                            _new_id("wrk"),
                            source_id,
                            old_ev.event_id,
                            f"deleted:{old_ev.version_etag}",
                            now,
                            now,
                        ),
                    )
            else:
                # Delta: apply only explicit deletions
                for del_event_id in deleted_event_ids:
                    del_cur = await conn.execute(
                        "DELETE FROM coordinator_events WHERE source_id = ? AND event_id = ?",
                        (source_id, del_event_id),
                    )
                    if (del_cur.rowcount or 0) > 0:
                        changed_count += 1
                        await conn.execute(
                            """
                            INSERT OR IGNORE INTO coordinator_work_items (
                                id, source_id, item_id, item_version, item_kind,
                                status, attempt_count, created_at, updated_at
                            )
                            VALUES (?, ?, ?, ?, 'calendar', 'PENDING', 0, ?, ?)
                            """,
                            (
                                _new_id("wrk"),
                                source_id,
                                del_event_id,
                                f"deleted:{now}",
                                now,
                                now,
                            ),
                        )

            dirty_sql = "dirty = 0," if clear_dirty else ""
            await conn.execute(
                f"""
                UPDATE coordinator_sources
                SET status = ?, {dirty_sql} sync_mode = ?, cursor = ?,
                    window_start_utc = ?, window_end_utc = ?,
                    last_success_at = ?, next_due_at = ?,
                    consecutive_failures = 0, last_error_category = NULL,
                    updated_at = ?
                WHERE id = ?
                """,  # noqa: S608
                (
                    SourceStatus.FRESH.value if clear_dirty else SourceStatus.STALE.value,
                    sync_mode.value,
                    next_cursor,
                    window_start_utc,
                    window_end_utc,
                    now,
                    next_due_at,
                    now,
                    source_id,
                ),
            )
            if changed_count > 0:
                await self._recheck_active_proposals(conn, reason="calendar_changed")
            await self._requeue_unblocked_proposals(conn, inputs_changed=changed_count > 0)
        return changed_count

    async def apply_email_sync_atomic(
        self,
        *,
        source_id: str,
        messages: list[EmailMessageMetadata],
        sync_mode: SyncMode,
        next_cursor: str | None,
        window_start_utc: str,
        next_due_at: str,
        clear_dirty: bool = True,
    ) -> int:
        """Atomically enqueue new/changed email work items and update source sync state."""
        now = self.now_iso()
        enqueued = 0
        async with self._db.transaction() as conn:
            for msg in messages:
                cur = await conn.execute(
                    """
                    INSERT OR IGNORE INTO coordinator_work_items (
                        id, source_id, item_id, item_version, item_kind,
                        status, attempt_count, source_received_at, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, 'email', 'PENDING', 0, ?, ?, ?)
                    """,
                    (
                        _new_id("wrk"),
                        source_id,
                        msg.message_id,
                        msg.version_etag,
                        msg.received_at_utc,
                        now,
                        now,
                    ),
                )
                if (cur.rowcount or 0) > 0:
                    enqueued += 1
                    await self._retire_older_versions(conn, source_id, msg)

            dirty_sql = "dirty = 0," if clear_dirty else ""
            await conn.execute(
                f"""
                UPDATE coordinator_sources
                SET status = ?, {dirty_sql} sync_mode = ?, cursor = ?,
                    window_start_utc = ?, last_success_at = ?, next_due_at = ?,
                    consecutive_failures = 0, last_error_category = NULL,
                    updated_at = ?
                WHERE id = ?
                """,  # noqa: S608
                (
                    SourceStatus.FRESH.value if clear_dirty else SourceStatus.STALE.value,
                    sync_mode.value,
                    next_cursor,
                    window_start_utc,
                    now,
                    next_due_at,
                    now,
                    source_id,
                ),
            )
        return enqueued

    async def _retire_older_versions(
        self, conn: aiosqlite.Connection, source_id: str, msg: EmailMessageMetadata
    ) -> None:
        """Mark open proposals from older versions of an email STALE and expire their previews."""
        cur = await conn.execute(
            """
            SELECT id FROM coordinator_proposals
            WHERE source_id = ? AND source_item_id = ? AND source_item_version != ?
              AND status IN ('ACTIVE', 'NEEDS_CLOUD_CONSENT')
            """,
            (source_id, msg.message_id, msg.version_etag),
        )
        for row in await cur.fetchall():
            proposal_id = str(row["id"])
            await conn.execute(
                """
                UPDATE coordinator_proposals
                SET status = 'STALE', stale_reason = 'superseded_version'
                WHERE id = ?
                """,
                (proposal_id,),
            )
            await self._expire_undecided_consents(conn, proposal_id)

    async def record_sync_transition_audit(
        self,
        *,
        source_id: str,
        phase: str,
        outcome: str,
        error_category: str | None = None,
        attempt: int | None = None,
        run_id: str | None = None,
    ) -> None:
        """Append a strictly content-free SYNC_TRANSITION audit event (FR-013, C7)."""
        sess = await self.get_or_create_coordinator_session()
        resolved_run_id = run_id
        if resolved_run_id is None:
            cur = await self._conn.execute(
                """
                SELECT id FROM runs
                WHERE session_id = ? AND user_prompt = 'coordinator:sync_transitions'
                ORDER BY created_at DESC LIMIT 1
                """,
                (sess.id,),
            )
            row = await cur.fetchone()
            if row is not None:
                resolved_run_id = str(row["id"])
            else:
                audit_run = await self.create_run(
                    session_id=sess.id,
                    user_prompt="coordinator:sync_transitions",
                    budget_microusd=0,
                    max_steps=1,
                    trigger="coordinator",
                )
                await self.save_run_state(
                    audit_run.id,
                    status=RunStatus.COMPLETED,
                    final_response="coordinator:sync_transitions",
                )
                resolved_run_id = audit_run.id

        payload: dict[str, Any] = {
            "source_id": source_id,
            "phase": phase,
            "outcome": outcome,
        }
        if error_category is not None:
            payload["error_category"] = error_category
        if attempt is not None:
            payload["attempt"] = attempt
        await self.append_audit_event(
            run_id=resolved_run_id,
            session_id=sess.id,
            step_num=0,
            event_type=AuditEventType.SYNC_TRANSITION,
            payload=payload,
        )

    async def recover_abandoned_sources(self) -> int:
        """On startup, reset crashed SYNCING/dirty sources (not in backoff) for immediate sync."""
        now = self.now_iso()
        async with self._db.transaction() as conn:
            cur = await conn.execute(
                """
                UPDATE coordinator_sources
                SET status = CASE WHEN status = 'SYNCING' THEN 'STALE' ELSE status END,
                    next_due_at = NULL,
                    updated_at = ?
                WHERE consecutive_failures = 0
                  AND status NOT IN ('DISCONNECTED', 'AUTH_ERROR', 'DISABLED_FOR_REVIEW')
                  AND (status IN ('SYNCING', 'CONNECTING') OR dirty = 1)
                """,
                (now,),
            )
            return int(cur.rowcount or 0)

    async def recover_abandoned_work_items(self) -> int:
        """On startup, reset any PROCESSING work items back to PENDING (C1)."""
        now = self.now_iso()
        async with self._db.transaction() as conn:
            cur = await conn.execute(
                """
                UPDATE coordinator_work_items
                SET status = 'PENDING', transient_body = NULL, updated_at = ?
                WHERE status = 'PROCESSING'
                """,
                (now,),
            )
            return int(cur.rowcount or 0)

    async def list_work_items(
        self, *, status: WorkItemStatus | None = None
    ) -> list[CoordinationWorkItem]:
        if status is not None:
            cur = await self._conn.execute(
                "SELECT * FROM coordinator_work_items WHERE status = ? ORDER BY created_at ASC",
                (status.value,),
            )
        else:
            cur = await self._conn.execute(
                "SELECT * FROM coordinator_work_items ORDER BY created_at ASC"
            )
        rows = await cur.fetchall()
        return [self._row_to_work_item(r) for r in rows]

    async def claim_next_pending_work_item(self) -> CoordinationWorkItem | None:
        """Atomically claim the oldest due PENDING work item (C1).

        Items waiting for a retry are skipped until due, and emails from a source that needs
        the user (auth error, review, disconnected) wait until it is reconnected.
        """
        now = self.now_iso()
        async with self._db.transaction() as conn:
            cur = await conn.execute(
                """
                SELECT * FROM coordinator_work_items
                WHERE status = 'PENDING'
                  AND (next_attempt_at IS NULL OR next_attempt_at <= ?)
                  AND (item_kind != 'email' OR source_id NOT IN (
                      SELECT id FROM coordinator_sources
                      WHERE status IN ('AUTH_ERROR', 'DISABLED_FOR_REVIEW', 'DISCONNECTED')
                  ))
                ORDER BY created_at ASC
                LIMIT 1
                """,
                (now,),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            wid = str(row["id"])
            await conn.execute(
                """
                UPDATE coordinator_work_items
                SET status = 'PROCESSING', attempt_count = attempt_count + 1,
                    next_attempt_at = NULL, updated_at = ?
                WHERE id = ?
                """,
                (now, wid),
            )
            cur2 = await conn.execute("SELECT * FROM coordinator_work_items WHERE id = ?", (wid,))
            updated = await cur2.fetchone()
            return self._row_to_work_item(updated) if updated is not None else None

    async def get_work_item(self, work_item_id: str) -> CoordinationWorkItem | None:
        cur = await self._conn.execute(
            "SELECT * FROM coordinator_work_items WHERE id = ?", (work_item_id,)
        )
        row = await cur.fetchone()
        return self._row_to_work_item(row) if row is not None else None

    async def link_work_item_run(self, work_item_id: str, run_id: str) -> None:
        """Persist the run before any work so every retry reuses it (one run per item)."""
        async with self._db.transaction() as conn:
            await conn.execute(
                "UPDATE coordinator_work_items SET run_id = ?, updated_at = ? WHERE id = ?",
                (run_id, self.now_iso(), work_item_id),
            )

    async def defer_work_item(
        self, work_item_id: str, *, error_category: str, delay_seconds: int
    ) -> None:
        """Return a temporarily failed item to PENDING and purge its body until the retry (E4)."""
        now_dt = self._clock().astimezone(UTC)
        async with self._db.transaction() as conn:
            await conn.execute(
                """
                UPDATE coordinator_work_items
                SET status = 'PENDING', transient_body = NULL, error_category = ?,
                    next_attempt_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    error_category,
                    (now_dt + timedelta(seconds=delay_seconds)).isoformat(),
                    now_dt.isoformat(),
                    work_item_id,
                ),
            )

    async def get_latest_work_item_version(
        self, *, source_id: str, item_id: str
    ) -> str | None:
        cur = await self._conn.execute(
            """
            SELECT item_version FROM coordinator_work_items
            WHERE source_id = ? AND item_id = ?
            ORDER BY created_at DESC, rowid DESC
            LIMIT 1
            """,
            (source_id, item_id),
        )
        row = await cur.fetchone()
        return str(row["item_version"]) if row is not None else None

    async def set_work_item_transient_body(self, work_item_id: str, body: str | None) -> None:
        async with self._db.transaction() as conn:
            await conn.execute(
                "UPDATE coordinator_work_items SET transient_body = ?, updated_at = ? WHERE id = ?",
                (body, self.now_iso(), work_item_id),
            )

    async def finish_work_item(
        self,
        work_item_id: str,
        *,
        status: WorkItemStatus,
        run_id: str | None = None,
        proposal_id: str | None = None,
        error_category: str | None = None,
    ) -> CoordinationWorkItem:
        """Mark work item DONE or INCOMPLETE and purge transient_body atomically (E4)."""
        now = self.now_iso()
        async with self._db.transaction() as conn:
            await conn.execute(
                """
                UPDATE coordinator_work_items
                SET status = ?, transient_body = NULL,
                    run_id = COALESCE(?, run_id),
                    proposal_id = COALESCE(?, proposal_id),
                    error_category = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (status.value, run_id, proposal_id, error_category, now, work_item_id),
            )
            cur = await conn.execute(
                "SELECT * FROM coordinator_work_items WHERE id = ?", (work_item_id,)
            )
            row = await cur.fetchone()
            if row is None:
                raise RunNotFoundError(f"Work item not found: {work_item_id}")
            return self._row_to_work_item(row)

    def _row_to_event(self, row: aiosqlite.Row) -> NormalizedCalendarEvent:
        return NormalizedCalendarEvent(
            id=str(row["id"]),
            source_id=str(row["source_id"]),
            calendar_id=str(row["calendar_id"]),
            event_id=str(row["event_id"]),
            recurring_series_id=(
                str(row["recurring_series_id"])
                if row["recurring_series_id"] is not None
                else None
            ),
            original_start_utc=(
                str(row["original_start_utc"]) if row["original_start_utc"] is not None else None
            ),
            version_etag=str(row["version_etag"]),
            canonical_hash=str(row["canonical_hash"]),
            start_utc=str(row["start_utc"]),
            end_utc=str(row["end_utc"]),
            is_all_day=bool(row["is_all_day"]),
            event_timezone=(
                str(row["event_timezone"]) if row["event_timezone"] is not None else None
            ),
            event_status=cast(Any, str(row["event_status"])),
            response_status=cast(Any, str(row["response_status"])),
            busy_status=cast(Any, str(row["busy_status"])),
            is_incomplete=bool(row["is_incomplete"]),
            incomplete_reason=(
                str(row["incomplete_reason"]) if row["incomplete_reason"] is not None else None
            ),
            title=str(row["title"]),
            organizer=str(row["organizer"]),
            last_modified_at=(
                str(row["last_modified_at"]) if row["last_modified_at"] is not None else None
            ),
            synced_at=str(row["synced_at"]),
        )

    def _row_to_work_item(self, row: aiosqlite.Row) -> CoordinationWorkItem:
        return CoordinationWorkItem(
            id=str(row["id"]),
            source_id=str(row["source_id"]),
            item_id=str(row["item_id"]),
            item_version=str(row["item_version"]),
            item_kind=cast(Any, str(row["item_kind"])),
            status=WorkItemStatus(str(row["status"])),
            transient_body=(
                str(row["transient_body"]) if row["transient_body"] is not None else None
            ),
            run_id=str(row["run_id"]) if row["run_id"] is not None else None,
            proposal_id=str(row["proposal_id"]) if row["proposal_id"] is not None else None,
            error_category=(
                str(row["error_category"]) if row["error_category"] is not None else None
            ),
            attempt_count=int(row["attempt_count"]),
            source_received_at=(
                str(row["source_received_at"]) if row["source_received_at"] is not None else None
            ),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    # ── Meeting Proposals, Freshness Recheck & E4 Window Retention (US3) ───────

    async def save_proposal_and_finish_work_atomic(
        self,
        *,
        work_item: CoordinationWorkItem,
        run_id: str,
        status: ProposalStatus,
        stale_reason: str | None,
        suggested_start_utc: str | None,
        suggested_end_utc: str | None,
        why_it_fits: str,
        source_context: list[SourceContextRef],
        alternatives: list[SlotCandidate],
        calendar_snapshot_hash: str,
        availability_updated_at: str,
        model_disclosure: ModelDisclosure | None,
        expires_at: str,
        work_final_status: WorkItemStatus,
        work_error_category: str | None = None,
    ) -> MeetingProposalRecord:
        """Atomically save proposal (checking commit-time version freshness) and finish work."""
        now = self.now_iso()
        effective_status = status
        effective_stale_reason = stale_reason

        async with self._db.transaction() as conn:
            # Commit-time freshness check: an older version N MUST NOT display as current after N+1
            latest_cur = await conn.execute(
                """
                SELECT item_version FROM coordinator_work_items
                WHERE source_id = ? AND item_id = ?
                ORDER BY created_at DESC, rowid DESC
                LIMIT 1
                """,
                (work_item.source_id, work_item.item_id),
            )
            latest_row = await latest_cur.fetchone()
            if (
                latest_row is not None
                and str(latest_row["item_version"]) != work_item.item_version
                and effective_status in _OPEN_PROPOSAL_STATUSES
            ):
                effective_status = ProposalStatus.STALE
                effective_stale_reason = "superseded_version"

            existing_cur = await conn.execute(
                "SELECT id FROM coordinator_proposals WHERE work_item_id = ?",
                (work_item.id,),
            )
            existing_row = await existing_cur.fetchone()
            proposal_id = str(existing_row["id"]) if existing_row is not None else _new_id("prop")

            src_ctx_json = json.dumps([s.model_dump() for s in source_context])
            alt_json = json.dumps([a.model_dump() for a in alternatives])
            disc_json = (
                model_disclosure.model_dump_json() if model_disclosure is not None else "{}"
            )

            await conn.execute(
                """
                INSERT INTO coordinator_proposals (
                    id, work_item_id, run_id, source_id, source_item_id, source_item_version,
                    status, stale_reason, suggested_start_utc, suggested_end_utc,
                    why_it_fits, source_context_json, alternatives_json,
                    calendar_snapshot_hash, availability_updated_at, model_disclosure_json,
                    expires_at, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(work_item_id) DO UPDATE SET
                    status = excluded.status,
                    stale_reason = excluded.stale_reason,
                    suggested_start_utc = excluded.suggested_start_utc,
                    suggested_end_utc = excluded.suggested_end_utc,
                    why_it_fits = excluded.why_it_fits,
                    source_context_json = excluded.source_context_json,
                    alternatives_json = excluded.alternatives_json,
                    calendar_snapshot_hash = excluded.calendar_snapshot_hash,
                    availability_updated_at = excluded.availability_updated_at,
                    model_disclosure_json = excluded.model_disclosure_json,
                    updated_at = excluded.updated_at
                """,
                (
                    proposal_id,
                    work_item.id,
                    run_id,
                    work_item.source_id,
                    work_item.item_id,
                    work_item.item_version,
                    effective_status.value,
                    effective_stale_reason,
                    suggested_start_utc,
                    suggested_end_utc,
                    why_it_fits,
                    src_ctx_json,
                    alt_json,
                    calendar_snapshot_hash,
                    availability_updated_at,
                    disc_json,
                    expires_at,
                    now,
                    now,
                ),
            )

            # E4: purge transient_body in the same transaction as work-item completion
            await conn.execute(
                """
                UPDATE coordinator_work_items
                SET status = ?, transient_body = NULL, run_id = ?, proposal_id = ?,
                    error_category = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    work_final_status.value,
                    run_id,
                    proposal_id,
                    work_error_category,
                    now,
                    work_item.id,
                ),
            )

            # The calendar or rules may have changed while the local model was running
            if effective_status in _OPEN_PROPOSAL_STATUSES:
                profile = await self.get_availability_profile()
                current_hash = compute_calendar_snapshot_hash(await self.list_coordinator_events())
                if (
                    calendar_snapshot_hash != current_hash
                    or availability_updated_at != profile.updated_at
                ):
                    await self._recheck_active_proposals(
                        conn,
                        reason=(
                            "calendar_changed"
                            if calendar_snapshot_hash != current_hash
                            else "rules_updated"
                        ),
                        proposal_id=proposal_id,
                    )
                    rechecked = await self.get_proposal(proposal_id)
                    if rechecked is not None:
                        effective_status = rechecked.status

            # Complete linked coordinator run with content-free summary label
            run_status = (
                RunStatus.COMPLETED
                if work_final_status == WorkItemStatus.DONE
                else RunStatus.FAILED
            )
            await conn.execute(
                """
                UPDATE runs
                SET status = ?, final_response = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    run_status.value,
                    f"coordinator:proposal:{proposal_id}:{effective_status.value}",
                    now,
                    run_id,
                ),
            )

        rec = await self.get_proposal(proposal_id)
        if rec is None:
            raise RunNotFoundError(f"Failed to load saved proposal: {proposal_id}")
        return rec

    async def get_proposal(self, proposal_id: str) -> MeetingProposalRecord | None:
        cur = await self._conn.execute(
            "SELECT * FROM coordinator_proposals WHERE id = ?", (proposal_id,)
        )
        row = await cur.fetchone()
        return self._row_to_proposal(row) if row is not None else None

    async def _current_stale_reason(
        self,
        prop: MeetingProposalRecord,
        *,
        now_dt: datetime,
        profile: AvailabilityProfile,
        sources_fresh: bool,
        snapshot_hash: str,
    ) -> str | None:
        """Return why an open proposal can no longer be relied on, or None if it still can."""
        if prop.status not in _OPEN_PROPOSAL_STATUSES:
            return None
        if await self._is_superseded(prop):
            return "superseded_version"
        if prop.status == ProposalStatus.ACTIVE:
            passed = _has_started(prop.suggested_start_utc, now_dt)
        else:
            passed = all(_has_started(a.start_utc, now_dt) for a in prop.alternatives)
        if passed:
            return "suggested_time_passed"
        if not profile.configured or prop.availability_updated_at != profile.updated_at:
            return "rules_updated"
        if not sources_fresh:
            return "source_stale"
        if prop.calendar_snapshot_hash != snapshot_hash:
            return "calendar_changed"
        return None

    async def cloud_release_blocker(self, proposal_id: str) -> str | None:
        """Return why this proposal must not be sent to the cloud right now, or None.

        A routine sync in progress is allowed as long as the last successful one is recent.
        """
        prop = await self.get_proposal(proposal_id)
        if prop is None:
            return "proposal_missing"
        if prop.status == ProposalStatus.STALE:
            return prop.stale_reason or "stale"
        now_dt = self._clock().astimezone(UTC)
        calendars = await self.list_coordinator_sources(kind=SourceKind.CALENDAR)

        def is_current(src: CoordinatorSourceRecord) -> bool:
            if src.status == SourceStatus.SYNCING and src.consecutive_failures == 0:
                src = src.model_copy(update={"status": SourceStatus.FRESH})
            return self.source_to_view(src).is_fresh

        return await self._current_stale_reason(
            prop,
            now_dt=now_dt,
            profile=await self.get_availability_profile(),
            sources_fresh=bool(calendars) and all(is_current(s) for s in calendars),
            snapshot_hash=compute_calendar_snapshot_hash(await self.list_coordinator_events()),
        )

    async def list_proposals_with_freshness_recheck(self) -> ProposalWorkspaceView:
        """Return proposals after rechecking live calendar, rules, and item-version freshness."""
        now_iso = self.now_iso()
        profile = await self.get_availability_profile()
        sources = await self.list_coordinator_sources()
        events = await self.list_coordinator_events()
        current_hash = compute_calendar_snapshot_hash(events)

        cal_sources = [s for s in sources if s.kind == SourceKind.CALENDAR]
        stale_sources = [
            s.display_name for s in cal_sources if not self.source_to_view(s).is_fresh
        ]
        sources_fresh = len(cal_sources) > 0 and len(stale_sources) == 0

        cur = await self._conn.execute(
            """
            SELECT * FROM coordinator_proposals
            ORDER BY status NOT IN ('ACTIVE', 'NEEDS_CLOUD_CONSENT'), updated_at DESC
            LIMIT 50
            """
        )
        rows = await cur.fetchall()
        proposals = [self._row_to_proposal(r) for r in rows]

        now_dt = datetime.fromisoformat(now_iso)
        checked: list[MeetingProposalRecord] = []
        for prop in proposals:
            reason = await self._current_stale_reason(
                prop,
                now_dt=now_dt,
                profile=profile,
                sources_fresh=sources_fresh,
                snapshot_hash=current_hash,
            )
            updates: dict[str, Any] = {
                "alternatives": [
                    a for a in prop.alternatives if not _has_started(a.start_utc, now_dt)
                ]
            }
            if reason is not None:
                updates |= {"status": ProposalStatus.STALE, "stale_reason": reason}
                # Display-only cases: a stale source may recover unchanged, and an undecided
                # proposal whose options passed must stay open so a calendar change requeues it.
                display_only = reason == "source_stale" or (
                    reason == "suggested_time_passed"
                    and prop.status == ProposalStatus.NEEDS_CLOUD_CONSENT
                )
                if not display_only:
                    async with self._db.transaction() as conn:
                        await conn.execute(
                            """
                            UPDATE coordinator_proposals SET status = 'STALE', stale_reason = ?
                            WHERE id = ?
                            """,
                            (reason, prop.id),
                        )
                        await self._expire_undecided_consents(conn, prop.id)
            checked.append(prop.model_copy(update=updates))
        # Usable suggestions first, newest first within each group
        checked.sort(key=lambda p: p.updated_at, reverse=True)
        checked.sort(key=lambda p: _PROPOSAL_DISPLAY_ORDER[p.status])

        return ProposalWorkspaceView(
            availability_configured=profile.configured,
            sources_fresh=sources_fresh,
            stale_sources=stale_sources,
            checked_at=now_iso,
            proposals=checked,
        )

    async def purge_expired_window_data(self, *, now_iso: str | None = None) -> dict[str, int]:
        """Purge expired events, proposals, and coordinator run messages/responses (E4, FR-013)."""
        cutoff = now_iso or self.now_iso()
        event_cutoff = (
            datetime.fromisoformat(cutoff).astimezone(UTC) - EVENT_RETENTION_LOOKBACK
        ).isoformat()
        async with self._db.transaction() as conn:
            cur_runs = await conn.execute(
                """
                SELECT DISTINCT run_id FROM coordinator_proposals
                WHERE expires_at < ?
                """,
                (cutoff,),
            )
            expired_run_ids = [str(r["run_id"]) for r in await cur_runs.fetchall()]

            await self._detach_proposal_references(
                conn, proposal_filter="expires_at < ?", param=cutoff
            )
            cur_props = await conn.execute(
                "DELETE FROM coordinator_proposals WHERE expires_at < ?",
                (cutoff,),
            )
            deleted_proposals = int(cur_props.rowcount or 0)

            # Incomplete events have unreliable bounds and must keep blocking until re-synced
            hash_before = compute_calendar_snapshot_hash(await self.list_coordinator_events())
            cur_events = await conn.execute(
                "DELETE FROM coordinator_events WHERE is_incomplete = 0 AND end_utc < ?",
                (event_cutoff,),
            )
            deleted_events = int(cur_events.rowcount or 0)
            if deleted_events > 0:
                # Expiry is not a calendar change: carry current proposals to the new hash
                hash_after = compute_calendar_snapshot_hash(await self.list_coordinator_events())
                await conn.execute(
                    """
                    UPDATE coordinator_proposals SET calendar_snapshot_hash = ?
                    WHERE status IN ('ACTIVE', 'NEEDS_CLOUD_CONSENT') AND calendar_snapshot_hash = ?
                    """,
                    (hash_after, hash_before),
                )

            cleared_runs = 0
            for rid in expired_run_ids:
                cur_upd = await conn.execute(
                    """
                    UPDATE runs
                    SET messages_json = '[]', final_response = NULL, updated_at = ?
                    WHERE id = ? AND trigger = 'coordinator'
                    """,
                    (cutoff, rid),
                )
                cleared_runs += int(cur_upd.rowcount or 0)

        return {
            "deleted_proposals": deleted_proposals,
            "deleted_events": deleted_events,
            "cleared_coordinator_runs": cleared_runs,
        }

    def _row_to_proposal(self, row: aiosqlite.Row) -> MeetingProposalRecord:
        raw_ctx = cast(list[dict[str, Any]], json.loads(str(row["source_context_json"])))
        raw_alts = cast(list[dict[str, Any]], json.loads(str(row["alternatives_json"])))
        raw_disc = cast(dict[str, Any], json.loads(str(row["model_disclosure_json"])))
        disclosure = ModelDisclosure.model_validate(raw_disc) if raw_disc else None
        return MeetingProposalRecord(
            id=str(row["id"]),
            work_item_id=str(row["work_item_id"]),
            run_id=str(row["run_id"]),
            source_id=str(row["source_id"]),
            source_item_id=str(row["source_item_id"]),
            source_item_version=str(row["source_item_version"]),
            status=ProposalStatus(str(row["status"])),
            stale_reason=(
                str(row["stale_reason"]) if row["stale_reason"] is not None else None
            ),
            suggested_start_utc=(
                str(row["suggested_start_utc"])
                if row["suggested_start_utc"] is not None
                else None
            ),
            suggested_end_utc=(
                str(row["suggested_end_utc"]) if row["suggested_end_utc"] is not None else None
            ),
            why_it_fits=str(row["why_it_fits"]),
            source_context=[SourceContextRef.model_validate(c) for c in raw_ctx],
            alternatives=[SlotCandidate.model_validate(a) for a in raw_alts],
            calendar_snapshot_hash=str(row["calendar_snapshot_hash"]),
            availability_updated_at=str(row["availability_updated_at"]),
            model_disclosure=disclosure,
            expires_at=str(row["expires_at"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    # ── Cloud Consents, Atomic Reservation, C5 Recovery & Outcomes (US4 / US5) ─

    async def is_quote_path_disabled(self, provider: str, model_id: str) -> str | None:
        key = f"{provider}:{model_id}"
        cur = await self._conn.execute(
            "SELECT reason FROM disabled_quote_paths WHERE model_key = ?", (key,)
        )
        row = await cur.fetchone()
        return str(row["reason"]) if row is not None else None

    async def disable_quote_path(self, provider: str, model_id: str, reason: str) -> None:
        key = f"{provider}:{model_id}"
        now = self.now_iso()
        async with self._db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO disabled_quote_paths (model_key, reason, disabled_at)
                VALUES (?, ?, ?)
                ON CONFLICT(model_key) DO UPDATE SET
                    reason = excluded.reason,
                    disabled_at = excluded.disabled_at
                """,
                (key, reason, now),
            )
            # Invalidate and scrub any other pre-prepared consents on the disabled quote path (C3)
            await conn.execute(
                """
                UPDATE cloud_consents
                SET status = 'EXPIRED', prepared_body_json = NULL, scrubbed_at = ?
                WHERE provider = ? AND model_id = ? AND status = 'PREPARED'
                """,
                (now, provider, model_id),
            )

    async def create_cloud_consent(
        self,
        *,
        session_id: str,
        run_id: str,
        proposal_id: str | None,
        prepared: PreparedCloudRequest,
        ttl_minutes: int = 15,
    ) -> CloudConsentRecord:
        now_dt = self._clock().astimezone(UTC)
        now_iso = now_dt.isoformat()
        expires_iso = (now_dt + timedelta(minutes=ttl_minutes)).isoformat()
        cid = _new_id("ccon")
        async with self._db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO cloud_consents (
                    id, session_id, run_id, proposal_id, provider, model_id,
                    destination_host, prepared_body_json, payload_sha256, request_bytes,
                    max_input_tokens, max_output_tokens, price_version, quoted_max_microusd,
                    status, created_at, expires_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PREPARED', ?, ?)
                """,
                (
                    cid,
                    session_id,
                    run_id,
                    proposal_id,
                    prepared.provider,
                    prepared.model_id,
                    prepared.destination_host,
                    prepared.body_json,
                    prepared.payload_sha256,
                    prepared.request_bytes,
                    prepared.max_input_tokens,
                    prepared.max_output_tokens,
                    prepared.price_version,
                    prepared.quoted_max_microusd,
                    now_iso,
                    expires_iso,
                ),
            )
        rec = await self.get_cloud_consent(cid)
        if rec is None:
            raise CloudConsentError(f"Failed to load created consent: {cid}")
        return rec

    async def get_cloud_consent(self, consent_id: str) -> CloudConsentRecord | None:
        cur = await self._conn.execute(
            "SELECT * FROM cloud_consents WHERE id = ?", (consent_id,)
        )
        row = await cur.fetchone()
        return self._row_to_consent(row) if row is not None else None

    async def deny_cloud_consent(self, consent_id: str) -> CloudConsentRecord:
        """Atomically mark PREPARED consent DENIED and scrub stored body (zero egress)."""
        now_iso = self.now_iso()
        async with self._db.transaction() as conn:
            cur = await conn.execute(
                "SELECT * FROM cloud_consents WHERE id = ?", (consent_id,)
            )
            row = await cur.fetchone()
            if row is None:
                raise CloudConsentError(f"Cloud consent not found: {consent_id}")
            status = CloudConsentStatus(str(row["status"]))
            if status != CloudConsentStatus.PREPARED:
                raise CloudConsentError(
                    f"Cloud consent {consent_id} is {status.value}, cannot deny."
                )
            await conn.execute(
                """
                UPDATE cloud_consents
                SET status = 'DENIED', decided_at = ?, prepared_body_json = NULL, scrubbed_at = ?
                WHERE id = ?
                """,
                (now_iso, now_iso, consent_id),
            )
        rec = await self.get_cloud_consent(consent_id)
        if rec is None:
            raise CloudConsentError(f"Cloud consent vanished: {consent_id}")
        return rec

    async def consume_consent_and_reserve_dispatch_atomic(
        self,
        *,
        consent_id: str,
        expected_payload_sha256: str,
        expected_provider: str,
        expected_model_id: str,
        expected_quoted_max_microusd: int,
        daily_budget_microusd: int,
    ) -> tuple[CloudConsentRecord, EgressLedgerRecord, str]:
        """Atomically validate, consume consent, reserve budget, and transition to DISPATCHING.

        Returns (consent_record, egress_record, exact_body_json_to_send).
        Session taint is NEVER altered (remains LOCAL_ONLY).
        """
        now_dt = self._clock().astimezone(UTC)
        now_iso = now_dt.isoformat()
        today_prefix = now_dt.strftime("%Y-%m-%d")
        expired_error_msg: str | None = None
        egress_id = ""
        exact_body = ""

        async with self._db.transaction() as conn:
            cur = await conn.execute(
                "SELECT * FROM cloud_consents WHERE id = ?", (consent_id,)
            )
            row = await cur.fetchone()
            if row is None:
                raise CloudConsentError(f"Cloud consent not found: {consent_id}")
            consent = self._row_to_consent(row)

            if consent.status != CloudConsentStatus.PREPARED:
                raise CloudConsentError(
                    f"Cloud consent {consent_id} cannot be reused (status={consent.status.value})."
                )

            # C3: enforce disabled_quote_paths at dispatch time, not only preview time
            disabled_cur = await conn.execute(
                "SELECT reason FROM disabled_quote_paths WHERE model_key = ?",
                (f"{consent.provider}:{consent.model_id}",),
            )
            disabled_row = await disabled_cur.fetchone()
            if disabled_row is not None:
                raise CloudQuoteUnavailableError(
                    f"Quote path for {consent.provider}/{consent.model_id} is disabled "
                    f"pending review: {disabled_row['reason']}"
                )

            expires_dt = datetime.fromisoformat(consent.expires_at).astimezone(UTC)
            if now_dt > expires_dt:
                await conn.execute(
                    """
                    UPDATE cloud_consents
                    SET status = 'EXPIRED', prepared_body_json = NULL, scrubbed_at = ?
                    WHERE id = ?
                    """,
                    (now_iso, consent_id),
                )
                expired_error_msg = (
                    f"Cloud consent {consent_id} expired at {consent.expires_at}; "
                    "prepare a fresh preview."
                )
            else:
                if consent.prepared_body_json is None or not consent.prepared_body_json.strip():
                    raise CloudConsentError(
                        "Stored prepared cloud body is empty or already scrubbed."
                    )

                recomputed_sha = hashlib.sha256(
                    consent.prepared_body_json.encode("utf-8")
                ).hexdigest()
                if (
                    recomputed_sha != consent.payload_sha256
                    or expected_payload_sha256 != consent.payload_sha256
                    or expected_provider != consent.provider
                    or expected_model_id != consent.model_id
                    or expected_quoted_max_microusd != consent.quoted_max_microusd
                ):
                    raise CloudConsentError(
                        "Cloud consent binding mismatch "
                        "(payload, provider, model, or quoted cost); dispatch blocked."
                    )

                # Atomic budget check including all settled + reserved + UNKNOWN egress rows (C3/E8)
                run_cur = await conn.execute(
                    "SELECT budget_microusd FROM runs WHERE id = ?", (consent.run_id,)
                )
                run_row = await run_cur.fetchone()
                if run_row is None:
                    raise RunNotFoundError(f"Run not found: {consent.run_id}")
                run_budget = int(run_row["budget_microusd"])

                run_spent_cur = await conn.execute(
                    """
                    SELECT COALESCE(SUM(
                        CASE
                            WHEN dispatch_state = 'COMPLETED' THEN cost_microusd
                            WHEN dispatch_state IN ('DISPATCHING', 'UNKNOWN') THEN reserved_microusd
                            WHEN dispatch_state = 'FAILED' AND charge_certainty = 'SETTLED'
                                THEN cost_microusd
                            WHEN dispatch_state = 'FAILED' AND charge_certainty = 'UNCERTAIN'
                                THEN reserved_microusd
                            ELSE 0
                        END
                    ), 0) AS total
                    FROM egress_ledger WHERE run_id = ?
                    """,
                    (consent.run_id,),
                )
                run_spent_row = await run_spent_cur.fetchone()
                run_spent = int(run_spent_row["total"]) if run_spent_row else 0
                if run_spent + consent.quoted_max_microusd > run_budget:
                    raise BudgetExceededError(
                        f"Run budget exceeded ({run_spent} + {consent.quoted_max_microusd} "
                        f"> {run_budget} microusd)."
                    )

                daily_cur = await conn.execute(
                    """
                    SELECT COALESCE(SUM(
                        CASE
                            WHEN dispatch_state = 'COMPLETED' THEN cost_microusd
                            WHEN dispatch_state IN ('DISPATCHING', 'UNKNOWN') THEN reserved_microusd
                            WHEN dispatch_state = 'FAILED' AND charge_certainty = 'SETTLED'
                                THEN cost_microusd
                            WHEN dispatch_state = 'FAILED' AND charge_certainty = 'UNCERTAIN'
                                THEN reserved_microusd
                            ELSE 0
                        END
                    ), 0) AS total
                    FROM egress_ledger WHERE sent_at >= ?
                    """,
                    (today_prefix,),
                )
                daily_row = await daily_cur.fetchone()
                daily_spent = int(daily_row["total"]) if daily_row else 0
                if daily_spent + consent.quoted_max_microusd > daily_budget_microusd:
                    raise BudgetExceededError(
                        f"Daily global budget exceeded ({daily_spent} + "
                        f"{consent.quoted_max_microusd} > {daily_budget_microusd} microusd)."
                    )

                # Atomic transition: PREPARED -> DISPATCHING + insert DISPATCHING egress reservation
                egress_id = _new_id("egr")
                await conn.execute(
                    """
                    INSERT INTO egress_ledger (
                        id, run_id, session_id, destination_host, provider, model_id,
                        request_payload_json, payload_sha256, request_bytes, consent_id,
                        dispatch_state, charge_certainty, reserved_microusd, max_output_tokens,
                        price_version, http_status, cost_microusd, sent_at, completed_at,
                        scrubbed_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'DISPATCHING', 'UNCERTAIN',
                            ?, ?, ?, NULL, 0, ?, NULL, NULL)
                    """,
                    (
                        egress_id,
                        consent.run_id,
                        consent.session_id,
                        consent.destination_host,
                        consent.provider,
                        consent.model_id,
                        consent.prepared_body_json,
                        consent.payload_sha256,
                        consent.request_bytes,
                        consent.id,
                        consent.quoted_max_microusd,
                        consent.max_output_tokens,
                        consent.price_version,
                        now_iso,
                    ),
                )
                upd = await conn.execute(
                    """
                    UPDATE cloud_consents
                    SET status = 'DISPATCHING', egress_id = ?, decided_at = ?
                    WHERE id = ? AND status = 'PREPARED'
                    """,
                    (egress_id, now_iso, consent_id),
                )
                if (upd.rowcount or 0) != 1:
                    raise CloudConsentError(
                        f"Concurrent consent consumption conflict: {consent_id}"
                    )
                exact_body = consent.prepared_body_json

        if expired_error_msg is not None:
            raise CloudConsentError(expired_error_msg)

        updated_consent = await self.get_cloud_consent(consent_id)
        if updated_consent is None:
            raise CloudConsentError(f"Consent vanished after consume: {consent_id}")
        cur_egr = await self._conn.execute(
            "SELECT * FROM egress_ledger WHERE id = ?", (egress_id,)
        )
        egr_row = await cur_egr.fetchone()
        if egr_row is None:
            raise CloudConsentError(f"Egress row missing after reserve: {egress_id}")
        return updated_consent, self._row_to_egress(egr_row), exact_body

    async def finalize_consent_and_scrub_atomic(
        self,
        *,
        consent_id: str,
        egress_id: str,
        final_state: CloudConsentStatus,
        charge_certainty: ChargeCertainty,
        http_status: int | None,
        settled_microusd: int,
    ) -> None:
        """Atomically record final C5 state and scrub raw payloads from BOTH tables (D11/C5)."""
        now_iso = self.now_iso()
        async with self._db.transaction() as conn:
            await conn.execute(
                """
                UPDATE egress_ledger
                SET dispatch_state = ?, charge_certainty = ?, http_status = ?,
                    cost_microusd = ?, completed_at = ?,
                    request_payload_json = NULL, scrubbed_at = ?
                WHERE id = ?
                """,
                (
                    final_state.value,
                    charge_certainty.value,
                    http_status,
                    settled_microusd,
                    now_iso,
                    now_iso,
                    egress_id,
                ),
            )
            await conn.execute(
                """
                UPDATE cloud_consents
                SET status = ?, prepared_body_json = NULL, scrubbed_at = ?
                WHERE id = ?
                """,
                (final_state.value, now_iso, consent_id),
            )

    async def recover_c5_dispatch_and_scrub(self) -> dict[str, int]:
        """Classify crashed/stale cloud rows BEFORE scrubbing in one atomic tx (C5/D11/D13)."""
        now_iso = self.now_iso()
        async with self._db.transaction() as conn:
            # 1. PREPARED consents on restart -> EXPIRED + scrub
            c_prep = await conn.execute(
                """
                UPDATE cloud_consents
                SET status = 'EXPIRED', prepared_body_json = NULL, scrubbed_at = ?
                WHERE status = 'PREPARED'
                """,
                (now_iso,),
            )
            # 2. DISPATCHING consents on restart -> UNKNOWN + scrub (retains full quote in egress)
            c_disp = await conn.execute(
                """
                UPDATE cloud_consents
                SET status = 'UNKNOWN', prepared_body_json = NULL, scrubbed_at = ?
                WHERE status = 'DISPATCHING'
                """,
                (now_iso,),
            )
            # 3. DISPATCHING egress rows on restart -> UNKNOWN + UNCERTAIN + scrub
            e_disp = await conn.execute(
                """
                UPDATE egress_ledger
                SET dispatch_state = 'UNKNOWN', charge_certainty = 'UNCERTAIN',
                    completed_at = COALESCE(completed_at, ?),
                    request_payload_json = NULL, scrubbed_at = ?
                WHERE dispatch_state = 'DISPATCHING'
                """,
                (now_iso, now_iso),
            )
            # 4. PREPARED egress rows on restart -> EXPIRED + NONE + scrub
            e_prep = await conn.execute(
                """
                UPDATE egress_ledger
                SET dispatch_state = 'EXPIRED', charge_certainty = 'NONE',
                    reserved_microusd = 0, completed_at = COALESCE(completed_at, ?),
                    request_payload_json = NULL, scrubbed_at = ?
                WHERE dispatch_state = 'PREPARED'
                """,
                (now_iso, now_iso),
            )
            # 5. Scrub any remaining non-NULL terminal bodies
            e_rem = await conn.execute(
                """
                UPDATE egress_ledger
                SET request_payload_json = NULL, scrubbed_at = COALESCE(scrubbed_at, ?)
                WHERE request_payload_json IS NOT NULL
                """,
                (now_iso,),
            )
            c_rem = await conn.execute(
                """
                UPDATE cloud_consents
                SET prepared_body_json = NULL, scrubbed_at = COALESCE(scrubbed_at, ?)
                WHERE prepared_body_json IS NOT NULL
                """,
                (now_iso,),
            )
        return {
            "expired_consents": int(c_prep.rowcount or 0),
            "unknown_consents": int(c_disp.rowcount or 0),
            "unknown_egress": int(e_disp.rowcount or 0),
            "expired_egress": int(e_prep.rowcount or 0),
            "scrubbed_extra": int((e_rem.rowcount or 0) + (c_rem.rowcount or 0)),
        }

    # ── Task Outcome Evaluations (US5 / T5) ────────────────────────────────────

    async def record_task_outcome(
        self,
        *,
        run_id: str | None,
        proposal_id: str | None,
        fixture_id: str | None,
        scenario_class: Literal["clear", "ambiguous", "conflict", "injection", "incomplete"],
        route_mode: Literal["system1_only", "system2_only", "routed_local", "approved_cloud"],
        tier_used: str,
        expected_outcome: str,
        actual_outcome: str,
        task_correct: bool,
        escalation_class: Literal[
            "correct_stay", "correct_escalate", "missed_escalation", "unnecessary_escalation"
        ],
        latency_ms: int,
        peak_memory_mb: int | None,
        cost_microusd: int,
    ) -> TaskOutcomeRecord:
        now = self.now_iso()
        oid = _new_id("out")
        async with self._db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO task_outcomes (
                    id, run_id, proposal_id, fixture_id, scenario_class, route_mode,
                    tier_used, expected_outcome, actual_outcome, task_correct,
                    escalation_class, latency_ms, peak_memory_mb, cost_microusd, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    oid,
                    run_id,
                    proposal_id,
                    fixture_id,
                    scenario_class,
                    route_mode,
                    tier_used,
                    expected_outcome,
                    actual_outcome,
                    1 if task_correct else 0,
                    escalation_class,
                    latency_ms,
                    peak_memory_mb,
                    cost_microusd,
                    now,
                ),
            )
        return TaskOutcomeRecord(
            id=oid,
            run_id=run_id,
            proposal_id=proposal_id,
            fixture_id=fixture_id,
            scenario_class=scenario_class,
            route_mode=route_mode,
            tier_used=tier_used,
            expected_outcome=expected_outcome,
            actual_outcome=actual_outcome,
            task_correct=task_correct,
            escalation_class=escalation_class,
            latency_ms=latency_ms,
            peak_memory_mb=peak_memory_mb,
            cost_microusd=cost_microusd,
            created_at=now,
        )

    async def get_task_outcomes_summary(self, *, limit: int = 200) -> TaskOutcomeSummary:
        cur = await self._conn.execute(
            "SELECT * FROM task_outcomes ORDER BY created_at DESC LIMIT ?", (limit,)
        )
        rows = await cur.fetchall()
        records = [
            TaskOutcomeRecord(
                id=str(r["id"]),
                run_id=str(r["run_id"]) if r["run_id"] is not None else None,
                proposal_id=str(r["proposal_id"]) if r["proposal_id"] is not None else None,
                fixture_id=str(r["fixture_id"]) if r["fixture_id"] is not None else None,
                scenario_class=cast(Any, str(r["scenario_class"])),
                route_mode=cast(Any, str(r["route_mode"])),
                tier_used=str(r["tier_used"]),
                expected_outcome=str(r["expected_outcome"]),
                actual_outcome=str(r["actual_outcome"]),
                task_correct=bool(r["task_correct"]),
                escalation_class=cast(Any, str(r["escalation_class"])),
                latency_ms=int(r["latency_ms"]),
                peak_memory_mb=(
                    int(r["peak_memory_mb"]) if r["peak_memory_mb"] is not None else None
                ),
                cost_microusd=int(r["cost_microusd"]),
                created_at=str(r["created_at"]),
            )
            for r in rows
        ]
        total = len(records)
        correct = sum(1 for r in records if r.task_correct)
        by_mode: dict[str, dict[str, float | int]] = {}
        for mode in ("system1_only", "system2_only", "routed_local", "approved_cloud"):
            subset = [r for r in records if r.route_mode == mode]
            if not subset:
                continue
            m_total = len(subset)
            m_correct = sum(1 for r in subset if r.task_correct)
            by_mode[mode] = {
                "count": m_total,
                "accuracy": round(m_correct / m_total, 4),
                "avg_latency_ms": round(sum(r.latency_ms for r in subset) / m_total, 2),
                "total_cost_microusd": sum(r.cost_microusd for r in subset),
                "missed_escalations": sum(
                    1 for r in subset if r.escalation_class == "missed_escalation"
                ),
                "unnecessary_escalations": sum(
                    1 for r in subset if r.escalation_class == "unnecessary_escalation"
                ),
            }
        return TaskOutcomeSummary(
            total_evaluated=total,
            overall_accuracy=round(correct / total, 4) if total > 0 else 0.0,
            by_route_mode=by_mode,
            records=records,
        )

    def _row_to_consent(self, row: aiosqlite.Row) -> CloudConsentRecord:
        return CloudConsentRecord(
            id=str(row["id"]),
            session_id=str(row["session_id"]),
            run_id=str(row["run_id"]),
            proposal_id=str(row["proposal_id"]) if row["proposal_id"] is not None else None,
            provider=str(row["provider"]),
            model_id=str(row["model_id"]),
            destination_host=str(row["destination_host"]),
            prepared_body_json=(
                str(row["prepared_body_json"])
                if row["prepared_body_json"] is not None
                else None
            ),
            payload_sha256=str(row["payload_sha256"]),
            request_bytes=int(row["request_bytes"]),
            max_input_tokens=int(row["max_input_tokens"]),
            max_output_tokens=int(row["max_output_tokens"]),
            price_version=str(row["price_version"]),
            quoted_max_microusd=int(row["quoted_max_microusd"]),
            status=CloudConsentStatus(str(row["status"])),
            egress_id=str(row["egress_id"]) if row["egress_id"] is not None else None,
            created_at=str(row["created_at"]),
            expires_at=str(row["expires_at"]),
            decided_at=str(row["decided_at"]) if row["decided_at"] is not None else None,
            scrubbed_at=str(row["scrubbed_at"]) if row["scrubbed_at"] is not None else None,
        )

"""Typed SQLite repository for sessions, runs, hash-chained audit logs, approvals, and egress."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

import aiosqlite
from pydantic import TypeAdapter

from agento.domain.errors import ApprovalIntegrityError, ApprovalNotFoundError, RunNotFoundError
from agento.domain.models import (
    ApprovalRecord,
    ApprovalStatus,
    AuditEventRecord,
    AuditEventType,
    BlobRecord,
    ChatMessage,
    EgressLedgerRecord,
    MetricsSummary,
    ModelCallRecord,
    RunRecord,
    RunStatus,
    SessionRecord,
    VerifierStatus,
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


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


class Repository:
    """Data access layer for AgentO's SQLite flight recorder and state machine."""

    def __init__(self, db: Any) -> None:
        # Typed against Database protocol-like interface to keep imports clean
        self._db = db

    @property
    def _conn(self) -> aiosqlite.Connection:
        return self._db.conn

    # ── Sessions ────────────────────────────────────────────────────────────────

    async def create_session(
        self,
        *,
        title: str,
        taint_level: Sensitivity = Sensitivity.CLOUD_OK,
        default_budget_microusd: int = 50_000,
    ) -> SessionRecord:
        now = utc_now_iso()
        session_id = _new_id("sess")
        async with self._db.write_lock:
            await self._conn.execute(
                """
                INSERT INTO sessions (
                    id, title, taint_level, default_budget_microusd, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (session_id, title, taint_level.value, default_budget_microusd, now, now),
            )
            await self._conn.commit()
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
        async with self._db.write_lock:
            cursor = await self._conn.execute(
                "SELECT taint_level FROM sessions WHERE id = ?", (session_id,)
            )
            row = await cursor.fetchone()
            if row is None:
                raise RunNotFoundError(f"Session not found: {session_id}")
            current = Sensitivity(str(row["taint_level"]))
            combined = combine_sensitivity(current, incoming)
            changed = combined != current
            if changed:
                await self._conn.execute(
                    "UPDATE sessions SET taint_level = ?, updated_at = ? WHERE id = ?",
                    (combined.value, utc_now_iso(), session_id),
                )
                await self._conn.commit()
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
    ) -> RunRecord:
        now = utc_now_iso()
        run_id = _new_id("run")
        async with self._db.write_lock:
            await self._conn.execute(
                """
                INSERT INTO runs (
                    id, session_id, user_prompt, status, active_tier,
                    step_count, max_steps, budget_microusd, spent_microusd,
                    messages_json, allow_tier2, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, 0, ?, ?, 0, '[]', ?, ?, ?)
                """,
                (
                    run_id,
                    session_id,
                    user_prompt,
                    RunStatus.RUNNING.value,
                    initial_tier.value,
                    max_steps,
                    budget_microusd,
                    1 if allow_tier2 else 0,
                    now,
                    now,
                ),
            )
            await self._conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?", (now, session_id)
            )
            await self._conn.commit()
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
        async with self._db.write_lock:
            await self._conn.execute(sql, tuple(params))
            await self._conn.commit()
        return await self.get_run(run_id)

    async def add_run_spend(self, run_id: str, delta_microusd: int) -> int:
        if delta_microusd <= 0:
            run = await self.get_run(run_id)
            return run.spent_microusd
        async with self._db.write_lock:
            await self._conn.execute(
                "UPDATE runs SET spent_microusd = spent_microusd + ?, updated_at = ? WHERE id = ?",
                (delta_microusd, utc_now_iso(), run_id),
            )
            await self._conn.commit()
            cursor = await self._conn.execute(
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
        now = utc_now_iso()
        payload_json = canonical_json(payload)
        async with self._db.write_lock:
            cursor = await self._conn.execute(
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
            insert_cur = await self._conn.execute(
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
            await self._conn.commit()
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
        now = utc_now_iso()
        call_id = _new_id("mc")
        async with self._db.write_lock:
            await self._conn.execute(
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
            await self._conn.commit()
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

    async def list_model_calls(self, run_id: str) -> list[ModelCallRecord]:
        cursor = await self._conn.execute(
            "SELECT * FROM model_calls WHERE run_id = ? ORDER BY created_at ASC", (run_id,)
        )
        rows = await cursor.fetchall()
        return [self._row_to_model_call(row) for row in rows]

    async def get_daily_spend_microusd(self) -> int:
        today_prefix = datetime.now(UTC).strftime("%Y-%m-%d")
        cursor = await self._conn.execute(
            "SELECT COALESCE(SUM(cost_microusd), 0) AS total "
            "FROM model_calls WHERE created_at >= ?",
            (today_prefix,),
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
    ) -> EgressLedgerRecord:
        now = utc_now_iso()
        egress_id = _new_id("egr")
        request_bytes = len(request_payload_json.encode("utf-8"))
        async with self._db.write_lock:
            await self._conn.execute(
                """
                INSERT INTO egress_ledger (
                    id, run_id, session_id, destination_host, provider, model_id,
                    request_payload_json, request_bytes, http_status, cost_microusd,
                    sent_at, completed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, ?, NULL)
                """,
                (
                    egress_id,
                    run_id,
                    session_id,
                    destination_host,
                    provider,
                    model_id,
                    request_payload_json,
                    request_bytes,
                    now,
                ),
            )
            await self._conn.commit()
        return EgressLedgerRecord(
            id=egress_id,
            run_id=run_id,
            session_id=session_id,
            destination_host=destination_host,
            provider=provider,
            model_id=model_id,
            request_payload_json=request_payload_json,
            request_bytes=request_bytes,
            http_status=None,
            cost_microusd=0,
            sent_at=now,
            completed_at=None,
        )

    async def complete_egress_record(
        self, egress_id: str, *, http_status: int, cost_microusd: int
    ) -> None:
        async with self._db.write_lock:
            await self._conn.execute(
                """
                UPDATE egress_ledger
                SET http_status = ?, cost_microusd = ?, completed_at = ?
                WHERE id = ?
                """,
                (http_status, cost_microusd, utc_now_iso(), egress_id),
            )
            await self._conn.commit()

    async def list_egress(self, limit: int = 50) -> list[EgressLedgerRecord]:
        cursor = await self._conn.execute(
            "SELECT * FROM egress_ledger ORDER BY sent_at DESC LIMIT ?", (limit,)
        )
        rows = await cursor.fetchall()
        return [self._row_to_egress(row) for row in rows]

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
        now = utc_now_iso()
        approval_id = _new_id("apr")
        args_json = canonical_json(args)
        args_sha256 = canonical_tool_call_hash(tool_name, args)
        async with self._db.write_lock:
            await self._conn.execute(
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
            await self._conn.commit()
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
        now = utc_now_iso()
        async with self._db.write_lock:
            cursor = await self._conn.execute(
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
            await self._conn.execute(
                """
                UPDATE approvals
                SET status = ?, decision_note = ?, decided_at = ?
                WHERE id = ?
                """,
                (new_status.value, note, decided_at, approval_id),
            )
            await self._conn.commit()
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
        now = utc_now_iso()
        blob_id = _new_id("blob")
        byte_size = len(body.encode("utf-8"))
        async with self._db.write_lock:
            await self._conn.execute(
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
            await self._conn.commit()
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
                COALESCE(SUM(CASE WHEN is_local = 0 THEN 1 ELSE 0 END), 0) AS cloud_calls,
                COALESCE(SUM(cost_microusd), 0) AS total_cost
            FROM model_calls
            """
        )
        mc_row = await cur.fetchone()
        total_model_calls = int(mc_row["total_calls"]) if mc_row else 0
        local_model_calls = int(mc_row["local_calls"]) if mc_row else 0
        cloud_model_calls = int(mc_row["cloud_calls"]) if mc_row else 0
        total_cost_microusd = int(mc_row["total_cost"]) if mc_row else 0

        today_cost = await self.get_daily_spend_microusd()

        cur = await self._conn.execute("SELECT COUNT(*) AS cnt FROM egress_ledger")
        egr_row = await cur.fetchone()
        total_egress_calls = int(egr_row["cnt"]) if egr_row else 0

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
        return RunRecord(
            id=str(row["id"]),
            session_id=str(row["session_id"]),
            user_prompt=str(row["user_prompt"]),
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
        return EgressLedgerRecord(
            id=str(row["id"]),
            run_id=str(row["run_id"]),
            session_id=str(row["session_id"]),
            destination_host=str(row["destination_host"]),
            provider=str(row["provider"]),
            model_id=str(row["model_id"]),
            request_payload_json=str(row["request_payload_json"]),
            request_bytes=int(row["request_bytes"]),
            http_status=int(row["http_status"]) if row["http_status"] is not None else None,
            cost_microusd=int(row["cost_microusd"]),
            sent_at=str(row["sent_at"]),
            completed_at=str(row["completed_at"]) if row["completed_at"] is not None else None,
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

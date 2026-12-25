"""Defense-in-depth Cloud Egress Gate enforcing taint, budgets, and pre-flight logging."""

from __future__ import annotations

import json
from typing import Any

from agento.domain.errors import BudgetExceededError, TaintViolationError
from agento.domain.models import AuditEventType, ChatMessage, ModelResponse
from agento.domain.security import Sensitivity
from agento.providers.base import CloudLLMProvider
from agento.storage.repository import Repository


class CloudEgressGate:
    """Single mandatory chokepoint for ALL non-localhost LLM traffic.

    Invariants enforced atomically before every outbound request:
    1. Freshly verifies session.taint_level == CLOUD_OK directly from SQLite.
    2. Verifies both per-run and daily global microdollar budgets have headroom.
    3. Logs the EXACT serialized JSON request payload to egress_ledger BEFORE sending.
    """

    def __init__(
        self,
        *,
        provider: CloudLLMProvider,
        repo: Repository,
        daily_budget_microusd: int,
    ) -> None:
        self._provider = provider
        self._repo = repo
        self._daily_budget_microusd = daily_budget_microusd

    @property
    def provider_name(self) -> str:
        return self._provider.provider_name

    async def complete_checked(
        self,
        *,
        session_id: str,
        run_id: str,
        step_num: int,
        model_id: str,
        messages: list[ChatMessage],
        tools: list[dict[str, Any]],
    ) -> ModelResponse:
        # 1. Re-verify authoritative taint state directly from SQLite (never trust stale memory)
        session = await self._repo.get_session(session_id)
        if session.taint_level != Sensitivity.CLOUD_OK:
            await self._repo.append_audit_event(
                run_id=run_id,
                session_id=session_id,
                step_num=step_num,
                event_type=AuditEventType.POLICY_DECISION,
                payload={
                    "decision": "BLOCKED_CLOUD_EGRESS",
                    "reason": "Session is tainted LOCAL_ONLY",
                    "target_provider": self._provider.provider_name,
                    "target_model": model_id,
                },
            )
            raise TaintViolationError(
                f"Blocked cloud egress to {self._provider.provider_name}/{model_id}: "
                f"session {session_id} is tainted LOCAL_ONLY."
            )

        # 2. Enforce run and daily global microdollar budgets
        run = await self._repo.get_run(run_id)
        if run.spent_microusd >= run.budget_microusd:
            raise BudgetExceededError(
                f"Run {run_id} exhausted budget "
                f"({run.spent_microusd} >= {run.budget_microusd} microusd)."
            )

        daily_spent = await self._repo.get_daily_spend_microusd()
        if daily_spent >= self._daily_budget_microusd:
            raise BudgetExceededError(
                f"Daily global budget exhausted "
                f"({daily_spent} >= {self._daily_budget_microusd} microusd)."
            )

        # 3. Serialize exact outbound body and write pre-flight egress ledger row BEFORE network I/O
        body = self._provider.build_request_body(
            model_id=model_id,
            messages=messages,
            tools=tools,
        )
        payload_json = json.dumps(body, sort_keys=True, ensure_ascii=False)
        egress = await self._repo.record_egress_preflight(
            run_id=run_id,
            session_id=session_id,
            destination_host=self._provider.destination_host,
            provider=self._provider.provider_name,
            model_id=model_id,
            request_payload_json=payload_json,
        )

        # 4. Dispatch request and record status + actual microdollar cost
        try:
            http_status, response = await self._provider.send_prepared_request(
                model_id=model_id,
                body=body,
            )
        except Exception:
            await self._repo.complete_egress_record(egress.id, http_status=0, cost_microusd=0)
            raise

        await self._repo.complete_egress_record(
            egress.id,
            http_status=http_status,
            cost_microusd=response.cost_microusd,
        )
        return response

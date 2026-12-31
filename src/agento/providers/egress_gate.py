"""Defense-in-depth Cloud Egress Gate: taint, one-use consent, verified quotes, UNKNOWN & scrub."""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Any, cast

from agento.config import Settings
from agento.domain.errors import (
    BudgetExceededError,
    CloudConsentError,
    CloudQuoteUnavailableError,
    ProviderUncertainDeliveryError,
    TaintViolationError,
)
from agento.domain.models import (
    AuditEventType,
    ChargeCertainty,
    ChatMessage,
    CloudConsentDecisionResponse,
    CloudConsentRecord,
    CloudConsentStatus,
    ModelResponse,
    PreparedCloudRequest,
)
from agento.providers.base import (
    CloudLLMProvider,
    calculate_max_quote_microusd,
    estimate_max_input_tokens_local,
)
from agento.storage.repository import Repository


class CloudEgressGate:
    """Single mandatory chokepoint for ALL non-localhost LLM traffic.

    Invariants enforced atomically before every outbound request:
    1. Ordinary calls (`complete_checked`): reject any session whose SQLite taint != CLOUD_OK.
    2. Explicit one-use pass (`complete_with_consent`): loads the immutable stored request,
       verifies exact payload/provider/model/quoted-cost/15m expiry, atomically consumes consent
       and reserves budget, dispatches that exact stored JSON, NEVER clears LOCAL_ONLY taint,
       handles C3 quote overrun + C5 UNKNOWN outcomes, and scrubs raw payloads post-dispatch.
    """

    def __init__(
        self,
        *,
        provider: CloudLLMProvider,
        repo: Repository,
        daily_budget_microusd: int,
        settings: Settings | None = None,
    ) -> None:
        self._provider = provider
        self._repo = repo
        self._daily_budget_microusd = daily_budget_microusd
        self._settings = settings or Settings()
        self.last_wal_checkpoint_warning: str | None = None

    @property
    def provider_name(self) -> str:
        return self._provider.provider_name

    async def _run_best_effort_wal_checkpoint(self) -> None:
        ok, warning = await self._repo.db.wal_checkpoint("PASSIVE")
        self.last_wal_checkpoint_warning = None if ok else warning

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
        """Ordinary CLOUD_OK path used by HybridRouter (never passes a consent_id)."""
        body = self._provider.build_request_body(
            model_id=model_id,
            messages=messages,
            tools=tools,
            max_output_tokens=self._settings.cloud_max_output_tokens,
        )
        payload_json = json.dumps(body, sort_keys=True, ensure_ascii=False)
        # Reserve the worst case so an UNKNOWN outcome or concurrent run counts against budgets
        reserved = calculate_max_quote_microusd(
            max_input_tokens=estimate_max_input_tokens_local(
                payload_json,
                overhead_factor=self._settings.cloud_input_overhead_factor,
                fixed_overhead_tokens=self._settings.cloud_input_fixed_overhead_tokens,
            ),
            max_output_tokens=self._settings.cloud_max_output_tokens,
            pricing=self._settings.get_pricing(model_id, is_local=False),
        )
        try:
            egress = await self._repo.reserve_ordinary_egress_atomic(
                session_id=session_id,
                run_id=run_id,
                destination_host=self._provider.destination_host,
                provider=self._provider.provider_name,
                model_id=model_id,
                request_payload_json=payload_json,
                reserved_microusd=reserved,
                max_output_tokens=self._settings.cloud_max_output_tokens,
                daily_budget_microusd=self._daily_budget_microusd,
            )
        except TaintViolationError:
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
            raise

        try:
            http_status, response = await self._provider.send_prepared_request(
                model_id=model_id,
                body=body,
            )
        except asyncio.CancelledError:
            await asyncio.shield(
                self._repo.complete_egress_record(
                    egress.id,
                    http_status=None,
                    cost_microusd=0,
                    dispatch_state=CloudConsentStatus.UNKNOWN,
                    charge_certainty=ChargeCertainty.UNCERTAIN,
                    scrub_payload=True,
                )
            )
            raise
        except ProviderUncertainDeliveryError:
            await self._repo.complete_egress_record(
                egress.id,
                http_status=None,
                cost_microusd=0,
                dispatch_state=CloudConsentStatus.UNKNOWN,
                charge_certainty=ChargeCertainty.UNCERTAIN,
                scrub_payload=True,
            )
            await self._run_best_effort_wal_checkpoint()
            raise
        except Exception:
            await self._repo.complete_egress_record(
                egress.id,
                http_status=None,
                cost_microusd=0,
                dispatch_state=CloudConsentStatus.FAILED,
                charge_certainty=ChargeCertainty.NONE,
                scrub_payload=True,
            )
            await self._run_best_effort_wal_checkpoint()
            raise

        await self._repo.complete_egress_record(
            egress.id,
            http_status=http_status,
            cost_microusd=response.cost_microusd,
            dispatch_state=CloudConsentStatus.COMPLETED,
            charge_certainty=ChargeCertainty.SETTLED,
            scrub_payload=True,
        )
        await self._run_best_effort_wal_checkpoint()
        return response

    # ── Explicit One-Use Cloud Release Consent Path (D8, D14, C3, C5, E8) ──────

    async def prepare_cloud_consent(
        self,
        *,
        session_id: str,
        run_id: str,
        proposal_id: str | None,
        messages: list[ChatMessage],
        model_id: str | None = None,
        max_output_tokens: int | None = None,
        ttl_minutes: int = 15,
    ) -> CloudConsentRecord:
        """Prepare one immutable cloud request, verify local bounds/pricing, and store consent."""
        if not messages or all(not m.content.strip() for m in messages):
            raise CloudConsentError("Cloud request candidate is empty; cannot prepare preview.")

        if model_id is None:
            cheapest = self._settings.cheapest_verified_cloud_model(
                provider=self._provider.provider_name
            )
            if cheapest is None:
                raise CloudQuoteUnavailableError(
                    "No configured cloud model has a verified catalog or user-override price."
                )
            resolved_model, pricing = cheapest
        else:
            resolved_model = model_id
            pricing = self._settings.get_verified_pricing(
                resolved_model, provider=self._provider.provider_name
            )
            if pricing is None:
                raise CloudQuoteUnavailableError(
                    f"Model '{resolved_model}' has no verified pricing entry; "
                    "fallback prices cannot produce a quote."
                )

        disabled_reason = await self._repo.is_quote_path_disabled(
            self._provider.provider_name, resolved_model
        )
        if disabled_reason is not None:
            raise CloudQuoteUnavailableError(
                f"Quote path for {self._provider.provider_name}/{resolved_model} is disabled "
                f"pending review: {disabled_reason}"
            )

        out_cap = (
            max_output_tokens
            if max_output_tokens is not None
            else self._settings.cloud_max_output_tokens
        )
        if out_cap <= 0:
            raise CloudQuoteUnavailableError(
                "Explicit positive max_output_tokens cap is required before cloud consent."
            )

        # Build the single immutable request body with tools=[] and explicit output cap
        body = self._provider.build_request_body(
            model_id=resolved_model,
            messages=messages,
            tools=[],
            max_output_tokens=out_cap,
        )
        body_json = json.dumps(body, sort_keys=True, ensure_ascii=False)
        body_bytes = body_json.encode("utf-8")
        payload_sha256 = hashlib.sha256(body_bytes).hexdigest()

        max_in_tokens = estimate_max_input_tokens_local(
            body_json,
            overhead_factor=self._settings.cloud_input_overhead_factor,
            fixed_overhead_tokens=self._settings.cloud_input_fixed_overhead_tokens,
        )
        quoted_max = calculate_max_quote_microusd(
            max_input_tokens=max_in_tokens,
            max_output_tokens=out_cap,
            pricing=pricing,
        )

        # Pre-check budget headroom before offering preview
        run = await self._repo.get_run(run_id)
        run_spent = await self._repo.get_run_spend_microusd(run_id)
        if run_spent + quoted_max > run.budget_microusd:
            raise BudgetExceededError(
                f"Quoted max charge ({quoted_max} microusd) exceeds remaining run budget "
                f"({run.budget_microusd - run_spent} microusd)."
            )
        daily_spent = await self._repo.get_daily_spend_microusd()
        if daily_spent + quoted_max > self._daily_budget_microusd:
            raise BudgetExceededError(
                f"Quoted max charge ({quoted_max} microusd) exceeds remaining daily budget "
                f"({self._daily_budget_microusd - daily_spent} microusd)."
            )

        prepared = PreparedCloudRequest(
            provider=self._provider.provider_name,
            model_id=resolved_model,
            destination_host=self._provider.destination_host,
            body_json=body_json,
            payload_sha256=payload_sha256,
            request_bytes=len(body_bytes),
            max_input_tokens=max_in_tokens,
            max_output_tokens=out_cap,
            price_version=pricing.price_version,
            quoted_max_microusd=quoted_max,
        )
        consent = await self._repo.create_cloud_consent(
            session_id=session_id,
            run_id=run_id,
            proposal_id=proposal_id,
            prepared=prepared,
            ttl_minutes=ttl_minutes,
        )
        await self._repo.append_audit_event(
            run_id=run_id,
            session_id=session_id,
            step_num=0,
            event_type=AuditEventType.CLOUD_CONSENT_PREPARED,
            payload={
                "consent_id": consent.id,
                "provider": consent.provider,
                "model_id": consent.model_id,
                "payload_sha256": consent.payload_sha256,
                "quoted_max_microusd": consent.quoted_max_microusd,
                "expires_at": consent.expires_at,
            },
        )
        return consent

    async def complete_with_consent(
        self,
        *,
        consent_id: str,
        decision: str,
        expected_payload_sha256: str,
        expected_provider: str,
        expected_model_id: str,
        expected_quoted_max_microusd: int,
    ) -> tuple[CloudConsentDecisionResponse, ModelResponse | None]:
        """Execute user's one-use cloud consent decision without ever clearing LOCAL_ONLY taint."""
        if decision == "DENY":
            denied = await self._repo.deny_cloud_consent(consent_id)
            await self._repo.append_audit_event(
                run_id=denied.run_id,
                session_id=denied.session_id,
                step_num=0,
                event_type=AuditEventType.CLOUD_CONSENT_DECIDED,
                payload={"consent_id": consent_id, "decision": "DENY", "egress": False},
            )
            await self._run_best_effort_wal_checkpoint()
            return (
                CloudConsentDecisionResponse(
                    consent_id=consent_id,
                    dispatch_state=CloudConsentStatus.DENIED,
                    charge_certainty=ChargeCertainty.NONE,
                    settled_microusd=0,
                    reserved_microusd=0,
                ),
                None,
            )

        # The calendar, rules, or email may have changed since the preview was prepared.
        # An expired preview skips this: the atomic step below reports expiry and scrubs it.
        pending = await self._repo.get_cloud_consent(consent_id)
        if (
            pending is not None
            and pending.status == CloudConsentStatus.PREPARED
            and pending.proposal_id is not None
            and self._repo.now_iso() <= pending.expires_at
        ):
            blocker = await self._repo.cloud_release_blocker(pending.proposal_id)
            if blocker is not None:
                raise CloudConsentError(
                    f"This preview is out of date ({blocker}); prepare a fresh one."
                )

        # Atomic check + consume + reserve + PREPARED -> DISPATCHING before any network I/O
        consent, egress, exact_body_json = (
            await self._repo.consume_consent_and_reserve_dispatch_atomic(
                consent_id=consent_id,
                expected_payload_sha256=expected_payload_sha256,
                expected_provider=expected_provider,
                expected_model_id=expected_model_id,
                expected_quoted_max_microusd=expected_quoted_max_microusd,
                daily_budget_microusd=self._daily_budget_microusd,
            )
        )
        await self._repo.append_audit_event(
            run_id=consent.run_id,
            session_id=consent.session_id,
            step_num=0,
            event_type=AuditEventType.CLOUD_CONSENT_DECIDED,
            payload={
                "consent_id": consent.id,
                "egress_id": egress.id,
                "decision": "APPROVE",
                "payload_sha256": consent.payload_sha256,
                "quoted_max_microusd": consent.quoted_max_microusd,
            },
        )

        # Dispatch ONLY the stored immutable prepared body (never a caller-supplied body)
        body_obj = cast(dict[str, Any], json.loads(exact_body_json))
        try:
            http_status, response = await self._provider.send_prepared_request(
                model_id=consent.model_id,
                body=body_obj,
            )
        except asyncio.CancelledError:
            await asyncio.shield(
                self._repo.finalize_consent_and_scrub_atomic(
                    consent_id=consent.id,
                    egress_id=egress.id,
                    final_state=CloudConsentStatus.UNKNOWN,
                    charge_certainty=ChargeCertainty.UNCERTAIN,
                    http_status=None,
                    settled_microusd=consent.quoted_max_microusd,
                )
            )
            raise
        except ProviderUncertainDeliveryError:
            await self._repo.finalize_consent_and_scrub_atomic(
                consent_id=consent.id,
                egress_id=egress.id,
                final_state=CloudConsentStatus.UNKNOWN,
                charge_certainty=ChargeCertainty.UNCERTAIN,
                http_status=None,
                settled_microusd=consent.quoted_max_microusd,
            )
            await self._run_best_effort_wal_checkpoint()
            return (
                CloudConsentDecisionResponse(
                    consent_id=consent.id,
                    dispatch_state=CloudConsentStatus.UNKNOWN,
                    charge_certainty=ChargeCertainty.UNCERTAIN,
                    settled_microusd=0,
                    reserved_microusd=consent.quoted_max_microusd,
                    warning=(
                        "Delivery outcome is UNKNOWN (timeout, interruption, or unusable reply). "
                        "The request may have been delivered and billed; full quoted charge is "
                        "retained against budgets and will not be retried automatically."
                    ),
                ),
                None,
            )
        except Exception as exc:
            await self._repo.finalize_consent_and_scrub_atomic(
                consent_id=consent.id,
                egress_id=egress.id,
                final_state=CloudConsentStatus.FAILED,
                charge_certainty=ChargeCertainty.NONE,
                http_status=None,
                settled_microusd=0,
            )
            await self._run_best_effort_wal_checkpoint()
            return (
                CloudConsentDecisionResponse(
                    consent_id=consent.id,
                    dispatch_state=CloudConsentStatus.FAILED,
                    charge_certainty=ChargeCertainty.NONE,
                    settled_microusd=0,
                    reserved_microusd=0,
                    warning=(
                        f"Cloud provider returned an error before billing: {type(exc).__name__}"
                    ),
                ),
                None,
            )

        # Success: settle actual cost, check C3 quote overrun, and scrub payload atomically
        overrun_warning: str | None = None
        if response.cost_microusd > consent.quoted_max_microusd:
            reason = (
                f"actual_cost={response.cost_microusd} exceeded "
                f"quoted_max={consent.quoted_max_microusd}"
            )
            await self._repo.disable_quote_path(consent.provider, consent.model_id, reason)
            await self._repo.append_audit_event(
                run_id=consent.run_id,
                session_id=consent.session_id,
                step_num=0,
                event_type=AuditEventType.QUOTE_OVERRUN,
                payload={
                    "consent_id": consent.id,
                    "provider": consent.provider,
                    "model_id": consent.model_id,
                    "quoted_max_microusd": consent.quoted_max_microusd,
                    "actual_cost_microusd": response.cost_microusd,
                },
            )
            overrun_warning = (
                f"Actual billed cost ({response.cost_microusd} microusd) exceeded the approved "
                f"quote ({consent.quoted_max_microusd} microusd). This quote path has been "
                "disabled until pricing and token bounds are reviewed."
            )

        await self._repo.finalize_consent_and_scrub_atomic(
            consent_id=consent.id,
            egress_id=egress.id,
            final_state=CloudConsentStatus.COMPLETED,
            charge_certainty=ChargeCertainty.SETTLED,
            http_status=http_status,
            settled_microusd=response.cost_microusd,
        )
        await self._repo.append_audit_event(
            run_id=consent.run_id,
            session_id=consent.session_id,
            step_num=0,
            event_type=AuditEventType.EGRESS_SCRUBBED,
            payload={
                "egress_id": egress.id,
                "payload_sha256": consent.payload_sha256,
                "dispatch_state": CloudConsentStatus.COMPLETED.value,
            },
        )
        await self._run_best_effort_wal_checkpoint()

        return (
            CloudConsentDecisionResponse(
                consent_id=consent.id,
                dispatch_state=CloudConsentStatus.COMPLETED,
                charge_certainty=ChargeCertainty.SETTLED,
                settled_microusd=response.cost_microusd,
                reserved_microusd=0,
                response_summary=response.content,
                warning=overrun_warning,
            ),
            response,
        )

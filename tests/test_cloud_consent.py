"""Comprehensive tests for one-use cloud consent, quotes, budget, and C5 crash recovery (T047)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from agento.api.app import AppContainer, create_app
from agento.config import Settings
from agento.coordinator.availability import default_unconfigured_availability_profile
from agento.domain.errors import (
    BudgetExceededError,
    CloudConsentError,
    CloudQuoteUnavailableError,
    ProviderUncertainDeliveryError,
)
from agento.domain.models import (
    ChargeCertainty,
    ChatMessage,
    CloudConsentStatus,
    CoordinationWorkItem,
    ModelResponse,
    ProposalStatus,
    SlotCandidate,
    SourceKind,
    SourceStatus,
    SyncMode,
    TokenUsage,
    WorkItemStatus,
)
from agento.domain.security import Sensitivity
from agento.providers.base import calculate_max_quote_microusd, estimate_max_input_tokens_local
from agento.providers.gemini import GeminiProvider
from tests.conftest import FakeClock, FakeCloudProvider, FakeLocalProvider, InMemorySecretStore


def test_local_utf8_input_bound_conservative_quote_and_gemini_max_output_tokens(
    tmp_settings: Settings,
) -> None:
    # Multibyte UTF-8 text: byte length > char length -> conservative bound uses UTF-8 bytes
    payload = '{"prompt": "こんにちは scheduling 📅"}'
    utf8_bytes = len(payload.encode("utf-8"))
    bound = estimate_max_input_tokens_local(
        payload,
        overhead_factor=1.15,
        fixed_overhead_tokens=64,
    )
    assert bound >= utf8_bytes + 64

    # Verified catalog pricing exists; uncatalogued models return None (never guessed!)
    pricing = tmp_settings.get_verified_pricing("gemini-2.5-flash-lite", provider="gemini")
    assert pricing is not None
    assert pricing.price_version.startswith("catalog:")
    assert tmp_settings.get_verified_pricing("unknown-future-model-999", provider="gemini") is None

    quote = calculate_max_quote_microusd(
        max_input_tokens=bound,
        max_output_tokens=1024,
        pricing=pricing,
    )
    assert quote > 0

    # GeminiProvider embeds explicit maxOutputTokens and fails closed if cap <= 0
    gem = GeminiProvider(settings=tmp_settings)
    body = gem.build_request_body(
        model_id="gemini-2.5-flash-lite",
        messages=[ChatMessage(role="user", content="Schedule 30m")],
        tools=[],
        max_output_tokens=512,
    )
    assert body["generationConfig"]["maxOutputTokens"] == 512

    with pytest.raises(CloudQuoteUnavailableError):
        gem.build_request_body(
            model_id="gemini-2.5-flash-lite",
            messages=[ChatMessage(role="user", content="Schedule 30m")],
            tools=[],
            max_output_tokens=0,
        )


async def test_fallback_price_rejection_nil_empty_binding_mismatch_and_replay_block(
    tmp_settings: Settings,
    fake_clock: FakeClock,
) -> None:
    cloud = FakeCloudProvider(
        [
            ModelResponse(
                provider="gemini",
                model_id="gemini-2.5-flash-lite",
                is_local=False,
                content="Slot 0 looks best.",
                usage=TokenUsage(input_tokens=40, output_tokens=20),
                cost_microusd=25,
            )
        ]
    )
    container = AppContainer(
        settings=tmp_settings,
        local_provider=FakeLocalProvider(),
        cloud_provider=cloud,
        secret_store=InMemorySecretStore(),
        clock=fake_clock.now,
    )
    await container.start()
    try:
        assert container.cloud_gate is not None
        sess = await container.repo.create_session(
            title="Coordinator", taint_level=Sensitivity.LOCAL_ONLY
        )
        run = await container.repo.create_run(
            session_id=sess.id,
            user_prompt="coord:cloud",
            budget_microusd=50_000,
            max_steps=4,
            trigger="coordinator",
        )

        # 1. Nil/empty candidate rejected with zero dispatch
        with pytest.raises(CloudConsentError, match="empty"):
            await container.cloud_gate.prepare_cloud_consent(
                session_id=sess.id,
                run_id=run.id,
                proposal_id=None,
                messages=[ChatMessage(role="user", content="   ")],
            )
        assert len(cloud.sent_bodies) == 0

        # 2. Uncatalogued model with no verified pricing rejected (never guessed)
        with pytest.raises(CloudQuoteUnavailableError, match="no verified pricing"):
            await container.cloud_gate.prepare_cloud_consent(
                session_id=sess.id,
                run_id=run.id,
                proposal_id=None,
                messages=[ChatMessage(role="user", content="Ambiguous meeting")],
                model_id="uncatalogued-mystery-model",
            )
        assert len(cloud.sent_bodies) == 0

        # 3. Prepare valid consent on LOCAL_ONLY session
        consent = await container.cloud_gate.prepare_cloud_consent(
            session_id=sess.id,
            run_id=run.id,
            proposal_id=None,
            messages=[ChatMessage(role="user", content="Ambiguous meeting Tue or Wed")],
            model_id="gemini-2.5-flash-lite",
        )
        assert consent.status == CloudConsentStatus.PREPARED
        assert consent.prepared_body_json is not None

        # 4. Exact binding mismatches (payload_sha256, provider, model, quote) send ZERO requests
        with pytest.raises(CloudConsentError, match="binding mismatch"):
            await container.cloud_gate.complete_with_consent(
                consent_id=consent.id,
                decision="APPROVE",
                expected_payload_sha256="0" * 64,
                expected_provider=consent.provider,
                expected_model_id=consent.model_id,
                expected_quoted_max_microusd=consent.quoted_max_microusd,
            )
        with pytest.raises(CloudConsentError, match="binding mismatch"):
            await container.cloud_gate.complete_with_consent(
                consent_id=consent.id,
                decision="APPROVE",
                expected_payload_sha256=consent.payload_sha256,
                expected_provider="other-provider",
                expected_model_id=consent.model_id,
                expected_quoted_max_microusd=consent.quoted_max_microusd,
            )
        with pytest.raises(CloudConsentError, match="binding mismatch"):
            await container.cloud_gate.complete_with_consent(
                consent_id=consent.id,
                decision="APPROVE",
                expected_payload_sha256=consent.payload_sha256,
                expected_provider=consent.provider,
                expected_model_id="gemini-2.5-pro",
                expected_quoted_max_microusd=consent.quoted_max_microusd,
            )
        with pytest.raises(CloudConsentError, match="binding mismatch"):
            await container.cloud_gate.complete_with_consent(
                consent_id=consent.id,
                decision="APPROVE",
                expected_payload_sha256=consent.payload_sha256,
                expected_provider=consent.provider,
                expected_model_id=consent.model_id,
                expected_quoted_max_microusd=consent.quoted_max_microusd + 1,
            )
        assert len(cloud.sent_bodies) == 0

        # 5. Valid one-use approval dispatches the exact stored body ONCE
        res, model_resp = await container.cloud_gate.complete_with_consent(
            consent_id=consent.id,
            decision="APPROVE",
            expected_payload_sha256=consent.payload_sha256,
            expected_provider=consent.provider,
            expected_model_id=consent.model_id,
            expected_quoted_max_microusd=consent.quoted_max_microusd,
        )
        assert res.dispatch_state == CloudConsentStatus.COMPLETED
        assert res.charge_certainty == ChargeCertainty.SETTLED
        assert res.settled_microusd == 25
        assert model_resp is not None
        assert len(cloud.sent_bodies) == 1
        assert (
            json.dumps(cloud.sent_bodies[0], sort_keys=True, ensure_ascii=False)
            == consent.prepared_body_json
        )

        # 6. Replay of same consent_id is strictly blocked
        with pytest.raises(CloudConsentError, match="cannot be reused"):
            await container.cloud_gate.complete_with_consent(
                consent_id=consent.id,
                decision="APPROVE",
                expected_payload_sha256=consent.payload_sha256,
                expected_provider=consent.provider,
                expected_model_id=consent.model_id,
                expected_quoted_max_microusd=consent.quoted_max_microusd,
            )
        assert len(cloud.sent_bodies) == 1
    finally:
        await container.stop()


async def test_15_minute_clock_boundary_expiry_and_deny(
    tmp_settings: Settings,
    fake_clock: FakeClock,
) -> None:
    cloud = FakeCloudProvider()
    container = AppContainer(
        settings=tmp_settings,
        local_provider=FakeLocalProvider(),
        cloud_provider=cloud,
        secret_store=InMemorySecretStore(),
        clock=fake_clock.now,
    )
    await container.start()
    try:
        assert container.cloud_gate is not None
        sess = await container.repo.create_session(
            title="Clock Test", taint_level=Sensitivity.LOCAL_ONLY
        )
        run = await container.repo.create_run(
            session_id=sess.id,
            user_prompt="coord",
            budget_microusd=50_000,
            max_steps=4,
            trigger="coordinator",
        )

        # Consent A: approved at EXACT 15m00s boundary -> still valid
        c_ok = await container.cloud_gate.prepare_cloud_consent(
            session_id=sess.id,
            run_id=run.id,
            proposal_id=None,
            messages=[ChatMessage(role="user", content="Boundary ok")],
            model_id="gemini-2.5-flash-lite",
        )
        fake_clock.advance(minutes=15)  # exactly 900s
        res_ok, _ = await container.cloud_gate.complete_with_consent(
            consent_id=c_ok.id,
            decision="APPROVE",
            expected_payload_sha256=c_ok.payload_sha256,
            expected_provider=c_ok.provider,
            expected_model_id=c_ok.model_id,
            expected_quoted_max_microusd=c_ok.quoted_max_microusd,
        )
        assert res_ok.dispatch_state == CloudConsentStatus.COMPLETED
        assert len(cloud.sent_bodies) == 1

        # Consent B: 15m01s -> EXPIRED, zero dispatch
        c_exp = await container.cloud_gate.prepare_cloud_consent(
            session_id=sess.id,
            run_id=run.id,
            proposal_id=None,
            messages=[ChatMessage(role="user", content="Boundary expired")],
            model_id="gemini-2.5-flash-lite",
        )
        fake_clock.advance(seconds=901)  # 15m01s
        with pytest.raises(CloudConsentError, match="expired"):
            await container.cloud_gate.complete_with_consent(
                consent_id=c_exp.id,
                decision="APPROVE",
                expected_payload_sha256=c_exp.payload_sha256,
                expected_provider=c_exp.provider,
                expected_model_id=c_exp.model_id,
                expected_quoted_max_microusd=c_exp.quoted_max_microusd,
            )
        assert len(cloud.sent_bodies) == 1
        rec_exp = await container.repo.get_cloud_consent(c_exp.id)
        assert rec_exp is not None
        assert rec_exp.status == CloudConsentStatus.EXPIRED
        assert rec_exp.prepared_body_json is None

        # Consent C: DENY sends zero requests and scrubs stored body
        c_deny = await container.cloud_gate.prepare_cloud_consent(
            session_id=sess.id,
            run_id=run.id,
            proposal_id=None,
            messages=[ChatMessage(role="user", content="User declines")],
            model_id="gemini-2.5-flash-lite",
        )
        res_deny, _ = await container.cloud_gate.complete_with_consent(
            consent_id=c_deny.id,
            decision="DENY",
            expected_payload_sha256=c_deny.payload_sha256,
            expected_provider=c_deny.provider,
            expected_model_id=c_deny.model_id,
            expected_quoted_max_microusd=c_deny.quoted_max_microusd,
        )
        assert res_deny.dispatch_state == CloudConsentStatus.DENIED
        assert len(cloud.sent_bodies) == 1
        rec_deny = await container.repo.get_cloud_consent(c_deny.id)
        assert rec_deny is not None
        assert rec_deny.prepared_body_json is None
    finally:
        await container.stop()


async def test_concurrent_double_approve_and_budget_reservation_race(
    tmp_settings: Settings,
    fake_clock: FakeClock,
) -> None:
    # Make a cloud provider that briefly yields inside send_prepared_request
    class SlowCloudProvider(FakeCloudProvider):
        async def send_prepared_request(
            self, *, model_id: str, body: dict[str, Any]
        ) -> tuple[int, ModelResponse]:
            await asyncio.sleep(0.05)
            return await super().send_prepared_request(model_id=model_id, body=body)

    cloud = SlowCloudProvider(
        [
            ModelResponse(
                provider="gemini",
                model_id="gemini-2.5-flash-lite",
                is_local=False,
                content="ok 1",
                cost_microusd=100,
            ),
            ModelResponse(
                provider="gemini",
                model_id="gemini-2.5-flash-lite",
                is_local=False,
                content="ok 2",
                cost_microusd=100,
            ),
        ]
    )
    container = AppContainer(
        settings=tmp_settings,
        local_provider=FakeLocalProvider(),
        cloud_provider=cloud,
        secret_store=InMemorySecretStore(),
        clock=fake_clock.now,
    )
    await container.start()
    try:
        assert container.cloud_gate is not None
        sess = await container.repo.create_session(
            title="Race", taint_level=Sensitivity.LOCAL_ONLY
        )
        run = await container.repo.create_run(
            session_id=sess.id,
            user_prompt="race",
            budget_microusd=50_000,
            max_steps=4,
            trigger="coordinator",
        )
        consent = await container.cloud_gate.prepare_cloud_consent(
            session_id=sess.id,
            run_id=run.id,
            proposal_id=None,
            messages=[ChatMessage(role="user", content="Double-click test")],
            model_id="gemini-2.5-flash-lite",
        )

        # Two concurrent approvals for the SAME consent -> exactly ONE dispatches
        results = await asyncio.gather(
            container.cloud_gate.complete_with_consent(
                consent_id=consent.id,
                decision="APPROVE",
                expected_payload_sha256=consent.payload_sha256,
                expected_provider=consent.provider,
                expected_model_id=consent.model_id,
                expected_quoted_max_microusd=consent.quoted_max_microusd,
            ),
            container.cloud_gate.complete_with_consent(
                consent_id=consent.id,
                decision="APPROVE",
                expected_payload_sha256=consent.payload_sha256,
                expected_provider=consent.provider,
                expected_model_id=consent.model_id,
                expected_quoted_max_microusd=consent.quoted_max_microusd,
            ),
            return_exceptions=True,
        )
        successes = [r for r in results if not isinstance(r, BaseException)]
        failures = [r for r in results if isinstance(r, CloudConsentError)]
        assert len(successes) == 1
        assert len(failures) == 1
        assert len(cloud.sent_bodies) == 1

        # Two distinct consents competing for remaining run budget -> at most ONE reserves & sends
        tight_run = await container.repo.create_run(
            session_id=sess.id,
            user_prompt="tight",
            budget_microusd=consent.quoted_max_microusd + 5,
            max_steps=4,
            trigger="coordinator",
        )
        c1 = await container.cloud_gate.prepare_cloud_consent(
            session_id=sess.id,
            run_id=tight_run.id,
            proposal_id=None,
            messages=[ChatMessage(role="user", content="Tight budget A")],
            model_id="gemini-2.5-flash-lite",
        )
        c2 = await container.cloud_gate.prepare_cloud_consent(
            session_id=sess.id,
            run_id=tight_run.id,
            proposal_id=None,
            messages=[ChatMessage(role="user", content="Tight budget B")],
            model_id="gemini-2.5-flash-lite",
        )
        budget_race = await asyncio.gather(
            container.cloud_gate.complete_with_consent(
                consent_id=c1.id,
                decision="APPROVE",
                expected_payload_sha256=c1.payload_sha256,
                expected_provider=c1.provider,
                expected_model_id=c1.model_id,
                expected_quoted_max_microusd=c1.quoted_max_microusd,
            ),
            container.cloud_gate.complete_with_consent(
                consent_id=c2.id,
                decision="APPROVE",
                expected_payload_sha256=c2.payload_sha256,
                expected_provider=c2.provider,
                expected_model_id=c2.model_id,
                expected_quoted_max_microusd=c2.quoted_max_microusd,
            ),
            return_exceptions=True,
        )
        b_ok = [r for r in budget_race if not isinstance(r, BaseException)]
        b_err = [r for r in budget_race if isinstance(r, BudgetExceededError)]
        assert len(b_ok) == 1
        assert len(b_err) == 1
        assert len(cloud.sent_bodies) == 2
    finally:
        await container.stop()


async def test_c3_quote_overrun_disables_quote_path_and_single_ledger_counting(
    tmp_settings: Settings,
    fake_clock: FakeClock,
) -> None:
    # First call: ordinary CLOUD_OK call costing 300 microusd
    # Second call: consent call whose actual cost (9999) exceeds quoted_max -> triggers C3 disable
    cloud = FakeCloudProvider(
        [
            ModelResponse(
                provider="gemini",
                model_id="gemini-2.5-flash-lite",
                is_local=False,
                content="ordinary ok",
                cost_microusd=300,
            ),
            ModelResponse(
                provider="gemini",
                model_id="gemini-2.5-flash-lite",
                is_local=False,
                content="overrun ok",
                cost_microusd=9_999,
            ),
        ]
    )
    container = AppContainer(
        settings=tmp_settings,
        local_provider=FakeLocalProvider(),
        cloud_provider=cloud,
        secret_store=InMemorySecretStore(),
        clock=fake_clock.now,
    )
    await container.start()
    try:
        assert container.cloud_gate is not None
        # Ordinary CLOUD_OK call recorded once in egress_ledger
        sess_ok = await container.repo.create_session(
            title="Public", taint_level=Sensitivity.CLOUD_OK
        )
        run_ok = await container.repo.create_run(
            session_id=sess_ok.id, user_prompt="public", budget_microusd=50_000, max_steps=4
        )
        await container.cloud_gate.complete_checked(
            session_id=sess_ok.id,
            run_id=run_ok.id,
            step_num=1,
            model_id="gemini-2.5-flash-lite",
            messages=[ChatMessage(role="user", content="hello")],
            tools=[],
        )
        assert await container.repo.get_daily_spend_microusd() == 300
        assert await container.repo.get_run_spend_microusd(run_ok.id) == 300

        # Consent call on LOCAL_ONLY session that overruns its quoted max
        sess_priv = await container.repo.create_session(
            title="Private", taint_level=Sensitivity.LOCAL_ONLY
        )
        run_priv = await container.repo.create_run(
            session_id=sess_priv.id,
            user_prompt="private",
            budget_microusd=50_000,
            max_steps=4,
            trigger="coordinator",
        )
        consent = await container.cloud_gate.prepare_cloud_consent(
            session_id=sess_priv.id,
            run_id=run_priv.id,
            proposal_id=None,
            messages=[ChatMessage(role="user", content="Short prompt")],
            model_id="gemini-2.5-flash-lite",
        )
        assert consent.quoted_max_microusd < 9_999

        decision_resp, _ = await container.cloud_gate.complete_with_consent(
            consent_id=consent.id,
            decision="APPROVE",
            expected_payload_sha256=consent.payload_sha256,
            expected_provider=consent.provider,
            expected_model_id=consent.model_id,
            expected_quoted_max_microusd=consent.quoted_max_microusd,
        )
        assert decision_resp.warning is not None
        assert "exceeded" in decision_resp.warning
        assert (
            await container.repo.is_quote_path_disabled("gemini", "gemini-2.5-flash-lite")
            is not None
        )

        # Single authoritative ledger: ordinary (300) + consent (9999) counted ONCE each = 10299
        assert await container.repo.get_daily_spend_microusd() == 300 + 9_999
        assert await container.repo.get_run_spend_microusd(run_priv.id) == 9_999

        # Quote path for gemini/gemini-2.5-flash-lite is now durably disabled until reviewed
        with pytest.raises(CloudQuoteUnavailableError, match="disabled"):
            await container.cloud_gate.prepare_cloud_consent(
                session_id=sess_priv.id,
                run_id=run_priv.id,
                proposal_id=None,
                messages=[ChatMessage(role="user", content="Another prompt")],
                model_id="gemini-2.5-flash-lite",
            )
    finally:
        await container.stop()


async def test_c5_timeout_and_crash_unknown_recovery_retain_full_quote_no_retry(
    tmp_settings: Settings,
    fake_clock: FakeClock,
) -> None:
    # 1. Timeout during dispatch -> UNKNOWN, full quote retained, zero auto-retry
    cloud = FakeCloudProvider([ProviderUncertainDeliveryError("read timeout")])
    c1 = AppContainer(
        settings=tmp_settings,
        local_provider=FakeLocalProvider(),
        cloud_provider=cloud,
        secret_store=InMemorySecretStore(),
        clock=fake_clock.now,
    )
    await c1.start()
    try:
        assert c1.cloud_gate is not None
        sess = await c1.repo.create_session(
            title="C5 Timeout", taint_level=Sensitivity.LOCAL_ONLY
        )
        run = await c1.repo.create_run(
            session_id=sess.id,
            user_prompt="timeout",
            budget_microusd=50_000,
            max_steps=4,
            trigger="coordinator",
        )
        consent = await c1.cloud_gate.prepare_cloud_consent(
            session_id=sess.id,
            run_id=run.id,
            proposal_id=None,
            messages=[ChatMessage(role="user", content="Timeout me")],
            model_id="gemini-2.5-flash-lite",
        )
        resp, model_resp = await c1.cloud_gate.complete_with_consent(
            consent_id=consent.id,
            decision="APPROVE",
            expected_payload_sha256=consent.payload_sha256,
            expected_provider=consent.provider,
            expected_model_id=consent.model_id,
            expected_quoted_max_microusd=consent.quoted_max_microusd,
        )
        assert model_resp is None
        assert resp.dispatch_state == CloudConsentStatus.UNKNOWN
        assert resp.charge_certainty == ChargeCertainty.UNCERTAIN
        assert resp.reserved_microusd == consent.quoted_max_microusd
        assert resp.warning is not None and "UNKNOWN" in resp.warning
        assert len(cloud.sent_bodies) == 1  # NO auto-retry!
        assert await c1.repo.get_daily_spend_microusd() == consent.quoted_max_microusd

        # 2. Simulate subprocess crash mid-DISPATCHING (row left in DISPATCHING)
        consent2 = await c1.cloud_gate.prepare_cloud_consent(
            session_id=sess.id,
            run_id=run.id,
            proposal_id=None,
            messages=[ChatMessage(role="user", content="Crash mid-flight")],
            model_id="gemini-2.5-flash-lite",
        )
        await c1.repo.consume_consent_and_reserve_dispatch_atomic(
            consent_id=consent2.id,
            expected_payload_sha256=consent2.payload_sha256,
            expected_provider=consent2.provider,
            expected_model_id=consent2.model_id,
            expected_quoted_max_microusd=consent2.quoted_max_microusd,
            daily_budget_microusd=tmp_settings.daily_global_budget_microusd,
        )
        quote2 = consent2.quoted_max_microusd
        c2_id = consent2.id
    finally:
        await c1.stop()

    # Restart process -> C5 startup recovery marks DISPATCHING as UNKNOWN & scrubs payload
    cloud2 = FakeCloudProvider()
    c2 = AppContainer(
        settings=tmp_settings,
        local_provider=FakeLocalProvider(),
        cloud_provider=cloud2,
        secret_store=InMemorySecretStore(),
        clock=fake_clock.now,
    )
    await c2.start()
    try:
        assert len(cloud2.sent_bodies) == 0  # Zero automatic retry on startup!
        recovered = await c2.repo.get_cloud_consent(c2_id)
        assert recovered is not None
        assert recovered.status == CloudConsentStatus.UNKNOWN
        assert recovered.prepared_body_json is None
        assert recovered.scrubbed_at is not None
        egress_rows = await c2.repo.list_egress_redacted(limit=10)
        matched = [e for e in egress_rows if e.id == recovered.egress_id]
        assert len(matched) == 1
        assert matched[0].dispatch_state == CloudConsentStatus.UNKNOWN
        assert matched[0].charge_certainty == ChargeCertainty.UNCERTAIN

        # Full quoted charge from BOTH UNKNOWN dispatches retained against daily budget
        assert await c2.repo.get_daily_spend_microusd() == consent.quoted_max_microusd + quote2
    finally:
        await c2.stop()


async def test_http_cloud_preview_and_decide_status_codes(
    tmp_settings: Settings,
    fake_clock: FakeClock,
) -> None:
    token = "test-cloud-consent-http-token-0123456789abcdef"
    cloud = FakeCloudProvider()
    app = create_app(
        settings=tmp_settings,
        local_provider=FakeLocalProvider(),
        cloud_provider=cloud,
        auth_token=token,
        secret_store=InMemorySecretStore(),
        clock=fake_clock.now,
    )
    async with app.router.lifespan_context(app):
        container: AppContainer = app.state.container
        sess = await container.repo.get_or_create_coordinator_session()
        run = await container.repo.create_run(
            session_id=sess.id,
            user_prompt="coord:prop",
            budget_microusd=50_000,
            max_steps=4,
            trigger="coordinator",
        )
        now_iso = fake_clock.now_iso()
        await container.repo.create_coordinator_source(
            source_id="src_mail",
            kind=SourceKind.EMAIL,
            display_name="Work Mail",
            publisher="Test",
            server_version="1.0.0",
            launch_command=["/bin/true"],
            read_only_scopes=["mail.readonly"],
            readable_data_summary="Mail",
            token_storage_info="Keychain",
            allowed_tools={},
            sync_mode=SyncMode.SNAPSHOT,
        )
        await container.repo.create_coordinator_source(
            source_id="src_cal",
            kind=SourceKind.CALENDAR,
            display_name="Calendar",
            publisher="Test",
            server_version="1.0.0",
            launch_command=["/bin/true"],
            read_only_scopes=["calendar.readonly"],
            readable_data_summary="Events",
            token_storage_info="Keychain",
            allowed_tools={},
            sync_mode=SyncMode.SNAPSHOT,
        )
        await container.repo.update_coordinator_source_state(
            "src_cal", status=SourceStatus.FRESH, dirty=False, last_success_at=now_iso
        )
        async with container.db.transaction() as tx:
            await tx.execute(
                """
                INSERT INTO coordinator_work_items (
                    id, source_id, item_id, item_version, item_kind, status,
                    attempt_count, created_at, updated_at
                )
                VALUES ('wrk_http', 'src_mail', 'msg_1', 'v1', 'email', 'DONE', 1, ?, ?)
                """,
                (now_iso, now_iso),
            )
        work_item = CoordinationWorkItem(
            id="wrk_http",
            source_id="src_mail",
            item_id="msg_1",
            item_version="v1",
            item_kind="email",
            status=WorkItemStatus.PROCESSING,
            attempt_count=1,
            created_at=now_iso,
            updated_at=now_iso,
        )
        profile = default_unconfigured_availability_profile(timezone="America/Los_Angeles")
        await container.repo.save_availability_profile(
            profile.model_copy(update={"configured": True})
        )
        prop = await container.repo.save_proposal_and_finish_work_atomic(
            work_item=work_item,
            run_id=run.id,
            status=ProposalStatus.NEEDS_CLOUD_CONSENT,
            stale_reason=None,
            suggested_start_utc=None,
            suggested_end_utc=None,
            why_it_fits="Ambiguous dates",
            source_context=[],
            alternatives=[
                SlotCandidate(
                    start_utc="2027-01-06T17:00:00+00:00",
                    end_utc="2027-01-06T17:30:00+00:00",
                    timezone="America/Los_Angeles",
                    note="Open slot",
                )
            ],
            calendar_snapshot_hash="snap_hash_test",
            availability_updated_at=now_iso,
            model_disclosure=None,
            expires_at="2027-01-07T16:00:00+00:00",
            work_final_status=WorkItemStatus.DONE,
        )

        transport = httpx.ASGITransport(app=app)
        headers = {"Authorization": f"Bearer {token}"}
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:7777"
        ) as client:
            # Empty prompt_excerpt -> 422
            r_empty = await client.post(
                f"/api/coordinator/proposals/{prop.id}/cloud-preview",
                headers=headers,
                json={"prompt_excerpt": "   "},
            )
            assert r_empty.status_code == 422

            # Uncatalogued model -> 409
            r_uncat = await client.post(
                f"/api/coordinator/proposals/{prop.id}/cloud-preview",
                headers=headers,
                json={"model_id": "nonexistent-model"},
            )
            assert r_uncat.status_code == 409

            # Valid preview -> 201
            r_prev = await client.post(
                f"/api/coordinator/proposals/{prop.id}/cloud-preview",
                headers=headers,
                json={},
            )
            assert r_prev.status_code == 201
            prev = r_prev.json()
            assert prev["model_id"] == "gemini-2.5-flash-lite"

            # Decide APPROVE -> 200
            r_ok = await client.post(
                f"/api/cloud-consents/{prev['consent_id']}/decide",
                headers=headers,
                json={
                    "decision": "APPROVE",
                    "expected_payload_sha256": prev["payload_sha256"],
                    "expected_provider": prev["provider"],
                    "expected_model_id": prev["model_id"],
                    "expected_quoted_max_microusd": prev["quoted_max_microusd"],
                },
            )
            assert r_ok.status_code == 200
            assert r_ok.json()["dispatch_state"] == "COMPLETED"

            # Replay -> 409
            r_replay = await client.post(
                f"/api/cloud-consents/{prev['consent_id']}/decide",
                headers=headers,
                json={
                    "decision": "APPROVE",
                    "expected_payload_sha256": prev["payload_sha256"],
                    "expected_provider": prev["provider"],
                    "expected_model_id": prev["model_id"],
                    "expected_quoted_max_microusd": prev["quoted_max_microusd"],
                },
            )
            assert r_replay.status_code == 409

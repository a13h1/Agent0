"""Tests for minimized egress retention, v3 D13 scrub, WAL warning, and 503 gate (T060)."""

from __future__ import annotations

from pathlib import Path

import aiosqlite
import httpx

from agento.api.app import AppContainer, create_app
from agento.config import Settings
from agento.domain.errors import ProviderUncertainDeliveryError
from agento.domain.models import (
    AuditEventType,
    ChargeCertainty,
    ChatMessage,
    CloudConsentStatus,
    ModelResponse,
)
from agento.domain.security import Sensitivity
from agento.storage.db import Database
from agento.storage.migrations import DEFAULT_MIGRATIONS, get_applied_versions, run_migrations
from agento.storage.repository import Repository
from tests.conftest import FakeClock, FakeCloudProvider, FakeLocalProvider, InMemorySecretStore


async def test_post_dispatch_scrub_and_active_db_canary_absence(
    tmp_settings: Settings,
    fake_clock: FakeClock,
) -> None:
    canary_completed = "CANARY_SECRET_COMPLETED_99412"
    canary_failed = "CANARY_SECRET_FAILED_77301"
    canary_unknown = "CANARY_SECRET_UNKNOWN_55198"
    canary_denied = "CANARY_SECRET_DENIED_33874"

    cloud = FakeCloudProvider(
        [
            ModelResponse(
                provider="gemini",
                model_id="gemini-2.5-flash-lite",
                is_local=False,
                content="ok",
                cost_microusd=100,
            ),
            RuntimeError("provider 400 bad request"),
            ProviderUncertainDeliveryError("socket dropped"),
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
            title="Retention", taint_level=Sensitivity.LOCAL_ONLY
        )
        run = await container.repo.create_run(
            session_id=sess.id,
            user_prompt="retention",
            budget_microusd=50_000,
            max_steps=4,
            trigger="coordinator",
        )

        # 1. Completed
        c1 = await container.cloud_gate.prepare_cloud_consent(
            session_id=sess.id,
            run_id=run.id,
            proposal_id=None,
            messages=[ChatMessage(role="user", content=canary_completed)],
            model_id="gemini-2.5-flash-lite",
        )
        await container.cloud_gate.complete_with_consent(
            consent_id=c1.id,
            decision="APPROVE",
            expected_payload_sha256=c1.payload_sha256,
            expected_provider=c1.provider,
            expected_model_id=c1.model_id,
            expected_quoted_max_microusd=c1.quoted_max_microusd,
        )

        # 2. Failed
        c2 = await container.cloud_gate.prepare_cloud_consent(
            session_id=sess.id,
            run_id=run.id,
            proposal_id=None,
            messages=[ChatMessage(role="user", content=canary_failed)],
            model_id="gemini-2.5-flash-lite",
        )
        r2, _ = await container.cloud_gate.complete_with_consent(
            consent_id=c2.id,
            decision="APPROVE",
            expected_payload_sha256=c2.payload_sha256,
            expected_provider=c2.provider,
            expected_model_id=c2.model_id,
            expected_quoted_max_microusd=c2.quoted_max_microusd,
        )
        assert r2.dispatch_state == CloudConsentStatus.FAILED

        # 3. Unknown
        c3 = await container.cloud_gate.prepare_cloud_consent(
            session_id=sess.id,
            run_id=run.id,
            proposal_id=None,
            messages=[ChatMessage(role="user", content=canary_unknown)],
            model_id="gemini-2.5-flash-lite",
        )
        r3, _ = await container.cloud_gate.complete_with_consent(
            consent_id=c3.id,
            decision="APPROVE",
            expected_payload_sha256=c3.payload_sha256,
            expected_provider=c3.provider,
            expected_model_id=c3.model_id,
            expected_quoted_max_microusd=c3.quoted_max_microusd,
        )
        assert r3.dispatch_state == CloudConsentStatus.UNKNOWN

        # 4. Denied
        c4 = await container.cloud_gate.prepare_cloud_consent(
            session_id=sess.id,
            run_id=run.id,
            proposal_id=None,
            messages=[ChatMessage(role="user", content=canary_denied)],
            model_id="gemini-2.5-flash-lite",
        )
        await container.cloud_gate.complete_with_consent(
            consent_id=c4.id,
            decision="DENY",
            expected_payload_sha256=c4.payload_sha256,
            expected_provider=c4.provider,
            expected_model_id=c4.model_id,
            expected_quoted_max_microusd=c4.quoted_max_microusd,
        )

        # Verify ALL rows in egress_ledger, cloud_consents, and audit_events contain ZERO canaries
        all_canaries = (canary_completed, canary_failed, canary_unknown, canary_denied)
        for table in ("egress_ledger", "cloud_consents", "audit_events"):
            cur = await container.db.conn.execute(f"SELECT * FROM {table}")  # noqa: S608
            rows = await cur.fetchall()
            blob = " ".join(str(dict(r)) for r in rows)
            for canary in all_canaries:
                assert canary not in blob, f"Canary {canary} leaked in table {table}"

        # Redacted egress views show SCRUBBED + SHA-256 digest + non-content metadata
        views = await container.repo.list_egress_redacted(limit=20)
        assert len(views) == 3
        for v in views:
            assert v.payload_state == "SCRUBBED"
            assert len(v.payload_sha256) == 64
            assert v.scrubbed_at is not None
    finally:
        await container.stop()


async def test_legacy_v1_d13_migration_classifies_unknown_before_scrub_and_startup_stale_preflight(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "legacy_d13.db"
    secret_completed = "LEGACY_M1_SECRET_COMPLETED_4412"
    secret_interrupted = "LEGACY_M1_SECRET_INTERRUPTED_8829"
    conn = await aiosqlite.connect(db_path)
    await conn.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            taint_level TEXT NOT NULL CHECK (taint_level IN ('CLOUD_OK', 'LOCAL_ONLY')),
            default_budget_microusd INTEGER NOT NULL DEFAULT 50000,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE runs (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL REFERENCES sessions(id),
            user_prompt TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN (
                'RUNNING', 'WAITING_APPROVAL', 'COMPLETED',
                'FAILED', 'CANCELLED', 'BUDGET_EXCEEDED'
            )),
            active_tier TEXT NOT NULL,
            step_count INTEGER NOT NULL DEFAULT 0,
            max_steps INTEGER NOT NULL DEFAULT 12,
            budget_microusd INTEGER NOT NULL,
            spent_microusd INTEGER NOT NULL DEFAULT 0,
            messages_json TEXT NOT NULL DEFAULT '[]',
            allow_tier2 INTEGER NOT NULL DEFAULT 0 CHECK (allow_tier2 IN (0, 1)),
            final_response TEXT,
            error_message TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE audit_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL REFERENCES runs(id),
            session_id TEXT NOT NULL REFERENCES sessions(id),
            step_num INTEGER NOT NULL,
            event_type TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            prev_hash TEXT NOT NULL,
            event_hash TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE model_calls (
            id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES runs(id),
            step_num INTEGER NOT NULL,
            tier TEXT NOT NULL,
            provider TEXT NOT NULL,
            model_id TEXT NOT NULL,
            is_local INTEGER NOT NULL,
            input_tokens INTEGER NOT NULL DEFAULT 0,
            cached_input_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0,
            latency_ms INTEGER NOT NULL,
            cost_microusd INTEGER NOT NULL DEFAULT 0,
            verifier_status TEXT NOT NULL,
            escalation_reason TEXT,
            created_at TEXT NOT NULL
        );
        CREATE TABLE egress_ledger (
            id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES runs(id),
            session_id TEXT NOT NULL REFERENCES sessions(id),
            destination_host TEXT NOT NULL,
            provider TEXT NOT NULL,
            model_id TEXT NOT NULL,
            request_payload_json TEXT NOT NULL,
            request_bytes INTEGER NOT NULL,
            http_status INTEGER,
            cost_microusd INTEGER NOT NULL DEFAULT 0,
            sent_at TEXT NOT NULL,
            completed_at TEXT
        );
        CREATE TABLE approvals (
            id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES runs(id),
            step_num INTEGER NOT NULL,
            tool_call_id TEXT NOT NULL,
            tool_name TEXT NOT NULL,
            args_json TEXT NOT NULL,
            args_sha256 TEXT NOT NULL,
            risk_tier TEXT NOT NULL,
            diff_preview TEXT NOT NULL,
            status TEXT NOT NULL,
            decision_note TEXT,
            created_at TEXT NOT NULL,
            decided_at TEXT
        );
        CREATE TABLE blobs (
            id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES runs(id),
            content_type TEXT NOT NULL,
            trust_level TEXT NOT NULL,
            sensitivity TEXT NOT NULL,
            body TEXT NOT NULL,
            byte_size INTEGER NOT NULL,
            created_at TEXT NOT NULL
        );
        """
    )
    await conn.execute(
        """
        INSERT INTO sessions VALUES (
            'sess_1', 'Legacy', 'CLOUD_OK', 50000,
            '2026-12-20T00:00:00+00:00', '2026-12-20T00:00:00+00:00'
        )
        """
    )
    await conn.execute(
        """
        INSERT INTO runs VALUES (
            'run_1', 'sess_1', 'hi', 'COMPLETED', 'T1_CHEAP', 1, 12,
            50000, 120, '[]', 0, 'ok', NULL,
            '2026-12-20T00:00:00+00:00', '2026-12-20T00:00:00+00:00'
        )
        """
    )
    # Completed legacy egress row with raw payload
    await conn.execute(
        """
        INSERT INTO egress_ledger VALUES (
            'egr_legacy_ok', 'run_1', 'sess_1', 'generativelanguage.googleapis.com',
            'gemini', 'gemini-2.5-flash', ?, 64, 200, 120,
            '2026-12-20T00:00:00+00:00', '2026-12-20T00:00:01+00:00'
        )
        """,
        (f'{{"text":"{secret_completed}"}}',),
    )
    # Interrupted legacy egress row (http_status=0, completed_at=NULL) -> must classify UNKNOWN!
    await conn.execute(
        """
        INSERT INTO egress_ledger VALUES (
            'egr_legacy_unk', 'run_1', 'sess_1', 'generativelanguage.googleapis.com',
            'gemini', 'gemini-2.5-flash', ?, 64, 0, 0,
            '2026-12-20T00:01:00+00:00', NULL
        )
        """,
        (f'{{"text":"{secret_interrupted}"}}',),
    )
    await conn.commit()
    await conn.close()

    # Run migrations v1->v2->v3
    db = Database(db_path)
    await db.connect(initialize_schema=False)
    try:
        applied = await run_migrations(db)
        assert applied == [1, 2, 3, 4, 5]
        assert await get_applied_versions(db) == [1, 2, 3, 4, 5]

        repo = Repository(db)
        records = {r.id: r for r in await repo.list_egress_redacted(limit=10)}
        assert records["egr_legacy_ok"].dispatch_state == CloudConsentStatus.COMPLETED
        assert records["egr_legacy_ok"].charge_certainty == ChargeCertainty.SETTLED
        assert records["egr_legacy_ok"].payload_state == "SCRUBBED"
        assert len(records["egr_legacy_ok"].payload_sha256) == 64

        # Legacy interrupted row classified as UNKNOWN atomically before scrubbing
        assert records["egr_legacy_unk"].dispatch_state == CloudConsentStatus.UNKNOWN
        assert records["egr_legacy_unk"].charge_certainty == ChargeCertainty.UNCERTAIN
        assert records["egr_legacy_unk"].http_status is None
        assert records["egr_legacy_unk"].payload_state == "SCRUBBED"

        # Active DB contains ZERO legacy secret text
        cur = await db.conn.execute("SELECT request_payload_json FROM egress_ledger")
        for row in await cur.fetchall():
            assert row["request_payload_json"] is None

        # Seed a stale PREPARED consent and verify startup recovery expires + scrubs it
        await repo.append_audit_event(
            run_id="run_1",
            session_id="sess_1",
            step_num=0,
            event_type=AuditEventType.RUN_STARTED,
            payload={},
        )
        async with db.transaction() as tx:
            await tx.execute(
                """
                INSERT INTO cloud_consents (
                    id, session_id, run_id, proposal_id, provider, model_id, destination_host,
                    prepared_body_json, payload_sha256, request_bytes, max_input_tokens,
                    max_output_tokens, price_version, quoted_max_microusd, status,
                    created_at, expires_at
                )
                VALUES (
                    'cons_stale', 'sess_1', 'run_1', NULL, 'gemini', 'gemini-2.5-flash-lite',
                    'generativelanguage.googleapis.com', '{"secret":"STALE_PREFLIGHT_SECRET"}',
                    'abc', 32, 64, 128, 'v1', 200, 'PREPARED',
                    '2026-12-20T00:00:00+00:00', '2026-12-20T00:15:00+00:00'
                )
                """
            )
        stats = await repo.recover_c5_dispatch_and_scrub()
        assert stats["expired_consents"] == 1
        stale = await repo.get_cloud_consent("cons_stale")
        assert stale is not None
        assert stale.status == CloudConsentStatus.EXPIRED
        assert stale.prepared_body_json is None
        assert stale.scrubbed_at is not None
    finally:
        await db.close()


async def test_get_egress_503_fail_closed_and_wal_checkpoint_warning(
    tmp_path: Path,
) -> None:
    token = "test-egress-503-token-0123456789abcdef0123456789"
    # 1. Fail closed with 503 if v3 scrub migration is NOT applied
    settings_no_v3 = Settings(workspace_dir=tmp_path / "ws1", data_dir=tmp_path / "data1")
    container_no_v3 = AppContainer(
        settings=settings_no_v3,
        local_provider=FakeLocalProvider(),
        migrations=(DEFAULT_MIGRATIONS[0], DEFAULT_MIGRATIONS[1]),
        secret_store=InMemorySecretStore(),
    )
    app_no_v3 = create_app(
        settings=settings_no_v3,
        auth_token=token,
        container=container_no_v3,
    )
    async with app_no_v3.router.lifespan_context(app_no_v3):
        transport = httpx.ASGITransport(app=app_no_v3)
        headers = {"Authorization": f"Bearer {token}"}
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:7777"
        ) as client:
            r503 = await client.get("/api/egress", headers=headers)
            assert r503.status_code == 503
            assert "scrub migration" in r503.json()["detail"].lower()

    # 2. Ready v3 returns RET1 caveat & propagates non-blocking WAL checkpoint warning
    settings_ok = Settings(workspace_dir=tmp_path / "ws2", data_dir=tmp_path / "data2")
    app_ok = create_app(
        settings=settings_ok,
        local_provider=FakeLocalProvider(),
        auth_token=token,
        secret_store=InMemorySecretStore(),
    )
    async with app_ok.router.lifespan_context(app_ok):
        app_ok.state.container.wal_checkpoint_warning = (
            "SQLite WAL checkpoint busy (log=4, checkpointed=2)"
        )
        transport = httpx.ASGITransport(app=app_ok)
        headers = {"Authorization": f"Bearer {token}"}
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:7777"
        ) as client:
            r200 = await client.get("/api/egress", headers=headers)
            assert r200.status_code == 200
            body = r200.json()
            assert "backups" in body["retention_notice"].lower()
            assert "snapshots" in body["retention_notice"].lower()
            assert "SQLite WAL checkpoint busy" in body["wal_checkpoint_warning"]
            assert body["records"] == []

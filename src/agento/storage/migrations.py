"""Versioned, transactional, idempotent SQLite schema migrations (C7, T010)."""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime

import aiosqlite

from agento.domain.errors import MigrationError
from agento.storage.db import Database

MigrationFn = Callable[[aiosqlite.Connection], Awaitable[None]]

LATEST_SCHEMA_VERSION = 5


@dataclass(frozen=True)
class MigrationStep:
    version: int
    name: str
    apply: MigrationFn


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


async def _table_columns(conn: aiosqlite.Connection, table: str) -> set[str]:
    cur = await conn.execute(f"PRAGMA table_info({table})")  # noqa: S608
    rows = await cur.fetchall()
    return {str(row["name"]) for row in rows}


async def _table_sql(conn: aiosqlite.Connection, table: str) -> str:
    cur = await conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    )
    row = await cur.fetchone()
    return str(row["sql"]) if row is not None and row["sql"] is not None else ""


async def _migrate_v1_baseline(conn: aiosqlite.Connection) -> None:
    """Create Milestone 1 baseline tables if absent (idempotent for fresh and legacy DBs)."""
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sessions (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            taint_level TEXT NOT NULL CHECK (taint_level IN ('CLOUD_OK', 'LOCAL_ONLY')),
            default_budget_microusd INTEGER NOT NULL DEFAULT 50000,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """
    )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS runs (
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
        """
    )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL REFERENCES runs(id),
            session_id TEXT NOT NULL REFERENCES sessions(id),
            step_num INTEGER NOT NULL,
            event_type TEXT NOT NULL CHECK (event_type IN (
                'RUN_STARTED', 'MODEL_CALL', 'VERIFIER_RESULT', 'ESCALATION',
                'TOOL_CALL', 'TOOL_RESULT', 'QUARANTINE_EXTRACT', 'POLICY_DECISION',
                'TAINT_CHANGE', 'COMPACTION', 'APPROVAL_REQUESTED',
                'APPROVAL_DECIDED', 'RUN_FINISHED'
            )),
            payload_json TEXT NOT NULL,
            prev_hash TEXT NOT NULL,
            event_hash TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """
    )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS model_calls (
            id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES runs(id),
            step_num INTEGER NOT NULL,
            tier TEXT NOT NULL,
            provider TEXT NOT NULL,
            model_id TEXT NOT NULL,
            is_local INTEGER NOT NULL CHECK (is_local IN (0, 1)),
            input_tokens INTEGER NOT NULL DEFAULT 0,
            cached_input_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0,
            latency_ms INTEGER NOT NULL,
            cost_microusd INTEGER NOT NULL DEFAULT 0,
            verifier_status TEXT NOT NULL,
            escalation_reason TEXT,
            created_at TEXT NOT NULL
        );
        """
    )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS egress_ledger (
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
        """
    )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS approvals (
            id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES runs(id),
            step_num INTEGER NOT NULL,
            tool_call_id TEXT NOT NULL,
            tool_name TEXT NOT NULL,
            args_json TEXT NOT NULL,
            args_sha256 TEXT NOT NULL,
            risk_tier TEXT NOT NULL,
            diff_preview TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN (
                'PENDING', 'APPROVED', 'EXECUTING', 'EXECUTED', 'REJECTED', 'EXPIRED'
            )),
            decision_note TEXT,
            created_at TEXT NOT NULL,
            decided_at TEXT
        );
        """
    )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS blobs (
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
        "CREATE INDEX IF NOT EXISTS idx_runs_session ON runs(session_id, created_at);"
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_audit_run_seq ON audit_events(run_id, seq);"
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_model_calls_created ON model_calls(created_at);"
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_model_calls_run ON model_calls(run_id, step_num);"
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_egress_sent ON egress_ledger(sent_at);"
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_approvals_status ON approvals(status, created_at);"
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_approvals_run ON approvals(run_id, status);"
    )


async def _migrate_v2_coordinator_foundation(conn: aiosqlite.Connection) -> None:
    """Upgrade Milestone 1 DB to v2: runs.trigger, extended audit_events, coordinator tables."""
    # 1. Add runs.trigger column if missing on legacy Milestone 1 DB
    run_cols = await _table_columns(conn, "runs")
    if "trigger" not in run_cols:
        await conn.execute(
            "ALTER TABLE runs ADD COLUMN trigger TEXT NOT NULL DEFAULT 'user' "
            "CHECK (trigger IN ('user', 'coordinator'))"
        )

    # 2. Rebuild audit_events if legacy CHECK constraint lacks v2 coordinator event types
    audit_sql = await _table_sql(conn, "audit_events")
    if "SYNC_TRANSITION" not in audit_sql:
        await conn.execute("PRAGMA foreign_keys = OFF;")
        await conn.execute("ALTER TABLE audit_events RENAME TO audit_events_legacy_v1;")
        await conn.execute(
            """
            CREATE TABLE audit_events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL REFERENCES runs(id),
                session_id TEXT NOT NULL REFERENCES sessions(id),
                step_num INTEGER NOT NULL,
                event_type TEXT NOT NULL CHECK (event_type IN (
                    'RUN_STARTED', 'MODEL_CALL', 'VERIFIER_RESULT', 'ESCALATION',
                    'TOOL_CALL', 'TOOL_RESULT', 'QUARANTINE_EXTRACT', 'POLICY_DECISION',
                    'TAINT_CHANGE', 'COMPACTION', 'APPROVAL_REQUESTED',
                    'APPROVAL_DECIDED', 'RUN_FINISHED',
                    'SYNC_TRANSITION', 'PROPOSAL_CREATED', 'PROPOSAL_STALE',
                    'CLOUD_CONSENT_PREPARED', 'CLOUD_CONSENT_DECIDED',
                    'EGRESS_SCRUBBED', 'RETENTION_PURGE', 'QUOTE_OVERRUN'
                )),
                payload_json TEXT NOT NULL,
                prev_hash TEXT NOT NULL,
                event_hash TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )
        await conn.execute(
            """
            INSERT INTO audit_events (
                seq, run_id, session_id, step_num, event_type,
                payload_json, prev_hash, event_hash, created_at
            )
            SELECT
                seq, run_id, session_id, step_num, event_type,
                payload_json, prev_hash, event_hash, created_at
            FROM audit_events_legacy_v1
            ORDER BY seq ASC;
            """
        )
        await conn.execute("DROP TABLE audit_events_legacy_v1;")
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_audit_run_seq ON audit_events(run_id, seq);"
        )
        await conn.execute("PRAGMA foreign_keys = ON;")

    # 3. Ensure all v2 coordinator tables and indexes exist (idempotent)
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS coordinator_sources (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL CHECK (kind IN ('email', 'calendar')),
            display_name TEXT NOT NULL,
            publisher TEXT NOT NULL,
            server_version TEXT NOT NULL,
            launch_command_json TEXT NOT NULL,
            read_only_scopes_json TEXT NOT NULL,
            readable_data_summary TEXT NOT NULL,
            token_storage_info TEXT NOT NULL,
            allowed_tools_json TEXT NOT NULL,
            sync_mode TEXT NOT NULL CHECK (sync_mode IN ('cursor', 'snapshot')),
            reconcile_interval_seconds INTEGER NOT NULL CHECK (reconcile_interval_seconds >= 60),
            max_staleness_seconds INTEGER NOT NULL CHECK (max_staleness_seconds >= 60),
            max_page_bytes INTEGER NOT NULL CHECK (max_page_bytes > 0),
            max_snapshot_bytes INTEGER NOT NULL CHECK (max_snapshot_bytes > 0),
            status TEXT NOT NULL CHECK (status IN (
                'DISCONNECTED', 'CONNECTING', 'SYNCING', 'FRESH',
                'STALE', 'AUTH_ERROR', 'DISABLED_FOR_REVIEW'
            )),
            dirty INTEGER NOT NULL DEFAULT 0 CHECK (dirty IN (0, 1)),
            cursor TEXT,
            window_start_utc TEXT,
            window_end_utc TEXT,
            last_attempt_at TEXT,
            last_success_at TEXT,
            next_due_at TEXT,
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            last_error_category TEXT,
            disclosure_accepted_at TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """
    )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS availability_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            timezone TEXT NOT NULL,
            working_hours_json TEXT NOT NULL,
            default_duration_minutes INTEGER NOT NULL
                CHECK (default_duration_minutes BETWEEN 15 AND 480),
            allowed_durations_json TEXT NOT NULL,
            buffer_minutes INTEGER NOT NULL DEFAULT 0 CHECK (buffer_minutes BETWEEN 0 AND 120),
            treat_tentative_as_busy INTEGER NOT NULL DEFAULT 1
                CHECK (treat_tentative_as_busy IN (0, 1)),
            search_horizon_days INTEGER NOT NULL DEFAULT 14
                CHECK (search_horizon_days BETWEEN 1 AND 60),
            configured INTEGER NOT NULL DEFAULT 0 CHECK (configured IN (0, 1)),
            updated_at TEXT NOT NULL
        );
        """
    )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS coordinator_events (
            id TEXT PRIMARY KEY,
            source_id TEXT NOT NULL REFERENCES coordinator_sources(id) ON DELETE CASCADE,
            calendar_id TEXT NOT NULL,
            event_id TEXT NOT NULL,
            recurring_series_id TEXT,
            original_start_utc TEXT,
            version_etag TEXT NOT NULL,
            canonical_hash TEXT NOT NULL,
            start_utc TEXT NOT NULL,
            end_utc TEXT NOT NULL,
            is_all_day INTEGER NOT NULL CHECK (is_all_day IN (0, 1)),
            event_timezone TEXT,
            event_status TEXT NOT NULL CHECK (event_status IN (
                'confirmed', 'tentative', 'cancelled', 'unknown'
            )),
            response_status TEXT NOT NULL CHECK (response_status IN (
                'accepted', 'declined', 'tentative', 'needs_action', 'unknown'
            )),
            busy_status TEXT NOT NULL CHECK (busy_status IN ('busy', 'free', 'missing')),
            is_incomplete INTEGER NOT NULL DEFAULT 0 CHECK (is_incomplete IN (0, 1)),
            incomplete_reason TEXT,
            title TEXT NOT NULL DEFAULT '',
            organizer TEXT NOT NULL DEFAULT '',
            last_modified_at TEXT,
            synced_at TEXT NOT NULL,
            UNIQUE (source_id, calendar_id, event_id)
        );
        """
    )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS coordinator_work_items (
            id TEXT PRIMARY KEY,
            source_id TEXT NOT NULL REFERENCES coordinator_sources(id) ON DELETE CASCADE,
            item_id TEXT NOT NULL,
            item_version TEXT NOT NULL,
            item_kind TEXT NOT NULL CHECK (item_kind IN ('email', 'calendar')),
            status TEXT NOT NULL CHECK (status IN ('PENDING', 'PROCESSING', 'DONE', 'INCOMPLETE')),
            transient_body TEXT,
            run_id TEXT REFERENCES runs(id),
            proposal_id TEXT,
            error_category TEXT,
            attempt_count INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE (source_id, item_id, item_version)
        );
        """
    )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS coordinator_proposals (
            id TEXT PRIMARY KEY,
            work_item_id TEXT NOT NULL UNIQUE
                REFERENCES coordinator_work_items(id) ON DELETE CASCADE,
            run_id TEXT NOT NULL REFERENCES runs(id),
            source_id TEXT NOT NULL,
            source_item_id TEXT NOT NULL,
            source_item_version TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN (
                'ACTIVE', 'STALE', 'INCOMPLETE', 'NEEDS_CLOUD_CONSENT'
            )),
            stale_reason TEXT,
            suggested_start_utc TEXT,
            suggested_end_utc TEXT,
            why_it_fits TEXT NOT NULL DEFAULT '',
            source_context_json TEXT NOT NULL DEFAULT '[]',
            alternatives_json TEXT NOT NULL DEFAULT '[]',
            calendar_snapshot_hash TEXT NOT NULL,
            availability_updated_at TEXT NOT NULL,
            model_disclosure_json TEXT NOT NULL DEFAULT '{}',
            expires_at TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """
    )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS task_outcomes (
            id TEXT PRIMARY KEY,
            run_id TEXT REFERENCES runs(id),
            proposal_id TEXT REFERENCES coordinator_proposals(id),
            fixture_id TEXT,
            scenario_class TEXT NOT NULL CHECK (scenario_class IN (
                'clear', 'ambiguous', 'conflict', 'injection', 'incomplete'
            )),
            route_mode TEXT NOT NULL CHECK (route_mode IN (
                'system1_only', 'system2_only', 'routed_local', 'approved_cloud'
            )),
            tier_used TEXT NOT NULL,
            expected_outcome TEXT NOT NULL,
            actual_outcome TEXT NOT NULL,
            task_correct INTEGER NOT NULL CHECK (task_correct IN (0, 1)),
            escalation_class TEXT NOT NULL CHECK (escalation_class IN (
                'correct_stay', 'correct_escalate', 'missed_escalation', 'unnecessary_escalation'
            )),
            latency_ms INTEGER NOT NULL,
            peak_memory_mb INTEGER,
            cost_microusd INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        """
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_coord_events_window "
        "ON coordinator_events(source_id, start_utc, end_utc);"
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_work_due "
        "ON coordinator_work_items(status, created_at);"
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_work_item_latest "
        "ON coordinator_work_items(source_id, item_id, created_at DESC);"
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_proposals_status_updated "
        "ON coordinator_proposals(status, updated_at DESC);"
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_task_outcomes_mode_class "
        "ON task_outcomes(route_mode, scenario_class, created_at DESC);"
    )


async def _migrate_v3_cloud_consent_and_retention_scrub(conn: aiosqlite.Connection) -> None:
    """Upgrade to v3: cloud_consents, single spend ledger columns, and D13 legacy scrub."""
    now = _utc_now_iso()
    egress_cols = await _table_columns(conn, "egress_ledger")

    if "payload_sha256" not in egress_cols:
        await conn.execute("PRAGMA foreign_keys = OFF;")
        await conn.execute("ALTER TABLE egress_ledger RENAME TO egress_ledger_legacy_v2;")
        await conn.execute(
            """
            CREATE TABLE egress_ledger (
                id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL REFERENCES runs(id),
                session_id TEXT NOT NULL REFERENCES sessions(id),
                destination_host TEXT NOT NULL,
                provider TEXT NOT NULL,
                model_id TEXT NOT NULL,
                request_payload_json TEXT,
                payload_sha256 TEXT NOT NULL DEFAULT '',
                request_bytes INTEGER NOT NULL,
                consent_id TEXT,
                dispatch_state TEXT NOT NULL DEFAULT 'COMPLETED' CHECK (dispatch_state IN (
                    'PREPARED', 'DISPATCHING', 'COMPLETED', 'FAILED',
                    'UNKNOWN', 'DENIED', 'EXPIRED'
                )),
                charge_certainty TEXT NOT NULL DEFAULT 'SETTLED' CHECK (charge_certainty IN (
                    'NONE', 'SETTLED', 'UNCERTAIN'
                )),
                reserved_microusd INTEGER NOT NULL DEFAULT 0,
                max_output_tokens INTEGER NOT NULL DEFAULT 0,
                price_version TEXT,
                http_status INTEGER,
                cost_microusd INTEGER NOT NULL DEFAULT 0,
                sent_at TEXT NOT NULL,
                completed_at TEXT,
                scrubbed_at TEXT
            );
            """
        )

        # D13 & C5: classify legacy rows (status 0 or NULL completed_at -> UNKNOWN) & scrub body
        cur = await conn.execute("SELECT * FROM egress_ledger_legacy_v2")
        legacy_rows = await cur.fetchall()
        for row in legacy_rows:
            raw_body = str(row["request_payload_json"] or "")
            digest = hashlib.sha256(raw_body.encode("utf-8")).hexdigest()
            http_status = int(row["http_status"]) if row["http_status"] is not None else None
            completed_at = str(row["completed_at"]) if row["completed_at"] is not None else None
            cost = int(row["cost_microusd"] or 0)
            if completed_at is None or http_status is None or http_status == 0:
                d_state = "UNKNOWN"
                c_cert = "UNCERTAIN"
                reserved = cost
                http_status = None
            elif 200 <= http_status < 300:
                d_state = "COMPLETED"
                c_cert = "SETTLED"
                reserved = cost
            else:
                d_state = "FAILED"
                c_cert = "NONE"
                reserved = 0
            await conn.execute(
                """
                INSERT INTO egress_ledger (
                    id, run_id, session_id, destination_host, provider, model_id,
                    request_payload_json, payload_sha256, request_bytes, consent_id,
                    dispatch_state, charge_certainty, reserved_microusd, max_output_tokens,
                    price_version, http_status, cost_microusd, sent_at, completed_at, scrubbed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?, NULL, ?, ?, ?, 0, NULL, ?, ?, ?, ?, ?)
                """,
                (
                    str(row["id"]),
                    str(row["run_id"]),
                    str(row["session_id"]),
                    str(row["destination_host"]),
                    str(row["provider"]),
                    str(row["model_id"]),
                    digest,
                    int(row["request_bytes"]),
                    d_state,
                    c_cert,
                    reserved,
                    http_status,
                    cost,
                    str(row["sent_at"]),
                    completed_at,
                    now,
                ),
            )
        await conn.execute("DROP TABLE egress_ledger_legacy_v2;")
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_egress_sent ON egress_ledger(sent_at);"
        )
        await conn.execute("PRAGMA foreign_keys = ON;")

    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS cloud_consents (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL REFERENCES sessions(id),
            run_id TEXT NOT NULL REFERENCES runs(id),
            proposal_id TEXT REFERENCES coordinator_proposals(id),
            provider TEXT NOT NULL,
            model_id TEXT NOT NULL,
            destination_host TEXT NOT NULL,
            prepared_body_json TEXT,
            payload_sha256 TEXT NOT NULL,
            request_bytes INTEGER NOT NULL,
            max_input_tokens INTEGER NOT NULL CHECK (max_input_tokens > 0),
            max_output_tokens INTEGER NOT NULL CHECK (max_output_tokens > 0),
            price_version TEXT NOT NULL,
            quoted_max_microusd INTEGER NOT NULL CHECK (quoted_max_microusd >= 0),
            status TEXT NOT NULL CHECK (status IN (
                'PREPARED', 'DISPATCHING', 'COMPLETED', 'FAILED',
                'UNKNOWN', 'DENIED', 'EXPIRED'
            )),
            egress_id TEXT REFERENCES egress_ledger(id),
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            decided_at TEXT,
            scrubbed_at TEXT
        );
        """
    )
    await conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_cloud_consents_status "
        "ON cloud_consents(status, expires_at);"
    )
    await conn.execute(
        """
        CREATE TABLE IF NOT EXISTS disabled_quote_paths (
            model_key TEXT PRIMARY KEY,
            reason TEXT NOT NULL,
            disabled_at TEXT NOT NULL
        );
        """
    )


async def _migrate_v4_work_item_retry(conn: aiosqlite.Connection) -> None:
    """Upgrade to v4: durable retry time for work items that failed temporarily."""
    if "next_attempt_at" not in await _table_columns(conn, "coordinator_work_items"):
        await conn.execute("ALTER TABLE coordinator_work_items ADD COLUMN next_attempt_at TEXT")


async def _migrate_v5_email_received_time(conn: aiosqlite.Connection) -> None:
    """Upgrade to v5: when an email arrived, so relative dates keep their meaning."""
    if "source_received_at" not in await _table_columns(conn, "coordinator_work_items"):
        await conn.execute("ALTER TABLE coordinator_work_items ADD COLUMN source_received_at TEXT")


DEFAULT_MIGRATIONS: tuple[MigrationStep, ...] = (
    MigrationStep(version=1, name="baseline_milestone1", apply=_migrate_v1_baseline),
    MigrationStep(
        version=2,
        name="coordinator_foundation",
        apply=_migrate_v2_coordinator_foundation,
    ),
    MigrationStep(
        version=3,
        name="cloud_consent_and_retention_scrub",
        apply=_migrate_v3_cloud_consent_and_retention_scrub,
    ),
    MigrationStep(version=4, name="work_item_retry", apply=_migrate_v4_work_item_retry),
    MigrationStep(version=5, name="email_received_time", apply=_migrate_v5_email_received_time),
)


async def get_applied_versions(db: Database) -> list[int]:
    """Return sorted applied migration versions."""
    cur = await db.conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
    )
    if await cur.fetchone() is None:
        return []
    cur = await db.conn.execute("SELECT version FROM schema_migrations ORDER BY version ASC")
    rows = await cur.fetchall()
    return [int(r["version"]) for r in rows]


async def run_migrations(
    db: Database,
    *,
    migrations: tuple[MigrationStep, ...] = DEFAULT_MIGRATIONS,
) -> list[int]:
    """Apply pending schema migrations atomically; fail closed with MigrationError on failure."""
    async with db.transaction() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                applied_at TEXT NOT NULL
            );
            """
        )

    applied = set(await get_applied_versions(db))
    newly_applied: list[int] = []

    for step in sorted(migrations, key=lambda m: m.version):
        if step.version in applied:
            continue
        try:
            async with db.transaction() as conn:
                await step.apply(conn)
                await conn.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                    (step.version, step.name, _utc_now_iso()),
                )
        except Exception as exc:
            raise MigrationError(
                f"Schema migration v{step.version} ({step.name}) failed: {exc}"
            ) from exc
        newly_applied.append(step.version)
        applied.add(step.version)

    return newly_applied

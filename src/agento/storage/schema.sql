-- AgentO Append-Only Flight Recorder & Durable State Schema (SQLite WAL)

CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    taint_level TEXT NOT NULL CHECK (taint_level IN ('CLOUD_OK', 'LOCAL_ONLY')),
    default_budget_microusd INTEGER NOT NULL DEFAULT 50000,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    user_prompt TEXT NOT NULL,
    trigger TEXT NOT NULL DEFAULT 'user' CHECK (trigger IN ('user', 'coordinator')),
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

CREATE TABLE IF NOT EXISTS audit_events (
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

CREATE TABLE IF NOT EXISTS egress_ledger (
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
        'PREPARED', 'DISPATCHING', 'COMPLETED', 'FAILED', 'UNKNOWN', 'DENIED', 'EXPIRED'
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
        'PREPARED', 'DISPATCHING', 'COMPLETED', 'FAILED', 'UNKNOWN', 'DENIED', 'EXPIRED'
    )),
    egress_id TEXT REFERENCES egress_ledger(id),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    decided_at TEXT,
    scrubbed_at TEXT
);

CREATE TABLE IF NOT EXISTS disabled_quote_paths (
    model_key TEXT PRIMARY KEY,
    reason TEXT NOT NULL,
    disabled_at TEXT NOT NULL
);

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

-- ── Coordinator v2 Tables ──────────────────────────────────────────────────────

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

CREATE TABLE IF NOT EXISTS availability_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    timezone TEXT NOT NULL,
    working_hours_json TEXT NOT NULL,
    default_duration_minutes INTEGER NOT NULL CHECK (default_duration_minutes BETWEEN 15 AND 480),
    allowed_durations_json TEXT NOT NULL,
    buffer_minutes INTEGER NOT NULL DEFAULT 0 CHECK (buffer_minutes BETWEEN 0 AND 120),
    treat_tentative_as_busy INTEGER NOT NULL DEFAULT 1 CHECK (treat_tentative_as_busy IN (0, 1)),
    search_horizon_days INTEGER NOT NULL DEFAULT 14 CHECK (search_horizon_days BETWEEN 1 AND 60),
    configured INTEGER NOT NULL DEFAULT 0 CHECK (configured IN (0, 1)),
    updated_at TEXT NOT NULL
);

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
    next_attempt_at TEXT,
    source_received_at TEXT,
    UNIQUE (source_id, item_id, item_version)
);

CREATE TABLE IF NOT EXISTS coordinator_proposals (
    id TEXT PRIMARY KEY,
    work_item_id TEXT NOT NULL UNIQUE REFERENCES coordinator_work_items(id) ON DELETE CASCADE,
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

-- ── Indexes ────────────────────────────────────────────────────────────────────

CREATE INDEX IF NOT EXISTS idx_runs_session ON runs(session_id, created_at);
CREATE INDEX IF NOT EXISTS idx_audit_run_seq ON audit_events(run_id, seq);
CREATE INDEX IF NOT EXISTS idx_model_calls_created ON model_calls(created_at);
CREATE INDEX IF NOT EXISTS idx_model_calls_run ON model_calls(run_id, step_num);
CREATE INDEX IF NOT EXISTS idx_egress_sent ON egress_ledger(sent_at);
CREATE INDEX IF NOT EXISTS idx_cloud_consents_status ON cloud_consents(status, expires_at);
CREATE INDEX IF NOT EXISTS idx_approvals_status ON approvals(status, created_at);
CREATE INDEX IF NOT EXISTS idx_approvals_run ON approvals(run_id, status);
CREATE INDEX IF NOT EXISTS idx_coord_events_window
    ON coordinator_events(source_id, start_utc, end_utc);
CREATE INDEX IF NOT EXISTS idx_work_due
    ON coordinator_work_items(status, created_at);
CREATE INDEX IF NOT EXISTS idx_work_item_latest
    ON coordinator_work_items(source_id, item_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_proposals_status_updated
    ON coordinator_proposals(status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_task_outcomes_mode_class
    ON task_outcomes(route_mode, scenario_class, created_at DESC);

-- AgentO Append-Only Flight Recorder & Durable State Schema (SQLite WAL)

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
        'APPROVAL_DECIDED', 'RUN_FINISHED'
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
    request_payload_json TEXT NOT NULL,
    request_bytes INTEGER NOT NULL,
    http_status INTEGER,
    cost_microusd INTEGER NOT NULL DEFAULT 0,
    sent_at TEXT NOT NULL,
    completed_at TEXT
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

CREATE INDEX IF NOT EXISTS idx_runs_session ON runs(session_id, created_at);
CREATE INDEX IF NOT EXISTS idx_audit_run_seq ON audit_events(run_id, seq);
CREATE INDEX IF NOT EXISTS idx_model_calls_created ON model_calls(created_at);
CREATE INDEX IF NOT EXISTS idx_model_calls_run ON model_calls(run_id, step_num);
CREATE INDEX IF NOT EXISTS idx_egress_sent ON egress_ledger(sent_at);
CREATE INDEX IF NOT EXISTS idx_approvals_status ON approvals(status, created_at);
CREATE INDEX IF NOT EXISTS idx_approvals_run ON approvals(run_id, status);

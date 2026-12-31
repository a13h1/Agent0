# Data Model: Local-First Event-Driven Meeting Coordinator

**Feature**: `001-meeting-coordinator` | **Date**: 2026-12-30 | **Spec**: [spec.md](spec.md)

All entities persist in AgentO's existing SQLite database (`~/.agento/agento.db`, WAL mode, `foreign_keys = ON`, `secure_delete = ON`) via versioned transactional migrations (`schema_migrations`). Domain types are strict Pydantic v2 models in `src/agento/domain/models.py`.

---

## 1. Schema Evolution & Migration Strategy

### Migration Tracking Table (`v1` baseline → `v2` coordinator foundation → `v3` cloud consent & retention)

- **`schema_migrations`**:
  - `version INTEGER PRIMARY KEY`
  - `name TEXT NOT NULL`
  - `applied_at TEXT NOT NULL` (ISO-8601 UTC)

### Existing Table Amendments

1. **`runs`** (Migration `v2` — E5):
   - Add `trigger TEXT NOT NULL DEFAULT 'user' CHECK (trigger IN ('user', 'coordinator'))`.
   - Coordinator runs reuse `sessions` (one dedicated `LOCAL_ONLY` session) and `runs` with content-free labels as `user_prompt` (e.g., `"coordinator:batch:<work_item_id>"`).

2. **`egress_ledger`** (Migration `v3` — C3, C5, D11, D13, E8, RET1):
   - Existing columns preserved: `id`, `run_id`, `session_id`, `destination_host`, `provider`, `model_id`, `request_bytes`, `http_status`, `cost_microusd`, `sent_at`, `completed_at`.
   - Nullable transition for `request_payload_json TEXT` (NULL once scrubbed; never populated in API responses after scrubbing).
   - Add columns:
     - `consent_id TEXT REFERENCES cloud_consents(id)` (NULL for ordinary `CLOUD_OK` calls; non-NULL for one-time `LOCAL_ONLY` cloud pass)
     - `payload_sha256 TEXT NOT NULL` (SHA-256 of canonical prepared request JSON)
     - `dispatch_state TEXT NOT NULL DEFAULT 'COMPLETED' CHECK (dispatch_state IN ('PREPARED', 'DISPATCHING', 'COMPLETED', 'FAILED', 'UNKNOWN', 'DENIED', 'EXPIRED'))`
     - `charge_certainty TEXT NOT NULL DEFAULT 'SETTLED' CHECK (charge_certainty IN ('NONE', 'SETTLED', 'UNCERTAIN'))`
     - `reserved_microusd INTEGER NOT NULL DEFAULT 0` (quoted maximum charge reserved before dispatch)
     - `max_output_tokens INTEGER NOT NULL DEFAULT 0`
     - `price_version TEXT` (catalog/override identifier)
     - `scrubbed_at TEXT` (ISO-8601 UTC timestamp when `request_payload_json` was replaced by NULL + digest)
   - **Legacy Backfill inside Migration `v3` (D13 / C5)**:
     - Compute `payload_sha256` from existing `request_payload_json`.
     - Rows with `http_status = 0` or `completed_at IS NULL` → set `dispatch_state = 'UNKNOWN'`, `charge_certainty = 'UNCERTAIN'`, `reserved_microusd = cost_microusd`.
     - Rows with `http_status >= 200 AND http_status < 300` → set `dispatch_state = 'COMPLETED'`, `charge_certainty = 'SETTLED'`.
     - Rows with other non-zero `http_status` → set `dispatch_state = 'FAILED'`, `charge_certainty = 'NONE'`.
     - Scrub `request_payload_json = NULL` and set `scrubbed_at = now_utc` atomically in the migration transaction.
   - **Budget Calculation Rule (E8)**:
     - Authoritative spend for a run or UTC day = `SUM(CASE WHEN dispatch_state = 'COMPLETED' THEN cost_microusd WHEN dispatch_state IN ('DISPATCHING', 'UNKNOWN') THEN reserved_microusd WHEN dispatch_state = 'FAILED' AND charge_certainty = 'SETTLED' THEN cost_microusd WHEN dispatch_state = 'FAILED' AND charge_certainty = 'UNCERTAIN' THEN reserved_microusd ELSE 0 END)`.

3. **`audit_events`** (Migration `v2` / `v3`):
   - Extend `event_type` check constraint (or table rebuild in SQLite migration) to include coordinator & consent events:
     - `SYNC_TRANSITION`, `PROPOSAL_CREATED`, `PROPOSAL_STALE`, `CLOUD_CONSENT_PREPARED`, `CLOUD_CONSENT_DECIDED`, `EGRESS_SCRUBBED`, `RETENTION_PURGE`.
   - **Invariant (C7 / E4)**: Coordinator audit payloads MUST contain only opaque IDs, counts, hashes, durations, error categories, and statuses—never email text, event titles, credentials, or raw model outputs.

---

## 2. New Domain Entities & Tables

### 2.1 Connected Source (`coordinator_sources`)

Represents a configured read-only local MCP email or calendar source.

| Field | Type / Constraints | Notes |
|---|---|---|
| `id` | `TEXT PRIMARY KEY` | Opaque stable ID (`src_<hex>`) |
| `kind` | `TEXT NOT NULL CHECK (kind IN ('email', 'calendar'))` | Source domain |
| `display_name` | `TEXT NOT NULL` | User-facing label |
| `publisher` | `TEXT NOT NULL` | Disclosed before connect (SEC1) |
| `server_version` | `TEXT NOT NULL` | Exact pinned version |
| `launch_command_json` | `TEXT NOT NULL` | Exact pinned argv JSON array (no floating latest) |
| `read_only_scopes_json` | `TEXT NOT NULL` | Provider read-only OAuth/scope strings |
| `readable_data_summary` | `TEXT NOT NULL` | Disclosed data scope |
| `token_storage_info` | `TEXT NOT NULL` | Keychain reference or disclosed server-owned token path |
| `allowed_tools_json` | `TEXT NOT NULL` | Map of `tool_name -> pinned_input_schema_sha256` |
| `sync_mode` | `TEXT NOT NULL CHECK (sync_mode IN ('cursor', 'snapshot'))` | Cursor delta or complete-window snapshot (E2) |
| `reconcile_interval_seconds` | `INTEGER NOT NULL CHECK (reconcile_interval_seconds >= 60)` | Configured from U2 quota contract |
| `max_staleness_seconds` | `INTEGER NOT NULL CHECK (max_staleness_seconds >= 60)` | Max age before proposals block |
| `max_page_bytes` | `INTEGER NOT NULL CHECK (max_page_bytes > 0)` | Provider-derived per-page cap |
| `max_snapshot_bytes` | `INTEGER NOT NULL CHECK (max_snapshot_bytes > 0)` | Provider-derived aggregate snapshot cap |
| `status` | `TEXT NOT NULL` | State machine below |
| `dirty` | `INTEGER NOT NULL DEFAULT 0 CHECK (dirty IN (0, 1))` | Latches mid-sync hints (HINT1) |
| `cursor` | `TEXT` | Durable provider cursor (nullable in snapshot mode) |
| `window_start_utc` | `TEXT` | Start of covered search window |
| `window_end_utc` | `TEXT` | End of covered search window |
| `last_attempt_at` | `TEXT` | ISO-8601 UTC |
| `last_success_at` | `TEXT` | ISO-8601 UTC |
| `next_due_at` | `TEXT` | Wall-clock ISO-8601 UTC for next reconciliation |
| `consecutive_failures` | `INTEGER NOT NULL DEFAULT 0` | For bounded exponential backoff |
| `last_error_category` | `TEXT` | Opaque error class (never raw provider text) |
| `disclosure_accepted_at` | `TEXT NOT NULL` | Timestamp user accepted SEC1 trust disclosure |
| `created_at` / `updated_at` | `TEXT NOT NULL` | ISO-8601 UTC |

**Source State Machine**:
```text
DISCONNECTED -> CONNECTING -> SYNCING -> FRESH
                                 |-- mid-sync hint --> dirty=1 (proposals blocked)
                                 |                     -> upon sync finish: 1 coalesced FOLLOW_UP -> SYNCING
                                 |-- transient/429/partial/oversized --> STALE (bounded backoff)
                                 |-- auth failure --> AUTH_ERROR (retries halted until reconnect)
                                 |-- missing/changed tool schema --> DISABLED_FOR_REVIEW (halted until review)
```

---

### 2.2 Availability Profile (`availability_settings`)

Singleton personal schedule configuration (U4 / D23 / T11).

| Field | Type / Constraints | Notes |
|---|---|---|
| `id` | `INTEGER PRIMARY KEY CHECK (id = 1)` | Single-user local profile |
| `timezone` | `TEXT NOT NULL` | Valid IANA timezone (validated via `zoneinfo.ZoneInfo`; seeded from host Mac) |
| `working_hours_json` | `TEXT NOT NULL` | Map of weekday (`mon`..`sun`) → `{enabled: bool, start: "HH:MM", end: "HH:MM"}` (`start < end`) |
| `default_duration_minutes` | `INTEGER NOT NULL CHECK (default_duration_minutes BETWEEN 15 AND 480)` | Preferred meeting length |
| `allowed_durations_json` | `TEXT NOT NULL` | Sorted list of valid integer minutes |
| `buffer_minutes` | `INTEGER NOT NULL DEFAULT 0 CHECK (buffer_minutes BETWEEN 0 AND 120)` | Optional buffer around busy events |
| `treat_tentative_as_busy` | `INTEGER NOT NULL DEFAULT 1 CHECK (treat_tentative_as_busy IN (0, 1))` | Default true, labeled soft conflict (C4) |
| `search_horizon_days` | `INTEGER NOT NULL DEFAULT 14 CHECK (search_horizon_days BETWEEN 1 AND 60)` | Bounded lookahead window |
| `configured` | `INTEGER NOT NULL DEFAULT 0 CHECK (configured IN (0, 1))` | Must be `1` before proposals can be generated |
| `updated_at` | `TEXT NOT NULL` | ISO-8601 UTC |

---

### 2.3 Normalized Calendar Event (`coordinator_events`)

Canonical provider-neutral calendar entry (C4).

| Field | Type / Constraints | Notes |
|---|---|---|
| `id` | `TEXT PRIMARY KEY` | Deterministic key `hash(source_id, calendar_id, event_id)` |
| `source_id` | `TEXT NOT NULL REFERENCES coordinator_sources(id) ON DELETE CASCADE` | Owning MCP source |
| `calendar_id` | `TEXT NOT NULL` | Provider calendar ID |
| `event_id` | `TEXT NOT NULL` | Provider event ID |
| `recurring_series_id` | `TEXT` | Nullable; links expanded recurring instances |
| `original_start_utc` | `TEXT` | Nullable; original start for moved/cancelled recurrence instance |
| `version_etag` | `TEXT NOT NULL` | Provider version/etag or canonical C4 hash |
| `canonical_hash` | `TEXT NOT NULL` | SHA-256 of canonical availability fields for diffing |
| `start_utc` | `TEXT NOT NULL` | ISO-8601 UTC instant |
| `end_utc` | `TEXT NOT NULL` | ISO-8601 UTC instant (`end_utc > start_utc` unless invalid/incomplete) |
| `is_all_day` | `INTEGER NOT NULL CHECK (is_all_day IN (0, 1))` | Local midnight-to-midnight in `event_timezone` |
| `event_timezone` | `TEXT` | Valid IANA zone; NULL on timed event marks event `is_incomplete = 1` |
| `event_status` | `TEXT NOT NULL CHECK (event_status IN ('confirmed', 'tentative', 'cancelled', 'unknown'))` | C4 status |
| `response_status` | `TEXT NOT NULL CHECK (response_status IN ('accepted', 'declined', 'tentative', 'needs_action', 'unknown'))` | User attendee status |
| `busy_status` | `TEXT NOT NULL CHECK (busy_status IN ('busy', 'free', 'missing'))` | Missing treated as busy (C4) |
| `is_incomplete` | `INTEGER NOT NULL DEFAULT 0 CHECK (is_incomplete IN (0, 1))` | Blocks overlapping proposals if 1 |
| `incomplete_reason` | `TEXT` | E.g., `missing_timezone`, `invalid_interval`, `unknown_status`, `unexpanded_recurrence` |
| `title` | `TEXT NOT NULL DEFAULT ''` | Explanation-only; excluded from availability math; purged when leaving window |
| `organizer` | `TEXT NOT NULL DEFAULT ''` | Explanation-only; purged when leaving window |
| `last_modified_at` | `TEXT` | Provider last-modified timestamp |
| `synced_at` | `TEXT NOT NULL` | ISO-8601 UTC |

**Unique & Query Indexes**:
- `UNIQUE (source_id, calendar_id, event_id)`
- `INDEX idx_coord_events_window ON coordinator_events (source_id, start_utc, end_utc)` (bounds window lookup & expiry purge)

---

### 2.4 Coordination Work Item (`coordinator_work_items`)

Durable work queue item representing a changed email or calendar delta (C1, E4).

| Field | Type / Constraints | Notes |
|---|---|---|
| `id` | `TEXT PRIMARY KEY` | `wrk_<hex>` |
| `source_id` | `TEXT NOT NULL REFERENCES coordinator_sources(id) ON DELETE CASCADE` | Originating source |
| `item_id` | `TEXT NOT NULL` | Stable provider message/event ID |
| `item_version` | `TEXT NOT NULL` | Provider version/etag or metadata hash |
| `item_kind` | `TEXT NOT NULL CHECK (item_kind IN ('email', 'calendar'))` | Input type |
| `status` | `TEXT NOT NULL CHECK (status IN ('PENDING', 'PROCESSING', 'DONE', 'INCOMPLETE'))` | Lifecycle |
| `transient_body` | `TEXT` | Ephemeral email body; MUST be set to `NULL` upon `DONE` or `INCOMPLETE` (E4) |
| `run_id` | `TEXT REFERENCES runs(id)` | At most one linked run (reused on replay) |
| `proposal_id` | `TEXT REFERENCES coordinator_proposals(id)` | At most one linked proposal |
| `error_category` | `TEXT` | Explicit reason when `INCOMPLETE` or waiting for a retry |
| `attempt_count` | `INTEGER NOT NULL DEFAULT 0` | Bounded retry counter; reset when an item is queued for recompute |
| `next_attempt_at` | `TEXT` | Earliest retry time after a temporary failure (v4 migration) |
| `source_received_at` | `TEXT` | When the email arrived; anchors relative dates such as "tomorrow" (v5 migration) |
| `created_at` / `updated_at` | `TEXT NOT NULL` | ISO-8601 UTC |

**Unique & Query Indexes**:
- `UNIQUE (source_id, item_id, item_version)` (guarantees idempotent replay)
- `INDEX idx_work_due ON coordinator_work_items (status, created_at)` (serves sequential worker pickup)
- `INDEX idx_work_item_latest ON coordinator_work_items (source_id, item_id, created_at DESC)` (enforces commit-time version freshness check)

**Work Item State Machine**:
```text
PENDING -> PROCESSING -> DONE | INCOMPLETE (transient_body = NULL)
               \-> crash/restart -> PENDING (body re-fetched from MCP on retry)
               \-> temporary failure -> PENDING until next_attempt_at (10 fetch / 3 processing attempts, then INCOMPLETE)
DONE | INCOMPLETE -> PENDING (suggested slot no longer fits, or the availability gate was unblocked; same run and proposal)
```

---

### 2.5 Meeting Proposal (`coordinator_proposals`)

Source-linked scheduling suggestion displayed in Run & Live Trace (D7, D27, C4).

| Field | Type / Constraints | Notes |
|---|---|---|
| `id` | `TEXT PRIMARY KEY` | `prop_<hex>` |
| `work_item_id` | `TEXT NOT NULL UNIQUE REFERENCES coordinator_work_items(id)` | 1:1 with work item |
| `run_id` | `TEXT NOT NULL REFERENCES runs(id)` | Linked coordinator run |
| `source_id` | `TEXT NOT NULL` | Triggering source |
| `source_item_id` | `TEXT NOT NULL` | Triggering email/event ID |
| `source_item_version` | `TEXT NOT NULL` | Version used; rejected on commit/read if newer version exists |
| `status` | `TEXT NOT NULL CHECK (status IN ('ACTIVE', 'STALE', 'INCOMPLETE', 'NEEDS_CLOUD_CONSENT'))` | Freshness/readiness state |
| `stale_reason` | `TEXT` | E.g., `calendar_changed`, `superseded_version`, `source_stale`, `rules_updated`, `suggested_time_passed` |
| `suggested_start_utc` | `TEXT` | Nullable when `INCOMPLETE` or `NEEDS_CLOUD_CONSENT` |
| `suggested_end_utc` | `TEXT` | Nullable |
| `why_it_fits` | `TEXT NOT NULL DEFAULT ''` | Deterministic + local conflict/fit explanation |
| `source_context_json` | `TEXT NOT NULL DEFAULT '[]'` | Compact verifiable source refs (event IDs, titles, timestamps) |
| `alternatives_json` | `TEXT NOT NULL DEFAULT '[]'` | Alternative valid slots with fit notes |
| `calendar_snapshot_hash` | `TEXT NOT NULL` | Hash of calendar state at proposal time (for display-time freshness recheck) |
| `availability_updated_at` | `TEXT NOT NULL` | Availability profile timestamp at proposal time |
| `expires_at` | `TEXT NOT NULL` | Matches search-window expiry for E4 retention purge; never extended by a recompute |
| `created_at` / `updated_at` | `TEXT NOT NULL` | ISO-8601 UTC |

**Query Index**:
- `INDEX idx_proposals_status_updated ON coordinator_proposals (status, updated_at DESC)`

---

### 2.6 Cloud Release Consent (`cloud_consents`)

One-use, 15-minute, session-bound cloud authorization bound to one immutable prepared request (D8, D14, C3, C5, E8).

| Field | Type / Constraints | Notes |
|---|---|---|
| `id` | `TEXT PRIMARY KEY` | `ccon_<hex>` |
| `session_id` | `TEXT NOT NULL REFERENCES sessions(id)` | Session-bound (session remains `LOCAL_ONLY`) |
| `run_id` | `TEXT NOT NULL REFERENCES runs(id)` | Linked run |
| `proposal_id` | `TEXT REFERENCES coordinator_proposals(id)` | Linked coordinator proposal |
| `provider` | `TEXT NOT NULL` | Target cloud provider (e.g., `gemini`) |
| `model_id` | `TEXT NOT NULL` | Exact target model ID |
| `destination_host` | `TEXT NOT NULL` | Exact target host |
| `prepared_body_json` | `TEXT` | Exact serialized request JSON; NULL once scrubbed after dispatch/expiry/denial |
| `payload_sha256` | `TEXT NOT NULL` | SHA-256 of canonical `prepared_body_json` |
| `request_bytes` | `INTEGER NOT NULL` | UTF-8 byte size |
| `max_input_tokens` | `INTEGER NOT NULL CHECK (max_input_tokens > 0)` | Locally calculated upper bound |
| `max_output_tokens` | `INTEGER NOT NULL CHECK (max_output_tokens > 0)` | Explicit cap embedded in `prepared_body_json` |
| `price_version` | `TEXT NOT NULL` | Verified catalog/override version + source |
| `quoted_max_microusd` | `INTEGER NOT NULL CHECK (quoted_max_microusd >= 0)` | Rounded-up worst-case direct cost |
| `status` | `TEXT NOT NULL CHECK (status IN ('PREPARED', 'DISPATCHING', 'COMPLETED', 'FAILED', 'UNKNOWN', 'DENIED', 'EXPIRED'))` | Authoritative dispatch state |
| `egress_id` | `TEXT REFERENCES egress_ledger(id)` | Linked egress record once dispatched |
| `created_at` | `TEXT NOT NULL` | Preview creation time (ISO-8601 UTC) |
| `expires_at` | `TEXT NOT NULL` | Exactly `created_at + 15 minutes` (D14) |
| `decided_at` | `TEXT` | Approval/denial timestamp |
| `scrubbed_at` | `TEXT` | When `prepared_body_json` was replaced with NULL |

**Query Index**:
- `INDEX idx_cloud_consents_status ON cloud_consents (status, expires_at)`

**Cloud Consent / Dispatch State Machine (C5)**:
```text
PREPARED --(approve within 15m, exact match, budget OK, atomic tx)--> DISPATCHING
PREPARED --(deny)--> DENIED --(scrub prepared_body_json)
PREPARED --(now > expires_at or restart)--> EXPIRED --(scrub prepared_body_json)
DISPATCHING --(provider 2xx + valid response)--> COMPLETED (settle actual cost, scrub body)
DISPATCHING --(definite pre-send error or non-billed provider error)--> FAILED (release or settle per certainty, scrub body)
DISPATCHING --(timeout, disconnect, unusable 2xx response, or crash/restart)--> UNKNOWN (retain full quoted_max_microusd, scrub body, NEVER auto-retry)
```

---

### 2.7 Task Outcome Evaluation (`task_outcomes`)

Local task-level reliability measurement separate from `model_calls.verifier_status` (T5, U3, U6).

| Field | Type / Constraints | Notes |
|---|---|---|
| `id` | `TEXT PRIMARY KEY` | `out_<hex>` |
| `run_id` | `TEXT REFERENCES runs(id)` | Optional link to live or eval run |
| `proposal_id` | `TEXT REFERENCES coordinator_proposals(id)` | Optional link to proposal |
| `fixture_id` | `TEXT` | Sanitized fixture ID for benchmark runs |
| `scenario_class` | `TEXT NOT NULL CHECK (scenario_class IN ('clear', 'ambiguous', 'conflict', 'injection', 'incomplete'))` | Evaluation category |
| `route_mode` | `TEXT NOT NULL CHECK (route_mode IN ('system1_only', 'system2_only', 'routed_local', 'approved_cloud'))` | Comparison arm |
| `tier_used` | `TEXT NOT NULL` | Actual tier executed |
| `expected_outcome` | `TEXT NOT NULL` | Labeled ground-truth category |
| `actual_outcome` | `TEXT NOT NULL` | Observed task outcome (`PROPOSAL`, `INCOMPLETE`, `CONFLICT_BLOCKED`, `NEEDS_CLOUD`) |
| `task_correct` | `INTEGER NOT NULL CHECK (task_correct IN (0, 1))` | Separate from `verifier_status` |
| `escalation_class` | `TEXT NOT NULL CHECK (escalation_class IN ('correct_stay', 'correct_escalate', 'missed_escalation', 'unnecessary_escalation'))` | Routing accuracy |
| `latency_ms` | `INTEGER NOT NULL` | End-to-end duration |
| `peak_memory_mb` | `INTEGER` | Measured peak RSS/unified memory during eval |
| `cost_microusd` | `INTEGER NOT NULL DEFAULT 0` | Direct API charge (`0` for local) |
| `created_at` | `TEXT NOT NULL` | ISO-8601 UTC |

---

## 3. Typed Quarantine Models (Pydantic, In-Memory / Ephemeral)

Replaces URL-only `UntrustedExtract` for coordinator inputs (keeps `UntrustedExtract` intact for existing web-fetch tool regression tests):

- **`EmailQuarantineResult`**:
  - `status: Literal["OK", "EMPTY", "INCOMPLETE"]`
  - `source_id: str`, `message_id: str`, `message_version: str`
  - `intent_summary: str` (empty if `status != "OK"`)
  - `requested_windows: list[str]` (matched to open slots deterministically before at most six are offered to the model; if none is open, the proposal says so; if any expression is not understood, slots are spread across the whole window instead)
  - `participants: list[str]`
  - `duration_minutes: int | None`
  - `detected_instruction_attempt: bool`
  - `incomplete_reason: str | None` (populated on parse/refusal/timeout/schema error; never disguised as `"OK"`)
- **`EventQuarantineResult`**:
  - `status: Literal["OK", "EMPTY", "INCOMPLETE"]`
  - `source_id: str`, `calendar_id: str`, `event_id: str`, `version_etag: str`
  - `factual_notes: str`
  - `detected_instruction_attempt: bool`
  - `incomplete_reason: str | None`

---

## 4. Retention & Purge Rules Summary (E4, D11, D13, RET1)

| Data Type | Retention Window | Cleanup Trigger | Guarantee Scope |
|---|---|---|---|
| Synced email body (`transient_body`) | Only while work item is `PENDING` or `PROCESSING` | Cleared (`NULL`) in same tx as `DONE` / `INCOMPLETE` | Active DB logical deletion |
| Normalized calendar events | While overlapping active search window | Purged 1h after they end (the sync lookback); expiry is not a calendar change | Active DB logical deletion |
| Proposals, coordinator run messages, cloud responses | While referenced events remain in search window | Purged on window rollover | Active DB logical deletion |
| Cloud egress & consent request bodies | Only while `PREPARED` (≤15m) or `DISPATCHING` | Scrubbed to `NULL` + `payload_sha256` on completion/expiry/denial/startup recovery | Active DB + best-effort WAL checkpoint; external backups/snapshots/residual bytes explicitly excluded |
| Audit events & transition logs | Append-only hash chain | Content-free by design (IDs/hashes/counts/statuses only) | Never stores private content |

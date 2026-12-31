# Contract: Localhost HTTP API

**Feature**: `001-meeting-coordinator` | **Date**: 2026-12-30

All `/api/*` endpoints inherit AgentO's existing `LocalhostSecurityMiddleware`:
- Loopback `Host` header required (`127.0.0.1` / `localhost`, plus `testserver` in tests).
- Loopback `Origin` header required on `POST` / `PUT` / `PATCH` / `DELETE`.
- Bearer token or `agento_auth` HttpOnly cookie required (`401 Unauthorized` otherwise).
- All request/response payloads are validated with strict Pydantic v2 models (`422 Unprocessable Entity` on schema/range errors).
- If startup scrub migration failed, history endpoints fail closed with `503 Service Unavailable` (never returning `200 []`).

---

## 1. Availability Settings (Resolves A2 / T11 / U4 / D23)

### `GET /api/coordinator/availability`
Returns the current availability profile. If unconfigured, returns `configured: false` with `timezone` seeded from the host Mac's local IANA time zone.

**Response `200 OK`**:
```json
{
  "configured": true,
  "timezone": "America/Los_Angeles",
  "working_hours": {
    "mon": {"enabled": true, "start": "09:00", "end": "17:00"},
    "tue": {"enabled": true, "start": "09:00", "end": "17:00"},
    "wed": {"enabled": true, "start": "09:00", "end": "17:00"},
    "thu": {"enabled": true, "start": "09:00", "end": "17:00"},
    "fri": {"enabled": true, "start": "09:00", "end": "17:00"},
    "sat": {"enabled": false, "start": "09:00", "end": "17:00"},
    "sun": {"enabled": false, "start": "09:00", "end": "17:00"}
  },
  "default_duration_minutes": 30,
  "allowed_durations_minutes": [15, 30, 45, 60],
  "buffer_minutes": 0,
  "treat_tentative_as_busy": true,
  "search_horizon_days": 14,
  "updated_at": "2026-12-30T16:40:00Z"
}
```

### `PUT /api/coordinator/availability`
Validates and atomically saves the availability profile, then rechecks all `ACTIVE` proposals against the new rules (marking newly invalid ones `STALE` with `stale_reason = "rules_updated"`). Proposals whose slot still fits stay `ACTIVE`. Invalidated ones are queued for a new suggestion, as are proposals the availability gate had blocked once it can offer slots again. Calendar changes follow the same rule with `calendar_changed`. The recheck also covers `NEEDS_CLOUD_CONSENT`: alternatives that no longer fit are dropped, and any undecided cloud preview listing one is expired. A suggestion whose start time has passed becomes `STALE` with `suggested_time_passed`.

**Validation Rules (`422` on failure)**:
- `timezone`: must be a valid IANA zone accepted by `zoneinfo.ZoneInfo`.
- `working_hours`: must include all 7 keys (`mon`..`sun`); at least one weekday enabled; for enabled days, `start` and `end` match `HH:MM` (00:00–23:59) and `start < end`.
- `default_duration_minutes`: integer in `[15, 480]` and present in `allowed_durations_minutes`.
- `allowed_durations_minutes`: non-empty unique integers in `[15, 480]`.
- `buffer_minutes`: integer in `[0, 120]`.
- `search_horizon_days`: integer in `[1, 60]`.

**Response `200 OK`**: Updated `AvailabilityProfile` + `"rechecked_proposals": <int>`.

---

## 2. Read-Only MCP Sources (T6 / T7 / DUI2 / SEC1)

### `GET /api/coordinator/sources`
Lists configured read-only MCP sources with phase, freshness, read-only scopes, and error categories (never credentials, raw message counts, or provider content).

**Response `200 OK`**: `list[CoordinatorSourceView]` containing:
- `id`, `kind`, `display_name`, `publisher`, `server_version`, `launch_command`, `read_only_scopes`, `readable_data_summary`, `token_storage_info`, `sync_mode`, `status`, `dirty`, `last_attempt_at`, `last_success_at`, `next_due_at`, `consecutive_failures`, `last_error_category`, `is_fresh`.

### `POST /api/coordinator/sources/preview-disclosure`
Validates a candidate pinned local MCP server manifest and returns the exact SEC1 disclosure payload that MUST be shown to the user before connecting. Rejects floating/unpinned commands or missing read-only scope metadata (`422`). Never launches the server: with `inspect_live_tools: true` and no `allowed_tools`, the response lists the tools that will be pinned after acceptance in `tools_pinned_on_connect`.

### `POST /api/coordinator/sources`
Connects a verified local stdio MCP source after explicit user confirmation (`disclosure_accepted: true` required; `422` if false). With `inspect_live_tools: true` the server is first started here, and a server missing a required tool is rejected (`422`). A secret that cannot be stored also returns `422` and leaves no source behind. Stores any AgentO-managed secret in macOS Keychain, persists pinned tool allowlist + schema SHA-256 hashes, latches coordinator session `LOCAL_ONLY`, and queues an initial sync. Idempotent on duplicate clicks (`409` if already connected with same ID).

### `POST /api/coordinator/sources/{source_id}/sync`
Requests a manual sync hint for `source_id` through the single `SyncWorker` coalescing entry point (C1 / HINT1). Returns `202 Accepted` with current source status (`SYNCING` or `dirty: true`).

### `POST /api/coordinator/sources/{source_id}/review-tools`
For a source in `DISABLED_FOR_REVIEW` (`409` otherwise), starts the already-accepted server and returns the live contract of each required tool: `name`, `schema_sha256`, `changed`, `input_schema`. Pins nothing and calls no data tool. An optional `secret_token` is used for this check only and is not stored.

### `POST /api/coordinator/sources/{source_id}/reconnect`
Re-enables a source in `AUTH_ERROR` or `DISABLED_FOR_REVIEW` after the user re-reviews the pinned disclosure/tool schemas or updates credentials. `allowed_tools`, when sent, must contain the reviewed hashes of every required tool (`422` otherwise); anything else in it is ignored. Returns `200 OK` with updated source status.

### `DELETE /api/coordinator/sources/{source_id}`
Disconnects and stops the source's MCP subprocess, removes Keychain secrets owned by AgentO for that source, and purges its cached events and transient work items atomically.

---

## 3. Meeting Proposals Workspace (T3 / DUI1 / C4)

### `GET /api/coordinator/proposals`
Lists coordinator proposals, usable ones first (`ACTIVE`, then `NEEDS_CLOUD_CONSENT`, then the rest), newest first within each group. Before returning, rechecks each `ACTIVE` and `NEEDS_CLOUD_CONSENT` proposal's freshness against:
1. Current availability rules (`availability_updated_at`),
2. Selected calendar sync completeness, `dirty` flag, and `max_staleness_seconds`,
3. Latest committed `source_item_version` and current `calendar_snapshot_hash`.

A `source_stale` result is display-only and not persisted, so a proposal recovers when the next sync finds no change. Slot search is clipped to the window every calendar has actually synced.

Any invalidated proposal is returned with `status: "STALE"` and explicit `stale_reason`—never presented as current.

**Response `200 OK`**:
```json
{
  "availability_configured": true,
  "sources_fresh": true,
  "stale_sources": [],
  "proposals": [
    {
      "id": "prop_abc123",
      "status": "ACTIVE",
      "stale_reason": null,
      "suggested_meeting": {
        "start_utc": "2027-01-05T18:00:00Z",
        "end_utc": "2027-01-05T18:30:00Z",
        "timezone": "America/Los_Angeles"
      },
      "why_it_fits": "Free in both calendars within working hours (10:00–10:30 PST); avoids soft conflict at 11:00.",
      "source_context": [
        {"kind": "email", "source_id": "src_mail", "item_id": "msg_1", "label": "Q1 Sync request"}
      ],
      "other_times": [
        {"start_utc": "2027-01-05T22:00:00Z", "end_utc": "2027-01-05T22:30:00Z", "note": "Open afternoon slot"}
      ],
      "freshness": {
        "checked_at": "2026-12-30T16:45:00Z",
        "sources_last_success_at": "2026-12-30T16:44:00Z"
      },
      "model_disclosure": {
        "tier": "T0_FAST",
        "provider": "local",
        "model_id": "system-one-minicpm5-2b-q8",
        "cost_label": "$0 model/API charge"
      },
      "cloud_consent_id": null
    }
  ]
}
```

---

## 4. One-Use Cloud Release Consent (T1 / C3 / C5 / D8 / D14 / E8)

### `POST /api/coordinator/proposals/{proposal_id}/cloud-preview`
Builds one immutable `PreparedCloudRequest` using the cheapest configured cloud tier with verified pricing, computes local input-token upper bound and explicit `maxOutputTokens`, checks remaining run + daily budget (from `egress_ledger`), persists a `PREPARED` `cloud_consents` row with `expires_at = created_at + 15m`, and returns the exact preview.

- Returns `422 Unprocessable Entity` if candidate request is nil/empty.
- Returns `409 Conflict` if the proposal is not current: stale, from an older email version, all options passed, or a calendar is disconnected or out of date. Approval repeats this check before any dispatch.
- Returns `409 Conflict` if no configured cloud tier, pricing is unverified/unknown, token bound cannot be verified, or quote exceeds remaining run/daily budget (zero outbound calls).

**Response `201 Created`**:
```json
{
  "consent_id": "ccon_9f2a",
  "status": "PREPARED",
  "session_id": "sess_coord",
  "provider": "gemini",
  "model_id": "gemini-2.5-flash-lite",
  "destination_host": "generativelanguage.googleapis.com",
  "exact_payload_json": "{\"contents\":[...],\"generationConfig\":{\"maxOutputTokens\":1024,\"temperature\":0.1}}",
  "payload_sha256": "e3b0c442...",
  "request_bytes": 1420,
  "max_input_tokens": 512,
  "max_output_tokens": 1024,
  "price_version": "catalog:gemini-2.5-flash-lite@2026-12-01",
  "quoted_max_microusd": 461,
  "created_at": "2026-12-30T16:45:00Z",
  "expires_at": "2026-12-30T17:00:00Z"
}
```

### `POST /api/cloud-consents/{consent_id}/decide`
Executes the user's explicit one-use decision (`APPROVE` or `DENY`).

**Request Body**:
```json
{
  "decision": "APPROVE",
  "expected_payload_sha256": "e3b0c442...",
  "expected_provider": "gemini",
  "expected_model_id": "gemini-2.5-flash-lite",
  "expected_quoted_max_microusd": 461
}
```

**Behavior & Status Codes**:
- `DENY`: atomically marks `DENIED`, scrubs `prepared_body_json`, makes zero provider calls → `200 OK`.
- `APPROVE`:
  - Rejects with `409 Conflict` (zero provider calls) if: expired (`now > expires_at`), already consumed/not `PREPARED`, concurrent duplicate request lost atomic transition, any `expected_*` field mismatches the stored record, or budget headroom is insufficient.
  - Otherwise atomically consumes consent, reserves `quoted_max_microusd`, creates `DISPATCHING` egress row, dispatches the stored `prepared_body_json` via `CloudEgressGate.complete_with_consent`, settles/marks `UNKNOWN`, and scrubs raw body.
  - Session `taint_level` MUST remain `LOCAL_ONLY`.
- **Response `200 OK`**: `{ "consent_id", "dispatch_state": "COMPLETED"|"FAILED"|"UNKNOWN"|"DENIED", "charge_certainty", "settled_microusd", "reserved_microusd", "warning": "<non-null if UNKNOWN>" }`.

---

## 5. Redacted Cloud Egress Ledger (T2 / D11 / D13 / RET1)

### `GET /api/egress` (Updated Contract)
Replaces raw `request_payload_json` exposure with an explicit scrubbed contract.

- If startup scrub migration is incomplete or failed, returns `503 Service Unavailable` with explicit migration error detail (never `200 []`).
- **Response `200 OK`**:
```json
{
  "retention_notice": "Scrubbed means logical removal from AgentO's active database and UI; external backups, filesystem snapshots, and residual storage bytes are excluded.",
  "wal_checkpoint_warning": null,
  "records": [
    {
      "id": "egr_01",
      "run_id": "run_01",
      "session_id": "sess_coord",
      "destination_host": "generativelanguage.googleapis.com",
      "provider": "gemini",
      "model_id": "gemini-2.5-flash-lite",
      "payload_state": "SCRUBBED",
      "payload_sha256": "e3b0c442...",
      "request_bytes": 1420,
      "dispatch_state": "COMPLETED",
      "charge_certainty": "SETTLED",
      "reserved_microusd": 461,
      "cost_microusd": 210,
      "http_status": 200,
      "sent_at": "2026-12-30T16:46:00Z",
      "completed_at": "2026-12-30T16:46:02Z",
      "scrubbed_at": "2026-12-30T16:46:02Z"
    }
  ]
}
```
- **Invariant**: No raw request payload text is ever returned in `GET /api/egress`.

---

## 6. Task Outcome Evaluation (T5 / U3 / U6)

### `GET /api/coordinator/outcomes`
Returns content-free local task-outcome evaluation records and aggregate reliability/cost/latency summaries grouped by `route_mode` and `scenario_class`.

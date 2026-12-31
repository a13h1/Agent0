# Phase 0 Research: Local-First Event-Driven Meeting Coordinator

**Feature**: `001-meeting-coordinator` | **Date**: 2026-12-30

This document resolves all technical design choices, integration patterns, and repository alignment decisions required to implement the Local-First Event-Driven Meeting Coordinator on top of AgentO's existing Milestone 1 kernel.

---

## 1. MCP Client Runtime & Credential Storage (C2, SEC1)

- **Decision**: Use the official Python `mcp` SDK over local `stdio` transport, with one long-lived `asyncio.Task` per configured source managing the `stdio_client` and `ClientSession` lifecycle (opening and closing inside the same task). Pin exact server versions and launch commands, allowlist exact tool names with SHA-256 hashes of each tool's input JSON Schema, and store any AgentO-managed credentials in macOS Keychain via `/usr/bin/security` behind a `SecretStore` protocol (with an in-memory implementation for tests).
- **Rationale**:
  - Local `stdio` keeps private email/calendar payloads on the user's Mac without introducing a third-party hosted MCP relay.
  - Opening and closing `anyio`-backed MCP client sessions in the same task avoids cross-task cancel-scope `RuntimeError`s during shutdown and restart.
  - Using `/usr/bin/security` natively on macOS adds zero native C-extension dependency friction while keeping secrets completely out of SQLite, logs, and dashboard responses.
  - MCP tools stay strictly isolated inside the coordinator's sync boundary and are never registered in `ToolRegistry` or passed to any LLM.
  - Per SEC1, AgentO discloses publisher/source, pinned version, launch command, read-only scopes, readable data, and server-owned token paths before connection and does not claim OS-level egress blocking over the pinned subprocess.
- **Alternatives considered**:
  - *Remote HTTP/SSE MCP servers*: Rejected for Milestone 1–4 because routing private email/calendar data through a remote MCP server creates a new third-party data boundary.
  - *Direct Google/Microsoft REST API adapters*: Rejected by D3/D22; AgentO uses MCP-only provider access with no direct-API fallback.
  - *Third-party `keyring` library*: Viable, but `/usr/bin/security` is built into macOS (the sole target OS) and keeps the dependency surface smaller.

---

## 2. Single-Process Lock, Atomic SQLite Transactions & Versioned Migrations (C1, C7, E3, E6, RET1)

- **Decision**:
  - Acquire an exclusive non-blocking POSIX file lock (`fcntl.flock(fd, LOCK_EX | LOCK_NB)`) on `~/.agento/agento.lock` during startup before opening SQLite; hold the open descriptor until clean shutdown (OS automatically releases on crash).
  - Add a shared `Database.transaction()` async context manager that acquires `write_lock`, executes `BEGIN IMMEDIATE`, commits on normal exit, and issues `ROLLBACK` on any `BaseException` (including `asyncio.CancelledError`). Migrate all existing and new `Repository` writes onto this helper.
  - Enable `PRAGMA secure_delete = ON;` alongside existing `WAL` and `foreign_keys = ON`.
  - Introduce a `schema_migrations` table (`version INTEGER PRIMARY KEY`, `applied_at TEXT NOT NULL`) and run ordered, transactional, idempotent migrations inside `AppContainer.start()` before starting the sync worker or serving HTTP routes, failing closed on migration errors.
  - After committing retention/egress scrubs, execute a best-effort `PRAGMA wal_checkpoint(PASSIVE)` and expose any checkpoint warning via API/UI without claiming forensic erasure of external backups, APFS snapshots, or residual media bytes.
- **Rationale**:
  - The current `Repository` issues individual commits without explicit rollback on multi-step failures, risking partial state leaking into later commits.
  - A single-process file lock eliminates multi-process database contention, replaces complex lease tables, and guarantees startup recovery never misclassifies live dispatches as crashed ones.
  - `schema.sql` uses `CREATE TABLE IF NOT EXISTS`, which cannot evolve existing databases (`runs.trigger`, `egress_ledger` state/digest columns, new coordinator tables).
- **Alternatives considered**:
  - *Per-source lease rows in SQLite*: Rejected (E3) because a single personal Mac never legitimately runs two AgentO instances on one data directory.
  - *SQLAlchemy / Alembic*: Rejected under Constitution Principle VI (YAGNI); the repository already uses lightweight `aiosqlite` with hand-written SQL, and versioned SQL/Python migration steps fit cleanly without ORM overhead.
  - *SQLCipher full-database encryption + backup erasure*: Rejected (RET1) due to key-management complexity and inability to control external user-managed backups/APFS snapshots.

---

## 3. Durable Sync Worker & Dual Change Detection (C1, D12, E2, HINT1)

- **Decision**: Run a single `SyncWorker` (`asyncio.Task`) inside `AppContainer` lifespan (started after DB connect, migrations, and C5 crash recovery; cancelled and awaited before DB close). Support both cursor-based delta sync (when the pinned MCP server offers a durable cursor) and complete bounded-window snapshot diffing (by stable event/message ID + canonical C4 hash) when cursorless. Poll stored wall-clock `next_due_at` timestamps at least once per minute so laptop sleep/wake cycles trigger timely reconciliation. Enforce max 1 concurrent sync per source, latching any mid-sync push/manual hint in a per-source `dirty` flag that triggers exactly one coalesced follow-up sync upon completion while blocking proposals until `FRESH`. Process interpretation work items sequentially (one at a time).
- **Rationale**:
  - Keeps deployment a single local process with zero external message broker or workflow server.
  - Snapshot comparison (E2) allows supporting read-only MCP servers that lack delta cursors without requiring a custom MCP server, while enforcing atomic commit and complete-window rules so partial fetches never delete events.
  - Sequential work-item execution avoids concurrent local LLM memory spikes on the 36 GB M3 Max.
- **Alternatives considered**:
  - *Temporal / Celery / Redis queue*: Rejected under Constitution Principle VI and design NOT-in-scope; unjustified operational complexity for a single-user local Mac app.
  - *Push-only delivery without periodic reconciliation*: Rejected (D12) because missed notifications while offline or asleep would leave calendar state stale indefinitely.

---

## 4. Two-Tier Local Inference Cascade & Typed Quarantine (D24, D29, D30, U3)

- **Decision**:
  - Always execute deterministic C4 availability and no-change checks first (`0` model calls when unchanged).
  - Introduce typed coordinator quarantine results (`EmailQuarantineResult`, `EventQuarantineResult`) reusing the tool-less (`tools=[]`) local extractor principle without `UntrustedExtract.source_url` or the broad `except Exception` success-shaped fallback in `src/agento/policy/quarantine.py`. Record every quarantine call in `model_calls`.
  - Structure local coordinator inference as a pluggable two-tier local cascade:
    - **System 1 (fast local decision tier)**: Candidate `system-one` / `system-one-minicpm5-2b-q8` behind a loopback adapter, enabled strictly for task classes validated by sanitized benchmarks (U3).
    - **System 2 (deliberate local reasoning tier)**: Existing `LocalOpenAICompatProvider` targeting loopback Ollama `qwen3.6:35b-a3b` (reconciling `Settings` defaults so System 2 configuration matches the installed 23 GB model).
  - Escalate System 1 → System 2 only when a task is outside System 1's validated class profile or fails deterministic schema/consistency validation—never solely on uncalibrated model self-reported confidence. Never silently fall back to cloud on local failure; return explicit `INCOMPLETE`.
- **Rationale**:
  - Separates prompt-injection quarantine for email/calendar from the legacy web-fetch DTO while preserving existing web regression tests.
  - Prevents swallowed extraction errors from turning into misleading meeting proposals.
  - Aligns `Settings` with the user's actual installed Ollama model (`qwen3.6:35b-a3b`) before benchmarking.
- **Alternatives considered**:
  - *Reusing `UntrustedExtract` with synthetic `mailto:` URLs*: Rejected in Code Quality Review because its broad exception fallback masks failures as valid summaries.
  - *Routing solely via model-reported confidence scores*: Rejected (D30) because uncalibrated self-confidence is unreliable without benchmark validation.

---

## 5. Immutable Cloud Request, Verified Pricing, Single Spend Ledger & Crash Recovery (C3, C5, D8, D11, D13, D14, E8)

- **Decision**:
  - Prepare one immutable `PreparedCloudRequest` (serialized canonical request JSON, SHA-256 digest, destination host, provider, model, explicit `maxOutputTokens`, verified `price_version`, locally bounded `max_input_tokens`, and conservative rounded-up `max_cost_microusd`).
  - Compute `max_input_tokens` locally from the serialized UTF-8 byte count plus a documented overhead margin (verified per supported cloud model; zero external token-count API calls). Inject explicit `maxOutputTokens` in `GeminiProvider.build_request_body` covering both candidate and thinking tokens; fail closed if unverified.
  - Add `Settings.get_verified_pricing(model_id)` that returns explicit catalog or user-override entries with `source` and `effective_date`, returning `None` (never the conservative fallback) for uncatalogued models so unknown prices always block cloud dispatch.
  - Make `egress_ledger` the single source of truth for cloud budget checks across both ordinary `CLOUD_OK` runs and consent-authorized `LOCAL_ONLY` coordinator calls (E8), summing settled actual costs + active `DISPATCHING` reservations + `UNKNOWN` full quotes.
  - Add `CloudEgressGate.complete_with_consent(consent_id=...)` which loads the persisted prepared request, re-checks session/provider/model/digest/cap/price/15-minute expiry, atomically transitions `PREPARED → DISPATCHING` + consumes consent + reserves budget in one SQLite transaction, dispatches that exact stored JSON (never accepting a caller-supplied body), settles cost or marks `UNKNOWN` on transport/timeout uncertainty, and scrubs the raw payload to `payload_sha256` + non-content metadata. `HybridRouter` never passes a `consent_id`.
  - On startup (after acquiring the process lock), run C5 recovery + D13 legacy scrub before serving traffic: `PREPARED → EXPIRED` (scrub), `DISPATCHING → UNKNOWN` (retain full quote, scrub), legacy rows with `http_status = 0` or `completed_at IS NULL` → `UNKNOWN` (scrub), legacy completed rows → scrub to digest + metadata.
- **Rationale**:
  - Guarantees preview-equals-wire-payload mathematically via one immutable stored artifact.
  - Eliminates double-counting or drift between `model_calls` and `egress_ledger`, and closes the existing bug where timed-out sends recorded `http_status=0, cost_microusd=0`.
  - Preserves monotonic `LOCAL_ONLY` taint on the session at all times.
- **Alternatives considered**:
  - *Temporarily clearing session taint during approved cloud call*: Rejected by Constitution Principle II (NON-NEGOTIABLE); breaks monotonicity and risks concurrent leak.
  - *Using Gemini's `countTokens` API for pre-consent quotes*: Rejected (C3) because it transmits private data to the cloud prior to user approval.

---

## 6. Dashboard UI Extension, Local Typography, Accessibility & Playwright Testing (D1–D7, D15–D21, D27–D28, E7)

- **Decision**:
  - Extend the existing single-page dashboard (`src/agento/api/static/index.html`) and serve locally bundled `IBM Plex Sans` WOFF2 font files under `src/agento/api/static/fonts/` via FastAPI `StaticFiles` (zero external CDN requests).
  - Embed the proposal-first Meeting Coordinator workspace inside the existing Run & Live Trace tab using exact utility headings (`Suggested meeting`, `Why it fits`, `Source context`, `Other times`, `Cloud release preview`), scoped 8/12/16/24/32px spacing variables, and updated accessible colors fixing the two failing contrast pairs (`--accent` button contrast from 3.22:1 → ≥4.5:1; `--red` on `--panel-2` from 4.22:1 → ≥4.5:1) plus ≥3:1 focus indicators.
  - Implement standard WAI-ARIA tablist keyboard navigation (`Tab`, `ArrowLeft`/`ArrowRight`, `Home`/`End`), polite/assertive live status regions (source/phase only, zero private excerpts), 16px body minimum, 44×44px touch targets, and single-column responsive rules (`≥960px`, `600–959px`, `<600px`).
  - Add `playwright` (and `pytest-playwright` or async Playwright fixtures) to `[dependency-groups] dev` in `pyproject.toml` for deterministic browser E2E testing against fake stdio MCP servers and fake cloud transports.
- **Rationale**:
  - Preserves AgentO's zero-Node-build simplicity while delivering full responsive, accessible, browser-verified UX.
  - Local font bundling respects the local-first, zero-external-telemetry rule.
- **Alternatives considered**:
  - *Migrating dashboard to React/Vite*: Rejected under Constitution Principle VI; unnecessary build toolchain overhead for a personal local dashboard.
  - *Loading IBM Plex Sans from Google Fonts*: Rejected because external asset fetches leak metadata off localhost and break offline operation.

---

## 7. Resolution of Pre-Implementation Prerequisites (U1–U6)

All six pre-implementation prerequisites from `docs/designs/event-driven-meeting-coordinator.md` are explicitly accounted for without fabricating assumptions:

| Prerequisite | How Resolved in Architecture | Gate Timing |
|---|---|---|
| **U1 (MCP servers & read-only scopes)** | Config-driven pinned MCP server manifest (`mcp_sources` config/table) with fake-stdio contract test harness so M1–M2 build against the exact C2 contract and bind to real providers once verified. | M0 gate before live connection |
| **U2 (Quota-derived reconciliation interval)** | Per-source configurable `reconcile_interval_seconds` and `max_staleness_seconds` stored in source config (no hardcoded global interval). | M0 gate before live sync |
| **U3 (M3 Max local cascade benchmark)** | Dedicated sanitized evaluation runner (`tests/evals/` or CLI script) comparing System 1-only, System 2-only, and routed cascade on accuracy, escalation errors, latency, and peak RSS/unified memory. | M3 gate before enabling System 1 routing |
| **U4 (User availability rules)** | User-configured via Availability Settings API + UI (`T11`), pre-seeded with host macOS IANA time zone; proposals fail closed until saved. | M3 setup gate |
| **U5 (Verified cloud pricing catalog)** | Explicit versioned pricing entries (`price_version`, `source`, `effective_date`) in config/overrides; unverified models cannot produce quotes. | M4 gate before live cloud enablement |
| **U6 (Task-level reliability threshold)** | Stored evaluation metrics in `task_outcomes`; proposals stay human-reviewed until sanitized evaluation establishes an empirical threshold. | M5 gate |

# Implementation Plan: Local-First Event-Driven Meeting Coordinator

**Branch**: `001-meeting-coordinator` | **Date**: 2026-12-30 | **Spec**: [spec.md](spec.md)

**Input**: Feature specification from `specs/001-meeting-coordinator/spec.md`

## Summary

Build a read-only, local-first, event-driven meeting coordinator directly inside AgentO's existing FastAPI + SQLite + Pydantic kernel (`src/agento/`). The coordinator observes email and calendar changes exclusively through pinned, user-disclosed local stdio MCP servers (supporting both durable delta cursors and complete bounded-window snapshot diffing), evaluates deterministic calendar availability and conflict rules first (zero AI calls on unchanged state), interprets changed text through a tool-less typed quarantine and two-tier local inference cascade (fast System 1 tier for validated task classes, escalating to loopback System 2 Ollama/Qwen only when needed), and offers an explicit, one-use, 15-minute, exact-payload/cost cloud escalation path through the existing `CloudEgressGate` without ever clearing the session's monotonic `LOCAL_ONLY` taint. All raw egress payloads are scrubbed post-dispatch and on upgrade startup to cryptographic digests + non-content metadata, while the existing Run & Live Trace dashboard is extended with a proposal-first, responsive, accessible workspace verified with automated Playwright tests.

## Technical Context

**Language/Version**: Python 3.12+ (managed via `uv`, strict `pyright`, `ruff`)
**Primary Dependencies**: FastAPI 0.115+, Uvicorn, Pydantic v2 (`pydantic-settings`), `httpx`, `aiosqlite`, official Python `mcp` SDK (local stdio transport); dev: `pytest`, `pytest-asyncio`, `playwright` / `pytest-playwright`, `ruff`, `pyright`
**Storage**: Local SQLite (`~/.agento/agento.db`, WAL mode, `foreign_keys = ON`, `secure_delete = ON`) with versioned transactional migrations (`schema_migrations`), shared atomic `Database.transaction()` helper, exclusive `fcntl.flock` single-process lock (`~/.agento/agento.lock`), and macOS Keychain via `/usr/bin/security` behind a `SecretStore` protocol for AgentO-managed credentials
**Testing**: `uv run pytest` (pure unit fixtures, SQLite/fake-stdio-MCP integration tests, real-subprocess crash-boundary tests, fake-provider Playwright E2E browser tests, and sanitized comparative model evaluation suite); `uv run ruff check .`; `uv run pyright`
**Target Platform**: Single-user macOS (Apple Silicon, e.g., MacBook Pro M3 Max 36 GB unified memory), localhost-only (`127.0.0.1:7777`)
**Project Type**: Single local Python web-service/daemon with bundled static dashboard (`src/agento/`)
**Performance Goals**: Zero model invocations and zero coordinator runs on unchanged snapshots; sequential work-item interpretation (1 item at a time) so local inference never stacks unified memory spikes; bounded per-page and aggregate snapshot sizes; indexed SQLite due-work and window queries; wall-clock due polling (≤60s) resilient to macOS sleep/wake; measured System 1 vs. System 2 latency and peak memory validated on target Mac (U3)
**Constraints**: Read-only MCP tools only (zero email/calendar writes, zero direct-API fallback, MCP tools never in `ToolRegistry` or LLM tool schemas); monotonic `LOCAL_ONLY` taint latched before first MCP call; 15-minute one-use consent bound to one immutable prepared cloud request; verified catalog/override pricing only (no fallback price quotes); single authoritative spend ledger (`egress_ledger`); logical active-DB deletion + best-effort WAL checkpoint (explicitly excluding external backups/APFS snapshots); zero external telemetry; bundled local IBM Plex Sans fonts; WCAG contrast (≥4.5:1 text, ≥3:1 focus), ≥16px body text, ≥44×44px touch targets
**Scale/Scope**: Personal single-user daemon across 5 phased milestones (M1–M5), extending existing AgentO kernel with focused new modules (`storage/lock.py`, `storage/migrations.py`, `mcp/`, `providers/system_one.py`, and `coordinator/` — `availability.py`, `sync_worker.py`, `cascade.py`, `service.py`, `eval_runner.py`) plus targeted extensions to `providers/egress_gate.py`, `providers/gemini.py`, `policy/quarantine.py`, `storage/`, `api/`, and `tests/`

## Constitution Check

*GATE: Must pass before Phase 0 research. Re-check after Phase 1 design.*

Evaluated against `.specify/memory/constitution.md` (`v1.0.0`):

| Constitution Principle / Constraint | Pre-Design Status | Post-Design Verification |
|---|---|---|
| **I. Local-First & Deterministic-First Execution** | PASS | Verified in `research.md` §3–§4, `data-model.md` §2.3–§2.5: unchanged snapshots invoke 0 models; deterministic C4 availability runs before any model; System 1 → System 2 local cascade never routes solely on self-confidence and never silently falls back to cloud. |
| **II. Monotonic Privacy Taint & Authoritative Cloud Egress Gate (NON-NEGOTIABLE)** | PASS | Verified in `contracts/mcp-adapter.md` §1, `data-model.md` §2.6, `contracts/http-api.md` §4: coordinator session latches `LOCAL_ONLY` in SQLite before first MCP call; `CloudEgressGate.complete_with_consent` validates immutable stored request, 15-minute expiry, session/provider/model/digest/cap/price binding, and consumes consent atomically; `HybridRouter` stays scoped to legacy non-coordinator `CLOUD_OK` user runs (counting spend via the unified `egress_ledger`) and never passes a consent ID; strictly separate from `L2_HIGH_IMPACT` approvals. |
| **III. Defense-in-Depth Quarantine & Least-Privilege Boundaries** | PASS | Verified in `data-model.md` §3, `contracts/mcp-adapter.md` §1–§4: typed `EmailQuarantineResult`/`EventQuarantineResult` run with `tools=[]` and explicit `INCOMPLETE` on failure (no success-shaped fallback); read-only pinned stdio MCP tools never enter `ToolRegistry`; Keychain credentials; loopback `LocalhostSecurityMiddleware` preserved. |
| **IV. Explicit Cost Visibility & Bounded Budgets** | PASS | Verified in `research.md` §5, `data-model.md` §1 & §2.6, `contracts/http-api.md` §3–§4: local calls labeled `$0 model/API charge`; local UTF-8 byte input bound + explicit `maxOutputTokens` cap + verified pricing only; single `egress_ledger` spend check counts each call once; `UNKNOWN` retains full quote and never auto-retries. |
| **V. Glass-Box Auditability & Minimized Local Retention** | PASS | Verified in `data-model.md` §1 & §4, `contracts/http-api.md` §5: hash-chained content-free audit events; email bodies purged on `DONE`/`INCOMPLETE`; events/proposals purged on window rollover; raw egress bodies scrubbed post-dispatch and on migration startup (503 fail-closed if scrub fails); best-effort WAL checkpoint + honest backup/snapshot caveat. |
| **VI. Simplicity, Grouped Boundaries & Evidence-Gated Scope** | PASS | Verified in `research.md` §1–§6: single grouped `MeetingCoordinator`, thin MCP adapters, reuses `CloudEgressGate`/SQLite/FastAPI/dashboard; zero broker/Temporal/ORM/React bloat; feedback controls (RED1), multi-agent platform (EXP1), and external writes strictly excluded. |
| **Technical & Security Constraints** | PASS | Strict `pyright`, `ruff`, atomic `Database.transaction()`, versioned migrations, `fcntl.flock` process lock, zero external telemetry, bundled local fonts. |
| **Development Workflow & Quality Gates** | PASS | `quickstart.md` defines unit, integration, subprocess crash-boundary, Playwright E2E, and sanitized comparative eval proofs plus `README.md` privacy-promise update. |

**Gate Result**: **PASS** (0 constitution violations, pre-design and post-design).

## Project Structure

### Documentation (this feature)

```text
specs/001-meeting-coordinator/
├── plan.md                      # This implementation plan
├── research.md                  # Phase 0 research & technical decisions
├── data-model.md                # Phase 1 SQLite migrations, Pydantic models & state machines
├── quickstart.md                # Phase 1 runnable validation & test guide
├── checklists/
│   └── requirements.md          # Specification quality checklist
├── contracts/
│   ├── http-api.md              # Localhost FastAPI endpoint & validation contracts
│   ├── mcp-adapter.md           # Local stdio MCP runtime, allowlist & adapter boundary
│   └── ui-states.md             # Proposal-first UI states, typography, responsive & a11y contract
└── tasks.md                     # Phase 2 output (/speckit-tasks — not created here)
```

### Source Code (repository root)

```text
src/agento/
├── config.py                    # Verified catalog pricing, System 1/2 config, MCP & sync settings
├── main.py                      # Exclusive process lock acquisition before startup
├── domain/
│   ├── errors.py                # Coordinator, MCP, quote, consent, and migration error types
│   ├── models.py                # C4 events, availability, work items, proposals, consents, outcomes, typed quarantine
│   └── security.py              # Unchanged monotonic lattice & SHA-256 helpers
├── storage/
│   ├── db.py                    # PRAGMA secure_delete, shared Database.transaction(), WAL checkpoint helper
│   ├── lock.py                  # NEW: Exclusive POSIX fcntl.flock process lock
│   ├── migrations.py            # NEW: Versioned transactional schema migrations (v1 -> v2 -> v3 + D13 scrub)
│   ├── repository.py            # All writes migrated to Database.transaction(); single spend ledger; coordinator & consent CRUD
│   └── schema.sql               # Baseline schema + coordinator/consent/outcome tables & indexes
├── mcp/                         # NEW: Isolated local stdio MCP boundary (never exposed to ToolRegistry/LLMs)
│   ├── __init__.py
│   ├── keychain.py              # SecretStore protocol + macOS /usr/bin/security Keychain adapter
│   ├── client.py                # Long-lived per-source stdio MCP session manager, schema SHA-256 pinning, size bounds
│   └── adapters.py              # Provider-neutral Calendar/Email MCP adapters & SEC1 disclosure validation
├── coordinator/                 # NEW: Grouped meeting coordinator (Shape B / D10)
│   ├── __init__.py
│   ├── availability.py          # Pure C4 event normalization, busy-time math, DST handling & proposal gate
│   ├── sync_worker.py           # Single asyncio SyncWorker, HINT1 dirty-flag coalescing, snapshot/cursor diffing
│   ├── cascade.py               # Two-tier local inference cascade (System 1 -> System 2) + evaluation hooks
│   ├── service.py               # MeetingCoordinator orchestrating work items, freshness rechecks, proposals & cloud preview
│   └── eval_runner.py           # Sanitized comparative evaluation harness recording task_outcomes
├── policy/
│   └── quarantine.py            # Add typed email/event tool-less quarantine with explicit INCOMPLETE outcomes; record model_calls
├── providers/
│   ├── base.py                  # Cost bound & verified pricing helpers
│   ├── egress_gate.py           # Immutable PreparedCloudRequest, complete_with_consent(), atomic reservation, UNKNOWN/scrub recovery
│   ├── gemini.py                # Inject explicit maxOutputTokens cap & strict verified pricing check
│   └── system_one.py            # NEW: Loopback adapter for System 1 local decision tier candidate
└── api/
    ├── app.py                   # AppContainer wiring: lock -> migrations -> C5 recovery -> SyncWorker -> routes; clean shutdown
    ├── routes.py                # Availability, MCP sources, proposals, cloud-consents, redacted /api/egress, outcomes
    └── static/
        ├── index.html           # Proposal-first coordinator workspace, 5-state coverage, contrast/a11y/responsive updates
        └── fonts/               # NEW: Locally bundled IBM Plex Sans WOFF2 assets (zero external fetches)

tests/
├── conftest.py                  # Shared isolated DB, fake clock, fake stdio MCP server, and fake cloud transport fixtures
├── fake_mcp_server.py           # NEW: Controllable stdio MCP test server (cursor/snapshot, schema drift, auth/429/hang/size faults)
├── fixtures/
│   └── coordinator_eval_cases.json  # NEW: Sanitized clear/ambiguous/conflict/injection/incomplete eval dataset
├── test_storage_transactions.py # NEW: Rollback on error/cancellation, single-process lock, index query plans
├── test_migrations_and_lock.py  # NEW: Legacy DB v1->v2 upgrade, interrupted migration retry, fail-closed startup & process lock
├── test_mcp_boundary.py         # NEW: SEC1 disclosure, schema pinning, taint-before-call, fault isolation, size caps
├── test_availability_rules.py   # NEW: Pure fixture tests for every C4 rule, DST transitions, unconfigured settings
├── test_sync_worker.py          # NEW: Zero-call unchanged sync, snapshot diffing, HINT1 pause/release orders, 429/auth stop
├── test_sync_crash_recovery.py  # NEW: Real subprocess kill tests across sync/work/dispatch commit boundaries
├── test_quarantine.py           # Extended: preserve web regression + add typed email/event injection & explicit INCOMPLETE tests
├── test_coordinator_local.py    # NEW: Local cascade escalation, version-freshness rejection, E4 retention & clean audit log
├── test_cloud_consent.py        # NEW: Exact binding, 15m expiry, deny/mutate/replay/concurrent/unknown-price/over-budget/UNKNOWN
├── test_egress_retention.py     # NEW: D11/D13 scrubbing, WAL checkpoint warning, redacted /api/egress, single spend ledger
├── test_availability_api.py     # NEW: T11 GET/PUT availability validation, host TZ seed, open-proposal recheck
├── test_task_outcomes.py        # NEW: T5 sanitized comparative evaluation harness (clear/ambiguous/conflict/injection/incomplete)
├── test_e2e_coordinator_ui.py   # NEW: Playwright browser E2E (connect, settings, review, stale update, consent, back-nav, a11y/responsive)
├── test_security_taint.py       # Extended: preserve ordinary LOCAL_ONLY blocking + verify one-use pass never resets taint
└── test_policy_approvals.py     # Preserved: verify L2 tool approvals remain strictly separate from cloud consent
```

**Structure Decision**: Single Python package layout (`src/agento/` + `tests/`), extending the existing Milestone 1 architecture with two narrowly scoped packages (`src/agento/mcp/` for the isolated read-only stdio connector boundary and `src/agento/coordinator/` for the grouped availability, sync worker, local cascade, and proposal orchestration). This honors Shape B (D10), keeps provider wire protocols out of the coordinator, avoids registering MCP tools in `ToolRegistry`, and avoids introducing any separate daemon, frontend build pipeline, or workflow runtime.

## Milestone Rollout & Execution Order

Follows C6 with gated prerequisites:

1. **M0 (Prerequisites — external/user gate)**: Verify candidate read-only email/calendar MCP servers (U1) and quota-derived sync intervals (U2); keep unverified providers disconnected. All M1–M4 engineering and tests execute deterministically against `tests/fake_mcp_server.py`.
2. **M1 (Foundation & Read Path — `T9`, then `T6` + `T8` in parallel)**:
   - `T9`: `Database.transaction()`, `schema_migrations`, `lock.py`, `runs.trigger`, quarantine call recording, index verification.
   - `T8` (parallel Lane B — merge first for shared `domain/models.py` types): pure C4 `availability.py` + fixture tests.
   - `T6` (parallel Lane A): `mcp/` client, `keychain.py`, schema pinning, taint-before-call, SEC1 disclosure, `fake_mcp_server.py` tests.
3. **M2 (Durable Sync — `T7`, deterministic `T3`, `DUI2`, `T10` connect flow)**:
   - `SyncWorker`, snapshot/cursor diffing, HINT1 dirty-flag coalescing, subprocess crash tests, MCP setup UI & Playwright connect flow.
4. **M3 (Local Interpretation — first useful release: `U3`, `T11`, `T4`, rest of `T3`, `DUI1`, `DUI4`, `T10` review flow)**:
   - Availability settings API/UI (`T11`), typed quarantine (`T4`), System 1 → System 2 local cascade + proposal service (`T3`), proposal-first Run & Live Trace workspace + bundled IBM Plex Sans + contrast/a11y fixes (`DUI1`/`DUI4`), Playwright review/a11y E2E (`T10`). Cloud path remains completely blocked for `LOCAL_ONLY` sessions through M3.
5. **M4 (Approved Cloud Path — `U5`, `T1` + `T2` paired, `T10` consent flow)**:
   - Immutable `PreparedCloudRequest`, local input bound + `maxOutputTokens` + verified pricing (`C3`), one-use 15m consent & `CloudEgressGate.complete_with_consent` (`C5`/`E8`), single `egress_ledger` spend calculation, D11/D13 scrubbing migration + WAL checkpoint + redacted `/api/egress`, `README.md` privacy-promise & troubleshooting updates, Playwright consent & browser-back E2E.
6. **M5 (Sanitized Evaluation — `T5`, `U6`)**:
   - `task_outcomes` persistence and comparative evaluation harness across `system1_only`, `system2_only`, `routed_local`, and approved-cloud arms on sanitized fixtures.

## Complexity Tracking

No Constitution Check violations require justification; all additions reuse AgentO's existing kernel boundaries and stay within single-process, zero-broker, zero-ORM YAGNI discipline.

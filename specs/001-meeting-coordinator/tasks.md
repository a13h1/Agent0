---

description: "Executable, dependency-ordered task list for Local-First Event-Driven Meeting Coordinator"
---

# Tasks: Local-First Event-Driven Meeting Coordinator

**Input**: Design documents from `/specs/001-meeting-coordinator/`
**Prerequisites**: [plan.md](plan.md), [spec.md](spec.md), [research.md](research.md), [data-model.md](data-model.md), [contracts/http-api.md](contracts/http-api.md), [contracts/mcp-adapter.md](contracts/mcp-adapter.md), [contracts/ui-states.md](contracts/ui-states.md), [quickstart.md](quickstart.md)

**Tests**: Required by `.specify/memory/constitution.md` (`Development Workflow & Quality Gates`) and `spec.md` (`SC-001`–`SC-008`). Deterministic unit, integration, subprocess crash-boundary, Playwright E2E, and sanitized evaluation tests are included per user story.

**Organization**: Tasks are grouped by user story (`US1`–`US5`) in priority order so each slice can be implemented and validated independently while respecting Milestone rollout order (`M1`–`M5`).

## Format: `[ID] [P?] [Story] Description`

- **[P]**: Can run in parallel (different files, no dependencies on incomplete tasks)
- **[Story]**: User story mapping (`[US1]`, `[US2]`, `[US3]`, `[US4]`, `[US5]`); omitted in Setup, Foundational, and Polish phases
- Exact repository-relative file paths are included in every task

---

## Phase 1: Setup (Shared Infrastructure)

**Purpose**: Dependency declarations, package scaffolds, bundled local font assets, and shared test harness

- [X] T001 Add official Python `mcp` SDK runtime dependency and `playwright` / `pytest-playwright` dev dependencies in `pyproject.toml`
- [X] T002 [P] Create package scaffolds for isolated MCP boundary and grouped coordinator in `src/agento/mcp/__init__.py` and `src/agento/coordinator/__init__.py`
- [X] T003 [P] Bundle local `IBM Plex Sans` WOFF2 font files (Regular, Medium, SemiBold; OFL-1.1 verified provenance, with system sans-serif fallback in CSS) under `src/agento/api/static/fonts/` with zero external network fetches
- [X] T004 [P] Build controllable fake local stdio MCP test server supporting cursor/snapshot modes, schema drift, auth/429/timeout/crash/oversized-page fault injection in `tests/fake_mcp_server.py`
- [X] T005 Extend shared test fixtures with injectable fake clock, isolated SQLite DB, in-memory `SecretStore`, fake stdio MCP server launcher, and fake cloud transport in `tests/conftest.py`

---

## Phase 2: Foundational (Blocking Prerequisites — Storage Foundation)

**Purpose**: Atomic SQLite transactions, versioned migrations, single-process lock, and base error/schema contracts that block ALL user stories

**⚠️ CRITICAL**: No user story work may begin until this phase is complete and all existing Milestone 1 tests still pass.

- [X] T006 Add coordinator, MCP boundary, quote/pricing, consent, availability, and migration exception classes in `src/agento/domain/errors.py`
- [X] T007 [P] Implement exclusive non-blocking POSIX `fcntl.flock` single-process data-directory lock in `src/agento/storage/lock.py`
- [X] T008 [P] Add `PRAGMA secure_delete = ON;`, shared atomic `Database.transaction()` async context manager (rollback on `BaseException`/`CancelledError`), and best-effort `wal_checkpoint()` helper in `src/agento/storage/db.py`
- [X] T009 Update baseline DDL with `schema_migrations`, `runs.trigger`, extended `audit_events` event types, and coordinator/availability/event/work-item/proposal/outcome tables and query indexes (keeping Milestone 1 `egress_ledger` contract intact until M4 `v3`) in `src/agento/storage/schema.sql`
- [X] T010 Implement versioned, transactional, idempotent schema migration runner and `v1`→`v2` coordinator schema migration (deferring `v2`→`v3` egress/consent scrub to `T054` so existing `GET /api/egress` tests pass across Phases 2–5) in `src/agento/storage/migrations.py`
- [X] T011 Migrate all existing `Repository` writes onto `Database.transaction()`, add `runs.trigger` support (`user` | `coordinator`), and add `model_calls` recording helper for quarantine calls in `src/agento/storage/repository.py`
- [X] T012 Wire single-process lock acquisition before DB open and fail-closed startup migration execution into `src/agento/main.py` and `src/agento/api/app.py`
- [X] T013 [P] Add rollback-on-error, rollback-on-cancellation, and `EXPLAIN QUERY PLAN` index verification tests in `tests/test_storage_transactions.py`
- [X] T014 [P] Add legacy Milestone 1 DB `v1`→`v2` upgrade, interrupted migration idempotent retry, fail-closed startup migration error, and second-process lock rejection tests in `tests/test_migrations_and_lock.py`

**Checkpoint**: Foundation verified — atomic writes, migrations, and process lock pass alongside all existing Milestone 1 tests.

---

## Phase 3: User Story 1 - Connect Read-Only Email & Calendar Sources with Full Transparency (Priority: P1) 🎯 MVP Slice 1

**Goal**: Enable users to connect verified, pinned local stdio read-only email and calendar MCP servers via an in-app setup flow with upfront SEC1 trust disclosure, macOS Keychain secret storage, schema SHA-256 pinning, fault isolation, and taint-before-call enforcement.

**Independent Test**: Connect `tests/fake_mcp_server.py` via the setup API/UI, verify SEC1 disclosure fields, confirm `LOCAL_ONLY` taint latches before first tool call, confirm schema drift disables only the affected source (`DISABLED_FOR_REVIEW`), confirm auth error stops retries until reconnect, and confirm unsupported providers stay disconnected with zero direct-API fallback.

### Tests for User Story 1

- [X] T015 [P] [US1] Add fake-stdio MCP contract & security tests covering SEC1 disclosure validation, unpinned command rejection, SHA-256 tool-schema drift disablement, taint-latch-failure blocking calls, zero `ToolRegistry` exposure, hang/crash/shutdown isolation, bounded page/snapshot sizes, and zero secrets/raw-content in logs in `tests/test_mcp_boundary.py`

### Implementation for User Story 1

- [X] T016 [P] [US1] Add `CoordinatorSourceRecord`, `CoordinatorSourceView`, `SourceStatus`, `SyncMode`, and `McpDisclosurePreview` Pydantic models in `src/agento/domain/models.py`
- [X] T017 [P] [US1] Implement `SecretStore` protocol and macOS `/usr/bin/security` Keychain adapter (plus in-memory test store) in `src/agento/mcp/keychain.py`
- [X] T018 [US1] Implement long-lived per-source stdio MCP session manager with single-task cancel-scope ownership, minimal env pass-through, startup/call timeouts, SHA-256 tool-schema allowlist pinning, size-bound enforcement, and durable `LOCAL_ONLY` taint-before-call latch in `src/agento/mcp/client.py`
- [X] T019 [US1] Implement SEC1 disclosure manifest validator and provider-neutral `CalendarMcpAdapter` / `EmailMcpAdapter` translating bounded MCP responses into domain DTOs in `src/agento/mcp/adapters.py`
- [X] T020 [US1] Add `coordinator_sources` CRUD, disclosure persistence, status/error-category updates, and source-disconnect cleanup methods in `src/agento/storage/repository.py`
- [X] T021 [US1] Add `GET /api/coordinator/sources`, `POST /api/coordinator/sources/preview-disclosure`, `POST /api/coordinator/sources` (using an injectable initial-sync callback defaulting to a direct one-shot adapter verify/read hook until `T032` binds `SyncWorker`), `POST /api/coordinator/sources/{source_id}/reconnect`, and `DELETE /api/coordinator/sources/{source_id}` endpoints in `src/agento/api/routes.py`
- [X] T022 [US1] Add in-app MCP Provider Setup UI with upfront SEC1 disclosure modal/panel, per-source phase/freshness status (no raw counts/content), and 5-state coverage (loading/empty/error/success/partial) in `src/agento/api/static/index.html`
- [X] T023 [US1] Add Playwright E2E test covering source disclosure, connect flow via `US1`'s initial connect hook, phase/freshness display, and missing/failed server error states in `tests/test_e2e_coordinator_ui.py`

**Checkpoint**: User Story 1 is independently functional and tested with fake stdio MCP servers.

---

## Phase 4: User Story 2 - Configure Availability Rules & Detect Scheduling Conflicts Deterministically (Priority: P1)

**Goal**: Provide user-configured availability rules (seeded with host Mac IANA time zone), pure deterministic C4 conflict/availability math (including DST and recurring rules), and a durable single-process `SyncWorker` supporting cursor/snapshot diffing, HINT1 mid-sync coalescing, crash recovery, and zero-model-call unchanged reconciliations.

**Independent Test**: Configure availability rules via API/UI, run unchanged and changed snapshots through `SyncWorker` + C4 availability engine (all C4 table rows, DST transitions, partial/oversized fetches, controlled-order mid-sync hints, 429 retry hints, auth stop, and real-subprocess kills), confirming zero model calls when unchanged and accurate conflict gating when changed.

### Tests for User Story 2

- [X] T024 [P] [US2] Add pure deterministic fixture tests covering every C4 table row (half-open UTC intervals, back-to-back, cancelled/declined/free, tentative soft conflict, all-day local midnight, missing busy/free, expanded/unexpanded recurrences, spring-forward/fall-back DST gaps/overlaps, missing timezone, partial coverage, and unconfigured settings) in `tests/test_availability_rules.py`
- [X] T025 [P] [US2] Add `GET/PUT /api/coordinator/availability` validation tests (host TZ seed, invalid timezone/hours/duration 422 rejection, open-proposal recheck on update) in `tests/test_availability_api.py`
- [X] T026 [P] [US2] Add `SyncWorker` integration tests covering zero-run/zero-call unchanged snapshots, cursor & snapshot add/change/move/delete diffing, partial/oversized fetch preserving prior events & cursor, controlled pause/release HINT1 mid-sync dirty-flag tests for both completion orders (exactly one follow-up, proposals blocked while dirty), 429 retry-hint backoff, auth-failure stop until reconnect, invalid-cursor resync, and content-free transition logs in `tests/test_sync_worker.py`
- [X] T027 [P] [US2] Add real-subprocess kill/restart crash-recovery tests across sync commit and work-item pickup boundaries proving no lost changes, no duplicate proposals, and clean shutdown in `tests/test_sync_crash_recovery.py`

### Implementation for User Story 2

- [X] T028 [P] [US2] Add `AvailabilityProfile`, `WeekdayHours`, `NormalizedCalendarEvent`, `CoordinationWorkItem`, `WorkItemStatus`, and `SlotCandidate` Pydantic models in `src/agento/domain/models.py`
- [X] T029 [P] [US2] Implement pure C4 event normalization, canonical diff hashing, UTC half-open busy-interval math, per-date DST working-hours conversion, soft-conflict labeling, and proposal completeness gate in `src/agento/coordinator/availability.py`
- [X] T030 [US2] Add `availability_settings`, `coordinator_events`, and `coordinator_work_items` atomic repository methods (including snapshot reconciliation, window expiry purge, and open-proposal recheck) in `src/agento/storage/repository.py`
- [X] T031 [US2] Implement single-task `SyncWorker` with wall-clock `next_due_at` polling (≤60s), single coalescing entry point, HINT1 per-source dirty flag & single follow-up, cursor/snapshot atomic commit, bounded exponential backoff + 429 retry hints, auth-failure stop, and opaque content-free transition logging in `src/agento/coordinator/sync_worker.py`
- [X] T032 [US2] Wire `SyncWorker` start (after lock, migrations, and recovery) and graceful cancel/await shutdown (before DB close) into `src/agento/api/app.py`
- [X] T033 [US2] Add `GET /api/coordinator/availability`, `PUT /api/coordinator/availability`, and `POST /api/coordinator/sources/{source_id}/sync` routes in `src/agento/api/routes.py`
- [X] T034 [US2] Add Availability Settings form (seeded with Mac IANA timezone, inline validation, direct link from blocked proposal state) in `src/agento/api/static/index.html`

**Checkpoint**: User Stories 1 and 2 work together; deterministic sync and conflict detection pass with zero AI model calls on unchanged snapshots.

---

## Phase 5: User Story 3 - Review Local-First, Source-Linked Meeting Suggestions (Priority: P1) 🎯 First Useful Release (M3)

**Goal**: Interpret changed email/calendar work items sequentially through tool-less typed quarantine and a two-tier local inference cascade (System 1 → System 2), persist freshness-checked source-linked proposals with E4 retention cleanup and content-free audit events, and deliver the proposal-first, responsive, WCAG-accessible Run & Live Trace workspace.

**Independent Test**: Run clear, ambiguous, conflicting, prompt-injection, and malformed email/calendar scenarios through local-only coordination (with cloud completely blocked), verify tool-less quarantine preserves source identity and fails explicitly as `INCOMPLETE`, verify stale version N inference never replaces committed version N+1, verify email body deletion and clean audit logs, and run Playwright desktop/tablet/mobile UI, stale-calendar, keyboard, contrast, and ARIA live-region tests.

### Tests for User Story 3

- [X] T035 [P] [US3] Extend `tests/test_quarantine.py` (preserving existing web regression test) with typed email/event quarantine tests proving `tools=[]`, stable source ID/version preservation, prompt-injection neutralization, `model_calls` recording, and explicit `INCOMPLETE` (never success-shaped fallback) on malformed/empty/refusal/exception results
- [X] T036 [P] [US3] Add local coordinator integration tests covering System 1 → System 2 escalation rules (validated class stays System 1; out-of-profile or deterministic invalid escalates locally; never routes solely on self-confidence; local failure yields `INCOMPLETE` with zero cloud calls), replay idempotency (one run, one proposal), paused version N vs. committed version N+1 freshness rejection, E4 transient email body deletion + window-rollover purge of expired events, proposals, coordinator `runs.messages_json`, and `runs.final_response`, and seeded-text scan confirming zero private content in `audit_events` in `tests/test_coordinator_local.py`

### Implementation for User Story 3

- [X] T037 [P] [US3] Add `EmailQuarantineResult`, `EventQuarantineResult`, `MeetingProposalRecord`, `ProposalStatus`, and `ProposalWorkspaceView` Pydantic models in `src/agento/domain/models.py`
- [X] T038 [P] [US3] Align local tier settings (`tier0_system1_model`, `tier0_system1_base_url`, `tier0_strong_model` default `qwen3.6:35b-a3b`, validated System 1 task-class allowlist) in `src/agento/config.py`
- [X] T039 [P] [US3] Implement loopback HTTP adapter for the System 1 local decision tier candidate (`system-one` / MiniCPM5) in `src/agento/providers/system_one.py`
- [X] T040 [US3] Add tool-less `extract_email()` and `extract_event()` methods to `QuarantineExtractor` returning typed `EmailQuarantineResult`/`EventQuarantineResult` with explicit `INCOMPLETE` on parse/refusal/error and recording every call in `model_calls` in `src/agento/policy/quarantine.py`
- [X] T041 [US3] Implement two-tier tool-less local inference cascade (`System 1` → loopback `System 2` Ollama/Qwen) with deterministic output validation, `$0 model/API charge` disclosure, and explicit `INCOMPLETE` on local unavailability/failure in `src/agento/coordinator/cascade.py`
- [X] T042 [US3] Add `coordinator_proposals` CRUD, commit-time version freshness verification, display-time calendar/rules freshness recheck, E4 `transient_body` clearing, and window-rollover retention purge (deleting expired events/proposals and clearing coordinator `runs.messages_json` and `runs.final_response`) in `src/agento/storage/repository.py`
- [X] T043 [US3] Implement `MeetingCoordinator` orchestrating sequential work-item processing, deterministic availability gate, typed quarantine, local cascade, proposal persistence, content-free `PROPOSAL_CREATED`/`PROPOSAL_STALE`/`RETENTION_PURGE` audit events, and run lifecycle reuse (`trigger='coordinator'`) in `src/agento/coordinator/service.py`
- [X] T044 [US3] Add `GET /api/coordinator/proposals` route (with live display-time freshness recheck) and mount local static font directory `/static/fonts` in `src/agento/api/routes.py` and `src/agento/api/app.py`
- [X] T045 [US3] Implement proposal-first coordinator workspace inside Run & Live Trace (`Suggested meeting`, `Why it fits`, `Source context`, `Other times`), 5-state coverage, bundled local `IBM Plex Sans`, scoped 8/12/16/24/32px spacing tokens, WCAG contrast fixes (`--accent` button & `--red` on `--panel-2` ≥4.5:1, focus ring ≥3:1), ≥16px body text, ≥44×44px touch targets, roving-tabindex keyboard tablist, polite/assertive non-private ARIA live regions, and desktop/tablet/phone responsive layout (explicitly excluding RED1 feedback controls) in `src/agento/api/static/index.html`
- [X] T046 [US3] Add Playwright E2E tests covering availability settings flow, proposal-first review, live calendar-change stale invalidation, responsive layout at `≥960px`/`768px`/`375px` (zero horizontal scroll), keyboard tablist navigation, focus/text contrast, touch-target sizes, and non-private live status announcements in `tests/test_e2e_coordinator_ui.py`

**Checkpoint**: Milestone 3 (First Useful Local Release) complete — end-to-end local-only meeting coordination works with zero cloud egress.

---

## Phase 6: User Story 4 - Inspect & Explicitly Approve One-Use Cloud Escalation (Priority: P2 — M4 Consent & Dispatch)

**Goal**: Enable exact-payload, 15-minute, one-use, session-bound cloud escalation through the existing `CloudEgressGate` with locally bounded verified cost quotes, atomic budget reservation via a single `egress_ledger` spend source, C5 `UNKNOWN` crash recovery, and zero taint reset.

**Independent Test**: Using a fake cloud provider, prepare an immutable cloud preview, verify preview JSON equals dispatched JSON, prove exact approval dispatches once while keeping session `LOCAL_ONLY`, prove zero outbound calls on nil/empty request, denial, 15-minute expiry, payload/provider/model/price mutation, unknown price, over-budget, replay, concurrent double-approve, and browser-back on expired preview, and prove mid-dispatch timeout/crash recovers as `UNKNOWN` with full quote retained and zero auto-retry.

### Tests for User Story 4

- [X] T047 [P] [US4] Add comprehensive cloud consent, quote, budget-reservation, and crash-recovery tests covering local UTF-8 input bound, explicit `maxOutputTokens` cap, fallback-price rejection, quote-overrun alert & quote-path disablement when actual cost exceeds `quoted_max_microusd`, single-ledger budget counting (ordinary + consent calls counted once), concurrent reservation/double-approve race, exact binding mismatch, nil/empty rejection, 15-minute clock-boundary expiry, replay blocking, and timeout/subprocess-kill `UNKNOWN` recovery in `tests/test_cloud_consent.py`
- [X] T048 [P] [US4] Extend `tests/test_security_taint.py` to preserve ordinary `LOCAL_ONLY` blocking (`HybridRouter` never passes consent ID) and prove one-use `CloudEgressGate.complete_with_consent()` never clears or weakens session `LOCAL_ONLY` taint
- [X] T049 [P] [US4] Verify in `tests/test_policy_approvals.py` that `L2_HIGH_IMPACT` tool approvals remain strictly separate from `cloud_consents` authorization

### Implementation for User Story 4

- [X] T050 [P] [US4] Add `VerifiedModelPricing`, `PreparedCloudRequest`, `CloudConsentStatus`, `ChargeCertainty`, `CloudConsentRecord`, `CloudPreviewResponse`, and `CloudConsentDecisionRequest` Pydantic models in `src/agento/domain/models.py`
- [X] T051 [P] [US4] Add versioned catalog/override pricing metadata (`price_version`, `source`, `effective_date`) and `Settings.get_verified_pricing()` returning `None` for uncatalogued models (never guessing fallback quotes) in `src/agento/config.py`
- [X] T052 [P] [US4] Implement local UTF-8 byte input-token upper-bound calculation and conservative rounded-up maximum charge quote helper in `src/agento/providers/base.py`
- [X] T053 [US4] Update `GeminiProvider.build_request_body()` to embed explicit `maxOutputTokens` covering candidate + reasoning tokens and fail closed if cap or verified pricing is unavailable in `src/agento/providers/gemini.py`
- [X] T054 [US4] Implement migration `v2`→`v3` (`cloud_consents` table, nullable `egress_ledger.request_payload_json`, `payload_sha256`/`dispatch_state`/`charge_certainty`/`reserved_microusd`/`scrubbed_at` columns, and atomic D13 legacy payload classification & scrub) in `src/agento/storage/migrations.py` and `src/agento/storage/schema.sql`
- [X] T055 [US4] Implement `cloud_consents` CRUD, atomic `PREPARED`→`DISPATCHING` consent consumption + budget reservation, single authoritative `egress_ledger` run/daily spend calculation (replacing `model_calls` budget checks across all cloud calls), C5 startup crash classification (`PREPARED`→`EXPIRED`, `DISPATCHING`→`UNKNOWN`), and atomic post-dispatch/startup payload scrubbing (`request_payload_json = NULL`, `prepared_body_json = NULL`, `scrubbed_at` in same tx as final C5 state) plus best-effort WAL checkpoint status tracking in `src/agento/storage/repository.py`
- [X] T056 [US4] Extend `CloudEgressGate` with `prepare_cloud_request()` and `complete_with_consent(consent_id=...)` dispatching only the stored immutable prepared body, enforcing post-dispatch scrubbing, recording `UNKNOWN` with full quote retained on uncertain delivery (never `http_status=0, cost=0`), handling C3 quote-overrun alerts + disabling the overrun quote path until reviewed, and wiring C5 startup recovery + `v3` scrub gate in `src/agento/providers/egress_gate.py` and `src/agento/api/app.py`
- [X] T057 [US4] Add `POST /api/coordinator/proposals/{proposal_id}/cloud-preview` and `POST /api/cloud-consents/{consent_id}/decide` endpoints (with `422` nil/empty and `409` expiry/mismatch/replay/budget/disabled-quote guards) in `src/agento/api/routes.py`
- [X] T058 [US4] Add inline `Cloud release preview` panel (exact payload JSON, provider, model, pricing source, max charge, 15m expiry, one-use Approve/Decline, explicit `UNKNOWN` delivery/billing warning, quote-overrun warning, and 5-state coverage) in `src/agento/api/static/index.html`
- [X] T059 [US4] Add Playwright E2E tests verifying displayed preview equals dispatched payload, double-click dispatches once, decline/expiry/mutation/nil-empty send zero requests, browser-back after preview expiry cannot dispatch, and `UNKNOWN` timeout warning renders clearly in `tests/test_e2e_coordinator_ui.py`

**Checkpoint**: User Story 4 consent, quote, budget, crash-recovery, and atomic payload-scrubbing invariants pass; keep live cloud routes gated until Phase 7 redacted history (`T060`, `T062`–`T064`, `T067`) completes as one paired M4 release.

---

## Phase 7: User Story 5 - Inspect Minimized Egress History & Evaluate Model Reliability (Priority: P3 — M4 Redacted History & M5 Eval)

**Goal**: Expose the redacted cloud egress history contract (digests, non-content metadata, `SCRUBBED` badge, honest RET1 backup/snapshot caveat, non-blocking WAL checkpoint warning, and `503` fail-closed on scrub migration failure) and provide sanitized comparative task-outcome evaluation across local tiers and approved cloud escalations.

**Independent Test**: Verify completed, failed, expired, interrupted, and legacy pre-upgrade egress rows contain zero raw request text in active SQLite/API/UI, verify `503` fail-closed behavior if scrub migration fails, verify non-blocking WAL checkpoint warning rendering, and run sanitized clear/ambiguous/conflict/injection/incomplete fixtures comparing `system1_only`, `system2_only`, `routed_local`, and fake-approved-cloud arms into `task_outcomes`.

### Tests for User Story 5

- [X] T060 [P] [US5] Add egress retention & `v3` migration tests proving post-dispatch scrub, startup stale-preflight & legacy D13 scrub, atomic C5-classify-before-scrub, active-DB seeded-text absence, WAL checkpoint result/warning propagation, and `503` fail-closed `GET /api/egress` when scrub migration fails in `tests/test_egress_retention.py`
- [X] T061 [P] [US5] Add sanitized task-outcome evaluation tests proving `task_outcomes` accuracy is recorded separately from `model_calls.verifier_status`, comparing `system1_only`, `system2_only`, `routed_local`, and `approved_cloud` arms on identical fixtures with zero raw content sent to external telemetry in `tests/test_task_outcomes.py`

### Implementation for User Story 5

- [X] T062 [P] [US5] Add redacted `EgressLedgerView`, `EgressHistoryResponse`, `TaskOutcomeRecord`, and `TaskOutcomeSummary` Pydantic models in `src/agento/domain/models.py`
- [X] T063 [US5] Update `GET /api/egress` to return the redacted `EgressHistoryResponse` contract (`payload_state="SCRUBBED"`, digest, metadata, RET1 retention notice, WAL checkpoint warning, `503` on incomplete/failed scrub migration) and add `GET /api/coordinator/outcomes` in `src/agento/api/routes.py`
- [X] T064 [US5] Update Cloud Egress Ledger dashboard tab to display `SCRUBBED` badge, cryptographic digest, non-content metadata, explicit RET1 external-backup/snapshot retention notice, non-blocking WAL checkpoint warning, and explicit migration-error state (never rendering empty history on 503) in `src/agento/api/static/index.html`
- [X] T065 [P] [US5] Create sanitized evaluation fixture dataset covering `clear`, `ambiguous`, `conflict`, `injection`, and `incomplete` meeting scenarios in `tests/fixtures/coordinator_eval_cases.json`
- [X] T066 [US5] Implement local comparative evaluation runner measuring task accuracy, missed/unnecessary escalation classification, latency, peak RSS/unified memory, and direct cost into `task_outcomes` in `src/agento/coordinator/eval_runner.py`
- [X] T067 [US5] Add Playwright E2E assertions verifying redacted egress history displays digest/metadata, RET1 backup/snapshot caveat, WAL checkpoint warning, and explicit migration-failure state (not empty history) in `tests/test_e2e_coordinator_ui.py`

**Checkpoint**: All five user stories are implemented, scrubbed retention is paired with cloud dispatch, and comparative evaluation fixtures run locally.

---

## Phase 8: Polish & Cross-Cutting Concerns

**Purpose**: Documentation synchronization, troubleshooting runbook, static analysis, and full end-to-end validation

- [X] T068 [P] Update `README.md` to reconcile the privacy promise (preserving monotonic `LOCAL_ONLY` taint while documenting the exact-payload one-use cloud consent exception and RET1 logical-deletion scope) and add troubleshooting runbooks for reconnect/schema review, stale sync, `UNKNOWN` delivery, unavailable quote/budget, and failed migration recovery
- [X] T069 Verify static analysis (`uv run ruff check .`, `uv run pyright`), run full test suite (`uv run pytest`), confirm zero scope leakage (no RED1 feedback UI/storage, no external email/calendar write tools, zero raw private text in audit/egress records), and execute all validation checks in `specs/001-meeting-coordinator/quickstart.md`

---

## Dependencies & Execution Order

### Phase Dependencies

- **Phase 1 (Setup)**: No dependencies — start immediately.
- **Phase 2 (Foundational — `T006`–`T014`)**: Depends on Phase 1 — **BLOCKS all user stories** (`US1`–`US5`).
- **Phase 3 (`US1` — Read-Only MCP Sources)**: Depends on Phase 2. Independent of `US2`–`US5`.
- **Phase 4 (`US2` — Availability Rules & Durable Sync)**: Depends on Phase 2. Pure C4 availability (`T024`, `T028`, `T029`) can run in parallel with `US1` (merge `domain/models.py` types for `US2` first to avoid merge conflicts); `SyncWorker` (`T031`) integrates `US1`'s MCP adapters (`T018`–`T019`).
- **Phase 5 (`US3` — Local-First Proposals & Accessible Workspace)**: Depends on `US1` + `US2`. Completes **Milestone 3 (First Useful Local Release)** with zero cloud egress.
- **Phase 6 (`US4` — One-Use Cloud Escalation & Atomic Scrubbing)** & **Phase 7 (`US5` — Redacted Egress History & Task Evaluation)**:
  - **Paired Release Gate (M4)**: Cloud consent/dispatch + `v3` scrub (`US4`: `T047`–`T059`) and redacted history API/UI/retention tests (`US5`: `T060`, `T062`–`T064`, `T067`) **MUST ship together** before enabling live cloud requests.
  - Sanitized comparative evaluation (`US5`: `T061`, `T065`, `T066`) can run as soon as `US3` completes for local arms and adds the approved-cloud arm once `US4` lands.
- **Phase 8 (Polish)**: Depends on all desired stories completing.

### Parallel Opportunities

- **Phase 1**: `T002`, `T003`, `T004` run concurrently after `T001`.
- **Phase 2**: `T007` and `T008` run concurrently; `T013` and `T014` run concurrently after `T012`.
- **Cross-Story Parallelism after Phase 2**:
  - Lane A (`US1`): `T015`, `T016`, `T017` → `T018`, `T019`
  - Lane B (`US2` pure C4): `T024`, `T028`, `T029` (merge `domain/models.py` first)
- **Within `US3`**: `T035`, `T036`, `T037`, `T038`, `T039` all target separate files and can be developed in parallel.
- **Within `US4`**: `T047`, `T048`, `T049`, `T050`, `T051`, `T052` run in parallel before `T053`–`T058`.
- **Within `US5`**: `T060`, `T061`, `T062`, `T065` run in parallel.

---

## Parallel Example: User Story 3 (Local-First Interpretation)

```text
# Parallel batch 1 (distinct files, no blockers after Phase 4):
- T035 [P] [US3] Typed quarantine tests in tests/test_quarantine.py
- T037 [P] [US3] Quarantine & proposal models in src/agento/domain/models.py
- T038 [P] [US3] System 1 / System 2 config alignment in src/agento/config.py
- T039 [P] [US3] System 1 loopback adapter in src/agento/providers/system_one.py

# Sequential integration after batch 1:
- T040 [US3] Typed quarantine methods in src/agento/policy/quarantine.py
- T041 [US3] Local cascade in src/agento/coordinator/cascade.py
- T042 [US3] Proposal repository & E4 retention in src/agento/storage/repository.py
- T043 [US3] MeetingCoordinator service in src/agento/coordinator/service.py
- T044 [US3] Proposals API route in src/agento/api/routes.py
- T045 [US3] Proposal-first accessible workspace in src/agento/api/static/index.html
- T046 [US3] Playwright review & accessibility E2E in tests/test_e2e_coordinator_ui.py
```

---

## Implementation Strategy

### Phased Local-First MVP Delivery

1. **Foundation + M1 (`Phase 1` + `Phase 2` + `US1` + pure `US2` C4)**: Atomic SQLite, migrations, process lock, isolated read-only MCP boundary, and deterministic availability rules.
2. **M2 (`US2` Sync Worker)**: Durable sync, snapshot/cursor diffing, HINT1 coalescing, crash recovery, and zero-model-call unchanged checks.
3. **M3 — First Useful Release (`US3`)**: Typed quarantine, two-tier local cascade, freshness-checked source-linked proposals, Availability Settings, and responsive accessible Run & Live Trace workspace. **STOP and VALIDATE** local-only operation before enabling cloud escalation.
4. **M4 — Approved Cloud Release (`US4` + `US5` Scrubbing paired)**: Immutable prepared cloud requests, verified local quotes, 15-minute one-use consent, single spend ledger, C5 `UNKNOWN` recovery, D11/D13 scrubbing, and redacted `/api/egress`.
5. **M5 — Evidence-Gated Evaluation (`US5` Eval + `Phase 8` Polish)**: Sanitized comparative evaluation across local and cloud arms, `README.md` privacy/runbook updates, and full static/test verification.

### Requirement & Success Criteria Traceability

- `FR-001`–`FR-003`, `SC-006` → `US1` (`T015`–`T023`)
- `FR-004`–`FR-007`, `SC-001`, `SC-002` → `Phase 2` + `US2` (`T006`–`T014`, `T024`–`T034`)
- `FR-008`, `FR-009`, `FR-014`, `FR-015`, `SC-004`, `SC-007` → `US3` (`T035`–`T046`)
- `FR-010`–`FR-012`, `SC-003` → `US4` (`T047`–`T059`)
- `FR-013`, `SC-005`, `SC-008` → `US4` (`T054`–`T056`) + `US5` (`T060`–`T067`) + `Phase 8` (`T068`–`T069`)


---

## Phase 9: Convergence

- [X] T070 Wire `SystemOneLocalProvider` from `settings.tier0_system1_base_url` as the default System 1 local provider in `AppContainer.__init__` (`src/agento/api/app.py`) with graceful local fallback to System 2 when unreachable, plus tests verifying live wiring in `tests/test_coordinator_local.py` per FR-008 / US3/AC3 / Constitution I (partial)
- [X] T071 Emit content-free `AuditEventType.SYNC_TRANSITION` records to `audit_events` on schema drift (`DISABLED_FOR_REVIEW`), auth halt (`AUTH_ERROR`), and sync state transitions in `src/agento/coordinator/sync_worker.py` and `src/agento/coordinator/service.py`, with verification in `tests/test_sync_worker.py` and `tests/test_mcp_boundary.py` per FR-013 / contracts/mcp-adapter.md §3 / Constitution V (missing)
- [X] T072 Populate `AvailabilityGateResult.soft_conflicts` from tentative/unanswered events in `src/agento/coordinator/availability.py` and surface soft-conflict callouts in `MeetingCoordinator` proposal rationale (`Why it fits`) in `src/agento/coordinator/service.py`, with tests in `tests/test_availability_rules.py` and `tests/test_coordinator_local.py` per FR-007 / US2/AC3 / contracts/ui-states.md §1 (partial)
- [X] T073 Add in-app Reconnect / Review & Reconnect (calling `POST /api/coordinator/sources/{source_id}/reconnect`) and manual Sync retry controls on `.coord-source-row` for `AUTH_ERROR`, `DISABLED_FOR_REVIEW`, and `STALE` sources in `src/agento/api/static/index.html`, with Playwright coverage in `tests/test_e2e_coordinator_ui.py` per US1/AC4 / FR-003 / contracts/ui-states.md §2 (partial)
- [X] T074 Compute actual `cost_microusd` for the `approved_cloud` evaluation arm from model response cost/usage and verified pricing instead of hardcoding `120` in `src/agento/coordinator/eval_runner.py`, with assertions in `tests/test_task_outcomes.py` per SC-008 / FR-011 (partial)
- [X] T075 Add a live 15-minute expiry countdown and client-side expiry timer that disables approval and renders the expired preview state once `expires_at` passes while the inline `Cloud release preview` remains open in `src/agento/api/static/index.html`, with Playwright coverage in `tests/test_e2e_coordinator_ui.py` per US4/AC3 / contracts/ui-states.md §1 (partial)

# Quickstart & Validation Guide: Local-First Event-Driven Meeting Coordinator

**Feature**: `001-meeting-coordinator` | **Date**: 2026-12-30

This guide describes how to validate the meeting coordinator end-to-end across its implementation milestones without making live paid cloud API calls or requiring external accounts during automated verification.

- **Data model & state machines**: [data-model.md](data-model.md)
- **HTTP API contract**: [contracts/http-api.md](contracts/http-api.md)
- **MCP boundary contract**: [contracts/mcp-adapter.md](contracts/mcp-adapter.md)
- **UI & accessibility contract**: [contracts/ui-states.md](contracts/ui-states.md)

---

## 1. Prerequisites & Local Environment Setup

```bash
# 1. Sync Python 3.12+ dependencies (including mcp SDK and dev Playwright)
uv sync

# 2. Install Chromium for deterministic Playwright browser tests (one-time)
uv run playwright install chromium

# 3. Verify static analysis & existing Milestone 1 baseline
uv run ruff check .
uv run pyright
uv run pytest
```

Expected baseline: zero ruff issues, zero pyright strict errors, and all existing tests passing.

---

## 2. Automated Verification Scenarios by Milestone

### Milestone 1 — Storage Foundation, MCP Boundary & Availability Contract (`T9`, `T6`, `T8`)

1. **Atomic transactions, migrations & process lock**:
   - Run storage/startup tests (`uv run pytest tests/test_storage_transactions.py tests/test_migrations_and_lock.py`).
   - Expected: injected errors or `asyncio.CancelledError` mid-transaction roll back completely; legacy Milestone 1 SQLite DB upgrades cleanly; interrupted migration retries idempotently and blocks serving history on failure; launching a second AgentO process against the same data dir exits immediately with a clear error.
2. **MCP runtime isolation & taint-before-call**:
   - Run fake-stdio MCP tests (`uv run pytest tests/test_mcp_boundary.py`).
   - Expected: unpinned commands rejected; changed/missing tool schema disables only that source (`DISABLED_FOR_REVIEW`) with zero calls; failed `LOCAL_ONLY` taint latch prevents any MCP call; MCP tools never appear in `ToolRegistry`; over-limit pages fail incomplete without advancing cursor; secrets and raw outputs never appear in logs.
3. **Deterministic availability contract (C4)**:
   - Run availability fixture tests (`uv run pytest tests/test_availability_rules.py`).
   - Expected: 100% pass across half-open UTC intervals, back-to-back events, cancelled/declined/free events, tentative soft conflicts, all-day local midnight bounds, unexpanded recurrences, spring-forward/fall-back DST transitions, missing time zones, and unconfigured availability rules.

### Milestone 2 — Durable Sync Worker & Connect Flow (`T7`, deterministic `T3`, `T10`)

1. **Sync coalescing, snapshot diffing & crash recovery**:
   - Run worker & subprocess kill tests (`uv run pytest tests/test_sync_worker.py tests/test_sync_crash_recovery.py`).
   - Expected: unchanged snapshots trigger `0` runs and `0` model calls; partial fetches never delete cached events; mid-sync hints (tested in both controlled pause/release orders) trigger exactly one follow-up while blocking proposals until fresh; auth failure halts retries until reconnect; 429 honors retry hints; killing the subprocess before/after commit loses no changes and produces no duplicate proposals.

### Milestone 3 — Local-First Interpretation & Proposal Workspace (`T4`, `T3`, `T11`, `DUI1`, `DUI4`, `T10`)

1. **Typed quarantine & local cascade**:
   - Run quarantine & coordinator tests (`uv run pytest tests/test_quarantine.py tests/test_coordinator_local.py`).
   - Expected: injected email text runs with `tools=[]` and preserves stable source identity; malformed/empty/refusal/unavailable local responses surface explicit `INCOMPLETE` (never proposals or silent cloud calls); stale version N inference finishing after version N+1 commits is rejected as stale; email body text is purged upon `DONE`/`INCOMPLETE`; coordinator audit events contain zero private content.
2. **Availability settings & responsive accessible workspace (Playwright)**:
   - Run browser tests (`uv run pytest tests/test_e2e_coordinator_ui.py`).
   - Expected: invalid availability settings return `422` and block proposals; saving valid settings rechecks open proposals; proposal-first headings (`Suggested meeting`, `Why it fits`, `Source context`, `Other times`) render at desktop (`≥960px`), tablet (`768px`), and phone (`375px`) widths with zero horizontal scroll, keyboard tablist navigation, ≥4.5:1 text contrast, ≥3:1 focus contrast, ≥16px body text, ≥44×44px touch targets, and non-private live announcements; calendar updates while open mark the proposal stale.

### Milestone 4 — One-Use Cloud Consent, Single Spend Ledger & Scrubbing (`T1`, `T2`, `T10`)

1. **Exact consent binding, budget reservation & crash recovery**:
   - Run cloud consent & retention tests (`uv run pytest tests/test_cloud_consent.py tests/test_egress_retention.py tests/test_security_taint.py`).
   - Expected: ordinary tainted calls remain blocked; one-use consent dispatches exact stored body once while keeping session `LOCAL_ONLY`; denial, 15-minute expiry, payload/provider/model/price mismatch, nil/empty request, unknown price, over-budget, replay, and concurrent double-approve produce `0` outbound calls; budget ledger counts every cloud call exactly once; timeout/crash during `DISPATCHING` lands in `UNKNOWN` with full quote retained and zero auto-retry; completed/stale/legacy rows scrub to digest + metadata and fail closed (503) if scrub migration fails; browser-back on an expired preview cannot dispatch.

### Milestone 5 — Sanitized Comparative Evaluation (`T5`, `U3`, `U6`)

1. **Hardware & reliability benchmark (manual on M3 Max)**:
   - Run the sanitized evaluation suite comparing `system1_only`, `system2_only`, `routed_local`, and fake/approved-cloud arms across labeled `clear`, `ambiguous`, `conflict`, `injection`, and `incomplete` fixtures:
     ```bash
     uv run pytest tests/test_task_outcomes.py
     ```
   - Inspect recorded `task_outcomes` metrics (task accuracy, missed/unnecessary escalation rates, latency, peak unified memory, direct cost) before approving any automated routing threshold.
   - System 1 handles no task class by default. Once results support one, enable it with, for example, `AGENTO_TIER0_SYSTEM1_VALIDATED_CLASSES='["clear"]'`.

---

## 3. Manual Smoke Run (Local Daemon)

```bash
# Start AgentO locally (127.0.0.1:7777)
uv run agento
```

1. Open the printed authenticated `http://127.0.0.1:7777/?token=...` URL.
2. Verify **Availability Settings** pre-seeds your Mac's IANA time zone; save working hours and meeting durations.
3. Verify **MCP Provider Setup** shows the full SEC1 disclosure before connection and reports phase/freshness without private content.
4. Confirm **Cloud Egress Ledger** displays only digests, metadata, `SCRUBBED` state, and the external-backup/snapshot retention notice.
5. Verify a second `uv run agento` invocation exits immediately due to the exclusive data-directory process lock.

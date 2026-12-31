# AgentO — Local-First Glass-Box Personal Agent & Meeting Coordinator

**AgentO** is a local-first, auditable, cost-optimal personal AI agent kernel and read-only event-driven meeting coordinator designed for Apple Silicon Macs (M3 Max 36 GB) with strictly gated, opt-in Google AI Studio (**Gemini**) cloud escalation.

## Core Privacy & Security Guarantees

- **Monotonic Privacy Taint Tracking (`CLOUD_OK` → `LOCAL_ONLY`)**: Reading any local private file or connecting/syncing any email/calendar MCP source durably latches the session as `LOCAL_ONLY` in SQLite before external tool calls execute. `LOCAL_ONLY` taint is **monotonic and permanent** — it is never cleared or downgraded.
- **Single Cloud Chokepoint (`CloudEgressGate`) & Explicit One-Use Consent Exception**:
  - Ordinary model routing (`HybridRouter`) can **never** contact any cloud provider for a `LOCAL_ONLY` session.
  - The **only** way data from a `LOCAL_ONLY` session can leave `localhost` is through an explicit, **one-use, 15-minute, session-bound cloud consent** (`cloud_consents`) bound to one immutable prepared request (`payload_sha256`, provider, model, explicit `maxOutputTokens` cap, verified catalog/override `price_version`, and rounded-up maximum charge quote).
  - Approving a one-use cloud release dispatches that exact previewed JSON payload once and **never clears `LOCAL_ONLY` taint**. Cloud release consents are completely separate from `L2_HIGH_IMPACT` tool approvals (`approvals`).
- **Read-Only Isolated MCP Boundary (Zero Email/Calendar Writes)**:
  - Email and calendar access uses pinned local stdio MCP servers exclusively (no floating `npx` / `@latest` / remote URLs, no direct-API fallback).
  - Every source requires explicit SEC1 trust-boundary disclosure acceptance before connecting and pins exact tool JSON-schema SHA-256 hashes. MCP tools are **never** registered in `ToolRegistry` or exposed to any LLM.
- **Minimized Local Retention & Honest Deletion Scope (RET1)**:
  - Email message bodies are purged (`transient_body = NULL`) immediately when a work item reaches `DONE` or `INCOMPLETE`.
  - Expired calendar events, proposals, and coordinator run transcripts are purged on window rollover.
  - Outbound cloud request payloads are scrubbed (`request_payload_json = NULL`, `prepared_body_json = NULL`) immediately after dispatch, denial, expiry, or startup recovery, retaining only SHA-256 digests and non-content metadata (`SCRUBBED` badge).
  - **Retention scope caveat (RET1)**: Logical deletion in active SQLite tables (with `PRAGMA secure_delete = ON` and best-effort `PASSIVE` WAL checkpoints) cannot erase copies already captured by external macOS backups (e.g., Time Machine), APFS snapshots, third-party MCP servers, or residual storage blocks.
- **Deterministic Risk-Tier Approval Gate (`L0` / `L1` / `L2`)**:
  - `L0_READ`: Auto-runs and logs.
  - `L1_WORKSPACE_WRITE`: Auto-runs strictly inside jailed `~/AgentOWorkspace` (symlink & traversal protected).
  - `L2_HIGH_IMPACT`: Durably pauses the run in SQLite (`WAITING_APPROVAL`), binds canonical arguments with SHA-256, and resumes only after explicit user approval.
- **Local-First Meeting Coordinator**:
  - Deterministic availability rules (IANA timezone, working hours, durations, buffers, half-open UTC busy math, DST spring-forward/fall-back handling, tentative-event policy) run before any model inference.
  - Two-tier tool-less local cascade (**System 1** validated narrow classes → **System 2** local Qwen/Ollama, `$0` direct API charge) with typed prompt-injection quarantine (`tools=[]`) and commit/display freshness rechecks.
  - Proposal-first accessible dashboard (`Suggested meeting`, `Why it fits`, `Source context`, `Other times`) served strictly on `127.0.0.1:7777` with bundled local fonts and token/cookie authentication (`~/.agento/auth.token`, `0600`).

## Quick Start

```bash
# 1. Install dependencies (Python 3.12+)
uv sync

# 2. Install Chromium once for Playwright browser E2E tests
uv run playwright install chromium

# 3. Configure environment (optional Gemini API key for explicit cloud escalation)
cp .env.example .env

# 4. Ensure Ollama (or mlx-lm server) is running locally on 127.0.0.1:11434
ollama pull qwen3.6:35b-a3b

# 5. Run static analysis & full test suite (zero live cloud calls)
uv run ruff check .
uv run pyright
uv run pytest

# 6. Start the local AgentO daemon
uv run agento
```

On startup, AgentO acquires an exclusive data-directory lock (`~/.agento/agento.lock`), runs atomic schema migrations (`v1`→`v3`), performs C5 crash recovery + payload scrubbing, and prints an authenticated `http://127.0.0.1:7777/?token=...` URL.

## Troubleshooting Runbooks

### 1. Source Reconnect & Schema Review (`DISABLED_FOR_REVIEW` / `AUTH_ERROR`)
- **Cause**: A connected MCP server changed, added, or removed a tool schema (SHA-256 pin mismatch), or its credentials expired/revoked (`AUTH_ERROR`). AgentO stops calling that source immediately while unaffected sources keep running.
- **Recovery**:
  1. Inspect the source card in **MCP Provider Setup** to confirm the publisher, pinned version, and error category.
  2. Disconnect the source (`Disconnect` button or `DELETE /api/coordinator/sources/{source_id}`), refresh credentials in macOS Keychain if auth failed, and re-run **Preview Disclosure** to review the disclosure, then accept it to start the server and pin the updated read-only tool schema before reconnecting.

### 2. Stale Sync or Stale Proposal (`STALE` / `BACKOFF`)
- **Cause**: A calendar/email sync exceeded `max_staleness_seconds`, hit rate limits (`429`), experienced a transient failure, or calendar events / availability rules changed after a proposal was generated.
- **Recovery**:
  1. Trigger a manual sync via `POST /api/coordinator/sources/{source_id}/sync` (or click **Refresh** in the dashboard).
  2. Wait for the source badge to return to `FRESH` and re-check **Suggested meeting**; AgentO automatically blocks or marks stale proposals rather than presenting outdated slots.

### 3. `UNKNOWN` Cloud Delivery Outcome
- **Cause**: A network timeout, broken socket, or process crash occurred after an approved cloud request transitioned to `DISPATCHING` and before a definitive HTTP response was recorded.
- **Behavior & Recovery**:
  - AgentO classifies the dispatch as `UNKNOWN` (`charge_certainty=UNCERTAIN`), retains the full `quoted_max_microusd` against run and daily budgets, scrubs the raw request body, and **never auto-retries**.
  - Check your Google AI Studio billing console if you need to confirm whether the provider processed the request. If you still want cloud assistance, prepare and explicitly approve a fresh **Cloud release preview**.

### 4. Unavailable Quote, Disabled Quote Path, or Budget Exhausted (`409 Conflict`)
- **Cause**:
  - Selected cloud model lacks verified catalog or `AGENTO_PRICING_OVERRIDES` pricing (AgentO refuses to guess fallback quotes).
  - A previous response exceeded its quoted maximum charge (`QUOTE_OVERRUN`), automatically disabling that `(provider, model)` quote path pending review.
  - Remaining run or daily global budget (`egress_ledger`) cannot cover `quoted_max_microusd`.
- **Recovery**:
  - Use a catalog-verified model (e.g. `gemini-2.5-flash-lite` or `gemini-2.5-flash`) or configure explicit verified `pricing_overrides`.
  - After auditing a `QUOTE_OVERRUN` audit event and updating pricing/token bounds, clear the disabled entry in `disabled_quote_paths` before re-enabling that model.
  - Wait for the UTC daily budget rollover or adjust `AGENTO_DAILY_GLOBAL_BUDGET_MICROUSD` / run budget intentionally.

### 5. Failed Startup Migration or `503` Cloud Egress History
- **Cause**: A schema migration (such as `v3` egress scrubbing) failed or was interrupted, or another AgentO instance holds `~/.agento/agento.lock`.
- **Recovery**:
  - If refused by lock (`ProcessLockError`), stop the existing AgentO process before starting a new one.
  - If a migration failed, `GET /api/egress` fails closed with `503` rather than displaying an empty history. Inspect the startup error log, ensure the SQLite file on disk is writable and has free space, back up `~/.agento/agento.db`, and restart `uv run agento` — migrations are transactional and idempotent on retry.
  - If a non-blocking **WAL checkpoint warning** appears in the Cloud Egress Ledger tab, close any external SQLite readers holding `~/.agento/agento.db-wal` open so the next `PASSIVE` checkpoint can complete.

# Contract: Local MCP Runtime & Provider Adapter Boundary

**Feature**: `001-meeting-coordinator` | **Date**: 2026-12-30

Defines the strict security, lifecycle, schema-pinning, and data-normalization boundary between AgentO's `SyncWorker` / `MeetingCoordinator` and local read-only MCP stdio servers (C2, SEC1, E2, C4).

---

## 1. Isolation & Taint Invariants

1. **Zero LLM Exposure**: MCP tools MUST NEVER be registered in `ToolRegistry` or included in any LLM's `tools` list. Only `SyncWorker` and `MeetingCoordinator` invoke MCP adapters.
2. **Taint Before First Call**: Before initiating any MCP read or tool call for a coordinator session, the runtime MUST durably latch the coordinator session to `Sensitivity.LOCAL_ONLY` in SQLite. If the latch write fails, abort immediately with zero MCP tool calls.
3. **Local Stdio Only**: Only local stdio MCP subprocesses are supported in this release. Remote HTTP/SSE MCP endpoints are rejected.
4. **Pinned Launch Manifest**: Each source stores an immutable launch argv array and exact pinned version (e.g., pinned package version or binary path). Floating invocations (e.g., `npx @pkg/latest` without exact version pin) are rejected during validation.
5. **SEC1 Disclosure Boundary**: Before first connection, the user must confirm publisher/source, exact version, launch command, read-only scopes, readable data summary, and token storage location, with explicit notice that AgentO trusts the pinned local subprocess and does not enforce OS-level network egress controls on it. Previewing the disclosure MUST NOT launch the server. When tool schemas are not supplied, the server is first started after acceptance and only the tools AgentO uses for that source kind are pinned; a server missing one is rejected as unsupported.

---

## 2. Subprocess & Session Lifecycle

- One dedicated long-lived `asyncio.Task` per connected source owns both `stdio_client(...)` and `ClientSession(...)` entry and exit (preventing `anyio` cross-task cancel-scope failures).
- Environment isolation: Pass only minimal required environment variables (`PATH`, explicit allowlisted server env vars, Keychain-loaded secret if managed by AgentO; secrets are never passed as process arguments); do not blindly inherit unrelated secrets (e.g., `AGENTO_GEMINI_API_KEY`).
- Timeouts:
  - Startup & handshake timeout (`mcp_startup_timeout_seconds`, default 15s).
  - Per-tool-call timeout (`mcp_call_timeout_seconds`, default 30s).
- Crash/hang isolation: A hung or crashed server transitions ONLY its own `source_id` to `STALE` (or `AUTH_ERROR`) and restarts under C1 bounded exponential backoff; other sources continue uninterrupted.
- Shutdown: `AppContainer.stop()` signals each source task to close its MCP session cleanly and terminate the subprocess before closing SQLite.

---

## 3. Tool Allowlist & Schema Pinning

On every server startup/reconnect (before invoking any data tool):
1. Call `session.list_tools()`.
2. Verify every required allowlisted tool name is present.
3. Canonicalize each allowlisted tool's `inputSchema` (sorted JSON keys, compact separators) and compute its SHA-256 digest.
4. Compare against `allowed_tools_json` pinned at connection time.
5. **On mismatch or missing tool**:
   - Transition source to `DISABLED_FOR_REVIEW` with `last_error_category = "tool_schema_changed"`.
   - Do NOT call the tool.
   - Emit content-free `SYNC_TRANSITION` audit event.
   - Require explicit user review/reconnect before resuming.

*(Server-supplied `readOnlyHint` annotations are treated as informational only; provider read-only OAuth scopes and the exact tool allowlist are the enforcing controls.)*

---

## 4. Bounded Input & Error Handling

- **Size limits**: Every MCP tool response is checked against provider-derived `max_page_bytes` and aggregate `max_snapshot_bytes` before normalization.
  - Over-limit response → reject cleanly, mark source `STALE` (`last_error_category = "response_size_exceeded"`), do NOT silently truncate, do NOT advance cursor, do NOT delete prior events.
- **Untrusted payloads**: Tool text, descriptions, and error messages are treated as untrusted input; never write raw MCP outputs or error bodies into logs or `audit_events`.
- **Error classification**:
  - Auth/token error → `AUTH_ERROR` (stop retries until user reconnects).
  - Rate limit (429 / retry-after) → `STALE` honoring provider retry hint within bounded backoff.
  - Invalid/expired cursor → trigger bounded full-window resync into fresh snapshot; block proposals until complete.
  - Cursor deltas never extend claimed coverage: `window_end_utc` stays at the last full fetch. When it trails the moving horizon by more than 24h (or 10% of the horizon, if shorter), refetch the full window with `cursor = null`.
  - Email listing starts 1h before the last successful sync, reaching back at most 14 days, so mail that arrived during downtime is still found. A first sync covers the last hour.
  - Failed syncs never trigger an immediate HINT1 follow-up; `dirty` stays latched until the next backoff-scheduled attempt.
  - Schema drift or auth failure during server startup applies the same stop rules as during a call.
  - Partial multi-page failure / timeout → rollback transaction, preserve prior cursor/snapshot, mark `STALE`.

---

## 5. Adapter Protocols (Provider-Neutral Domain Output)

Adapters translate raw MCP tool payloads into strict Pydantic DTOs so provider wire shapes never leak into `MeetingCoordinator`:

```python
class CalendarFetchResult(BaseModel):
    sync_mode: Literal["cursor", "snapshot"]
    complete: bool
    next_cursor: str | None
    window_start_utc: str
    window_end_utc: str
    events: list[NormalizedCalendarEventInput]
    deleted_event_ids: list[str]  # used in cursor mode; snapshot mode diffs complete sets
    total_bytes: int

class EmailFetchResult(BaseModel):
    sync_mode: Literal["cursor", "snapshot"]
    complete: bool
    next_cursor: str | None
    changed_messages: list[EmailMessageMetadata]  # stable message_id + version_etag
    total_bytes: int
```

- Email bodies are fetched on demand only for new/changed `(source_id, item_id, item_version)` work items or retries, bounded by `max_page_bytes`, and discarded immediately after work-item completion (E4).
- Fake stdio MCP servers in `tests/` implement this exact wire protocol so M1–M4 tests exercise the real MCP client, subprocess lifecycle, schema hashing, timeouts, crash recovery, and size bounds without live external accounts.

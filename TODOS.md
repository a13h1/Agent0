# TODOS

## Clean up stored web page content

**What:** Apply the meeting coordinator's retention rule (E4) to the web tool: delete raw page text once it is no longer needed, and stop copying content previews into the audit log.

**Why:** The web tool keeps every fetched page in full, forever, and puts up to 500 characters of tool output in the hash-chained audit log, where it cannot be removed.

**Context:** See `src/agento/core/orchestrator.py`, where untrusted output is saved with `store_blob` and `TOOL_RESULT` events include `output_preview`. The preview applies to all tools, including workspace reads. Decide how long raw pages stay useful for debugging, and what the dashboard should show instead of the preview. Existing audit previews cannot be removed without breaking the chain, so decide whether to keep or restart the old chain.

**Pros:** One privacy rule for all stored content, and a database that stops growing without limit.

**Cons:** Less detail when debugging old runs.

**Effort:** human ~4h / CC ~30 min

**Priority:** P2

**Depends on:** T9 in `docs/designs/event-driven-meeting-coordinator.md` (migrations and transaction helper)

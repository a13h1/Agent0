# TODOS

## Personal Assistant Platform

### Design task-routed specialist-agent platform

**What:** Design a future Agent0 personal-assistant platform that routes distinct task types to bounded specialists under shared privacy, cost, audit, and user-approval controls.

**Why:** The user wants Agent0 to eventually do more than meeting scheduling; a deliberate platform design can prevent future capabilities from inventing separate routing and policy boundaries.

**Context:** The approved meeting coordinator remains one grouped, read-only capability and does not include delegation. Revisit after its workflow and task-level evaluation produce evidence (T3/T5 in `docs/designs/event-driven-meeting-coordinator.md`). Inventory concrete candidate tasks, capability/tool boundaries, routing contracts, inherited privacy and consent rules, durable handoffs, failure/observability needs, and the smallest useful second specialist. Do not assume agent spawning is itself the right abstraction.

**Pros:** A shared policy and routing model could keep future assistant capabilities consistent; later design can reuse real coordinator evidence.

**Cons:** A multi-agent runtime adds orchestration, security, and testing complexity; it may be unnecessary if only one task family proves valuable.

**Effort:** human L / CC+gstack M

**Priority:** P3

**Depends on:** Coordinator workflow and evaluation evidence (T3/T5 in `docs/designs/event-driven-meeting-coordinator.md`).

### Add optional coordinator feedback loop

**What:** Add used/adjusted/not-useful controls and user-managed, coordinator-scoped local preferences that can inform future meeting suggestions.

**Why:** The first useful release should validate source-linked meeting suggestions before adding an optional feedback and personalization loop.

**Context:** Deferred from M3 under RED1; the user chose “defer” during the CEO review. The first useful release must not collect feedback or apply stored preferences. Revisit after coordinator workflow and evaluation evidence exists (T3/T5 in `docs/designs/event-driven-meeting-coordinator.md`), starting from design decision D6 and design handoff DUI3. If approved later, retain only explicit structured feedback, provide view/edit/delete controls, and keep it out of raw-content telemetry and model-weight training.

**Pros:** Keeps the first release focused on reliable suggestions; preserves a user-controlled path to improve future proposals.

**Cons:** Suggestions will not adapt to explicit feedback until this follow-up is designed and implemented.

**Effort:** human M / CC+gstack S

**Priority:** P3

**Depends on:** Coordinator workflow and evaluation evidence (T3/T5 in `docs/designs/event-driven-meeting-coordinator.md`).

## Clean up stored web page content

**What:** Apply the meeting coordinator's retention rule (E4) to the web tool: delete raw page text once it is no longer needed, and stop copying content previews into the audit log.

**Why:** The web tool keeps every fetched page in full, forever, and puts up to 500 characters of tool output in the hash-chained audit log, where it cannot be removed.

**Context:** See `src/agento/core/orchestrator.py`, where untrusted output is saved with `store_blob` and `TOOL_RESULT` events include `output_preview`. The preview applies to all tools, including workspace reads. Decide how long raw pages stay useful for debugging, and what the dashboard should show instead of the preview. Existing audit previews cannot be removed without breaking the chain, so decide whether to keep or restart the old chain.

**Pros:** One privacy rule for all stored content, and a database that stops growing without limit.

**Cons:** Less detail when debugging old runs.

**Effort:** human ~4h / CC ~30 min

**Priority:** P2

**Depends on:** T9 in `docs/designs/event-driven-meeting-coordinator.md` (migrations and transaction helper)

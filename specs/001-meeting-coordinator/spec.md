# Feature Specification: Local-First Event-Driven Meeting Coordinator

**Feature Branch**: `001-meeting-coordinator`

**Created**: 2026-12-30

**Status**: Draft

**Input**: User description: "Local-First Event-Driven Meeting Coordinator — from docs/designs/event-driven-meeting-coordinator.md"

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Connect Read-Only Email & Calendar Sources with Full Transparency (Priority: P1)

As a personal assistant user, I want to connect read-only local email and calendar connectors through an in-app setup flow that clearly discloses who published each connector, its pinned version, what data it can read, and where credentials live, so that I stay fully informed and in control of my private accounts.

**Why this priority**: Without trusted, read-only access to email and calendar changes, the coordinator cannot observe scheduling context or enforce its privacy boundary from the start.

**Independent Test**: Can be fully tested by connecting a local read-only calendar/email test source through the setup flow, verifying the upfront disclosure, observing phase and freshness states during initial sync, simulating authentication errors or unexpected connector contract changes, and confirming unsupported sources remain disconnected without any fallback.

**Acceptance Scenarios**:

1. **Given** no email or calendar source is connected, **When** the user opens setup to connect a source, **Then** the system displays the connector's publisher/source, exact pinned version and launch command, read-only permissions, readable data scope, token storage location, and an explicit notice that the pinned local connector is trusted and its own network activity is not restricted by AgentO before requesting confirmation.
2. **Given** a source is connected and syncing for the first time, **When** the user views setup status, **Then** the system shows the active connection/sync phase, read-only scope, and last successful reconciliation time without displaying raw message or event content or counts.
3. **Given** a connected source changes its advertised tools or input contract unexpectedly, **When** a sync check runs, **Then** the system immediately disables that source for user review, blocks proposals relying on it, and leaves other healthy sources unaffected.
4. **Given** a connected source fails authentication, **When** a sync check runs, **Then** the system stops further sync retries for that source until the user explicitly reconnects and displays an actionable reconnect status.
5. **Given** a provider has no compatible read-only local connector, **When** the user attempts to configure it, **Then** the system reports it as unsupported and keeps it disconnected without falling back to direct provider access.

---

### User Story 2 - Configure Availability Rules & Detect Scheduling Conflicts Deterministically (Priority: P1)

As a personal assistant user, I want to configure my time zone, working hours, meeting lengths, and conflict preferences and have the system reconcile email and calendar updates automatically so that unchanged snapshots consume zero AI compute and conflicts are detected reliably.

**Why this priority**: Deterministic change detection and calendar availability checks handle the routine workload at zero inference cost and prevent unreliable or stale suggestions.

**Independent Test**: Can be fully tested by configuring availability rules, feeding unchanged and changed calendar snapshots (covering timed, all-day, tentative, cancelled, declined, free, recurring, and daylight-saving cases), simulating mid-sync change hints and unexpected restarts, and verifying zero model invocations on unchanged state and accurate conflict gating on changed state.

**Acceptance Scenarios**:

1. **Given** availability rules have not yet been configured, **When** the user opens settings, **Then** the system pre-fills the host device's current time zone, requires explicit working hours and meeting-length/conflict rules, rejects invalid values, and blocks scheduling proposals (with a direct link to settings) until rules are saved.
2. **Given** connected sources have already synced and no relevant event or message has changed, **When** periodic reconciliation or a duplicate wake-up notification occurs, **Then** the system records the fresh check, invokes zero AI models, and creates zero new coordinator runs or proposals.
3. **Given** a calendar contains overlapping timed events, back-to-back events, tentative invitations, cancelled or declined events, explicitly free all-day events, and daylight-saving transitions, **When** deterministic availability checks run, **Then** back-to-back, cancelled, declined, and explicitly free events do not block slots, tentative/unanswered and busy all-day events block slots (with tentative labeled as a soft conflict), and slots starting or ending on nonexistent or repeated daylight-saving times are never proposed.
4. **Given** a new provider change notification arrives while a sync for that source is already in progress, **When** the active sync completes, **Then** the system keeps the source marked stale during the update, runs at most one coalesced follow-up sync without overlapping syncs, and resumes proposals only after the latest sync succeeds.
5. **Given** a multi-page calendar sync fails partway through or exceeds configured size limits, **When** the sync terminates, **Then** the system does not delete previously known events, does not advance its sync position, marks the source stale/incomplete, and blocks proposals until a complete sync succeeds.
6. **Given** the user modifies their availability rules while proposals are open, **When** the rules are saved, **Then** open proposals are rechecked immediately against the updated rules.

---

### User Story 3 - Review Local-First, Source-Linked Meeting Suggestions (Priority: P1)

As a personal assistant user, I want changed scheduling emails and calendar events to be interpreted locally and presented as clear, explainable meeting suggestions with source context and alternatives so that I can decide quickly without exposing private data to cloud services.

**Why this priority**: Delivering trustworthy, explainable, local-only meeting suggestions is the core first useful release of the coordinator.

**Independent Test**: Can be fully tested using sanitized clear, ambiguous, conflicting, and prompt-injection email/calendar scenarios against local models, verifying proposal-first workspace presentation, zero unauthorized actions, local-only escalation behavior, explicit incomplete states on extraction/model failures, and stale-proposal invalidation when calendar state changes.

**Acceptance Scenarios**:

1. **Given** a relevant scheduling email arrives alongside a fresh, complete calendar snapshot, **When** local coordination completes, **Then** the workspace presents the recommendation in proposal-first order ("Suggested meeting", "Why it fits", "Source context", "Other times") with clear conflict/fit explanations, verifiable source links, and freshness status, without sending any email or modifying any calendar.
2. **Given** an incoming email contains prompt-injection instructions attempting to trigger actions or override rules, **When** the coordinator extracts scheduling facts, **Then** the text is processed strictly as untrusted data with zero tool authority, the injection attempt is neutralized, and zero actions or external writes occur.
3. **Given** changed content fits a validated routine scheduling task class, **When** local interpretation runs, **Then** the system uses the fast local decision tier first and escalates to the stronger local reasoning tier only when the task is outside the validated profile or fails deterministic output validation—never solely on uncalibrated model self-confidence.
4. **Given** local extraction or local reasoning returns malformed, empty, refused, or unavailable results, **When** interpretation finishes, **Then** the system surfaces an explicit incomplete or error outcome and neither presents a misleading proposal nor silently sends data to a cloud provider.
5. **Given** a newer version of a source message or calendar event commits while an older interpretation is still running or while a proposal is open on screen, **When** the older result finishes or the user views the workspace, **Then** the superseded result is marked stale and never replaces or displays as current.

---

### User Story 4 - Inspect & Explicitly Approve One-Use Cloud Escalation (Priority: P2)

As a privacy-conscious user, I want any optional cloud escalation for a difficult scheduling case to show me the exact private data payload, provider, model, and maximum direct charge upfront and require a fresh, one-use approval so that nothing leaves my machine or incurs a billable charge without my explicit per-request consent.

**Why this priority**: Adds a safe, user-controlled escape hatch for genuinely hard cases after the local-only release works, while preserving the non-negotiable privacy and budget invariants.

**Independent Test**: Can be fully tested with a simulated cloud provider by inspecting the inline preview, confirming the preview matches the exact prepared outbound request, testing approval (dispatches once), denial, 15-minute expiry, payload/provider/model/price mutation, unknown pricing, budget exhaustion, double-click/replay, browser-back after expiry, and mid-dispatch timeout/crash recovery.

**Acceptance Scenarios**:

1. **Given** local reasoning cannot resolve a scheduling case and a configured cloud tier with a verified price is available within remaining budgets, **When** cloud escalation is offered, **Then** the workspace shows an inline "Cloud release preview" containing the exact outbound private-data payload, target provider, model, pricing source, and maximum direct billable charge before any outbound request is made.
2. **Given** a valid cloud release preview has been presented, **When** the user explicitly approves it within 15 minutes of preview creation, **Then** the system atomically consumes the one-use consent, reserves the quoted maximum charge, dispatches that exact prepared request once, records the outcome, and keeps the session permanently latched as local-only for all other operations.
3. **Given** a pending cloud release preview, **When** the user declines it, waits past 15 minutes, navigates back to an expired preview, submits twice concurrently, attempts to reuse a consumed approval, or any part of the payload, provider, model, output cap, or price changes, **Then** the system makes zero outbound requests to any cloud provider and requires a freshly prepared preview where eligible.
4. **Given** a cloud provider has no verified pricing entry, cannot guarantee a bounded input/output cost estimate, or would exceed the run or daily budget cap (including outstanding reservations), **When** cloud escalation is considered, **Then** the system reports cloud as unavailable or over budget and makes zero outbound requests.
5. **Given** an approved cloud request times out, disconnects, or is interrupted by an application crash after consent is consumed, **When** the timeout occurs or the application restarts, **Then** the system marks the delivery outcome as `UNKNOWN`, retains the full quoted charge against budgets, warns the user that the request may have been delivered and billed, and never retries automatically.

---

### User Story 5 - Inspect Minimized Egress History & Evaluate Model Reliability (Priority: P3)

As a personal assistant user, I want my local cloud-request history to scrub raw private request text after dispatch while preserving digests and cost/outcome records, and I want sanitized local evaluations comparing local and approved cloud tiers so I can judge reliability and cost on evidence.

**Why this priority**: Minimizes long-term local retention of private excerpts and provides empirical evidence before tuning routing policies or considering future assistant capabilities.

**Independent Test**: Can be fully tested by running completed, failed, interrupted, and legacy pre-upgrade cloud records through startup migration and history inspection (confirming zero raw request bodies remain in active storage/UI, explicit scrubbed status, honest retention caveats, and fail-closed behavior if cleanup fails), and by running sanitized benchmark fixtures comparing local tiers and approved cloud results.

**Acceptance Scenarios**:

1. **Given** a cloud request has completed, failed, expired, or been denied, **When** the user views cloud egress history, **Then** the history displays the cryptographic digest, non-content metadata (provider, model, cost, delivery state, timestamps), an explicit scrubbed indicator, and a clear notice that active-storage deletion does not erase external backups, filesystem snapshots, or residual storage bytes—with zero raw private request text shown.
2. **Given** pre-upgrade historical egress records contain raw request payloads or stale preflight records exist after a crash, **When** the application starts up, **Then** it classifies interrupted dispatches before scrubbing, replaces all eligible raw payloads with digests and non-content metadata before serving history, and blocks history access with an explicit error (never an empty-history state) if cleanup fails.
3. **Given** active storage cleanup succeeds but post-commit storage compaction/checkpointing emits a warning, **When** the user views egress history, **Then** the scrubbed history remains visible alongside a clear non-blocking warning without claiming forensic erasure.
4. **Given** a set of sanitized clear, ambiguous, conflicting, and prompt-injection evaluation fixtures, **When** the user runs comparative evaluation, **Then** the system records task-level accuracy separately from formatting/verifier status alongside tier, latency, peak memory, missed/unnecessary escalations, and direct cost, with zero private content sent to external telemetry.

---

### Edge Cases

- **Duplicate application launch**: Starting a second instance of AgentO against the same local data directory MUST fail immediately at startup with a clear error message before reading or mutating durable state.
- **Process crash at any commit or dispatch boundary**: Killing the application mid-sync, mid-interpretation, mid-migration, or mid-cloud-dispatch MUST leave no half-committed state, lose no committed changes, create no duplicate proposals on replay, retry interrupted migrations idempotently, and classify interrupted dispatches as `UNKNOWN` before scrubbing.
- **Empty vs. partial provider snapshots**: An empty snapshot MUST only reconcile/clear removed events after every page of the search window succeeds; a partial or over-limit snapshot MUST leave prior state intact, avoid advancing the cursor, and mark the source stale.
- **Invalid or expired provider cursor**: When a provider rejects a stored change cursor, the coordinator MUST perform a bounded full resync into a fresh snapshot and block proposals until that resync finishes cleanly.
- **Rate limiting and sleep/wake gaps**: Provider rate-limit responses MUST honor provider retry hints within bounded backoff; scheduled reconciliation MUST compare wall-clock due times so laptop sleep/wake cycles trigger catch-up within 60 seconds of wake or startup.
- **Unexpanded recurring events & DST anomalies**: Calendars whose connector cannot expand recurring series (including moved and cancelled instances) within the search window, or events with missing time zones, invalid intervals, or unknown statuses, MUST mark the affected calendar incomplete and block overlapping proposals.
- **Nil, empty, or malformed cloud candidate**: Attempting to prepare or dispatch a nil or empty cloud request MUST be rejected prior to preview/dispatch with an explicit invalid/incomplete state and zero provider requests.
- **Actual charge exceeds quote**: If a completed cloud response reports a billed charge higher than the approved maximum quote, the system MUST record the actual charge, surface an explicit overrun alert to the user, and disable further quotes on that model/pricing path until reviewed.
- **Transient email retention on retry**: Synced email body text MUST be removed once its work item reaches `done` or `incomplete`; if a work item is retried later, the connector re-fetches the body rather than retaining it indefinitely.
- **Narrow viewports & assistive technology**: On phone widths, long source evidence MUST collapse into an accessible disclosure, consent metadata MUST wrap cleanly, actions MUST stack without horizontal page scrolling, and screen-reader status announcements MUST report source/phase without reading private email/event excerpts aloud.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001 (Connector Trust Disclosure & Setup)**: The system MUST provide an in-app setup flow for read-only local email and calendar connectors that discloses, before connection: publisher/source, exact pinned version and launch command, read-only permissions, readable data scope, where any connector-owned tokens are stored, and an explicit statement that the pinned local connector is trusted and its own network traffic is not restricted by AgentO. Providers lacking a compatible read-only local connector MUST remain disconnected with no direct provider fallback.
- **FR-002 (Strict Read-Only Capability Boundary)**: The first release MUST support read-only email and calendar access only. The system MUST NOT expose or execute email sending, invitation creation, or calendar modification actions, and MUST NOT offer external connector tools directly to AI models.
- **FR-003 (Connector Integrity, Fault Isolation & Stop Rules)**: The system MUST allowlist exact connector tool names and pin each tool's input contract; any missing or changed tool contract MUST disable that source for user review without affecting other sources. Authentication failures MUST halt retries for that source until the user reconnects. Rate-limit errors MUST honor provider retry hints within bounded backoff. Connector credentials managed by AgentO MUST be stored in the operating system's secure keychain and never written to local data storage, logs, or the user interface.
- **FR-004 (Event-Driven Sync, Reconciliation & Hint Coalescing)**: The system MUST treat provider change notifications as wake-up hints and perform periodic wall-clock reconciliation using durable change cursors when supported, or bounded complete-window snapshot comparison otherwise. At most one sync per source MAY run at a time; hints arriving during an active sync MUST set a per-source dirty flag, block proposals while dirty/stale, and trigger exactly one coalesced follow-up sync after the active sync finishes.
- **FR-005 (Single-Instance Safety & Atomic Durable Progress)**: The system MUST enforce a single active process per local data directory via an exclusive startup lock. Multi-step state updates (normalized events, pending work items, sync cursors/snapshots, proposals, and completion states) MUST commit atomically so errors, cancellations, or restarts never leave partial updates, lose changes, delete events from partial/oversized fetches, or produce duplicate runs/proposals on replay.
- **FR-006 (Zero-Model No-Op Execution)**: Complete sync checks whose normalized state has not changed MUST create zero coordinator runs, invoke zero AI models, and produce zero new proposals.
- **FR-007 (Availability Configuration & Deterministic Conflict Gate)**: Users MUST be able to configure time zone (seeded from the host device), working hours, acceptable meeting durations, and conflict rules, with invalid inputs rejected and rule updates immediately rechecking open proposals. Deterministic availability logic MUST evaluate timed events as half-open UTC intervals (permitting back-to-back events), treat cancelled/declined/explicitly-free events as non-busy, treat tentative/unanswered events as busy soft conflicts, treat all-day events as local midnight-to-midnight busy unless marked free, treat missing busy/free values as busy, require expanded recurring instances, convert working hours per date for daylight-saving accuracy, exclude slots starting or ending on nonexistent or repeated DST times, and block proposals whenever any selected calendar is stale, incomplete, or missing user availability rules.
- **FR-008 (Untrusted Content Quarantine & Tool-Less Local Cascade)**: All external email, calendar, and connector content MUST be treated strictly as untrusted data and processed through a tool-less local quarantine boundary that preserves stable source identity. Changed content requiring interpretation MUST execute sequentially (one work item at a time) through a tool-less two-tier local cascade: the fast local decision tier handles only task classes validated by sanitized evaluation, escalating to the stronger local reasoning tier only for out-of-profile tasks or deterministic output validation failures—never solely on uncalibrated model self-confidence. Any extraction, parsing, refusal, empty, or local-model availability failure MUST surface as an explicit incomplete/error outcome and MUST NOT produce a proposal or silently fall back to cloud.
- **FR-009 (Proposal-First Workspace, Freshness & State Coverage)**: The system MUST integrate meeting coordination into the existing operational workspace using a proposal-first layout with task-specific section headings ("Suggested meeting", "Why it fits", "Source context", "Other times", and inline "Cloud release preview" only when needed). The system MUST recheck calendar freshness whenever proposals are displayed, prevent superseded older interpretations from replacing or displaying over newer committed versions, and implement explicit loading, empty, error, success, and partial states for connector setup, meeting workspace, cloud release consent, and egress history.
- **FR-010 (Monotonic Privacy Taint & Per-Request Cloud Consent)**: The system MUST latch coordinator sessions to a permanent local-only privacy state before the first private connector call; no approval or configuration MAY clear or weaken that latch. Any cloud release of private data or any action with a positive expected direct charge MUST require explicit, per-request, one-use, session-bound user consent bound to a single immutable prepared request (exact outbound payload, provider, model, output cap, pricing version, and quoted maximum direct charge) that expires 15 minutes after preview creation. Cloud data-release consent MUST remain distinct from high-impact tool approvals.
- **FR-011 (Fail-Closed Cost Transparency & Single Budget Ledger)**: Before any model invocation, the system MUST disclose the selected provider, model, and expected maximum direct billable cost, labeling local inference as `$0 model/API charge` (without claiming zero electricity or hardware cost). Cloud quotes MUST compute maximum input size locally (never calling external token-counting services with private text), enforce an explicit billable output-token cap, and rely exclusively on verified catalog or user-override prices (never guessed fallback prices). All cloud spend, outstanding reservations, and unknown-outcome charges MUST be tracked in a single authoritative spending ledger enforcing per-run and daily global budget caps atomically so every cloud call is counted exactly once. The system MUST block dispatch whenever cost is unknown, unverified, or exceeds remaining budget. If an actual settled provider charge ever exceeds the approved quoted maximum, the system MUST record the actual charge, alert the user visibly, and disable that quote path until reviewed.
- **FR-012 (Atomic Cloud Dispatch & Uncertain-Delivery Recovery)**: Consent consumption, maximum-charge reservation, and dispatch initiation MUST commit atomically prior to network transmission. Denial, expiry, mismatch of any bound attribute, nil/empty request, failure to satisfy FR-011's verified quote/budget preconditions, replay, or concurrent double-submission MUST result in zero outbound provider requests. Timeouts, disconnects, or crashes after dispatch initiation MUST transition to an explicit `UNKNOWN` outcome retaining the full quoted charge, warning the user of possible delivery and billing, and prohibiting automatic retries.
- **FR-013 (Minimized Local Retention, Upgrade Scrubbing & Content-Free Auditability)**: Synced email bodies MUST be deleted once their work item reaches `done` or `incomplete`; cached events, proposals, coordinator run messages, and cloud responses MUST expire once their events leave the search window. Cloud egress request bodies MUST be replaced with cryptographic digests and non-content metadata after dispatch finishes, and startup recovery MUST classify and scrub stale preflight rows plus legacy pre-upgrade raw-payload rows before serving the workspace or running background syncs (failing closed on cleanup failure). The user interface and documentation MUST accurately describe scrubbing as active-storage logical deletion excluding external backups, filesystem snapshots, and residual bytes, and display non-blocking warnings if storage compaction/checkpointing fails. Audit logs and operational transition records MUST store opaque identifiers, counts, hashes, durations, error categories, costs, and outcomes only—never raw private content, credentials, or external telemetry.
- **FR-014 (Explicit First-Release Scope Boundaries)**: The first useful release MUST NOT collect user feedback, apply stored personalization preferences, perform external email/calendar writes, ingest financial records, build broad cross-domain memory, or implement multi-agent delegation/spawning.
- **FR-015 (Responsive Layout & Accessibility)**: The workspace MUST preserve the proposal-first sequence across desktop, tablet, and phone widths without page-level horizontal scrolling, retain horizontally scrollable labeled navigation tabs on narrow screens, support standard keyboard tablist navigation (Tab, Arrow keys, Home/End) with visible high-contrast focus indicators (at least 3:1 contrast), enforce at least 16px readable body text, 4.5:1 normal-text contrast, color-independent status indicators, and 44×44px minimum touch targets on touch layouts, and emit polite live announcements for routine status and assertive alerts for blocking errors without reading private message text aloud.

### Key Entities *(include if feature involves data)*

- **Connected Source**: Represents a user-approved read-only email or calendar connector, including pinned identity/version, permission scope, sync mode (cursor or snapshot), sync status (`disconnected`, `connecting`, `syncing`, `fresh`, `dirty`, `stale`, `auth error`, `disabled for review`), cursor/window metadata, last attempt/success times, retry schedule, and last error category.
- **Availability Profile**: Represents the user's scheduling rules—standard geographic time zone, working hours per day, acceptable meeting lengths, and conflict handling rules—used deterministically to filter candidate slots.
- **Normalized Calendar Event**: Represents a provider-neutral calendar entry with source/calendar identity, event identity, recurring-series linkage, version, start/end instants, all-day indicator, time zone, event status, attendee response status, busy/free classification, sync timestamp, and explanation-only display metadata (title, organizer).
- **Coordination Work Item**: Represents a durable change unit keyed uniquely by source, item identity, and version, tracking processing lifecycle (`pending`, `processing`, `done`, `incomplete`) and linking to at most one coordinator run and one meeting proposal.
- **Meeting Proposal**: Represents a source-linked scheduling recommendation containing the suggested time slot, fit/conflict rationale, compact source context references, alternative slots, source freshness metadata, and current/stale validity state.
- **Cloud Release Consent**: Represents a 15-minute, one-use, session-bound authorization tied to a single immutable prepared cloud request (payload digest, provider, model, output limit, pricing version, maximum direct charge) and its dispatch lifecycle (`prepared`, `dispatching`, `completed`, `failed`, `unknown`, `denied`, `expired`).
- **Egress Record**: Represents an entry in the authoritative cloud spending and audit ledger containing destination metadata, provider, model, cryptographic payload digest, reserved/actual charge, delivery outcome, separate charge certainty, timestamps, and scrubbed retention status.
- **Task Outcome Evaluation**: Represents a local evaluation record comparing end-to-end scheduling suggestion quality (correctness, routing/escalation accuracy) separately from formatting verification, paired with model tier, latency, peak memory, and direct cost on sanitized test scenarios.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: 100% of unchanged provider sync reconciliations complete with zero AI model invocations and zero newly created coordinator runs or proposals.
- **SC-002**: 100% of deterministic availability test scenarios (timed intervals, back-to-back boundaries, all-day, tentative, cancelled/declined, free, recurring expansions, DST transitions, stale/incomplete calendars, and unconfigured rules) either detect conflicts accurately or block proposals with a named reason.
- **SC-003**: 100% of unauthorized, denied, expired (past 15 minutes), mutated, replayed, concurrently double-submitted, nil/empty, unpriced, or over-budget cloud escalation attempts generate zero outbound cloud provider requests while keeping the session permanently local-only.
- **SC-004**: 100% of prompt-injection, malformed, refused, or empty external text inputs trigger zero unauthorized actions and never silently produce a meeting proposal or cloud request.
- **SC-005**: 100% of completed, failed, expired, interrupted, and pre-upgrade legacy cloud egress records expose zero raw private request payloads in active local storage or the user interface after cleanup finishes, while retaining cryptographic digests and non-content metadata.
- **SC-006**: 0 external write actions (sent emails, created invitations, or modified calendar entries) can be initiated or executed by the coordinator in the first release.
- **SC-007**: In end-to-end verification across desktop and mobile screen widths, a user can configure availability rules, connect a read-only source, review a source-linked meeting proposal with fit rationale and alternatives, and inspect/decide an inline cloud release preview without horizontal page scrolling and meeting all keyboard, focus, contrast, text-size, touch-target, and non-private screen-reader announcement requirements.
- **SC-008**: Sanitized comparative evaluation across labeled clear, ambiguous, conflicting, and prompt-injection fixtures measures task accuracy, missed and unnecessary escalations, latency, peak memory, and direct cost across both local tiers and approved cloud escalations prior to automating any routing threshold.

## Assumptions

- **Single Personal User & Host Environment**: The coordinator is built for a single personal user running locally on their macOS workstation; multi-user hosting, public distribution, and cloud-hosted synchronization are out of scope.
- **Local-Only Sync Window**: Synchronization runs only while the local application is running; changes occurring while the application is stopped or the computer is asleep are recovered on next startup or wake via durable cursor or snapshot reconciliation.
- **Deferred Pre-Implementation Prerequisites**: Specific email/calendar provider selection and read-only connector verification (U1), provider-quota-derived reconciliation intervals (U2), hardware benchmarking of the two-tier local cascade (U3), user-specific availability defaults beyond device time zone (U4), verified cloud provider pricing sources (U5), and task-level reliability thresholds (U6) are intentionally resolved as gated setup/evaluation steps rather than assumed in advance.
- **Existing Security Kernel Reuse**: The coordinator builds upon AgentO's existing local authentication, monotonic session-taint enforcement, tool-less quarantine pattern, cost accounting, and local dashboard rather than replacing them with separate subsystems.
- **Legacy Non-Coordinator `CLOUD_OK` Escalation Boundary**: `FR-010`'s explicit per-request cloud consent governs all Meeting Coordinator cloud invocations (whose sessions are permanently `LOCAL_ONLY`). Existing Milestone 1 non-coordinator `CLOUD_OK` router auto-escalation remains outside this feature's scope and continues enforcing per-run and daily budget caps through the unified spending ledger; extending per-request consent to non-coordinator `CLOUD_OK` runs is a separate follow-up if desired.
- **Deferred Future Capabilities**: Optional local proposal feedback/preferences (RED1), a multi-specialist personal-assistant routing platform (EXP1), and retention cleanup for the existing web-fetch tool (E9) are tracked separately in `TODOS.md` and excluded from this specification.
- **Honest Retention Scope**: Logical deletion from active local storage with best-effort storage compaction is the accepted retention boundary (RET1); erasure from user-managed external backups, OS filesystem snapshots, or residual physical media bytes is explicitly outside the system's guarantee.

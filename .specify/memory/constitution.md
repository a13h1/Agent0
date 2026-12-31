<!--
Sync Impact Report
- Version change: template (unratified) → 1.0.0
- Modified principles:
  - [PRINCIPLE_1_NAME] → I. Local-First & Deterministic-First Execution
  - [PRINCIPLE_2_NAME] → II. Monotonic Privacy Taint & Authoritative Cloud Egress Gate (NON-NEGOTIABLE)
  - [PRINCIPLE_3_NAME] → III. Defense-in-Depth Quarantine & Least-Privilege Boundaries
  - [PRINCIPLE_4_NAME] → IV. Explicit Cost Visibility & Bounded Budgets
  - [PRINCIPLE_5_NAME] → V. Glass-Box Auditability & Minimized Local Retention
- Added principles:
  - VI. Simplicity, Grouped Boundaries & Evidence-Gated Scope
- Added sections:
  - Technical & Security Constraints (replaces [SECTION_2_NAME])
  - Development Workflow & Quality Gates (replaces [SECTION_3_NAME])
- Removed sections: None
- Follow-up TODOs: None (all placeholders resolved from repository context and ratified design decisions)
-->

# AgentO Constitution

## Core Principles

### I. Local-First & Deterministic-First Execution

Deterministic checks, state diffing, and no-op paths MUST execute before any model invocation;
unchanged normalized state MUST trigger zero model calls. All interpretation and extraction MUST
default to local inference on the host Mac using the tiered local cascade (fast System 1 local
tier for validated task classes, escalating to the stronger System 2 local LLM tier only when
outside the validated profile or when deterministic validation fails). Model selection MUST choose
the lowest-cost option that meets validated task reliability and latency needs, MUST NOT select or
escalate solely on uncalibrated model self-reported confidence, and MUST NOT silently fall back to
cloud inference when a local tier fails or is unavailable.

*Rationale*: Keeps routine personal automation fast, private, and $0 model/API charge while
reserving heavier compute and cloud exceptions for genuinely ambiguous work.

### II. Monotonic Privacy Taint & Authoritative Cloud Egress Gate (NON-NEGOTIABLE)

Session sensitivity MUST enforce a monotonic lattice (`CLOUD_OK` → `LOCAL_ONLY`). Accessing any
private local workspace file or private provider data MUST permanently latch the session to
`LOCAL_ONLY` in durable SQLite storage prior to execution, and no approval or configuration flag
MAY clear or weaken that taint. ALL non-localhost model traffic MUST flow through the single
authoritative `CloudEgressGate`, which MUST re-verify session state directly from SQLite before
network I/O. Any cloud release of private data or any action with a positive expected direct charge
MUST require explicit, per-request, one-use, session-bound user consent bound to a single immutable
prepared request (exact outbound payload, provider, model, and quoted cost) expiring 15 minutes
after preview creation. Denial, expiry, mutation, unknown cost, or replay MUST block dispatch with
zero provider I/O. Cloud data-release consent MUST remain strictly separate from `L2_HIGH_IMPACT`
tool side-effect approvals.

*Rationale*: Enforces privacy as an architectural invariant in code rather than a prompt
instruction or hidden router setting.

### III. Defense-in-Depth Quarantine & Least-Privilege Boundaries

All untrusted external content (HTTP fetches, emails, calendar text, third-party tool outputs) MUST
be treated strictly as data—never executable instructions—and MUST pass through a tool-less
(`tools=[]`) local quarantine extractor producing typed domain outputs before entering planner or
coordinator context. Local extraction, parsing, or schema failures MUST surface as explicit
incomplete or error outcomes; silent success-shaped fallbacks MUST NOT generate proposals or
trigger cloud dispatch. Tool execution MUST enforce deterministic `L0_READ`, `L1_WORKSPACE_WRITE`,
and `L2_HIGH_IMPACT` risk tiers outside the LLM, with SHA-256 argument integrity binding for
`L2_HIGH_IMPACT` approvals, symlink- and traversal-hardened workspace jailing, SSRF guards on HTTP
fetch, and read-only MCP tool boundaries with pinned-server disclosure and no silent direct-API
fallback. Localhost APIs MUST enforce loopback binding (`127.0.0.1` by default), `Host`/`Origin`
validation, and `0600` local token authentication.

*Rationale*: Contains prompt injection, accidental external side effects, and local privilege
escalation behind deterministic, independently testable boundaries.

### IV. Explicit Cost Visibility & Bounded Budgets

Every model invocation MUST make the selected provider, model, and expected direct billable cost
visible prior to execution; local inference MUST be labeled as `$0 model/API charge` without
implying zero electricity or hardware cost. Integer microdollar accounting
(`1 USD = 1,000,000 microusd`) MUST enforce per-run and daily global budget caps atomically before
cloud dispatch. If cost cannot be estimated reliably, dispatch MUST fail closed. Uncertain network
deliveries (timeouts or process crashes during dispatch) MUST be recorded as `UNKNOWN` with charge
certainty tracked separately and MUST NOT be retried automatically.

*Rationale*: Eliminates surprise cloud spend, unattributed charges, and silent duplicate billable
requests.

### V. Glass-Box Auditability & Minimized Local Retention

Every run, model call, verifier result, escalation, policy decision, taint transition, and approval
MUST be recorded in SQLite (WAL mode) using tamper-evident hash-chained audit events and
content-free operational transition logs sufficient to evaluate cost, latency, and task-level
outcomes. Raw cloud egress request payloads MUST be scrubbed after dispatch completes to a
cryptographic digest plus non-content metadata, and stale preflight rows MUST be scrubbed on
startup before serving routes or background workers. Retention claims MUST remain exact: scrubbing
guarantees logical deletion from AgentO's active database and API with a best-effort WAL checkpoint
after commit, and MUST explicitly exclude external backups, filesystem snapshots, and residual
storage bytes.

*Rationale*: Preserves full operational inspectability and evidence-based model evaluation while
minimizing durable copies of sensitive personal content.

### VI. Simplicity, Grouped Boundaries & Evidence-Gated Scope

New capabilities MUST extend AgentO's existing `ToolRegistry`, `PolicyGate`, `CloudEgressGate`,
`QuarantineExtractor`, SQLite repository, and FastAPI/dashboard lifecycle; parallel approval
engines, duplicate model routers, or speculative abstraction frameworks MUST NOT be added. Provider
wire protocols MUST stay isolated inside explicit integration adapters while cross-provider logic
remains grouped behind a single coordinator boundary. Autonomous external writes, broad memory,
personalization/feedback loops, and multi-agent delegation MUST remain excluded until justified by
measured workflow evaluation evidence and explicit user approval.

*Rationale*: Keeps a personal-first macOS codebase small, auditable, and maintainable under strict
YAGNI discipline.

## Technical & Security Constraints

- **Target Environment & Stack**: Personal-first macOS application (Apple Silicon, local-first
  execution), Python 3.12+ managed via `uv`, FastAPI + Uvicorn, Pydantic v2 (`pydantic-settings`),
  `httpx`, and SQLite in WAL mode via `aiosqlite`.
- **Static Analysis & Typing**: All code in `src/` and `tests/` MUST pass `pyright` in `strict`
  mode and `ruff check .` (rules `E`, `F`, `I`, `UP`, `B`, `SIM`, `ASYNC`, `S`; 100-character line
  limit). Broad exception handlers MUST NOT convert failures into success-shaped domain results.
- **Transactional Integrity & Migrations**: Coupled state mutations (cursors, snapshots, work
  items, consent consumption, and payload scrubs) MUST commit atomically. Schema migrations MUST be
  versioned, transactional, idempotent, and fail closed before HTTP routes or background workers
  start. Single-process locking MUST prevent concurrent worker races against the same SQLite
  database.
- **Zero External Telemetry**: All traces, metrics, and evaluation logs MUST remain local to the
  user's machine. Private content and user data MUST NOT be exported to third-party telemetry or
  model-training services.

## Development Workflow & Quality Gates

- **Mandatory Pre-Merge Checks**: Every change MUST pass `uv run pytest`, `uv run ruff check .`,
  and `uv run pyright` with zero errors before merge or release.
- **Deterministic Security & Invariant Regression Proof**: Changes affecting privacy taint,
  `CloudEgressGate`, consent/approval flows, quarantine extraction, workspace jailing, SSRF guards,
  localhost auth, migrations, or sync ordering MUST add deterministic automated tests (using fake
  clocks, gated futures, local provider twins, and isolated SQLite databases—never live paid API
  calls or timing sleeps) verifying both allowed behavior and fail-closed rejection paths.
- **Evidence-Gated Model Evaluation**: Changes to local tier routing, escalation policies, or
  task-level reliability thresholds MUST be backed by sanitized fixture evaluations comparing tiers
  on identical clear, ambiguous, conflict, and prompt-injection scenarios.
- **Contract Synchronization**: Any change altering privacy guarantees, egress rules, API/UI
  contracts, or retention semantics MUST update `README.md` and corresponding spec/design documents
  in the same change set.

## Governance

This Constitution supersedes all other project practices, design notes, and ad-hoc conventions.

- **Amendment Procedure**: Any amendment MUST document the rationale, exact principle or section
  changes, and required migration or verification steps, and MUST receive explicit approval from
  the project owner before adoption.
- **Versioning Policy**: Semantic versioning (`MAJOR.MINOR.PATCH`) governs this document:
  - **MAJOR**: Backward-incompatible governance changes, principle removals, or any weakening of
    security or privacy invariants.
  - **MINOR**: Addition of a new principle or section, or materially expanded normative guidance.
  - **PATCH**: Clarifications, wording refinements, typo fixes, or non-semantic edits.
- **Compliance Review**: All feature specifications, implementation plans, task lists, and code
  reviews MUST explicitly verify compliance with every Core Principle and Technical & Security
  Constraint. Any necessary complexity MUST be justified in the feature plan's Complexity Tracking
  section. Principles marked `(NON-NEGOTIABLE)` MUST NOT be waived without a `MAJOR` constitutional
  amendment.

**Version**: 1.0.0 | **Ratified**: 2026-12-30 | **Last Amended**: 2026-12-30

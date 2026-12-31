# Contract: Dashboard UI States, Layout & Accessibility

**Feature**: `001-meeting-coordinator` | **Date**: 2026-12-30

Defines the user-facing dashboard contract extending `src/agento/api/static/index.html` per Design Review decisions D1–D7, D15–D21, D27–D28, RET1, and RED1.

---

## 1. Information Architecture & Section Order

- **No new top-level tab** (D1): Meeting coordination lives inside the existing **Run & Live Trace** workspace alongside existing tabs (Pending Approvals, Cloud Egress Ledger, Cost & Reliability).
- **Proposal-first structured workspace** (D7 / D27) — exact section order and utility headings:
  1. **Suggested meeting** (primary visual anchor; displays freshness badge or stale/incomplete banner)
  2. **Why it fits** (conflict/availability rationale, soft-conflict callouts, model tier + `$0 model/API charge` disclosure)
  3. **Source context** (compact verifiable email/calendar references; collapsible disclosure below 600px)
  4. **Other times** (alternative valid slots)
  5. **Cloud release preview** (rendered inline ONLY when cloud escalation is offered; exact outbound payload, provider, model, pricing source, maximum direct charge, 15-minute expiry countdown, one-use Approve / Decline actions)
- **No generic card mosaic**: Use card/surface containers only for interactive surfaces, never decorative wrapping.
- **No feedback controls (RED1)**: Do not render used/adjusted/not-useful buttons or preference-management controls in this release.

---

## 2. Mandatory 5-State Coverage Matrix (D4)

| Surface | Loading | Empty | Error | Success | Partial |
|---|---|---|---|---|---|
| **MCP Provider Setup** | Show connection/sync phase, read-only scope, last successful reconciliation (no counts/content) | State no provider connected; offer in-app Connect action | Name failed/unsupported MCP server; offer retry/reconnect; never suggest direct API | Show connected source, read-only tools, last successful reconciliation | Show each source independently; identify unavailable source without implying full coverage |
| **Meeting Workspace** | Show sync activity + last freshness; mark prior proposal stale while refreshing | State no relevant changes/proposals; show last check time + Connect or Availability Settings link if missing | Show MCP read/cursor/local-model failure + recovery path; never show stale proposal as current | Show proposal-first layout (`Suggested meeting` → `Why it fits` → `Source context` → `Other times`) | Identify missing/incomplete calendar or source; block or mark affected proposals incomplete |
| **Cloud Release Consent** | Show preview preparation in progress; zero provider requests sent | State cloud release not needed; render no approval controls | Explain denial, 15m expiry, mismatch, unknown price, over budget, or replay; show zero-egress outcome + refresh option | Show distinct one-use approval & dispatch result (never conflating verifier status with suggestion quality) | On timeout/crash, show explicit `UNKNOWN` state, warn of possible delivery & billing, consume consent, offer no auto-retry |
| **Cloud Egress Ledger** | Show local history loading | State no cloud requests recorded | Show migration/history error (503); never render an empty table pretending zero history | Show digest, non-content metadata, explicit `SCRUBBED` badge, and external backup/snapshot retention caveat | Block history until legacy scrub finishes; if WAL checkpoint warning exists, show non-blocking warning while keeping logical-deletion caveat; never display raw payloads |

---

## 3. Visual Tokens, Bundled Typography & Spacing (D15, D21, D28)

- **Typography**: Bundle `IBM Plex Sans` WOFF2 locally under `src/agento/api/static/fonts/` (zero third-party font network fetches). Retain existing monospace font stack strictly for IDs, SHA-256 digests, and exact preview JSON.
- **Color Palette & Contrast Fixes**:
  - Reuse existing CSS variables (`--bg`, `--panel`, `--panel-2`, `--border`, `--text`, `--muted`, `--accent`, `--green`, `--amber`, `--red`).
  - **Required contrast fixes**:
    - White text on `--accent` (previously `3.22:1`) → adjust button/accent contrast pair to `≥ 4.5:1`.
    - `--red` text on `--panel-2` (previously `4.22:1`) → adjust error text color on `--panel-2` to `≥ 4.5:1`.
  - Focus ring: visible outline with `≥ 3:1` contrast against adjacent surfaces.
  - Status meaning MUST pair color with text/icon labels (never color alone).
- **Scoped Spacing Scale (coordinator workspace only)**:
  - `8px` tight control groups, `12px` related details, `16px` inside sections, `24px` between related groups, `32px` between major sections. Do not refactor unrelated legacy tabs.

---

## 4. Responsive & Accessibility Contract (D16–D21)

- **Breakpoints**:
  - `≥ 960px`: centered reading column preserving proposal-first sequence.
  - `600px – 959px`: single column with compact source evidence.
  - `< 600px`: collapse long `Source context` into an accessible `<details>` / disclosure, wrap consent metadata cleanly, stack full-width action buttons, zero page-level horizontal scroll.
- **Navigation**: Horizontally scrollable labeled tablist on phone widths preserving text labels and active indicator (never icon-only tabs).
- **Keyboard Tablist**: Full WAI-ARIA `tablist` / `tab` / `tabpanel` pattern (`Tab` enters active tab/panel, `ArrowLeft`/`ArrowRight` move between tabs, `Home`/`End` jump to first/last tab).
- **Live Regions**:
  - Routine sync/freshness/result updates → `aria-live="polite"` mentioning source and phase only.
  - Blocking errors (auth failure, schema drift, migration failure, UNKNOWN dispatch) → `role="alert"` (`aria-live="assertive"`).
  - **Privacy invariant**: Live regions MUST NEVER automatically announce private email/event text or raw excerpts.
- **Sizing**: Body/proposal/source/consent text `≥ 16px`; interactive touch targets (tabs, buttons, disclosures, consent actions) `≥ 44×44 CSS px` on touch layouts.

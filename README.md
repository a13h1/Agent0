# AgentO — Local-First Glass-Box Personal Agent

**AgentO** is a local-first, auditable, cost-optimal personal AI agent kernel designed for Apple Silicon Macs (M3 Max 36 GB) with optional Google AI Studio (**Gemini**) cloud bursting for non-private tasks.

## Milestone 1 Capabilities

- **Monotonic Privacy Taint Tracking (`CLOUD_OK` → `LOCAL_ONLY`)**: Reading any local private tool permanently latches the session as `LOCAL_ONLY`. The defense-in-depth `CloudEgressGate` blocks any cloud API call from a tainted session and logs every single byte sent off `localhost` into `egress_ledger`.
- **Deterministic Risk-Tier Approval Gate (`L0` / `L1` / `L2`)**:
  - `L0_READ`: Auto-runs and logs.
  - `L1_WORKSPACE_WRITE`: Auto-runs strictly inside jailed `~/AgentOWorkspace` (symlink & traversal protected).
  - `L2_HIGH_IMPACT`: Durably pauses the run in SQLite (`WAITING_APPROVAL`), binds the exact canonical tool arguments with SHA-256, and resumes only after explicit user approval.
- **Hybrid Cost–Reliability Router**:
  - Defaults to **Tier 0 (`T0_FAST`, local Ollama/MLX, \$0)**.
  - Runs strict Pydantic tool-arg verification, loop/thrash circuit breaking, and context compaction.
  - Cascades to **`T0_STRONG`** (local) if tainted, or **`T1_CHEAP` (Gemini Flash)** if `CLOUD_OK` and within microdollar budget caps.
- **Prompt-Injection Quarantine**: Untrusted external tool outputs (e.g., `public_http_fetch`, SSRF-guarded) are routed through a tool-less local Tier-0 structured extractor before entering planner context.
- **Hardened Localhost API & 4-Tab Glass-Box Dashboard** (`http://127.0.0.1:7777`):
  - Enforces `127.0.0.1` bind, `Host`/`Origin` validation, and local bearer/cookie token auth (`~/.agento/auth.token`).
  - Live SSE trace viewer, Pending Approvals queue, Cloud Egress Ledger, and Cost & Reliability metrics.

## Quick Start

```bash
# 1. Install dependencies (Python 3.12+)
uv sync

# 2. Configure environment (optional Gemini API key for CLOUD_OK escalations)
cp .env.example .env

# 3. Ensure Ollama (or mlx-lm server) is running locally on 127.0.0.1:11434
ollama pull qwen3.6:35b-a3b

# 4. Run tests & static checks
uv run pytest
uv run ruff check .
uv run pyright

# 5. Start the local AgentO daemon
uv run agento
```

On startup, AgentO prints a local login URL containing your locally generated auth token (stored at `~/.agento/auth.token` with `0600` permissions) to open the dashboard at `http://127.0.0.1:7777`.

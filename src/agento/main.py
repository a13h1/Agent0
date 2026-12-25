"""CLI entrypoint for AgentO daemon."""

from __future__ import annotations

import sys

import uvicorn

from agento.api.app import create_app
from agento.api.auth import load_or_create_auth_token
from agento.config import Settings


def run() -> None:
    settings = Settings()
    if (
        settings.host not in ("127.0.0.1", "localhost")
        and not settings.allow_unsafe_non_loopback_bind
    ):
        print(
            f"Refusing to bind to non-loopback host {settings.host!r}. "
            "Set AGENTO_ALLOW_UNSAFE_NON_LOOPBACK_BIND=true to override.",
            file=sys.stderr,
        )
        raise SystemExit(2)

    token = load_or_create_auth_token(settings.auth_token_path)
    app = create_app(settings=settings, auth_token=token)

    print("──────────────────────────────────────────────────────────────")
    print(" AgentO Glass-Box Personal Agent (Milestone 1)")
    print(f" Workspace Jail : {settings.resolved_workspace_dir}")
    print(f" SQLite Ledger  : {settings.db_path}")
    print(f" Tier 0 Local   : {settings.tier0_fast_model} ({settings.local_llm_base_url})")
    gemini_status = (
        f"{settings.tier1_model} (enabled for CLOUD_OK)"
        if settings.gemini_api_key.strip()
        else "disabled (100% local mode)"
    )
    print(f" Tier 1 Gemini  : {gemini_status}")
    print(f" Open Dashboard : http://{settings.host}:{settings.port}/?token={token}")
    print("──────────────────────────────────────────────────────────────")

    uvicorn.run(app, host=settings.host, port=settings.port, log_level="info")


if __name__ == "__main__":
    run()

"""Application container and FastAPI factory with clean dependency injection."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from agento.api.auth import LocalhostSecurityMiddleware, load_or_create_auth_token
from agento.api.routes import build_router
from agento.config import Settings
from agento.core.orchestrator import AgentOrchestrator
from agento.policy.gate import PolicyGate
from agento.policy.quarantine import QuarantineExtractor
from agento.providers.base import CloudLLMProvider, LLMProvider
from agento.providers.egress_gate import CloudEgressGate
from agento.providers.gemini import GeminiProvider
from agento.providers.openai_compat import LocalOpenAICompatProvider
from agento.router.policy import HybridRouter
from agento.storage.db import Database
from agento.storage.repository import Repository
from agento.tools.registry import ToolRegistry
from agento.tools.web import register_web_tools
from agento.tools.workspace import register_workspace_tools


class AppContainer:
    """Wires together storage, tools, policy, providers, router, and orchestrator."""

    def __init__(
        self,
        *,
        settings: Settings,
        local_provider: LLMProvider | None = None,
        cloud_provider: CloudLLMProvider | None = None,
    ) -> None:
        self.settings = settings
        self.db = Database(settings.db_path)
        self.repo = Repository(self.db)

        self.registry = ToolRegistry()
        register_workspace_tools(
            self.registry,
            workspace_root=settings.resolved_workspace_dir,
            max_read_bytes=settings.max_workspace_read_bytes,
            max_write_bytes=settings.max_workspace_write_bytes,
        )
        register_web_tools(
            self.registry,
            max_bytes=settings.max_http_fetch_bytes,
            timeout_seconds=settings.http_fetch_timeout_seconds,
        )

        self.policy_gate = PolicyGate()

        self.local_provider: LLMProvider = local_provider or LocalOpenAICompatProvider(
            base_url=settings.local_llm_base_url,
            api_key=settings.local_llm_api_key,
            num_ctx=settings.tier0_num_ctx,
            timeout_seconds=settings.local_timeout_seconds,
        )

        resolved_cloud: CloudLLMProvider | None = cloud_provider
        if resolved_cloud is None and settings.gemini_api_key.strip():
            resolved_cloud = GeminiProvider(settings=settings)

        self.cloud_gate: CloudEgressGate | None = (
            CloudEgressGate(
                provider=resolved_cloud,
                repo=self.repo,
                daily_budget_microusd=settings.daily_global_budget_microusd,
            )
            if resolved_cloud is not None
            else None
        )

        self.router = HybridRouter(
            settings=settings,
            local_provider=self.local_provider,
            cloud_gate=self.cloud_gate,
            repo=self.repo,
            registry=self.registry,
        )

        self.quarantine = QuarantineExtractor(
            local_client=self.local_provider,
            model_id=settings.tier0_fast_model,
        )

        self.orchestrator = AgentOrchestrator(
            settings=settings,
            repo=self.repo,
            registry=self.registry,
            policy_gate=self.policy_gate,
            router=self.router,
            quarantine=self.quarantine,
        )

    async def start(self) -> None:
        self.settings.resolved_workspace_dir.mkdir(parents=True, exist_ok=True)
        await self.db.connect()

    async def stop(self) -> None:
        await self.db.close()

    async def check_local_health(self) -> tuple[bool, str]:
        if isinstance(self.local_provider, LocalOpenAICompatProvider):
            return await self.local_provider.health_check()
        return True, "custom_provider"


def create_app(
    *,
    settings: Settings | None = None,
    local_provider: LLMProvider | None = None,
    cloud_provider: CloudLLMProvider | None = None,
    auth_token: str | None = None,
    allow_testserver: bool = False,
) -> FastAPI:
    cfg = settings or Settings()
    token = auth_token or load_or_create_auth_token(cfg.auth_token_path)
    container = AppContainer(
        settings=cfg,
        local_provider=local_provider,
        cloud_provider=cloud_provider,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
        await container.start()
        try:
            yield
        finally:
            await container.stop()

    app = FastAPI(
        title="AgentO — Glass-Box Personal Agent",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.container = container
    app.state.auth_token = token

    app.add_middleware(
        LocalhostSecurityMiddleware,
        auth_token=token,
        allow_testserver=allow_testserver,
    )
    app.include_router(build_router())
    return app

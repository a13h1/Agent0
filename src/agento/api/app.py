"""Application container and FastAPI factory with clean dependency injection."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from agento.api.auth import LocalhostSecurityMiddleware, load_or_create_auth_token
from agento.api.routes import build_router
from agento.config import Settings
from agento.coordinator.cascade import LocalMeetingCascade
from agento.coordinator.service import MeetingCoordinator
from agento.coordinator.sync_worker import SyncWorker
from agento.core.orchestrator import AgentOrchestrator
from agento.domain.models import CoordinatorSourceRecord
from agento.domain.security import Sensitivity
from agento.mcp.client import McpClientManager, McpSourceClient
from agento.mcp.keychain import MacOSKeychainSecretStore, SecretStore
from agento.policy.gate import PolicyGate
from agento.policy.quarantine import QuarantineExtractor
from agento.providers.base import CloudLLMProvider, LLMProvider
from agento.providers.egress_gate import CloudEgressGate
from agento.providers.gemini import GeminiProvider
from agento.providers.openai_compat import LocalOpenAICompatProvider
from agento.providers.system_one import SystemOneLocalProvider
from agento.router.policy import HybridRouter
from agento.storage.db import Database
from agento.storage.lock import DataDirectoryLock
from agento.storage.migrations import (
    DEFAULT_MIGRATIONS,
    MigrationStep,
    get_applied_versions,
    run_migrations,
)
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
        process_lock: DataDirectoryLock | None = None,
        migrations: tuple[MigrationStep, ...] = DEFAULT_MIGRATIONS,
        secret_store: SecretStore | None = None,
        clock: Callable[[], datetime] | None = None,
        initial_sync_hook: Callable[[str], Awaitable[None]] | None = None,
        system1_provider: LLMProvider | None = None,
    ) -> None:
        self.settings = settings
        self._owns_lock = process_lock is None
        self.process_lock = process_lock or DataDirectoryLock(settings.resolved_data_dir)
        self._migrations = migrations
        self.clock: Callable[[], datetime] = clock or (lambda: datetime.now(UTC))
        self.db = Database(settings.db_path)
        self.repo = Repository(self.db, clock=self.clock)
        self.secret_store: SecretStore = secret_store or MacOSKeychainSecretStore()
        self.mcp_manager = McpClientManager()
        self._mcp_client_lock = asyncio.Lock()
        self.source_connect_lock = asyncio.Lock()
        self._initial_sync_hook = initial_sync_hook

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
                settings=settings,
            )
            if resolved_cloud is not None
            else None
        )
        self.scrub_migration_ready: bool = False
        self.scrub_migration_error: str | None = None
        self.wal_checkpoint_warning: str | None = None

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

        self.system1_provider: LLMProvider | None = system1_provider
        if (
            self.system1_provider is None
            and local_provider is None
            and settings.tier0_system1_base_url.strip()
        ):
            self.system1_provider = SystemOneLocalProvider(
                base_url=settings.tier0_system1_base_url,
                timeout_seconds=settings.tier0_system1_timeout_seconds,
            )

        self.local_cascade = LocalMeetingCascade(
            settings=settings,
            system1_provider=self.system1_provider,
            system2_provider=self.local_provider,
            repo=self.repo,
        )

        self.coordinator = MeetingCoordinator(
            settings=settings,
            repo=self.repo,
            quarantine=self.quarantine,
            cascade=self.local_cascade,
            client_factory=self.build_mcp_client,
            close_source=self.mcp_manager.close_source,
            clock=self.clock,
        )

        self.sync_worker = SyncWorker(
            repo=self.repo,
            mcp_manager=self.mcp_manager,
            client_factory=self.build_mcp_client,
            clock=self.clock,
            work_processor=self.coordinator.process_pending_work,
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
        if not self.process_lock.is_held:
            self.process_lock.acquire()
        try:
            await self.db.connect(initialize_schema=False)
            await run_migrations(self.db, migrations=self._migrations)
            applied_versions = await get_applied_versions(self.db)
            if 3 in applied_versions:
                await self.repo.recover_c5_dispatch_and_scrub()
                ok, warn = await self.db.wal_checkpoint("PASSIVE")
                self.wal_checkpoint_warning = None if ok else warn
                self.scrub_migration_ready = True
                self.scrub_migration_error = None
            else:
                self.scrub_migration_ready = False
                self.scrub_migration_error = "Egress scrubbing migration v3 is not applied."
            await self.sync_worker.start()
        except BaseException as exc:
            self.scrub_migration_ready = False
            self.scrub_migration_error = str(exc)
            await self.sync_worker.stop()
            await self.mcp_manager.close_all()
            await self.db.close()
            if self._owns_lock:
                self.process_lock.release()
            raise

    async def stop(self) -> None:
        try:
            await self.sync_worker.stop()
        finally:
            try:
                await self.mcp_manager.close_all()
            finally:
                try:
                    await self.db.close()
                finally:
                    if self._owns_lock:
                        self.process_lock.release()

    async def latch_coordinator_taint(self) -> None:
        """Durably latch the coordinator session to LOCAL_ONLY before any MCP call (C2)."""
        sess = await self.repo.get_or_create_coordinator_session(
            default_budget_microusd=self.settings.default_run_budget_microusd
        )
        await self.repo.latch_session_taint(sess.id, Sensitivity.LOCAL_ONLY)

    async def build_mcp_client(self, source: CoordinatorSourceRecord) -> McpSourceClient:
        """Create or retrieve an isolated stdio MCP client for one source."""
        existing = self.mcp_manager.get(source.id)
        if existing is not None:
            return existing
        async with self._mcp_client_lock:
            existing = self.mcp_manager.get(source.id)
            if existing is not None:
                return existing
            secret = await self.secret_store.get_secret("agento.mcp", source.id)
            extra_env = {"MCP_SOURCE_SECRET": secret} if secret else None
            client = McpSourceClient(
                source_id=source.id,
                launch_command=source.launch_command,
                allowed_tools=source.allowed_tools,
                max_page_bytes=source.max_page_bytes,
                taint_latch=self.latch_coordinator_taint,
                extra_env=extra_env,
            )
            self.mcp_manager.register(client)
            return client

    async def run_initial_source_connect(self, source_id: str) -> CoordinatorSourceRecord:
        """Verify/connect a newly added source via injectable hook or direct MCP handshake (US1)."""
        if self._initial_sync_hook is not None:
            await self._initial_sync_hook(source_id)
            rec = await self.repo.get_coordinator_source(source_id)
            if rec is None:
                raise RuntimeError(f"Source vanished during connect: {source_id}")
            return rec

        await self.sync_worker.sync_source_and_wait(source_id)
        rec = await self.repo.get_coordinator_source(source_id)
        if rec is None:
            raise RuntimeError(f"Source not found: {source_id}")
        return rec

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
    process_lock: DataDirectoryLock | None = None,
    secret_store: SecretStore | None = None,
    clock: Callable[[], datetime] | None = None,
    initial_sync_hook: Callable[[str], Awaitable[None]] | None = None,
    system1_provider: LLMProvider | None = None,
    container: AppContainer | None = None,
) -> FastAPI:
    cfg = settings or (container.settings if container is not None else Settings())
    token = auth_token or load_or_create_auth_token(cfg.auth_token_path)
    resolved_container = container or AppContainer(
        settings=cfg,
        local_provider=local_provider,
        cloud_provider=cloud_provider,
        process_lock=process_lock,
        secret_store=secret_store,
        clock=clock,
        initial_sync_hook=initial_sync_hook,
        system1_provider=system1_provider,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
        await resolved_container.start()
        try:
            yield
        finally:
            await resolved_container.stop()

    app = FastAPI(
        title="AgentO — Glass-Box Personal Agent",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.container = resolved_container
    app.state.auth_token = token

    app.add_middleware(
        LocalhostSecurityMiddleware,
        auth_token=token,
        allow_testserver=allow_testserver,
    )
    app.include_router(build_router())
    fonts_dir = Path(__file__).with_name("static") / "fonts"
    if fonts_dir.is_dir():
        app.mount("/static/fonts", StaticFiles(directory=str(fonts_dir)), name="static-fonts")
    return app

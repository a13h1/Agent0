"""Isolated local stdio MCP client runtime with schema pinning and taint-before-call (C2)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, cast

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client

from agento.domain.errors import (
    McpAuthError,
    McpBoundaryError,
    McpInvalidCursorError,
    McpRateLimitError,
    McpSchemaDriftError,
    McpSizeLimitError,
)
from agento.domain.security import canonical_json

TaintLatchFn = Callable[[], Awaitable[None]]

_RETRY_AFTER_RE = re.compile(r"retry_after\s*=\s*(\d+)", re.IGNORECASE)
_SAFE_ENV_KEYS = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "USER", "PYTHONUNBUFFERED")


def compute_tool_schema_sha256(input_schema: dict[str, Any]) -> str:
    """Compute canonical SHA-256 hash of an MCP tool's inputSchema."""
    return hashlib.sha256(canonical_json(input_schema).encode("utf-8")).hexdigest()


def build_minimal_subprocess_env(extra_env: dict[str, str] | None = None) -> dict[str, str]:
    """Construct a minimal environment for an MCP subprocess without leaking AgentO secrets."""
    env: dict[str, str] = {}
    for key in _SAFE_ENV_KEYS:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    if extra_env:
        for key, val in extra_env.items():
            if not key.startswith("AGENTO_"):
                env[key] = val
    return env


def _classify_tool_error(message: str) -> McpBoundaryError:
    upper = message.upper()
    if "AUTH_ERROR" in upper or "UNAUTHORIZED" in upper or "INVALID_GRANT" in upper:
        return McpAuthError("Provider authentication failed; reconnect required.")
    if "RATE_LIMIT" in upper or "429" in upper:
        match = _RETRY_AFTER_RE.search(message)
        retry_after = int(match.group(1)) if match else None
        return McpRateLimitError(
            "Provider rate limit encountered.",
            retry_after_seconds=retry_after,
        )
    if "INVALID_CURSOR" in upper or "SYNC_TOKEN_EXPIRED" in upper:
        return McpInvalidCursorError("Provider delta cursor expired; full resync required.")
    return McpBoundaryError("MCP tool call failed.")


def _unwrap_startup_error(exc: BaseException) -> BaseException:
    """Recover the real error from anyio's ExceptionGroup so drift/auth stop rules apply."""
    leaves: list[BaseException] = []
    pending: list[BaseException] = [exc]
    while pending:
        current = pending.pop(0)
        if isinstance(current, BaseExceptionGroup):
            pending.extend(cast(BaseExceptionGroup[BaseException], current).exceptions)
        else:
            leaves.append(current)
    for leaf in leaves:
        if isinstance(leaf, McpBoundaryError):
            return leaf
    for leaf in leaves:
        if not isinstance(leaf, Exception):
            return leaf
    for leaf in leaves:
        classified = _classify_tool_error(str(leaf))
        if type(classified) is not McpBoundaryError:
            return classified
    return McpBoundaryError(f"MCP server failed to start: {type(leaves[0]).__name__}.")


@dataclass
class _RpcRequest:
    kind: str  # "list_tools" | "call_tool" | "stop"
    tool_name: str = ""
    arguments: dict[str, Any] | None = None
    future: asyncio.Future[Any] | None = None


class McpSourceClient:
    """Manages one pinned local stdio MCP subprocess inside a single owning asyncio.Task.

    Opening and closing `stdio_client` and `ClientSession` in the same task guarantees clean
    anyio cancel-scope teardown without cross-task RuntimeErrors.
    """

    def __init__(
        self,
        *,
        source_id: str,
        launch_command: list[str],
        allowed_tools: dict[str, str],
        max_page_bytes: int,
        taint_latch: TaintLatchFn,
        extra_env: dict[str, str] | None = None,
        startup_timeout_seconds: float = 15.0,
        call_timeout_seconds: float = 30.0,
    ) -> None:
        if not launch_command:
            raise McpBoundaryError("Launch command must not be empty.")
        self._source_id = source_id
        self._launch_command = list(launch_command)
        self._allowed_tools = dict(allowed_tools)
        self._max_page_bytes = max_page_bytes
        self._taint_latch = taint_latch
        self._extra_env = dict(extra_env or {})
        self._startup_timeout = startup_timeout_seconds
        self._call_timeout = call_timeout_seconds

        self._queue: asyncio.Queue[_RpcRequest] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None
        self._ready: asyncio.Future[None] | None = None
        self._verified_schemas: dict[str, str] = {}

    @property
    def source_id(self) -> str:
        return self._source_id

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        """Start the stdio MCP subprocess and verify allowlisted tool schemas."""
        if self.is_running:
            return
        loop = asyncio.get_running_loop()
        self._ready = loop.create_future()
        self._task = asyncio.create_task(
            self._session_loop(),
            name=f"mcp-source-{self._source_id}",
        )
        try:
            await asyncio.wait_for(self._ready, timeout=self._startup_timeout)
        except TimeoutError as exc:
            await self.close()
            raise McpBoundaryError(
                f"MCP server for source {self._source_id} timed out during startup."
            ) from exc
        except BaseException:
            await self.close()
            raise

    async def _session_loop(self) -> None:
        params = StdioServerParameters(
            command=self._launch_command[0],
            args=self._launch_command[1:],
            env=build_minimal_subprocess_env(self._extra_env),
        )
        try:
            async with (
                stdio_client(params) as (read_stream, write_stream),
                ClientSession(read_stream, write_stream) as session,
            ):
                await session.initialize()
                await self._verify_tools(session)
                if self._ready is not None and not self._ready.done():
                    self._ready.set_result(None)

                while True:
                    req = await self._queue.get()
                    if req.kind == "stop":
                        if req.future is not None and not req.future.done():
                            req.future.set_result(None)
                        break
                    try:
                        if req.kind == "list_tools":
                            tools_res = await session.list_tools()
                            result: Any = tools_res.tools
                        elif req.kind == "call_tool":
                            # Always re-verify allowlist & schema hash before calling tool
                            await self._verify_tools(session)
                            call_res = await session.call_tool(
                                req.tool_name,
                                arguments=req.arguments or {},
                            )
                            result = call_res
                        else:
                            raise McpBoundaryError(f"Unsupported RPC kind: {req.kind}")
                    except BaseException as exc:
                        if req.future is not None and not req.future.done():
                            req.future.set_exception(exc)
                        if isinstance(exc, asyncio.CancelledError):
                            raise
                    else:
                        if req.future is not None and not req.future.done():
                            req.future.set_result(result)
        except BaseException as exc:
            if self._ready is not None and not self._ready.done():
                self._ready.set_exception(_unwrap_startup_error(exc))
            # Fail any queued waiters cleanly
            while not self._queue.empty():
                pending = self._queue.get_nowait()
                if pending.future is not None and not pending.future.done():
                    pending.future.set_exception(
                        McpBoundaryError(f"MCP session terminated for {self._source_id}.")
                    )

    async def _verify_tools(self, session: ClientSession) -> None:
        listed = await session.list_tools()
        by_name: dict[str, types.Tool] = {t.name: t for t in listed.tools}
        verified: dict[str, str] = {}
        for expected_name, expected_hash in self._allowed_tools.items():
            tool = by_name.get(expected_name)
            if tool is None:
                raise McpSchemaDriftError(
                    f"Allowlisted MCP tool '{expected_name}' is missing on source "
                    f"{self._source_id}; source disabled for review."
                )
            actual_hash = compute_tool_schema_sha256(dict(tool.inputSchema))
            if expected_hash != actual_hash:
                raise McpSchemaDriftError(
                    f"Allowlisted MCP tool '{expected_name}' schema hash changed on source "
                    f"{self._source_id}; source disabled for review."
                )
            verified[expected_name] = actual_hash
        self._verified_schemas = verified

    async def list_tool_hashes(self) -> dict[str, str]:
        """Inspect live tools from the server and return tool_name -> inputSchema SHA-256."""
        if not self.is_running:
            await self.start()
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[list[types.Tool]] = loop.create_future()
        await self._queue.put(_RpcRequest(kind="list_tools", future=fut))
        try:
            tools = await asyncio.wait_for(fut, timeout=self._call_timeout)
        except TimeoutError as exc:
            await self.close()
            raise McpBoundaryError(f"MCP list_tools timed out for {self._source_id}.") from exc
        return {t.name: compute_tool_schema_sha256(dict(t.inputSchema)) for t in tools}

    async def call_tool_text(
        self,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> tuple[str, int]:
        """Call an allowlisted MCP tool after latching LOCAL_ONLY taint and verifying size caps."""
        if tool_name not in self._allowed_tools:
            raise McpSchemaDriftError(
                f"Tool '{tool_name}' is not in the pinned allowlist for {self._source_id}."
            )

        # C2 invariant: latch LOCAL_ONLY BEFORE any MCP tool invocation; abort if latch fails.
        await self._taint_latch()

        if not self.is_running:
            await self.start()

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[types.CallToolResult] = loop.create_future()
        await self._queue.put(
            _RpcRequest(
                kind="call_tool",
                tool_name=tool_name,
                arguments=arguments,
                future=fut,
            )
        )
        try:
            result = await asyncio.wait_for(fut, timeout=self._call_timeout)
        except TimeoutError as exc:
            await self.close()
            raise McpBoundaryError(
                f"MCP tool '{tool_name}' timed out on source {self._source_id}."
            ) from exc
        except McpBoundaryError:
            raise
        except Exception as exc:
            await self.close()
            raise _classify_tool_error(str(exc)) from exc

        if result.isError:
            err_chunks = [
                c.text for c in result.content if isinstance(c, types.TextContent) and c.text
            ]
            raise _classify_tool_error(" ".join(err_chunks))

        text_chunks = [
            c.text for c in result.content if isinstance(c, types.TextContent) and c.text
        ]
        raw_text = "\n".join(text_chunks)
        byte_len = len(raw_text.encode("utf-8"))
        if byte_len > self._max_page_bytes:
            raise McpSizeLimitError(
                f"MCP response from '{tool_name}' ({byte_len} bytes) exceeded "
                f"page cap ({self._max_page_bytes} bytes)."
            )
        return raw_text, byte_len

    async def close(self) -> None:
        """Gracefully shut down the owning stdio session task."""
        task = self._task
        self._task = None
        if task is None:
            return
        if not task.done():
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[None] = loop.create_future()
            await self._queue.put(_RpcRequest(kind="stop", future=fut))
            try:
                await asyncio.wait_for(task, timeout=5.0)
            except (TimeoutError, asyncio.CancelledError):
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
        else:
            with contextlib.suppress(BaseException):
                await task


async def inspect_stdio_server_tool_schemas(
    *,
    launch_command: list[str],
    extra_env: dict[str, str] | None = None,
    timeout_seconds: float = 15.0,
) -> dict[str, dict[str, Any]]:
    """One-shot inspection of a local stdio MCP server's tool names and input schemas."""
    params = StdioServerParameters(
        command=launch_command[0],
        args=launch_command[1:],
        env=build_minimal_subprocess_env(extra_env),
    )

    async def _inspect() -> dict[str, dict[str, Any]]:
        async with (
            stdio_client(params) as (read_stream, write_stream),
            ClientSession(read_stream, write_stream) as session,
        ):
            await session.initialize()
            listed = await session.list_tools()
            return {t.name: dict(t.inputSchema) for t in listed.tools}

    try:
        return await asyncio.wait_for(_inspect(), timeout=timeout_seconds)
    except TimeoutError as exc:
        raise McpBoundaryError("Timed out inspecting local stdio MCP server tools.") from exc
    except Exception as exc:
        raise McpBoundaryError(
            f"Failed to inspect local stdio MCP server: {_unwrap_startup_error(exc)}"
        ) from exc


async def inspect_stdio_server_tool_hashes(
    *,
    launch_command: list[str],
    extra_env: dict[str, str] | None = None,
    timeout_seconds: float = 15.0,
) -> dict[str, str]:
    """One-shot inspection of a local stdio MCP server's tool names and inputSchema SHA-256s."""
    schemas = await inspect_stdio_server_tool_schemas(
        launch_command=launch_command, extra_env=extra_env, timeout_seconds=timeout_seconds
    )
    return {name: compute_tool_schema_sha256(schema) for name, schema in schemas.items()}


class McpClientManager:
    """Registry managing isolated McpSourceClient instances keyed by source_id."""

    def __init__(self) -> None:
        self._clients: dict[str, McpSourceClient] = {}

    def get(self, source_id: str) -> McpSourceClient | None:
        return self._clients.get(source_id)

    def register(self, client: McpSourceClient) -> None:
        self._clients[client.source_id] = client

    async def close_source(self, source_id: str) -> None:
        client = self._clients.pop(source_id, None)
        if client is not None:
            await client.close()

    async def close_all(self) -> None:
        source_ids = list(self._clients.keys())
        for sid in source_ids:
            await self.close_source(sid)

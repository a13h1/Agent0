"""Controllable local stdio MCP test server for deterministic AgentO testing."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any, cast

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

DEFAULT_TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "calendar_list_events": {
        "type": "object",
        "properties": {
            "window_start_utc": {"type": "string"},
            "window_end_utc": {"type": "string"},
            "cursor": {"type": ["string", "null"]},
            "page_token": {"type": ["string", "null"]},
        },
        "required": ["window_start_utc", "window_end_utc"],
        "additionalProperties": False,
    },
    "email_list_messages": {
        "type": "object",
        "properties": {
            "window_start_utc": {"type": "string"},
            "cursor": {"type": ["string", "null"]},
            "page_token": {"type": ["string", "null"]},
        },
        "required": ["window_start_utc"],
        "additionalProperties": False,
    },
    "email_get_message": {
        "type": "object",
        "properties": {
            "message_id": {"type": "string"},
        },
        "required": ["message_id"],
        "additionalProperties": False,
    },
}


def _load_scenario(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _append_call_log(scenario: dict[str, Any], entry: dict[str, Any]) -> None:
    log_path_raw = scenario.get("call_log_file")
    if not isinstance(log_path_raw, str) or not log_path_raw:
        return
    log_path = Path(log_path_raw)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True) + "\n")


async def _run_server(scenario_path: Path) -> None:
    server = Server("agento-fake-mcp")

    @server.list_tools()  # type: ignore[untyped-decorator]
    async def handle_list_tools() -> list[types.Tool]:
        scenario = _load_scenario(scenario_path)
        omit = set(scenario.get("omit_tools", []))
        overrides = dict(scenario.get("schema_override", {}))
        tools: list[types.Tool] = []
        for name, default_schema in DEFAULT_TOOL_SCHEMAS.items():
            if name in omit:
                continue
            schema = overrides.get(name, default_schema)
            tools.append(
                types.Tool(
                    name=name,
                    description=f"Fake read-only MCP tool {name}",
                    inputSchema=schema,
                )
            )
        for extra in scenario.get("extra_tools", []):
            tools.append(
                types.Tool(
                    name=str(extra["name"]),
                    description=str(extra.get("description", "extra tool")),
                    inputSchema=dict(extra.get("inputSchema", {"type": "object"})),
                )
            )
        return tools

    @server.call_tool()  # type: ignore[untyped-decorator]
    async def handle_call_tool(
        name: str, arguments: dict[str, Any] | None
    ) -> list[types.TextContent]:
        args = arguments or {}
        scenario = _load_scenario(scenario_path)
        _append_call_log(scenario, {"tool": name, "arguments": args})

        # Optional pause/release barrier for deterministic HINT1 concurrency tests
        pause_raw = scenario.get("pause")
        if isinstance(pause_raw, dict):
            pause_cfg = cast(dict[str, Any], pause_raw)
            if pause_cfg.get("tool") in (None, name):
                entered_file = pause_cfg.get("entered_file")
                release_file = pause_cfg.get("release_file")
                if isinstance(entered_file, str) and entered_file:
                    await asyncio.to_thread(Path(entered_file).write_text, "entered\n", "utf-8")
                if isinstance(release_file, str) and release_file:
                    release_path = Path(release_file)
                    while not await asyncio.to_thread(release_path.exists):  # noqa: ASYNC110
                        await asyncio.sleep(0.02)
                # Re-read scenario after release so tests can update state while paused
                scenario = _load_scenario(scenario_path)

        fault_raw = scenario.get("fault")
        fault: dict[str, Any] | None = (
            cast(dict[str, Any], fault_raw) if isinstance(fault_raw, dict) else None
        )
        if fault is not None and fault.get("tool") in (None, name):
            kind = str(fault.get("kind", ""))
            if kind == "hang":
                await asyncio.sleep(float(fault.get("seconds", 10.0)))
            elif kind == "crash":
                sys.exit(int(fault.get("exit_code", 1)))
            elif kind == "auth_error":
                raise RuntimeError("AUTH_ERROR: invalid or revoked provider token")
            elif kind == "rate_limit":
                retry_after = int(fault.get("retry_after", 30))
                raise RuntimeError(f"RATE_LIMIT_429: retry_after={retry_after}")
            elif kind == "invalid_cursor" and args.get("cursor"):
                raise RuntimeError("INVALID_CURSOR: sync token expired")
            elif kind == "oversized":
                size = int(fault.get("bytes", 200_000))
                oversized_payload: dict[str, Any] = {"events": [], "padding": "X" * size}
                return [types.TextContent(type="text", text=json.dumps(oversized_payload))]

        if name == "calendar_list_events":
            pages: list[dict[str, Any]] = list(scenario.get("calendar_pages", []))
            page_token = args.get("page_token")
            page_idx = int(page_token) if page_token is not None else 0
            if fault is not None and fault.get("kind") == "partial_page" and page_idx >= 1:
                raise RuntimeError("TRANSIENT_NETWORK: connection reset on page 2")
            page: dict[str, Any]
            if page_idx < len(pages):
                page = pages[page_idx]
            else:
                page = {
                    "sync_mode": scenario.get("sync_mode", "snapshot"),
                    "events": [],
                    "deleted_event_ids": [],
                    "next_cursor": scenario.get("next_cursor"),
                    "next_page_token": None,
                }
            return [types.TextContent(type="text", text=json.dumps(page))]

        if name == "email_list_messages":
            payload = {
                "sync_mode": scenario.get("sync_mode", "snapshot"),
                "messages": scenario.get("email_messages", []),
                "next_cursor": scenario.get("email_next_cursor"),
                "next_page_token": None,
            }
            return [types.TextContent(type="text", text=json.dumps(payload))]

        if name == "email_get_message":
            msg_id = str(args.get("message_id", ""))
            bodies: dict[str, Any] = dict(scenario.get("email_bodies", {}))
            if msg_id not in bodies:
                raise RuntimeError(f"NOT_FOUND: message {msg_id} does not exist")
            body_entry = bodies[msg_id]
            if isinstance(body_entry, str):
                payload = {"message_id": msg_id, "body": body_entry}
            else:
                payload = dict(body_entry)
            return [types.TextContent(type="text", text=json.dumps(payload))]

        raise RuntimeError(f"UNKNOWN_TOOL: {name}")

    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            server.create_initialization_options(),
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Fake stdio MCP server for AgentO tests")
    parser.add_argument("--scenario", required=True, type=Path)
    parsed = parser.parse_args()
    asyncio.run(_run_server(parsed.scenario))


if __name__ == "__main__":
    main()

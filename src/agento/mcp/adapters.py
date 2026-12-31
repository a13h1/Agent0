"""SEC1 disclosure validation and provider-neutral read-only MCP adapters (C2, E2)."""

from __future__ import annotations

import json
import re
from typing import Any, cast

from agento.domain.errors import McpBoundaryError, McpSizeLimitError
from agento.domain.models import (
    CalendarFetchResult,
    EmailFetchResult,
    EmailMessageMetadata,
    McpDisclosurePreview,
    NormalizedCalendarEventInput,
    SourceKind,
    SyncMode,
)
from agento.mcp.client import McpSourceClient

SEC1_TRUST_BOUNDARY_NOTICE = (
    "AgentO trusts this exact pinned local stdio MCP server as your integration boundary. "
    "AgentO's CloudEgressGate and provider read-only scopes do not enforce OS-level network "
    "egress restrictions on the subprocess itself."
)

# The only connector tools AgentO ever calls, per source kind
REQUIRED_TOOLS: dict[SourceKind, tuple[str, ...]] = {
    SourceKind.CALENDAR: ("calendar_list_events",),
    SourceKind.EMAIL: ("email_list_messages", "email_get_message"),
}

_UNPINNED_VERSION_TOKENS = frozenset({"latest", "next", "canary", "main", "master", "head"})
_FLOATING_NPX_PKG_RE = re.compile(r"^(@[^/\s]+/)?[^@\s]+(@(latest|next|canary))?$", re.IGNORECASE)


def validate_pinned_launch_command(launch_command: list[str], server_version: str) -> None:
    """Reject empty, remote-URL, or floating/unpinned local MCP launch commands (C2)."""
    if not launch_command or not launch_command[0].strip():
        raise McpBoundaryError("MCP launch_command must be a non-empty local command array.")
    version_clean = server_version.strip().lower()
    if not version_clean or version_clean in _UNPINNED_VERSION_TOKENS:
        raise McpBoundaryError(
            f"MCP server_version must be an exact pinned version (got {server_version!r})."
        )

    joined = " ".join(launch_command).lower()
    if "http://" in joined or "https://" in joined or "sse://" in joined:
        raise McpBoundaryError(
            "Remote HTTP/SSE MCP servers are not supported; only local stdio servers are allowed."
        )

    exe = launch_command[0].rsplit("/", 1)[-1].lower()
    if exe in ("npx", "uvx", "bunx", "pnpx"):
        pkg_args = [a for a in launch_command[1:] if not a.startswith("-")]
        if not pkg_args:
            raise McpBoundaryError(f"Unpinned {exe} command missing pinned package version.")
        pkg = pkg_args[0]
        if "@latest" in pkg.lower() or _FLOATING_NPX_PKG_RE.match(pkg):
            raise McpBoundaryError(
                f"Floating {exe} package '{pkg}' is forbidden; pin an exact version."
            )


def select_required_tools(kind: SourceKind, live_tools: dict[str, str]) -> dict[str, str]:
    """Pin only the read-only tools AgentO uses, ignoring anything else the server offers."""
    missing = [name for name in REQUIRED_TOOLS[kind] if name not in live_tools]
    if missing:
        raise McpBoundaryError(
            f"Unsupported {kind.value} MCP server: missing required tools {missing}."
        )
    return {name: live_tools[name] for name in REQUIRED_TOOLS[kind]}


def build_disclosure_preview(
    *,
    kind: SourceKind,
    display_name: str,
    publisher: str,
    server_version: str,
    launch_command: list[str],
    read_only_scopes: list[str],
    readable_data_summary: str,
    token_storage_info: str,
    allowed_tools: dict[str, str],
    pin_tools_on_connect: bool = False,
) -> McpDisclosurePreview:
    """Validate SEC1 metadata and build the mandatory pre-connect user disclosure.

    Never launches the server: with `pin_tools_on_connect`, the disclosure names the tools
    whose schemas are pinned once the user has accepted and the server may start.
    """
    validate_pinned_launch_command(launch_command, server_version)
    if not publisher.strip():
        raise McpBoundaryError("Publisher/source must be disclosed before connecting.")
    if not read_only_scopes or any(not s.strip() for s in read_only_scopes):
        raise McpBoundaryError("At least one explicit read-only provider scope is required.")
    if not readable_data_summary.strip():
        raise McpBoundaryError("Readable data scope summary must be disclosed.")
    if not token_storage_info.strip():
        raise McpBoundaryError("Token storage location must be disclosed.")
    if not allowed_tools and not pin_tools_on_connect:
        raise McpBoundaryError("At least one pinned allowlisted read-only tool is required.")

    return McpDisclosurePreview(
        kind=kind,
        display_name=display_name.strip(),
        publisher=publisher.strip(),
        server_version=server_version.strip(),
        launch_command=list(launch_command),
        read_only_scopes=[s.strip() for s in read_only_scopes],
        readable_data_summary=readable_data_summary.strip(),
        token_storage_info=token_storage_info.strip(),
        allowed_tools=dict(allowed_tools),
        tools_pinned_on_connect=[] if allowed_tools else list(REQUIRED_TOOLS[kind]),
        trust_boundary_notice=SEC1_TRUST_BOUNDARY_NOTICE,
    )


def _parse_json_object(raw_text: str, *, context: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw_text)
    except ValueError as exc:
        raise McpBoundaryError(f"Invalid JSON from MCP {context}.") from exc
    if not isinstance(parsed, dict):
        raise McpBoundaryError(f"Expected JSON object from MCP {context}.")
    return cast(dict[str, Any], parsed)


class CalendarMcpAdapter:
    """Provider-neutral read-only calendar adapter enforcing page & aggregate snapshot bounds."""

    def __init__(
        self,
        *,
        client: McpSourceClient,
        list_tool_name: str = "calendar_list_events",
        max_snapshot_bytes: int = 2_000_000,
        max_pages: int = 50,
    ) -> None:
        self._client = client
        self._list_tool = list_tool_name
        self._max_snapshot_bytes = max_snapshot_bytes
        self._max_pages = max_pages

    async def fetch_events(
        self,
        *,
        window_start_utc: str,
        window_end_utc: str,
        cursor: str | None = None,
    ) -> CalendarFetchResult:
        all_events: list[NormalizedCalendarEventInput] = []
        deleted_ids: list[str] = []
        total_bytes = 0
        page_token: str | None = None
        sync_mode = SyncMode.SNAPSHOT
        next_cursor: str | None = None

        for _ in range(self._max_pages):
            args: dict[str, Any] = {
                "window_start_utc": window_start_utc,
                "window_end_utc": window_end_utc,
                "cursor": cursor,
                "page_token": page_token,
            }
            raw_text, page_bytes = await self._client.call_tool_text(self._list_tool, args)
            total_bytes += page_bytes
            if total_bytes > self._max_snapshot_bytes:
                raise McpSizeLimitError(
                    f"Aggregate calendar snapshot ({total_bytes} bytes) exceeded "
                    f"limit ({self._max_snapshot_bytes} bytes)."
                )

            data = _parse_json_object(raw_text, context=self._list_tool)
            raw_mode = str(data.get("sync_mode", "snapshot")).lower()
            sync_mode = SyncMode.CURSOR if raw_mode == "cursor" else SyncMode.SNAPSHOT

            raw_events = data.get("events")
            if not isinstance(raw_events, list):
                raise McpBoundaryError("Calendar MCP response missing 'events' list.")
            for item in cast(list[Any], raw_events):
                if not isinstance(item, dict):
                    raise McpBoundaryError("Calendar event item must be a JSON object.")
                all_events.append(NormalizedCalendarEventInput.model_validate(item))

            raw_deleted = data.get("deleted_event_ids", [])
            if isinstance(raw_deleted, list):
                deleted_ids.extend(str(d) for d in cast(list[Any], raw_deleted))

            if data.get("next_cursor") is not None:
                next_cursor = str(data["next_cursor"])

            raw_next_token = data.get("next_page_token")
            if raw_next_token is None or str(raw_next_token) == "":
                return CalendarFetchResult(
                    sync_mode=sync_mode,
                    complete=True,
                    next_cursor=next_cursor,
                    window_start_utc=window_start_utc,
                    window_end_utc=window_end_utc,
                    events=all_events,
                    deleted_event_ids=deleted_ids,
                    total_bytes=total_bytes,
                )
            page_token = str(raw_next_token)

        raise McpSizeLimitError(
            f"Calendar sync exceeded maximum page cap ({self._max_pages} pages)."
        )


class EmailMcpAdapter:
    """Provider-neutral read-only email adapter fetching metadata lists and on-demand bodies."""

    def __init__(
        self,
        *,
        client: McpSourceClient,
        list_tool_name: str = "email_list_messages",
        get_tool_name: str = "email_get_message",
        max_snapshot_bytes: int = 1_000_000,
        max_pages: int = 25,
    ) -> None:
        self._client = client
        self._list_tool = list_tool_name
        self._get_tool = get_tool_name
        self._max_snapshot_bytes = max_snapshot_bytes
        self._max_pages = max_pages

    async def fetch_changes(
        self,
        *,
        window_start_utc: str,
        cursor: str | None = None,
    ) -> EmailFetchResult:
        messages: list[EmailMessageMetadata] = []
        total_bytes = 0
        page_token: str | None = None
        sync_mode = SyncMode.SNAPSHOT
        next_cursor: str | None = None

        for _ in range(self._max_pages):
            args: dict[str, Any] = {
                "window_start_utc": window_start_utc,
                "cursor": cursor,
                "page_token": page_token,
            }
            raw_text, page_bytes = await self._client.call_tool_text(self._list_tool, args)
            total_bytes += page_bytes
            if total_bytes > self._max_snapshot_bytes:
                raise McpSizeLimitError(
                    f"Aggregate email listing ({total_bytes} bytes) exceeded "
                    f"limit ({self._max_snapshot_bytes} bytes)."
                )

            data = _parse_json_object(raw_text, context=self._list_tool)
            raw_mode = str(data.get("sync_mode", "snapshot")).lower()
            sync_mode = SyncMode.CURSOR if raw_mode == "cursor" else SyncMode.SNAPSHOT

            raw_msgs = data.get("messages")
            if not isinstance(raw_msgs, list):
                raise McpBoundaryError("Email MCP response missing 'messages' list.")
            for item in cast(list[Any], raw_msgs):
                if not isinstance(item, dict):
                    raise McpBoundaryError("Email message metadata must be a JSON object.")
                messages.append(EmailMessageMetadata.model_validate(item))

            if data.get("next_cursor") is not None:
                next_cursor = str(data["next_cursor"])

            raw_next_token = data.get("next_page_token")
            if raw_next_token is None or str(raw_next_token) == "":
                return EmailFetchResult(
                    sync_mode=sync_mode,
                    complete=True,
                    next_cursor=next_cursor,
                    changed_messages=messages,
                    total_bytes=total_bytes,
                )
            page_token = str(raw_next_token)

        raise McpSizeLimitError(f"Email listing exceeded maximum page cap ({self._max_pages}).")

    async def fetch_message_body(self, message_id: str) -> str:
        raw_text, _ = await self._client.call_tool_text(
            self._get_tool,
            {"message_id": message_id},
        )
        data = _parse_json_object(raw_text, context=self._get_tool)
        body = data.get("body")
        if not isinstance(body, str):
            raise McpBoundaryError("Email message payload missing string 'body'.")
        return body

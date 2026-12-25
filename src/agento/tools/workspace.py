"""Jailed workspace filesystem tools with symlink and path-traversal protection."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from agento.domain.errors import WorkspaceJailError
from agento.domain.security import RiskTier, Sensitivity, TrustLevel
from agento.tools.registry import ToolDefinition, ToolRegistry


def resolve_jailed_path(workspace_root: Path, rel_path: str) -> Path:
    """Resolve a user-supplied relative path strictly inside workspace_root.

    Blocks absolute paths, null bytes, '..' traversals, and symlinks escaping the jail.
    """
    if "\x00" in rel_path:
        raise WorkspaceJailError("Null byte not allowed in path.")
    cleaned = rel_path.strip()
    if not cleaned:
        cleaned = "."
    candidate = Path(cleaned)
    if candidate.is_absolute():
        raise WorkspaceJailError(f"Absolute paths are forbidden: {rel_path}")

    root = workspace_root.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)

    joined = root / candidate
    # Check every existing ancestor and the target itself via resolve()
    resolved = joined.resolve()
    if not resolved.is_relative_to(root):
        raise WorkspaceJailError(f"Path escapes workspace jail: {rel_path}")
    return resolved


class WorkspaceListArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subpath: str = Field(default=".", description="Relative directory inside workspace to list.")


class WorkspaceReadArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(..., min_length=1, description="Relative file path inside workspace to read.")


class WorkspaceWriteDraftArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(..., min_length=1, description="Relative file path inside workspace.")
    content: str = Field(..., description="UTF-8 text content to write.")


class WorkspaceDeleteArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(
        ..., min_length=1, description="Relative file path inside workspace to delete."
    )
    reason: str = Field(
        ..., min_length=3, description="Short explanation of why deletion is needed."
    )


def register_workspace_tools(
    registry: ToolRegistry,
    *,
    workspace_root: Path,
    max_read_bytes: int = 256 * 1024,
    max_write_bytes: int = 512 * 1024,
) -> None:
    """Register the 4 jailed workspace tools covering L0, L1, and L2 risk tiers."""
    root = workspace_root.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)

    async def handle_list(args: BaseModel) -> str:
        assert isinstance(args, WorkspaceListArgs)
        target = resolve_jailed_path(root, args.subpath)
        if not target.exists():
            raise FileNotFoundError(f"Directory does not exist: {args.subpath}")
        if not target.is_dir():
            raise NotADirectoryError(f"Not a directory: {args.subpath}")
        entries: list[str] = []
        for item in sorted(target.iterdir(), key=lambda p: p.name):
            # Ensure even listed symlinks don't leak external info
            try:
                resolved = item.resolve()
                if not resolved.is_relative_to(root):
                    continue
            except OSError:
                continue
            rel = item.relative_to(root)
            kind = "dir" if item.is_dir() else f"file ({item.stat().st_size} bytes)"
            entries.append(f"{rel} [{kind}]")
        return "\n".join(entries) if entries else "(empty workspace directory)"

    async def handle_read(args: BaseModel) -> str:
        assert isinstance(args, WorkspaceReadArgs)
        target = resolve_jailed_path(root, args.path)
        if not target.exists() or not target.is_file():
            raise FileNotFoundError(f"File not found: {args.path}")
        size = target.stat().st_size
        if size > max_read_bytes:
            raise WorkspaceJailError(
                f"File exceeds max_read_bytes ({size} > {max_read_bytes}): {args.path}"
            )
        return target.read_text(encoding="utf-8", errors="replace")

    async def handle_write_draft(args: BaseModel) -> str:
        assert isinstance(args, WorkspaceWriteDraftArgs)
        encoded = args.content.encode("utf-8")
        if len(encoded) > max_write_bytes:
            raise WorkspaceJailError(
                f"Content exceeds max_write_bytes ({len(encoded)} > {max_write_bytes})"
            )
        target = resolve_jailed_path(root, args.path)
        target.parent.mkdir(parents=True, exist_ok=True)
        # Re-verify after parent creation in case of race/symlink
        if not target.resolve().is_relative_to(root):
            raise WorkspaceJailError(f"Resolved write target escapes jail: {args.path}")
        target.write_text(args.content, encoding="utf-8")
        return f"Wrote {len(encoded)} bytes to {target.relative_to(root)}"

    async def handle_delete(args: BaseModel) -> str:
        assert isinstance(args, WorkspaceDeleteArgs)
        target = resolve_jailed_path(root, args.path)
        if not target.exists():
            raise FileNotFoundError(f"File not found: {args.path}")
        if target.is_dir():
            raise WorkspaceJailError("Deleting directories is not permitted; specify a file.")
        rel = target.relative_to(root)
        target.unlink()
        return f"Deleted file: {rel}"

    def preview_delete(args: BaseModel) -> str:
        assert isinstance(args, WorkspaceDeleteArgs)
        try:
            target = resolve_jailed_path(root, args.path)
        except WorkspaceJailError as exc:
            return f"BLOCKED JAIL VIOLATION: {exc}"
        if not target.exists():
            return f"DELETE {args.path} (file currently does not exist)\nReason: {args.reason}"
        size = target.stat().st_size
        snippet = target.read_text(encoding="utf-8", errors="replace")[:300]
        return (
            f"DELETE FILE: {target.relative_to(root)} ({size} bytes)\n"
            f"Reason: {args.reason}\n"
            f"--- First 300 chars ---\n{snippet}"
        )

    registry.register(
        ToolDefinition(
            name="workspace_list",
            description="List files and subdirectories inside the jailed AgentO workspace.",
            args_model=WorkspaceListArgs,
            risk_tier=RiskTier.L0_READ,
            sensitivity=Sensitivity.LOCAL_ONLY,
            trust_level=TrustLevel.TRUSTED_USER,
            handler=handle_list,
            tags=("files", "workspace", "list", "directory"),
        )
    )
    registry.register(
        ToolDefinition(
            name="workspace_read",
            description="Read a UTF-8 text file from inside the jailed AgentO workspace.",
            args_model=WorkspaceReadArgs,
            risk_tier=RiskTier.L0_READ,
            sensitivity=Sensitivity.LOCAL_ONLY,
            trust_level=TrustLevel.TRUSTED_USER,
            handler=handle_read,
            tags=("files", "workspace", "read", "note", "document"),
        )
    )
    registry.register(
        ToolDefinition(
            name="workspace_write_draft",
            description="Create or overwrite a draft text file inside the jailed AgentO workspace.",
            args_model=WorkspaceWriteDraftArgs,
            risk_tier=RiskTier.L1_WORKSPACE_WRITE,
            sensitivity=Sensitivity.LOCAL_ONLY,
            trust_level=TrustLevel.TRUSTED_USER,
            handler=handle_write_draft,
            tags=("files", "workspace", "write", "draft", "save"),
        )
    )
    registry.register(
        ToolDefinition(
            name="workspace_delete",
            description=(
                "Permanently delete a single file inside the jailed AgentO workspace "
                "(requires user approval)."
            ),
            args_model=WorkspaceDeleteArgs,
            risk_tier=RiskTier.L2_HIGH_IMPACT,
            sensitivity=Sensitivity.LOCAL_ONLY,
            trust_level=TrustLevel.TRUSTED_USER,
            handler=handle_delete,
            preview_fn=preview_delete,
            tags=("files", "workspace", "delete", "remove"),
        )
    )

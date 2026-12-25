"""Tests proving workspace tools strictly enforce the filesystem jail."""

from __future__ import annotations

from pathlib import Path

import pytest

from agento.domain.errors import WorkspaceJailError
from agento.tools.workspace import resolve_jailed_path


def test_workspace_jail_allows_nested_relative_paths(tmp_path: Path) -> None:
    jail = tmp_path / "jail"
    jail.mkdir()
    resolved = resolve_jailed_path(jail, "notes/2026/summary.md")
    assert resolved.is_relative_to(jail.resolve())


@pytest.mark.parametrize(
    "bad_path",
    [
        "../outside.txt",
        "subdir/../../outside.txt",
        "/etc/hosts",
        "/Users/abhishek/.ssh/id_rsa",
        "bad\x00name.txt",
    ],
)
def test_workspace_jail_blocks_traversal_and_absolute_paths(tmp_path: Path, bad_path: str) -> None:
    jail = tmp_path / "jail"
    jail.mkdir()
    with pytest.raises(WorkspaceJailError):
        resolve_jailed_path(jail, bad_path)


def test_workspace_jail_blocks_escaping_symlink(tmp_path: Path) -> None:
    jail = tmp_path / "jail"
    jail.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("secret", encoding="utf-8")

    escape_link = jail / "innocent.txt"
    escape_link.symlink_to(outside)

    with pytest.raises(WorkspaceJailError):
        resolve_jailed_path(jail, "innocent.txt")

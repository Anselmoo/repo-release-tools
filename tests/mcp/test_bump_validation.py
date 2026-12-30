"""``rrt_bump`` checks every version group before it writes one (issue #271 F25)."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("fastmcp", reason="[mcp] extra not installed")
from repo_fixtures import commit_as, init_git_repo

from repo_release_tools.config import RrtConfig, VersionGroup, VersionTarget
from repo_release_tools.mcp.tools.version_tools import register


def _bump_tool() -> Any:
    """Return the undecorated ``rrt_bump`` function."""
    tools: dict[str, Any] = {}
    mcp = MagicMock()
    mcp.tool = lambda **_: lambda fn: tools.setdefault(fn.__name__, fn)
    register(mcp)
    return tools["rrt_bump"]


def _group(root: Path, name: str, filename: str, kind: str) -> VersionGroup:
    """Return a version group *name* with one target."""
    return VersionGroup(
        name=name,
        release_branch=f"release/{name}/v{{version}}",
        changelog_file=root / "CHANGELOG.md",
        lock_command=[],
        generated_files=[],
        version_targets=[VersionTarget(path=root / filename, kind=kind)],
    )


@pytest.mark.parametrize("dry_run", [True, False])
def test_rrt_bump_writes_no_group_when_one_cannot_be_written(tmp_path: Path, dry_run: bool) -> None:
    init_git_repo(tmp_path, branch="main")
    (tmp_path / "package.json").write_text('{"version": "1.0.0"}\n', encoding="utf-8")
    package = {"registryType": "oci", "identifier": "ghcr.io/x/y:latest"}
    server = json.dumps({"version": "1.0.0", "packages": [package]})
    (tmp_path / "server.json").write_text(server, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    commit_as(tmp_path, "chore: start")
    groups = [
        _group(tmp_path, "app", "package.json", "package_json"),
        _group(tmp_path, "server", "server.json", "mcp_server_json"),
    ]
    config = RrtConfig(root=tmp_path, config_file=tmp_path / ".rrt.toml", version_groups=groups)
    ctx = MagicMock()
    ctx.lifespan_context = {"root": tmp_path, "config": config}
    ctx.info = AsyncMock()
    ctx.report_progress = AsyncMock()

    app, server_result = asyncio.run(_bump_tool()(ctx, level="patch", dry_run=dry_run))

    assert "'ghcr.io/x/y:latest'" in server_result.error
    assert "Not bumped" in app.error
    assert "'server'" in app.error
    assert not app.applied
    for command in (["status", "--porcelain"], ["branch", "--list", "release/*"]):
        out = subprocess.run(["git", *command], cwd=tmp_path, capture_output=True, text=True)
        assert out.stdout == ""

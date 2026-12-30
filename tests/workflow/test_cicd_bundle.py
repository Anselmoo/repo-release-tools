"""The ``.mcpb`` bundle starts the MCP server in the version that it was built for."""

from __future__ import annotations

import os
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]


def _bundle_step() -> dict[str, Any]:
    workflow = yaml.safe_load((ROOT / ".github/workflows/cicd.yml").read_text(encoding="utf-8"))
    [step] = [
        step
        for step in workflow["jobs"]["build-mcpb"]["steps"]
        if step["name"] == "Build .mcpb bundle"
    ]
    return step


def _bundle_command(directory: Path) -> list[str]:
    """Run the step with a stand-in for ``uvx`` and return the arguments it receives."""
    (directory / "dist").mkdir()
    for name in (
        "repo_release_tools-2.1.0rc1-py3-none-any.whl",
        "repo_release_tools-2.1.0rc1.tar.gz",
    ):
        (directory / "dist" / name).touch()
    uvx = directory / "bin" / "uvx"
    uvx.parent.mkdir()
    uvx.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n', encoding="utf-8")
    uvx.chmod(0o755)
    result = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", _bundle_step()["run"]],
        cwd=directory,
        env={**os.environ, "PATH": f"{uvx.parent}{os.pathsep}{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.splitlines()


def test_bundle_starts_the_mcp_server_of_its_own_version(tmp_path: Path) -> None:
    """Without these options it starts the rrt command line of the newest final release."""
    arguments = _bundle_command(tmp_path)

    def option(name: str) -> str:
        return arguments[arguments.index(name) + 1]

    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["scripts"][option("--entry-script")] == "repo_release_tools.mcp.server:main"
    assert option("--extra") == "mcp"
    assert option("--extra") in project["optional-dependencies"]
    assert option("--pin") == "2.1.0rc1"


def test_bundle_tool_is_pinned(tmp_path: Path) -> None:
    """The bundle is published, so the tool that writes it must not change by itself."""
    arguments = _bundle_command(tmp_path)
    assert arguments[0] == "--from"
    assert arguments[1].startswith("mcp2mcpb==")

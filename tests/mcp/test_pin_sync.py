"""MCP parity for ``pin_policy`` and ``pin_sync`` (issue #271 F24, decision D-6)."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("fastmcp", reason="[mcp] extra not installed")
from repo_fixtures import commit_as, init_git_repo

from repo_release_tools.config import PinTarget, RrtConfig, VersionGroup, VersionTarget
from repo_release_tools.mcp.tools.release_tools import register as register_release
from repo_release_tools.mcp.tools.version_tools import register as register_version

PATTERN = r"(app@v)(\d+\.\d+\.\d+)()"


class _CaptureMCP:
    """Collects the functions registered as MCP tools."""

    def __init__(self) -> None:
        self._tools: dict[str, Any] = {}

    def tool(self, *_args: Any, **_kwargs: Any) -> Any:
        def decorator(fn: Any) -> Any:
            self._tools[fn.__name__] = fn
            return fn

        return decorator


def _ctx(root: Path, config: RrtConfig) -> MagicMock:
    ctx = MagicMock()
    ctx.lifespan_context = {"root": root, "config": config}
    ctx.info = AsyncMock()
    ctx.report_progress = AsyncMock()
    return ctx


def _config(root: Path, *, version: str, pin: str, policy: str | None = None) -> RrtConfig:
    """Write a project at *version* with one pin and return its config."""
    (root / "package.json").write_text(f'{{"version": "{version}"}}\n', encoding="utf-8")
    (root / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [Unreleased]\n\n### Added\n\n- x\n", encoding="utf-8"
    )
    (root / "README.md").write_text(f"app@v{pin}.\n", encoding="utf-8")
    group = VersionGroup(
        name="default",
        release_branch="release/v{version}",
        changelog_file=root / "CHANGELOG.md",
        lock_command=[],
        generated_files=[],
        version_targets=[VersionTarget(path=root / "package.json", kind="package_json")],
    )
    return RrtConfig(
        root=root,
        config_file=root / ".rrt.toml",
        version_groups=[group],
        global_pin_targets=[PinTarget(root / "README.md", PATTERN, policy)],
    )


def _tools() -> dict[str, Any]:
    mcp = _CaptureMCP()
    register_version(mcp)  # ty: ignore[invalid-argument-type]
    register_release(mcp)  # ty: ignore[invalid-argument-type]
    return mcp._tools


@pytest.mark.parametrize(
    ("level", "pin_sync", "policy", "expected"),
    [
        ("rc", None, None, "1.18.0"),
        ("rc", None, "all", "1.18.1-rc.1"),
        ("rc", True, None, "1.18.1-rc.1"),
        ("rc", False, "all", "1.18.0"),
        ("patch", None, None, "1.18.1"),
        ("patch", False, None, "1.18.0"),
    ],
)
def test_rrt_bump_pin_sync_overrides_the_policy(
    tmp_path: Path, level: str, pin_sync: bool | None, policy: str | None, expected: str
) -> None:
    init_git_repo(tmp_path, branch="main")
    config = _config(tmp_path, version="1.18.0", pin="1.18.0", policy=policy)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    commit_as(tmp_path, "chore: seed")
    ctx = _ctx(tmp_path, config=config)

    async def _run(dry_run: bool) -> Any:
        return await _tools()["rrt_bump"](ctx, level=level, dry_run=dry_run, pin_sync=pin_sync)

    preview = asyncio.run(_run(True))[0]
    assert (tmp_path / "README.md").read_text(encoding="utf-8") == "app@v1.18.0.\n"
    result = asyncio.run(_run(False))[0]
    assert result.error is None
    assert (tmp_path / "README.md").read_text(encoding="utf-8") == f"app@v{expected}.\n"
    assert ("README.md" in result.changed_paths) is (expected != "1.18.0")
    assert preview.changed_paths == result.changed_paths


@pytest.mark.parametrize(
    ("version", "pin", "policy", "drift"),
    [
        ("1.19.0", "1.19.0-rc.2-rc.1", None, True),
        ("1.19.0-rc.2", "1.19.0-rc.2-rc.1", None, True),
        ("1.19.0-rc.2", "1.18.0", None, False),
        ("1.19.0-rc.2", "1.18.0", "all", True),
    ],
)
def test_rrt_release_check_uses_the_same_pin_decision(
    tmp_path: Path, version: str, pin: str, policy: str | None, drift: bool
) -> None:
    config = _config(tmp_path, version=version, pin=pin, policy=policy)
    result = _tools()["rrt_release_check"](_ctx(tmp_path, config=config))
    entry = next(e for e in result.groups[0].entries if e.message.startswith("README.md"))
    assert ("drift" in entry.message) is drift
    assert entry.severity == ("warning" if drift else "ok")


def test_dead_pin_target_is_reported_by_both_tools(tmp_path: Path) -> None:
    """Issue #271 F31: `rrt_release_check` warns, `rrt_bump` refuses under the error policy."""
    init_git_repo(tmp_path, branch="main")
    config = _config(tmp_path, version="1.18.0", pin="1.18.0")
    (tmp_path / "README.md").write_text("no pin here\n", encoding="utf-8")
    ctx = _ctx(tmp_path, config)
    message = "README.md: pin target matched 0 pins across 1 file"

    check = _tools()["rrt_release_check"](ctx)
    [entry] = [e for e in check.groups[0].entries if "matched 0 pins" in e.message]
    assert (entry.message.endswith(message), entry.ok, entry.severity) == (True, True, "warning")
    assert check.all_ok

    [result] = asyncio.run(_tools()["rrt_bump"](ctx, level="patch", dry_run=True))
    assert message in result.error

"""Tests for all MCP tool registrations (tools/*.py and tools/__init__.py)."""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import subprocess
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

pytest.importorskip("fastmcp", reason="[mcp] extra not installed")

from repo_release_tools.config import (
    ArtifactProtection,
    EolConfig,
    PinTarget,
    RrtConfig,
    VersionGroup,
    VersionTarget,
    load_or_autodetect_config,
)
from repo_release_tools.conventions import TypeRegistry
from repo_release_tools.eol import EolRecord
from repo_release_tools.mcp.models import (
    BranchResult,
    BranchValidationResult,
    ChangelogResponse,
    CommitValidationResult,
    ConfigError,
    DocsCheckResponse,
    DoctorResponse,
    EolResponse,
    FolderCheckResponse,
    LockError,
    PublishSnapshotResult,
    ReleaseCheckResponse,
    SyncCheckResponse,
)
from repo_release_tools.mcp.tools import publish_tools, register_tools
from repo_release_tools.mcp.tools.changelog_tools import register as register_changelog
from repo_release_tools.mcp.tools.config_tools import _path_to_str
from repo_release_tools.mcp.tools.config_tools import register as register_config
from repo_release_tools.mcp.tools.docs_tools import register as register_docs
from repo_release_tools.mcp.tools.eol_tools import register as register_eol
from repo_release_tools.mcp.tools.folder_tools import register as register_folder
from repo_release_tools.mcp.tools.git_tools import register as register_git
from repo_release_tools.mcp.tools.lock_tools import register as register_locks
from repo_release_tools.mcp.tools.publish_tools import register as register_publish
from repo_release_tools.mcp.tools.release_tools import register as register_release
from repo_release_tools.mcp.tools.sync_tools import register as register_sync
from repo_release_tools.mcp.tools.validation_tools import register as register_validation
from repo_release_tools.mcp.tools.version_tools import register as register_version

pytestmark = pytest.mark.mcp


# ── shared ────────────────────────────────────────────────────────────────────


class _CaptureMCP:
    def __init__(self) -> None:
        self._tools: dict[str, Any] = {}

    def tool(self, *args: Any, **kwargs: Any) -> Any:
        def decorator(fn: Any) -> Any:
            self._tools[fn.__name__] = fn
            return fn

        return decorator


def _ctx(tmp_path: Path, config: Any = None) -> MagicMock:
    ctx = MagicMock()
    ctx.lifespan_context = {"root": tmp_path, "config": config}
    ctx.info = AsyncMock()
    ctx.warning = AsyncMock()
    ctx.report_progress = AsyncMock()
    return ctx


# ── register_tools ────────────────────────────────────────────────────────────


def test_register_tools_all_present() -> None:
    mcp = _CaptureMCP()
    register_tools(mcp)  # ty: ignore[invalid-argument-type]
    expected = {
        "rrt_config",
        "rrt_doctor",
        "rrt_health",
        "rrt_drift",
        "rrt_tree",
        "rrt_artifacts",
        "rrt_version",
        "rrt_bump",
        "rrt_validate_branch",
        "rrt_validate_commit",
        "rrt_changelog",
        "rrt_branch_new",
        "rrt_eol",
        "rrt_release_check",
        "rrt_release_verify",
        "rrt_release_preflight",
        "rrt_sync_check",
        "rrt_folder_check",
        "rrt_arch_check",
        "rrt_docs_check",
        "rrt_git_dirty_tree",
        "rrt_git_commits_since",
        "rrt_git_land",
        "rrt_git_catch_up",
        "rrt_gate_run",
        "rrt_tree_board",
    }
    assert expected <= set(mcp._tools.keys())


# ── config_tools._path_to_str ─────────────────────────────────────────────────


def test_path_to_str_config_path() -> None:
    assert _path_to_str(Path("/tmp")) == "/tmp"


def test_path_to_str_config_dict() -> None:
    assert _path_to_str({"k": Path("/x")}) == {"k": "/x"}


def test_path_to_str_config_list() -> None:
    assert _path_to_str([Path("/a"), "b"]) == ["/a", "b"]


def test_path_to_str_config_tuple() -> None:
    assert _path_to_str((Path("/a"),)) == ["/a"]


def test_path_to_str_config_primitive() -> None:
    assert _path_to_str(99) == 99


# ── rrt_config ────────────────────────────────────────────────────────────────


def test_rrt_config_config_error(tmp_path: Path) -> None:
    mcp = _CaptureMCP()
    register_config(mcp)  # ty: ignore[invalid-argument-type]
    ctx = _ctx(tmp_path, config=None)
    ctx.lifespan_context["config_error"] = "bad TOML"
    result = mcp._tools["rrt_config"](ctx)
    assert isinstance(result, ConfigError)
    assert "bad TOML" in result.error


def test_rrt_config_no_config(tmp_path: Path) -> None:
    mcp = _CaptureMCP()
    register_config(mcp)  # ty: ignore[invalid-argument-type]
    ctx = _ctx(tmp_path, config=None)
    result = mcp._tools["rrt_config"](ctx)
    assert isinstance(result, ConfigError)


def test_rrt_config_success(tmp_path: Path) -> None:
    mcp = _CaptureMCP()
    register_config(mcp)  # ty: ignore[invalid-argument-type]
    mock_config = MagicMock()
    ctx = _ctx(tmp_path, config=mock_config)
    with patch(
        "repo_release_tools.mcp.tools.config_tools.asdict", return_value={"version": "1.0.0"}
    ):
        result = mcp._tools["rrt_config"](ctx)
    assert isinstance(result, dict)


def test_rrt_config_exposes_resolved_prerelease_base_per_group(tmp_path: Path) -> None:
    """rrt_config returns each group's resolved prerelease_base (decision D-1)."""
    from repo_release_tools.config import load_config

    (tmp_path / ".rrt.toml").write_text(
        """\
[tool.rrt]
prerelease_base = "minor"
default_group = "python"

[[tool.rrt.version_groups]]
name = "python"

[[tool.rrt.version_groups.version_targets]]
path = "pyproject.toml"
kind = "pep621"

[[tool.rrt.version_groups]]
name = "web"
prerelease_base = "auto"

[[tool.rrt.version_groups.version_targets]]
path = "package.json"
kind = "package_json"
""",
        encoding="utf-8",
    )
    mcp = _CaptureMCP()
    register_config(mcp)  # ty: ignore[invalid-argument-type]
    ctx = _ctx(tmp_path, config=load_config(tmp_path))

    result = mcp._tools["rrt_config"](ctx)

    assert isinstance(result, dict)
    bases = {group["name"]: group["prerelease_base"] for group in result["version_groups"]}
    assert bases == {"python": "minor", "web": "auto"}


def test_rrt_config_error(tmp_path: Path) -> None:
    mcp = _CaptureMCP()
    register_config(mcp)  # ty: ignore[invalid-argument-type]
    mock_config = MagicMock()  # Not a dataclass → asdict() raises TypeError → ConfigError
    ctx = _ctx(tmp_path, config=mock_config)
    with patch("repo_release_tools.mcp.tools.config_tools.asdict", side_effect=Exception("boom")):
        result = mcp._tools["rrt_config"](ctx)
    assert isinstance(result, ConfigError)


# ── rrt_doctor ────────────────────────────────────────────────────────────────


def test_rrt_doctor(tmp_path: Path) -> None:
    mcp = _CaptureMCP()
    register_config(mcp)  # ty: ignore[invalid-argument-type]
    ctx = _ctx(tmp_path)
    ok_check = ("all good", True, "ok")
    hook_checks = {"pre_commit": ok_check, "lefthook": ok_check, "husky": ok_check}
    with (
        patch(
            "repo_release_tools.commands.doctor._check_hook_integrations", return_value=hook_checks
        ),
        patch("repo_release_tools.commands.doctor._check_github_workflows", return_value=ok_check),
        patch(
            "repo_release_tools.commands.doctor._check_artifact_protection", return_value=ok_check
        ),
    ):
        result = mcp._tools["rrt_doctor"](ctx)
    assert isinstance(result, DoctorResponse)
    assert result.pre_commit.ok
    assert result.artifact_protection.ok


def test_rrt_doctor_artifact_protection_fail(tmp_path: Path) -> None:
    """`rrt_doctor` surfaces a failing artifact-protection lens, not just a passing one."""
    mcp = _CaptureMCP()
    register_config(mcp)  # ty: ignore[invalid-argument-type]
    ctx = _ctx(tmp_path)
    ok_check = ("all good", True, "ok")
    hook_checks = {"pre_commit": ok_check, "lefthook": ok_check, "husky": ok_check}
    fail_check = ("undeclared fetch: .gitlab-ci.yml:3", False, "error")
    with (
        patch(
            "repo_release_tools.commands.doctor._check_hook_integrations", return_value=hook_checks
        ),
        patch("repo_release_tools.commands.doctor._check_github_workflows", return_value=ok_check),
        patch(
            "repo_release_tools.commands.doctor._check_artifact_protection",
            return_value=fail_check,
        ),
    ):
        result = mcp._tools["rrt_doctor"](ctx)
    assert isinstance(result, DoctorResponse)
    assert result.artifact_protection.ok is False
    assert result.artifact_protection.severity == "error"
    assert "gitlab-ci.yml:3" in result.artifact_protection.message


def test_rrt_doctor_config_error(tmp_path: Path) -> None:
    """An invalid `[tool.rrt]` config returns `ConfigError`, matching `rrt_config`'s convention."""
    mcp = _CaptureMCP()
    register_config(mcp)  # ty: ignore[invalid-argument-type]
    ctx = _ctx(tmp_path, config=None)
    ctx.lifespan_context["config_error"] = "bad TOML"
    result = mcp._tools["rrt_doctor"](ctx)
    assert isinstance(result, ConfigError)
    assert "bad TOML" in result.error


def test_rrt_doctor_reuses_cli_artifact_protection_lens(tmp_path: Path) -> None:
    """`rrt_doctor` calls the real CLI lens rather than reimplementing the join logic.

    Exercises `_check_artifact_protection` end-to-end (unmocked): an undeclared
    cross-pipeline CI fetch with no matching `[tool.rrt.artifact_protection.consumed]`
    entry must surface through the MCP surface exactly as it does on the CLI, including
    the file:line evidence and the ready-to-paste TOML block.
    """
    (tmp_path / ".gitlab-ci.yml").write_text(
        "build:docs:\n"
        "  script:\n"
        '    - curl "https://example.com/api/v4/projects/1/jobs/artifacts/main/raw/'
        'artifacts/manifest.json?job=build:report_html:bundle" --output out.json\n',
        encoding="utf-8",
    )
    target = VersionTarget(path=tmp_path / "pyproject.toml", kind="pep621")
    group = VersionGroup(
        name="default",
        release_branch="release/v{version}",
        changelog_file=tmp_path / "CHANGELOG.md",
        lock_command=[],
        generated_files=[],
        version_targets=[target],
    )
    config = RrtConfig(
        root=tmp_path,
        config_file=tmp_path / "pyproject.toml",
        version_groups=[group],
        default_group_name="default",
        artifact_protection=ArtifactProtection(consumed=()),
    )
    mcp = _CaptureMCP()
    register_config(mcp)  # ty: ignore[invalid-argument-type]
    ctx = _ctx(tmp_path, config=config)

    result = mcp._tools["rrt_doctor"](ctx)

    assert isinstance(result, DoctorResponse)
    assert result.artifact_protection.ok is False
    assert result.artifact_protection.severity == "error"
    assert ".gitlab-ci.yml:3" in result.artifact_protection.message
    assert "[[tool.rrt.artifact_protection.consumed]]" in result.artifact_protection.message


# ── lock tools ────────────────────────────────────────────────────────────────


def _lock_tools(tmp_path: Path) -> dict[str, Any]:
    mcp = _CaptureMCP()
    register_locks(mcp)  # ty: ignore[invalid-argument-type]
    return mcp._tools


def test_rrt_health_empty(tmp_path: Path) -> None:
    tools = _lock_tools(tmp_path)
    ctx = _ctx(tmp_path)
    with patch("repo_release_tools.state.read_lock", return_value={}):
        result = tools["rrt_health"](ctx)
    assert "error" in result


def test_rrt_health_data(tmp_path: Path) -> None:
    tools = _lock_tools(tmp_path)
    ctx = _ctx(tmp_path)
    data = {"checks": {"lint": {"status": "ok"}}}
    with patch("repo_release_tools.state.read_lock", return_value=data):
        result = tools["rrt_health"](ctx)
    assert "checks" in result


def test_rrt_drift_empty(tmp_path: Path) -> None:
    tools = _lock_tools(tmp_path)
    ctx = _ctx(tmp_path)
    with patch("repo_release_tools.state.read_lock", return_value={}):
        result = tools["rrt_drift"](ctx)
    assert "error" in result


def test_rrt_drift_data(tmp_path: Path) -> None:
    tools = _lock_tools(tmp_path)
    ctx = _ctx(tmp_path)
    with patch("repo_release_tools.state.read_lock", return_value={"sources": {}}):
        result = tools["rrt_drift"](ctx)
    assert "sources" in result


def test_rrt_tree_empty(tmp_path: Path) -> None:
    tools = _lock_tools(tmp_path)
    ctx = _ctx(tmp_path)
    with patch("repo_release_tools.state.read_lock", return_value={}):
        result = tools["rrt_tree"](ctx)
    assert "error" in result


def test_rrt_tree_data(tmp_path: Path) -> None:
    tools = _lock_tools(tmp_path)
    ctx = _ctx(tmp_path)
    with patch("repo_release_tools.state.read_lock", return_value={"snapshot": {}}):
        result = tools["rrt_tree"](ctx)
    assert "snapshot" in result


def test_rrt_tree_schema2_includes_summary(tmp_path: Path) -> None:
    tools = _lock_tools(tmp_path)
    ctx = _ctx(tmp_path)
    lock = {"meta": {"schema": 2}, "snapshot": {"paths": ["a/b.py", "c.py"]}}
    with patch("repo_release_tools.state.read_lock", return_value=lock):
        result = tools["rrt_tree"](ctx)
    assert result["snapshot"] == lock["snapshot"]
    assert result["summary"]["schema"] == 2
    assert result["summary"]["entry_count"] == 2
    assert sorted(result["summary"]["paths"]) == ["a/b.py", "c.py"]


def test_rrt_tree_schema2_summary_counts_leaves_of_a_lock_with_directory_lines(
    tmp_path: Path,
) -> None:
    tools = _lock_tools(tmp_path)
    ctx = _ctx(tmp_path)
    lock = {"meta": {"schema": 2}, "snapshot": {"paths": ["a/", "a/b.py"]}}
    with patch("repo_release_tools.state.read_lock", return_value=lock):
        result = tools["rrt_tree"](ctx)
    assert result["summary"]["entry_count"] == 1
    assert result["summary"]["paths"] == ["a/b.py"]


def test_rrt_tree_legacy_summary_uses_stored_values(tmp_path: Path) -> None:
    tools = _lock_tools(tmp_path)
    ctx = _ctx(tmp_path)
    lock = {"snapshot": {"tree_hash": "abc", "entry_count": 7}}
    with patch("repo_release_tools.state.read_lock", return_value=lock):
        result = tools["rrt_tree"](ctx)
    assert result["summary"] == {
        "schema": 1,
        "entry_count": 7,
        "tree_hash": "abc",
        "paths": None,
    }


def test_rrt_artifacts_empty(tmp_path: Path) -> None:
    tools = _lock_tools(tmp_path)
    ctx = _ctx(tmp_path)
    with patch("repo_release_tools.state.read_lock", return_value={}):
        result = tools["rrt_artifacts"](ctx)
    assert "error" in result


def test_rrt_artifacts_data(tmp_path: Path) -> None:
    tools = _lock_tools(tmp_path)
    ctx = _ctx(tmp_path)
    with patch("repo_release_tools.state.read_lock", return_value={"files": {}}):
        result = tools["rrt_artifacts"](ctx)
    assert "files" in result


# ── version tools ─────────────────────────────────────────────────────────────


def _ver_tools(tmp_path: Path) -> dict[str, Any]:
    mcp = _CaptureMCP()
    register_version(mcp)  # ty: ignore[invalid-argument-type]
    return mcp._tools


def test_rrt_version_config_error(tmp_path: Path) -> None:
    tools = _ver_tools(tmp_path)
    ctx = _ctx(tmp_path, config=None)
    ctx.lifespan_context["config_error"] = "broken config"
    result = tools["rrt_version"](ctx)
    assert isinstance(result, ConfigError)
    assert "broken config" in result.error


def test_rrt_version_no_config(tmp_path: Path) -> None:
    tools = _ver_tools(tmp_path)
    ctx = _ctx(tmp_path, config=None)
    result = tools["rrt_version"](ctx)
    assert isinstance(result, ConfigError)


def test_rrt_version_with_config(tmp_path: Path) -> None:
    tools = _ver_tools(tmp_path)
    mock_target = MagicMock()
    mock_group = MagicMock()
    mock_group.name = "main"
    mock_group.primary_target.return_value = mock_target
    mock_config = MagicMock()
    mock_config.version_groups = [mock_group]
    ctx = _ctx(tmp_path, config=mock_config)
    with patch("repo_release_tools.version.targets.read_version_string", return_value="1.0.0"):
        result = tools["rrt_version"](ctx)
    assert isinstance(result, list)
    assert result[0].version == "1.0.0"


def test_rrt_version_read_error(tmp_path: Path) -> None:
    tools = _ver_tools(tmp_path)
    mock_group = MagicMock()
    mock_group.name = "main"
    mock_group.primary_target.return_value = MagicMock()
    mock_config = MagicMock()
    mock_config.version_groups = [mock_group]
    ctx = _ctx(tmp_path, config=mock_config)
    with patch(
        "repo_release_tools.version.targets.read_version_string", side_effect=RuntimeError("oops")
    ):
        result = tools["rrt_version"](ctx)
    assert result[0].error is not None


def test_rrt_bump_config_error(tmp_path: Path) -> None:
    tools = _ver_tools(tmp_path)
    ctx = _ctx(tmp_path, config=None)
    ctx.lifespan_context["config_error"] = "broken config"

    async def _run() -> Any:
        return await tools["rrt_bump"](ctx, level="patch")

    result = asyncio.run(_run())
    assert "error" in result
    assert "broken config" in result["error"]


def test_rrt_bump_invalid_level(tmp_path: Path) -> None:
    tools = _ver_tools(tmp_path)
    ctx = _ctx(tmp_path)

    async def _run() -> Any:
        return await tools["rrt_bump"](ctx, level="invalid")

    result = asyncio.run(_run())
    assert "error" in result


def test_rrt_bump_no_config(tmp_path: Path) -> None:
    tools = _ver_tools(tmp_path)
    ctx = _ctx(tmp_path, config=None)

    async def _run() -> Any:
        return await tools["rrt_bump"](ctx, level="patch")

    result = asyncio.run(_run())
    assert "error" in result


def test_rrt_bump_empty_groups_skips_progress(tmp_path: Path) -> None:
    tools = _ver_tools(tmp_path)
    mock_config = MagicMock()
    mock_config.version_groups = []
    ctx = _ctx(tmp_path, config=mock_config)

    async def _run() -> Any:
        return await tools["rrt_bump"](ctx, level="patch")

    result = asyncio.run(_run())
    assert result == []
    ctx.report_progress.assert_not_called()


def _real_group_config(tmp_path: Path, *, name: str = "default") -> tuple[VersionGroup, RrtConfig]:
    """Build a real (non-mock) VersionGroup + RrtConfig backed by a pyproject.toml on disk.

    Used by the rrt_bump tests below to exercise the actual Phase-5 pipeline
    (resolve_bump_target -> apply_bump_files -> update_changelog -> ... ->
    finalize_bump_git) end-to-end, matching how tests/commands/test_bump.py fixtures
    the same functions for the CLI side.
    """
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "fixture"\nversion = "1.0.0"\n',
        encoding="utf-8",
    )
    (tmp_path / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [Unreleased]\n### Added\n- something\n",
        encoding="utf-8",
    )
    target = VersionTarget(path=tmp_path / "pyproject.toml", kind="pep621")
    group = VersionGroup(
        name=name,
        release_branch="release/v{version}",
        changelog_file=tmp_path / "CHANGELOG.md",
        lock_command=[],
        generated_files=[],
        version_targets=[target],
        changelog_workflow="incremental",
    )
    config = RrtConfig(
        root=tmp_path,
        config_file=tmp_path / ".rrt.toml",
        version_groups=[group],
        default_group_name=name,
    )
    return group, config


def test_rrt_bump_dry_run(tmp_path: Path) -> None:
    tools = _ver_tools(tmp_path)
    _, config = _real_group_config(tmp_path)
    ctx = _ctx(tmp_path, config=config)

    async def _run() -> Any:
        return await tools["rrt_bump"](ctx, level="patch", dry_run=True)

    result = asyncio.run(_run())
    assert isinstance(result, list)
    assert result[0].current == "1.0.0"
    assert result[0].new == "1.0.1"
    assert result[0].dry_run is True
    assert result[0].applied is False
    assert result[0].changed_paths == ["pyproject.toml"]
    assert ctx.report_progress.await_count >= 1

    # dry-run must not touch disk at all (D9 fix: preflight + apply_bump_files both
    # honour dry_run just like the CLI).
    assert "1.0.0" in (tmp_path / "pyproject.toml").read_text(encoding="utf-8")
    assert "[Unreleased]" in (tmp_path / "CHANGELOG.md").read_text(encoding="utf-8")


def test_rrt_bump_applied(tmp_path: Path) -> None:
    """D9 fix: a non-dry-run MCP bump runs the SAME pipeline as the CLI's cmd_bump.

    Version target, changelog promotion, and git branch/commit all happen -- unlike
    the pre-Phase-5 MCP tool, which only wrote version targets.
    """
    tools = _ver_tools(tmp_path)
    _, config = _real_group_config(tmp_path)
    ctx = _ctx(tmp_path, config=config)

    monkeypatch_calls: list[list[str]] = []

    def fake_run(
        cmd: list[str],
        root: Path,
        *,
        dry_run: bool,
        label: str,
        suppress_announce: bool = False,
    ) -> str:
        monkeypatch_calls.append(cmd)
        return ""

    async def _run() -> Any:
        with (
            patch("repo_release_tools.commands.bump.git.working_tree_clean", return_value=True),
            patch("repo_release_tools.commands.bump.git.branch_exists", return_value=False),
            patch("repo_release_tools.commands.bump.git.current_branch", return_value="main"),
            patch("repo_release_tools.commands.bump.git.run", side_effect=fake_run),
        ):
            return await tools["rrt_bump"](ctx, level="patch", dry_run=False)

    result = asyncio.run(_run())
    assert result[0].error is None, result[0]
    assert result[0].applied is True
    assert result[0].new == "1.0.1"

    # Version target updated on disk.
    assert "1.0.1" in (tmp_path / "pyproject.toml").read_text(encoding="utf-8")
    # Changelog promoted -- the D9 fix: this file was never touched by the old tool.
    changelog_text = (tmp_path / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "[1.0.1]" in changelog_text

    # Git branch + commit stage happened via finalize_bump_git -- the D9 fix.
    assert ["git", "checkout", "-b", "release/v1.0.1"] in monkeypatch_calls
    assert any(cmd[:2] == ["git", "commit"] for cmd in monkeypatch_calls)


def test_rrt_bump_existing_release_branch_returns_error(tmp_path: Path) -> None:
    """A non-dry-run bump refuses to proceed when the release branch already exists."""
    tools = _ver_tools(tmp_path)
    _, config = _real_group_config(tmp_path)
    ctx = _ctx(tmp_path, config=config)

    async def _run() -> Any:
        with (
            patch("repo_release_tools.commands.bump.git.working_tree_clean", return_value=True),
            patch("repo_release_tools.commands.bump.git.branch_exists", return_value=True),
            patch("repo_release_tools.commands.bump.git.current_branch", return_value="main"),
        ):
            return await tools["rrt_bump"](ctx, level="patch", dry_run=False)

    result = asyncio.run(_run())
    assert result[0].error is not None
    assert "already exists" in result[0].error
    # No files should have been touched -- the error is raised before apply_bump_files.
    assert "1.0.0" in (tmp_path / "pyproject.toml").read_text(encoding="utf-8")


def test_rrt_bump_runs_lock_command_when_configured(tmp_path: Path) -> None:
    """When a group configures ``lock_command``, the MCP bump refreshes it like the CLI."""
    tools = _ver_tools(tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "fixture"\nversion = "1.0.0"\n', encoding="utf-8"
    )
    (tmp_path / "CHANGELOG.md").write_text("# Changelog\n\n## [Unreleased]\n", encoding="utf-8")
    group = VersionGroup(
        name="default",
        release_branch="release/v{version}",
        changelog_file=tmp_path / "CHANGELOG.md",
        lock_command=["echo", "locking"],
        generated_files=[],
        version_targets=[VersionTarget(path=tmp_path / "pyproject.toml", kind="pep621")],
        changelog_workflow="incremental",
    )
    config = RrtConfig(
        root=tmp_path,
        config_file=tmp_path / ".rrt.toml",
        version_groups=[group],
        default_group_name="default",
    )
    ctx = _ctx(tmp_path, config=config)

    async def _run() -> Any:
        with patch("repo_release_tools.commands.bump.refresh_bump_lockfile") as mock_refresh:
            return await tools["rrt_bump"](ctx, level="patch", dry_run=True), mock_refresh

    result, mock_refresh = asyncio.run(_run())
    assert result[0].error is None, result[0]
    mock_refresh.assert_called_once()
    assert mock_refresh.call_args.kwargs["dry_run"] is True


def test_rrt_bump_generated_asset_failure_returns_error(tmp_path: Path) -> None:
    """A generated-asset refresh failure surfaces as a per-group error, not a crash."""
    from repo_release_tools.config import GeneratedAsset

    tools = _ver_tools(tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "fixture"\nversion = "1.0.0"\n', encoding="utf-8"
    )
    (tmp_path / "CHANGELOG.md").write_text("# Changelog\n\n## [Unreleased]\n", encoding="utf-8")
    group = VersionGroup(
        name="default",
        release_branch="release/v{version}",
        changelog_file=tmp_path / "CHANGELOG.md",
        lock_command=[],
        generated_files=[],
        version_targets=[VersionTarget(path=tmp_path / "pyproject.toml", kind="pep621")],
        generated_assets=[GeneratedAsset(path=Path("out.txt"), command=["true"])],
        changelog_workflow="incremental",
    )
    config = RrtConfig(
        root=tmp_path,
        config_file=tmp_path / ".rrt.toml",
        version_groups=[group],
        default_group_name="default",
    )
    ctx = _ctx(tmp_path, config=config)

    async def _run() -> Any:
        with patch(
            "repo_release_tools.commands.bump.refresh_bump_generated_assets", return_value=False
        ):
            return await tools["rrt_bump"](ctx, level="patch", dry_run=True)

    result = asyncio.run(_run())
    assert result[0].error is not None
    assert "Generated asset refresh failed" in result[0].error


def test_rrt_bump_group_filter_selects_one_group(tmp_path: Path) -> None:
    """The new ``group`` parameter restricts the bump to a single named version group."""
    tools = _ver_tools(tmp_path)
    target_a = VersionTarget(path=tmp_path / "a.json", kind="package_json")
    target_b = VersionTarget(path=tmp_path / "b.json", kind="package_json")
    (tmp_path / "a.json").write_text('{"name": "a", "version": "1.0.0"}\n', encoding="utf-8")
    (tmp_path / "b.json").write_text('{"name": "b", "version": "2.0.0"}\n', encoding="utf-8")
    group_a = VersionGroup(
        name="a",
        release_branch="release/a-v{version}",
        changelog_file=tmp_path / "CHANGELOG.md",
        lock_command=[],
        generated_files=[],
        version_targets=[target_a],
        changelog_workflow="incremental",
    )
    group_b = VersionGroup(
        name="b",
        release_branch="release/b-v{version}",
        changelog_file=tmp_path / "CHANGELOG.md",
        lock_command=[],
        generated_files=[],
        version_targets=[target_b],
        changelog_workflow="incremental",
    )
    config = RrtConfig(
        root=tmp_path,
        config_file=tmp_path / ".rrt.toml",
        version_groups=[group_a, group_b],
        default_group_name="a",
    )
    ctx = _ctx(tmp_path, config=config)

    async def _run() -> Any:
        return await tools["rrt_bump"](ctx, level="patch", dry_run=True, group="b")

    result = asyncio.run(_run())
    assert len(result) == 1
    assert result[0].group == "b"
    assert result[0].current == "2.0.0"
    assert result[0].new == "2.0.1"


def test_rrt_bump_unknown_group_returns_error(tmp_path: Path) -> None:
    tools = _ver_tools(tmp_path)
    _, config = _real_group_config(tmp_path)
    ctx = _ctx(tmp_path, config=config)

    async def _run() -> Any:
        return await tools["rrt_bump"](ctx, level="patch", group="does-not-exist")

    result = asyncio.run(_run())
    assert "error" in result
    assert "does-not-exist" in result["error"]


def test_rrt_bump_version_error(tmp_path: Path) -> None:
    tools = _ver_tools(tmp_path)
    mock_group = MagicMock()
    mock_group.name = "main"
    mock_group.primary_target.return_value = MagicMock()
    mock_config = MagicMock()
    mock_config.version_groups = [mock_group]
    ctx = _ctx(tmp_path, config=mock_config)

    async def _run() -> Any:
        with patch(
            "repo_release_tools.version.targets.read_version_string", side_effect=OSError("no file")
        ):
            return await tools["rrt_bump"](ctx, level="minor")

    result = asyncio.run(_run())
    assert result[0].error is not None


def test_rrt_bump_accepts_base_and_rejects_invalid_base(tmp_path: Path) -> None:
    """D-1/D-4: ``base`` mirrors the CLI ``--base`` flag and ``prerelease_base`` config.

    Starting ``rc`` from the final ``1.0.0`` targets the next patch by default. An explicit
    ``base`` picks another core, the group's ``prerelease_base`` is the fallback, ``auto``
    goes through the CLI's own inference, and an unknown base is rejected up front.
    """
    tools = _ver_tools(tmp_path)
    group, config = _real_group_config(tmp_path)
    ctx = _ctx(tmp_path, config=config)

    def _bump(**kwargs: Any) -> Any:
        async def _run() -> Any:
            return await tools["rrt_bump"](ctx, level="rc", dry_run=True, **kwargs)

        return asyncio.run(_run())

    assert _bump(base="minor")[0].new == "1.1.0-rc.1"
    assert _bump(base="major")[0].new == "2.0.0-rc.1"
    assert _bump(base="patch")[0].new == "1.0.1-rc.1"
    # base omitted -> next patch (the default prerelease_base).
    default = _bump()
    assert default[0].error is None, default[0]
    assert default[0].current == "1.0.0"
    assert default[0].new == "1.0.1-rc.1"

    # base='auto' resolves through the CLI's infer_prerelease_base for the group.
    with patch(
        "repo_release_tools.commands.bump.infer_prerelease_base", return_value="minor"
    ) as mock_infer:
        auto = _bump(base="auto")
    assert auto[0].new == "1.1.0-rc.1"
    mock_infer.assert_called_once()
    assert mock_infer.call_args.args[0] == tmp_path
    assert mock_infer.call_args.args[1] == "v"

    # base omitted -> the group's configured prerelease_base wins over the patch default.
    major_group = dataclasses.replace(group, prerelease_base="major")
    ctx.lifespan_context["config"] = dataclasses.replace(config, version_groups=[major_group])
    assert _bump()[0].new == "2.0.0-rc.1"
    # An explicit base still overrides the config, just like `rrt bump rc --base`.
    assert _bump(base="minor")[0].new == "1.1.0-rc.1"

    # An unknown base is rejected before the config is even consulted.
    expected_error = {"error": "base must be one of: patch, minor, major, auto"}
    assert _bump(base="bogus") == expected_error
    no_config_ctx = _ctx(tmp_path, config=None)

    async def _run_no_config() -> Any:
        return await tools["rrt_bump"](no_config_ctx, level="rc", base="bogus")

    assert asyncio.run(_run_no_config()) == expected_error


def test_rrt_bump_rejects_invalid_scheme(tmp_path: Path) -> None:
    """D-4: ``scheme`` mirrors the CLI ``--scheme`` flag and the ``version_scheme`` config.

    An unknown scheme is rejected up front with the same error shape as ``base``. A valid
    scheme (or none) is handed to the shared bump pipeline through ``Options``.
    """
    from repo_release_tools.commands import bump as bump_cmd

    tools = _ver_tools(tmp_path)
    _group, config = _real_group_config(tmp_path)
    ctx = _ctx(tmp_path, config=config)

    def _bump(context: Any, **kwargs: Any) -> Any:
        async def _run() -> Any:
            return await tools["rrt_bump"](context, level="patch", dry_run=True, **kwargs)

        return asyncio.run(_run())

    expected_error = {"error": "scheme must be one of: semver, pep440, calver"}
    assert _bump(ctx, scheme="semver2") == expected_error
    assert _bump(ctx, scheme="SemVer") == expected_error
    # Rejected before the config is even consulted, like ``base``.
    assert _bump(_ctx(tmp_path, config=None), scheme="bogus") == expected_error

    seen: list[str | None] = []
    real_resolve = bump_cmd.resolve_bump_target

    def _spy(cfg: Any, opts: Any) -> Any:
        seen.append(opts.version_scheme)
        return real_resolve(cfg, opts)

    with patch("repo_release_tools.commands.bump.resolve_bump_target", side_effect=_spy):
        result = _bump(ctx, scheme="pep440")
        default = _bump(ctx)

    assert result[0].error is None, result[0]
    assert result[0].new == "1.0.1"
    assert default[0].new == "1.0.1"
    assert seen == ["pep440", None]


def test_rrt_bump_calver_scheme_rejects_keyword_level_with_a_clean_error(
    tmp_path: Path,
) -> None:
    """A ``calver`` scheme refuses ``level="rc"`` the same way ``rrt bump rc`` does (T1.2)."""
    tools = _ver_tools(tmp_path)
    _group, config = _real_group_config(tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "fixture"\nversion = "2026.05.15"\n', encoding="utf-8"
    )
    ctx = _ctx(tmp_path, config=config)

    async def _run() -> Any:
        return await tools["rrt_bump"](ctx, level="rc", dry_run=True, scheme="calver")

    results = asyncio.run(_run())

    assert results[0].error is not None
    assert "'calver'" in results[0].error
    assert "only supports the 'calver' bump kind" in results[0].error


def test_rrt_bump_base_applies_to_every_group(tmp_path: Path) -> None:
    """Regression: the branch-base local must not clobber the pre-release ``base``.

    With several version groups, every group gets the requested pre-release base (or
    its own ``prerelease_base`` fallback), not the ``'<current>'`` branch placeholder
    left over from the previous group. The git branch base stays ``'<current>'``.
    """
    from repo_release_tools.commands import bump as bump_cmd

    tools = _ver_tools(tmp_path)
    first, config = _real_group_config(tmp_path)
    sub = tmp_path / "sdk"
    sub.mkdir()
    (sub / "pyproject.toml").write_text(
        '[project]\nname = "sdk"\nversion = "2.0.0"\n', encoding="utf-8"
    )
    (sub / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [Unreleased]\n### Added\n- sdk thing\n", encoding="utf-8"
    )
    second = dataclasses.replace(
        first,
        name="sdk",
        release_branch="release/sdk-v{version}",
        changelog_file=sub / "CHANGELOG.md",
        version_targets=[VersionTarget(path=sub / "pyproject.toml", kind="pep621")],
        tag_prefix="sdk-v",
        prerelease_base="minor",
    )
    ctx = _ctx(tmp_path, config=dataclasses.replace(config, version_groups=[first, second]))

    def _bump(**kwargs: Any) -> Any:
        async def _run() -> Any:
            return await tools["rrt_bump"](ctx, level="rc", dry_run=True, **kwargs)

        with patch.object(bump_cmd, "finalize_bump_git", wraps=bump_cmd.finalize_bump_git) as spy:
            results = asyncio.run(_run())
        assert [c.kwargs["base"] for c in spy.call_args_list] == ["<current>", "<current>"]
        assert [r.error for r in results] == [None, None], results
        return {r.group: r.new for r in results}

    # base omitted: first group -> patch default, second -> its own prerelease_base.
    assert _bump() == {"default": "1.0.1-rc.1", "sdk": "2.1.0-rc.1"}
    # An explicit base applies to every group and wins over the per-group config.
    assert _bump(base="minor") == {"default": "1.1.0-rc.1", "sdk": "2.1.0-rc.1"}
    assert _bump(base="major") == {"default": "2.0.0-rc.1", "sdk": "3.0.0-rc.1"}
    assert _bump(base="patch") == {"default": "1.0.1-rc.1", "sdk": "2.0.1-rc.1"}


# ── validation tools ──────────────────────────────────────────────────────────


def _val_tools(tmp_path: Path) -> dict[str, Any]:
    mcp = _CaptureMCP()
    register_validation(mcp)  # ty: ignore[invalid-argument-type]
    return mcp._tools


def test_rrt_validate_branch_valid(tmp_path: Path) -> None:
    tools = _val_tools(tmp_path)
    ctx = _ctx(tmp_path)
    with (
        patch("repo_release_tools.config.load_type_registry", return_value=TypeRegistry()),
        patch("repo_release_tools.workflow.hooks.validate_branch_name", return_value=None),
    ):
        result = tools["rrt_validate_branch"](ctx, branch_name="feat/foo")
    assert isinstance(result, BranchValidationResult)
    assert result.valid is True


def test_rrt_validate_branch_invalid(tmp_path: Path) -> None:
    tools = _val_tools(tmp_path)
    ctx = _ctx(tmp_path)
    with (
        patch("repo_release_tools.config.load_type_registry", return_value=TypeRegistry()),
        patch("repo_release_tools.workflow.hooks.validate_branch_name", return_value="bad format"),
    ):
        result = tools["rrt_validate_branch"](ctx, branch_name="bad")
    assert result.valid is False
    assert result.reason == "bad format"


def test_rrt_validate_branch_load_error(tmp_path: Path) -> None:
    tools = _val_tools(tmp_path)
    ctx = _ctx(tmp_path)
    with patch(
        "repo_release_tools.config.load_type_registry",
        side_effect=ValueError("broken type config"),
    ):
        result = tools["rrt_validate_branch"](ctx, branch_name="feat/ok")
    assert result.valid is False
    assert result.reason == "broken type config"


def test_rrt_validate_commit_valid(tmp_path: Path) -> None:
    tools = _val_tools(tmp_path)
    ctx = _ctx(tmp_path)
    with (
        patch("repo_release_tools.config.load_type_registry", return_value=TypeRegistry()),
        patch("repo_release_tools.workflow.hooks.validate_commit_subject", return_value=None),
    ):
        result = tools["rrt_validate_commit"](ctx, subject="feat: add thing")
    assert isinstance(result, CommitValidationResult)
    assert result.valid is True


def test_rrt_validate_commit_invalid(tmp_path: Path) -> None:
    tools = _val_tools(tmp_path)
    ctx = _ctx(tmp_path)
    with (
        patch("repo_release_tools.config.load_type_registry", return_value=TypeRegistry()),
        patch("repo_release_tools.workflow.hooks.validate_commit_subject", return_value="no colon"),
    ):
        result = tools["rrt_validate_commit"](ctx, subject="bad")
    assert result.valid is False


def test_rrt_validate_commit_load_error(tmp_path: Path) -> None:
    tools = _val_tools(tmp_path)
    ctx = _ctx(tmp_path)
    with patch(
        "repo_release_tools.config.load_type_registry",
        side_effect=ValueError("broken type config"),
    ):
        result = tools["rrt_validate_commit"](ctx, subject="feat: good")
    assert result.valid is False
    assert result.reason == "broken type config"


def test_rrt_validate_commit_honours_extra_commit_types(tmp_path: Path) -> None:
    (tmp_path / ".rrt.toml").write_text(
        """\
[tool.rrt]
extra_commit_types = ["security"]
extra_branch_types = ["snyk"]

[[tool.rrt.version_targets]]
path = "package.json"
kind = "package_json"
""",
        encoding="utf-8",
    )
    tools = _val_tools(tmp_path)
    ctx = _ctx(tmp_path)

    assert tools["rrt_validate_commit"](ctx, subject="security: pin scope").valid is True
    rejected = tools["rrt_validate_commit"](ctx, subject="snyk: bump")
    assert rejected.valid is False
    assert rejected.reason is not None
    assert "security" in rejected.reason


def test_rrt_validate_commit_typed_types_and_branch_restriction(tmp_path: Path) -> None:
    (tmp_path / ".rrt.toml").write_text(
        """\
[tool.rrt]

[[tool.rrt.commit_types]]
name = "security"
description = "Security fix or hardening"
changelog_section = "Security"

[[tool.rrt.branch_types]]
name = "design"
description = "Design records"
commit_types = ["docs", "chore"]

[[tool.rrt.version_targets]]
path = "package.json"
kind = "package_json"
""",
        encoding="utf-8",
    )
    tools = _val_tools(tmp_path)
    ctx = _ctx(tmp_path)

    assert tools["rrt_validate_commit"](ctx, subject="security: pin scope").valid is True
    assert tools["rrt_validate_commit"](ctx, subject="feat: x", branch="design/adr").valid is False
    ok = tools["rrt_validate_commit"](ctx, subject="docs: adr 1", branch="design/adr")
    assert ok.valid is True
    rejected = tools["rrt_validate_commit"](ctx, subject="feat:missing space")
    assert rejected.valid is False
    assert rejected.reason is not None
    assert "exactly one space" in rejected.reason
    unknown = tools["rrt_validate_commit"](ctx, subject="nope: x")
    assert unknown.reason is not None
    assert "security — Security fix or hardening" in unknown.reason
    assert tools["rrt_validate_branch"](ctx, branch_name="design/adr-1").valid is True


# ── changelog tools ───────────────────────────────────────────────────────────


def _changelog_tools(tmp_path: Path) -> dict[str, Any]:
    mcp = _CaptureMCP()
    register_changelog(mcp)  # ty: ignore[invalid-argument-type]
    return mcp._tools


def test_rrt_changelog_no_config_no_file(tmp_path: Path) -> None:
    tools = _changelog_tools(tmp_path)
    ctx = _ctx(tmp_path, config=None)
    result = tools["rrt_changelog"](ctx)
    assert isinstance(result, LockError)


def test_rrt_changelog_no_config_with_file(tmp_path: Path) -> None:
    tools = _changelog_tools(tmp_path)
    (tmp_path / "CHANGELOG.md").write_text("## Unreleased\n- Added: foo")
    ctx = _ctx(tmp_path, config=None)
    with patch("repo_release_tools.changelog.get_unreleased_entries", return_value=["Added: foo"]):
        result = tools["rrt_changelog"](ctx)
    assert isinstance(result, ChangelogResponse)
    assert result.section == "unreleased"


def test_rrt_changelog_full_section(tmp_path: Path) -> None:
    tools = _changelog_tools(tmp_path)
    (tmp_path / "CHANGELOG.md").write_text("# Full changelog")
    ctx = _ctx(tmp_path, config=None)
    result = tools["rrt_changelog"](ctx, section="full")
    assert isinstance(result, ChangelogResponse)
    assert result.section == "full"
    assert result.content is not None


def test_rrt_changelog_with_config(tmp_path: Path) -> None:
    tools = _changelog_tools(tmp_path)
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("## Unreleased\n- Added: bar")
    mock_group = MagicMock()
    mock_group.changelog_file = changelog
    mock_config = MagicMock()
    mock_config.version_groups = [mock_group]
    ctx = _ctx(tmp_path, config=mock_config)
    with patch("repo_release_tools.changelog.get_unreleased_entries", return_value=["Added: bar"]):
        result = tools["rrt_changelog"](ctx)
    assert isinstance(result, ChangelogResponse)


# ── git tools ─────────────────────────────────────────────────────────────────


def _git_tools(tmp_path: Path) -> dict[str, Any]:
    mcp = _CaptureMCP()
    register_git(mcp)  # ty: ignore[invalid-argument-type]
    return mcp._tools


def test_rrt_branch_new_invalid_type(tmp_path: Path) -> None:
    tools = _git_tools(tmp_path)
    ctx = _ctx(tmp_path)

    async def _run() -> BranchResult:
        return await tools["rrt_branch_new"](ctx, commit_type="invalid", description="foo")

    result = asyncio.run(_run())
    assert result.created is False
    assert result.error is not None


def test_rrt_branch_new_custom_type_and_config_error(tmp_path: Path) -> None:
    (tmp_path / ".rrt.toml").write_text(
        """\
[tool.rrt]

[[tool.rrt.branch_types]]
name = "design"
description = "Design records"
commit_types = ["docs"]

[[tool.rrt.version_targets]]
path = "package.json"
kind = "package_json"
""",
        encoding="utf-8",
    )
    tools = _git_tools(tmp_path)
    ctx = _ctx(tmp_path)

    async def _run(commit_type: str) -> BranchResult:
        return await tools["rrt_branch_new"](ctx, commit_type=commit_type, description="adr one")

    result = asyncio.run(_run("design"))
    assert result.branch == "design/adr-one"
    assert result.suggested_commit_title == "docs: adr one"
    assert asyncio.run(_run("claude")).error is not None

    with patch(
        "repo_release_tools.config.load_type_registry",
        side_effect=ValueError("broken type config"),
    ):
        broken = asyncio.run(_run("feat"))
    assert broken.error == "broken type config"


def test_rrt_branch_new_dry_run(tmp_path: Path) -> None:
    tools = _git_tools(tmp_path)
    ctx = _ctx(tmp_path)

    async def _run() -> BranchResult:
        return await tools["rrt_branch_new"](
            ctx, commit_type="feat", description="add thing", dry_run=True
        )

    result = asyncio.run(_run())
    assert result.dry_run is True
    assert result.created is False
    assert "feat" in result.branch


def test_rrt_branch_new_with_scope(tmp_path: Path) -> None:
    tools = _git_tools(tmp_path)
    ctx = _ctx(tmp_path)

    async def _run() -> BranchResult:
        return await tools["rrt_branch_new"](
            ctx, commit_type="fix", description="crash on load", scope="cli", dry_run=True
        )

    result = asyncio.run(_run())
    assert result.dry_run is True
    assert "fix" in result.branch


def test_rrt_branch_new_apply_success(tmp_path: Path) -> None:
    tools = _git_tools(tmp_path)
    ctx = _ctx(tmp_path)
    mock_run = MagicMock(return_value=MagicMock(returncode=0, stdout="", stderr=""))

    async def _run() -> BranchResult:
        with (
            patch("repo_release_tools.workflow.git.branch_exists", return_value=False),
            patch("subprocess.run", mock_run),
        ):
            return await tools["rrt_branch_new"](
                ctx, commit_type="feat", description="new feature", dry_run=False
            )

    result = asyncio.run(_run())
    assert result.created is True
    mock_run.assert_called_once()
    assert mock_run.call_args.args[0] == ["git", "checkout", "-b", result.branch]
    assert mock_run.call_args.kwargs["timeout"] == 8.0
    assert mock_run.call_args.kwargs["capture_output"] is True
    assert mock_run.call_args.kwargs["text"] is True


def test_rrt_branch_new_apply_git_fails(tmp_path: Path) -> None:
    tools = _git_tools(tmp_path)
    ctx = _ctx(tmp_path)

    async def _run() -> BranchResult:
        fake_proc = MagicMock(returncode=1, stdout="", stderr="branch error")
        with (
            patch("repo_release_tools.workflow.git.branch_exists", return_value=False),
            patch("subprocess.run", return_value=fake_proc),
        ):
            return await tools["rrt_branch_new"](
                ctx, commit_type="feat", description="bad branch", dry_run=False
            )

    result = asyncio.run(_run())
    assert result.created is False
    assert result.error is not None
    assert "git checkout -b failed" in result.error


def test_rrt_branch_new_apply_already_exists(tmp_path: Path) -> None:
    tools = _git_tools(tmp_path)
    ctx = _ctx(tmp_path)

    async def _run() -> BranchResult:
        with patch("repo_release_tools.workflow.git.branch_exists", return_value=True):
            return await tools["rrt_branch_new"](
                ctx, commit_type="feat", description="dup", dry_run=False
            )

    result = asyncio.run(_run())
    assert result.created is False
    assert result.error is not None


def test_rrt_branch_new_apply_timeout(tmp_path: Path) -> None:
    tools = _git_tools(tmp_path)
    ctx = _ctx(tmp_path)

    async def _run() -> BranchResult:
        with (
            patch("repo_release_tools.workflow.git.branch_exists", return_value=False),
            patch(
                "subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd=["git", "checkout", "-b"], timeout=8.0),
            ),
        ):
            return await tools["rrt_branch_new"](
                ctx, commit_type="feat", description="slow branch", dry_run=False
            )

    result = asyncio.run(_run())
    assert result.created is False
    assert result.error == "git checkout -b timed out after 8 seconds."


# ── publish snapshot tools ────────────────────────────────────────────────────


def _publish_tools(tmp_path: Path) -> dict[str, Any]:
    mcp = _CaptureMCP()
    register_publish(mcp)  # ty: ignore[invalid-argument-type]
    return mcp._tools


def test_rrt_publish_snapshot_not_a_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(publish_tools.git, "is_git_repository", lambda root: False)
    tools = _publish_tools(tmp_path)
    ctx = _ctx(tmp_path)

    async def _run() -> PublishSnapshotResult:
        return await tools["rrt_publish_snapshot"](
            ctx, remote="mirror", branch="main", dry_run=True
        )

    result = asyncio.run(_run())
    assert result.published is False
    assert result.error is not None
    assert "not inside a Git work tree" in result.error


def test_rrt_publish_snapshot_dry_run_previews(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(publish_tools.git, "is_git_repository", lambda root: True)
    monkeypatch.setattr(
        publish_tools.git,
        "remote_url",
        lambda root, name: {"origin": "https://x/a.git", "mirror": "https://x/b.git"}.get(name),
    )
    monkeypatch.setattr(publish_tools.git, "in_progress_operation", lambda root: None)
    monkeypatch.setattr(publish_tools.git, "status_porcelain", lambda root, **kwargs: [])
    tools = _publish_tools(tmp_path)
    ctx = _ctx(tmp_path)

    async def _run() -> PublishSnapshotResult:
        return await tools["rrt_publish_snapshot"](
            ctx, remote="mirror", branch="main", dry_run=True
        )

    result = asyncio.run(_run())
    assert result.dry_run is True
    assert result.published is False
    assert result.error is None


def test_rrt_publish_snapshot_allows_when_origin_not_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(publish_tools.git, "is_git_repository", lambda root: True)
    monkeypatch.setattr(
        publish_tools.git,
        "remote_url",
        lambda root, name: {"origin": None, "mirror": "https://x/b.git"}.get(name),
    )
    monkeypatch.setattr(publish_tools.git, "in_progress_operation", lambda root: None)
    monkeypatch.setattr(publish_tools.git, "status_porcelain", lambda root, **kwargs: [])
    tools = _publish_tools(tmp_path)
    ctx = _ctx(tmp_path)

    async def _run() -> PublishSnapshotResult:
        return await tools["rrt_publish_snapshot"](
            ctx, remote="mirror", branch="main", dry_run=True
        )

    result = asyncio.run(_run())
    assert result.dry_run is True
    assert result.published is False
    assert result.error is None


def test_rrt_publish_snapshot_rejects_origin_remote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(publish_tools.git, "is_git_repository", lambda root: True)
    monkeypatch.setattr(publish_tools.git, "remote_url", lambda root, name: "https://x/a.git")
    tools = _publish_tools(tmp_path)
    ctx = _ctx(tmp_path)

    async def _run() -> PublishSnapshotResult:
        return await tools["rrt_publish_snapshot"](
            ctx, remote="origin", branch="main", dry_run=True
        )

    result = asyncio.run(_run())
    assert result.published is False
    assert result.error is not None
    assert "origin" in result.error.lower()


def test_rrt_publish_snapshot_allows_origin_when_primary_remote_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repo with primary_remote = 'gitlab' can publish-snapshot to origin."""
    (tmp_path / ".rrt.toml").write_text(
        """\
[tool.rrt]
primary_remote = "gitlab"

[[tool.rrt.version_targets]]
path = "package.json"
kind = "package_json"
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(publish_tools.git, "is_git_repository", lambda root: True)
    monkeypatch.setattr(
        publish_tools.git,
        "remote_url",
        lambda root, name: {
            "origin": "https://github.com/org/repo.git",
            "gitlab": "https://gitlab.example.org/org/repo.git",
        }.get(name),
    )
    monkeypatch.setattr(publish_tools.git, "in_progress_operation", lambda root: None)
    monkeypatch.setattr(publish_tools.git, "status_porcelain", lambda root, **kwargs: [])
    tools = _publish_tools(tmp_path)
    ctx = _ctx(tmp_path)

    async def _run() -> PublishSnapshotResult:
        return await tools["rrt_publish_snapshot"](
            ctx, remote="origin", branch="main", dry_run=True
        )

    result = asyncio.run(_run())
    assert result.dry_run is True
    assert result.published is False
    assert result.error is None


def test_rrt_publish_snapshot_allows_raw_url_target_when_primary_remote_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #135's second repro: passing origin's raw URL (not the name 'origin')
    must not be refused either, once a non-default primary_remote is configured."""
    (tmp_path / ".rrt.toml").write_text(
        """\
[tool.rrt]
primary_remote = "gitlab"

[[tool.rrt.version_targets]]
path = "package.json"
kind = "package_json"
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(publish_tools.git, "is_git_repository", lambda root: True)
    monkeypatch.setattr(
        publish_tools.git,
        "remote_url",
        lambda root, name: {
            "origin": "https://github.com/org/repo.git",
            "gitlab": "https://gitlab.example.org/org/repo.git",
        }.get(name),
    )
    monkeypatch.setattr(publish_tools.git, "in_progress_operation", lambda root: None)
    monkeypatch.setattr(publish_tools.git, "status_porcelain", lambda root, **kwargs: [])
    tools = _publish_tools(tmp_path)
    ctx = _ctx(tmp_path)

    async def _run() -> PublishSnapshotResult:
        return await tools["rrt_publish_snapshot"](
            ctx, remote="https://github.com/org/repo.git", branch="main", dry_run=True
        )

    result = asyncio.run(_run())
    assert result.dry_run is True
    assert result.published is False
    assert result.error is None


def test_rrt_publish_snapshot_in_progress_operation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(publish_tools.git, "is_git_repository", lambda root: True)
    monkeypatch.setattr(
        publish_tools.git,
        "remote_url",
        lambda root, name: {"origin": "https://x/a.git", "mirror": "https://x/b.git"}.get(name),
    )
    monkeypatch.setattr(publish_tools.git, "in_progress_operation", lambda root: "rebase")
    tools = _publish_tools(tmp_path)
    ctx = _ctx(tmp_path)

    async def _run() -> PublishSnapshotResult:
        return await tools["rrt_publish_snapshot"](
            ctx, remote="mirror", branch="main", dry_run=True
        )

    result = asyncio.run(_run())
    assert result.published is False
    assert result.error is not None
    assert "rebase" in result.error


# ── D4/D6 fix: confirm parameter gates the destructive push ──────────────────


def test_rrt_publish_snapshot_dry_run_false_without_confirm_fails_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D6 fix: dry_run=False alone (confirm omitted/False) must NOT force-push.

    Mirrors the CLI's two-signal requirement (not-dry-run AND
    --yes-i-know-this-overwrites-remote-history). No git mutation calls should even
    be attempted -- the tool should short-circuit to the dry-run preview branch.
    """
    monkeypatch.setattr(publish_tools.git, "is_git_repository", lambda root: True)
    monkeypatch.setattr(
        publish_tools.git,
        "remote_url",
        lambda root, name: {"origin": "https://x/a.git", "mirror": "https://x/b.git"}.get(name),
    )
    monkeypatch.setattr(publish_tools.git, "in_progress_operation", lambda root: None)
    monkeypatch.setattr(publish_tools.git, "status_porcelain", lambda root, **kwargs: [])
    run_calls: list[list[str]] = []

    def _fake_run(cmd: list[str], root: Path, *, dry_run: bool, label: str) -> str:
        run_calls.append(cmd)
        return ""

    monkeypatch.setattr(publish_tools.git, "run", _fake_run)
    tools = _publish_tools(tmp_path)
    ctx = _ctx(tmp_path)

    async def _run() -> PublishSnapshotResult:
        # confirm intentionally omitted (defaults to False).
        return await tools["rrt_publish_snapshot"](
            ctx, remote="mirror", branch="main", dry_run=False
        )

    result = asyncio.run(_run())
    assert result.published is False
    assert result.dry_run is True
    assert result.error is None
    assert run_calls == [], f"no git mutation commands should run without confirm; got {run_calls}"


def test_rrt_publish_snapshot_confirm_true_without_dry_run_false_still_previews(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D4/D6 fix: confirm=True alone (dry_run defaults to True) must NOT force-push either.

    Both signals are required; confirm=True is not sufficient on its own.
    """
    monkeypatch.setattr(publish_tools.git, "is_git_repository", lambda root: True)
    monkeypatch.setattr(
        publish_tools.git,
        "remote_url",
        lambda root, name: {"origin": "https://x/a.git", "mirror": "https://x/b.git"}.get(name),
    )
    monkeypatch.setattr(publish_tools.git, "in_progress_operation", lambda root: None)
    monkeypatch.setattr(publish_tools.git, "status_porcelain", lambda root, **kwargs: [])
    run_calls: list[list[str]] = []

    def _fake_run(cmd: list[str], root: Path, *, dry_run: bool, label: str) -> str:
        run_calls.append(cmd)
        return ""

    monkeypatch.setattr(publish_tools.git, "run", _fake_run)
    tools = _publish_tools(tmp_path)
    ctx = _ctx(tmp_path)

    async def _run() -> PublishSnapshotResult:
        # dry_run intentionally omitted (defaults to True); confirm=True alone.
        return await tools["rrt_publish_snapshot"](
            ctx, remote="mirror", branch="main", confirm=True
        )

    result = asyncio.run(_run())
    assert result.published is False
    assert result.dry_run is True
    assert run_calls == [], f"confirm=True alone must not push; got {run_calls}"


def test_rrt_publish_snapshot_dry_run_false_and_confirm_true_publishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D4/D6 fix: both dry_run=False AND confirm=True together force-push."""
    monkeypatch.setattr(publish_tools.git, "is_git_repository", lambda root: True)
    monkeypatch.setattr(
        publish_tools.git,
        "remote_url",
        lambda root, name: {"origin": "https://x/a.git", "mirror": "https://x/b.git"}.get(name),
    )
    monkeypatch.setattr(publish_tools.git, "in_progress_operation", lambda root: None)
    monkeypatch.setattr(publish_tools.git, "status_porcelain", lambda root, **kwargs: [])
    monkeypatch.setattr(publish_tools.git, "current_branch", lambda root: "main")
    monkeypatch.setattr(
        publish_tools.git, "unique_snapshot_branch_name", lambda root: "snapshot-tmp"
    )
    run_calls: list[list[str]] = []

    def _fake_run(cmd: list[str], root: Path, *, dry_run: bool, label: str) -> str:
        run_calls.append(cmd)
        return ""

    monkeypatch.setattr(publish_tools.git, "run", _fake_run)
    tools = _publish_tools(tmp_path)
    ctx = _ctx(tmp_path)

    async def _run() -> PublishSnapshotResult:
        return await tools["rrt_publish_snapshot"](
            ctx, remote="mirror", branch="main", dry_run=False, confirm=True
        )

    result = asyncio.run(_run())
    assert result.published is True
    assert result.dry_run is False
    assert any(cmd[:2] == ["git", "push"] for cmd in run_calls)


def test_rrt_publish_snapshot_apply_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(publish_tools.git, "is_git_repository", lambda root: True)
    monkeypatch.setattr(
        publish_tools.git,
        "remote_url",
        lambda root, name: {"origin": "https://x/a.git", "mirror": "https://x/b.git"}.get(name),
    )
    monkeypatch.setattr(publish_tools.git, "in_progress_operation", lambda root: None)
    monkeypatch.setattr(publish_tools.git, "status_porcelain", lambda root, **kwargs: [])
    monkeypatch.setattr(publish_tools.git, "current_branch", lambda root: "main")
    monkeypatch.setattr(
        publish_tools.git, "unique_snapshot_branch_name", lambda root: "snapshot-tmp"
    )
    run_calls: list[list[str]] = []

    def _fake_run(cmd: list[str], root: Path, *, dry_run: bool, label: str) -> str:
        run_calls.append(cmd)
        return ""

    monkeypatch.setattr(publish_tools.git, "run", _fake_run)
    tools = _publish_tools(tmp_path)
    ctx = _ctx(tmp_path)

    async def _run() -> PublishSnapshotResult:
        return await tools["rrt_publish_snapshot"](
            ctx, remote="mirror", branch="main", message="snap", dry_run=False, confirm=True
        )

    result = asyncio.run(_run())
    assert result.published is True
    assert result.dry_run is False
    assert result.error is None
    assert any(cmd[:2] == ["git", "push"] for cmd in run_calls)
    assert any(cmd[:2] == ["git", "checkout"] and cmd[-1] == "main" for cmd in run_calls)
    assert any(cmd[:3] == ["git", "branch", "-D"] for cmd in run_calls)


def test_rrt_publish_snapshot_excludes_matching_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(publish_tools.git, "is_git_repository", lambda root: True)
    monkeypatch.setattr(
        publish_tools.git,
        "remote_url",
        lambda root, name: {"origin": "https://x/a.git", "mirror": "https://x/b.git"}.get(name),
    )
    monkeypatch.setattr(publish_tools.git, "in_progress_operation", lambda root: None)
    monkeypatch.setattr(publish_tools.git, "status_porcelain", lambda root, **kwargs: [])
    monkeypatch.setattr(publish_tools.git, "current_branch", lambda root: "main")
    monkeypatch.setattr(
        publish_tools.git, "unique_snapshot_branch_name", lambda root: "snapshot-tmp"
    )
    monkeypatch.setattr(
        publish_tools.git,
        "tracked_paths",
        lambda root: {"README.md", "docs/superpowers/plans/x.md"},
    )
    run_calls: list[list[str]] = []

    def _fake_run(cmd: list[str], root: Path, *, dry_run: bool, label: str) -> str:
        run_calls.append(cmd)
        return ""

    monkeypatch.setattr(publish_tools.git, "run", _fake_run)
    tools = _publish_tools(tmp_path)
    ctx = _ctx(tmp_path)

    async def _run() -> PublishSnapshotResult:
        return await tools["rrt_publish_snapshot"](
            ctx,
            remote="mirror",
            branch="main",
            message="snap",
            exclude=["docs/superpowers/*"],
            dry_run=False,
            confirm=True,
        )

    result = asyncio.run(_run())
    assert result.published is True
    assert result.excluded_paths == ("docs/superpowers/plans/x.md",)
    assert [
        "git",
        "--literal-pathspecs",
        "rm",
        "-f",
        "-r",
        "--",
        "docs/superpowers/plans/x.md",
    ] in run_calls


@pytest.mark.parametrize(
    ("status", "tracked", "dry_run", "error"),
    [
        ([" M a.py"], {"a.py"}, False, "uncommitted changes"),
        ([" M a.py"], {"a.py"}, True, None),
        ([], None, False, "Cannot list the tracked files"),
        ([], None, True, "Cannot list the tracked files"),
    ],
)
def test_rrt_publish_snapshot_refuses_what_it_cannot_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: list[str],
    tracked: set[str] | None,
    dry_run: bool,
    error: str | None,
) -> None:
    """Uncommitted changes and an unreadable file list stop the push, as in the CLI."""
    fake = {
        "is_git_repository": lambda root: True,
        "remote_url": lambda root, name: "https://x/a.git" if name == "origin" else None,
        "in_progress_operation": lambda root: None,
        "status_porcelain": lambda root, untracked_files=None: status,
        "tracked_paths": lambda root: tracked,
        "run": lambda *args, **kwargs: pytest.fail("git must not run"),
    }
    for name, replacement in fake.items():
        monkeypatch.setattr(publish_tools.git, name, replacement)
    tools = _publish_tools(tmp_path)
    ctx = _ctx(tmp_path)

    async def _run() -> PublishSnapshotResult:
        return await tools["rrt_publish_snapshot"](
            ctx, remote="mirror", exclude=["internal/*"], dry_run=dry_run, confirm=True
        )

    result = asyncio.run(_run())
    assert result.published is False
    if error is None:
        assert result.error is None
    else:
        assert result.error is not None and error in result.error


def test_rrt_publish_snapshot_apply_push_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(publish_tools.git, "is_git_repository", lambda root: True)
    monkeypatch.setattr(
        publish_tools.git,
        "remote_url",
        lambda root, name: {"origin": "https://x/a.git", "mirror": "https://x/b.git"}.get(name),
    )
    monkeypatch.setattr(publish_tools.git, "in_progress_operation", lambda root: None)
    monkeypatch.setattr(publish_tools.git, "status_porcelain", lambda root, **kwargs: [])
    monkeypatch.setattr(publish_tools.git, "current_branch", lambda root: "main")
    monkeypatch.setattr(
        publish_tools.git, "unique_snapshot_branch_name", lambda root: "snapshot-tmp"
    )
    cleanup_calls: list[list[str]] = []

    def _fake_run(cmd: list[str], root: Path, *, dry_run: bool, label: str) -> str:
        if cmd[:2] == ["git", "push"]:
            raise RuntimeError("git push --force failed (exit 1): rejected")
        cleanup_calls.append(cmd)
        return ""

    monkeypatch.setattr(publish_tools.git, "run", _fake_run)
    tools = _publish_tools(tmp_path)
    ctx = _ctx(tmp_path)

    async def _run() -> PublishSnapshotResult:
        return await tools["rrt_publish_snapshot"](
            ctx, remote="mirror", branch="main", dry_run=False, confirm=True
        )

    result = asyncio.run(_run())
    assert result.published is False
    assert result.dry_run is False
    assert result.error is not None
    assert "rejected" in result.error
    assert any(cmd[:2] == ["git", "checkout"] for cmd in cleanup_calls)
    assert any(cmd[:3] == ["git", "branch", "-D"] for cmd in cleanup_calls)


def test_rrt_publish_snapshot_cleanup_failure_does_not_mask_push_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed cleanup step must warn, not replace the original push error."""
    monkeypatch.setattr(publish_tools.git, "is_git_repository", lambda root: True)
    monkeypatch.setattr(
        publish_tools.git,
        "remote_url",
        lambda root, name: {"origin": "https://x/a.git", "mirror": "https://x/b.git"}.get(name),
    )
    monkeypatch.setattr(publish_tools.git, "in_progress_operation", lambda root: None)
    monkeypatch.setattr(publish_tools.git, "status_porcelain", lambda root, **kwargs: [])
    monkeypatch.setattr(publish_tools.git, "current_branch", lambda root: "main")
    monkeypatch.setattr(
        publish_tools.git, "unique_snapshot_branch_name", lambda root: "snapshot-tmp"
    )

    def _fake_run(cmd: list[str], root: Path, *, dry_run: bool, label: str) -> str:
        if cmd[:2] == ["git", "push"]:
            raise RuntimeError("git push --force failed (exit 1): rejected")
        if cmd[:2] == ["git", "checkout"] and "--orphan" not in cmd:
            raise RuntimeError("checkout failed (exit 128): could not restore branch")
        if cmd[:2] == ["git", "branch"]:
            raise RuntimeError("branch failed (exit 1): branch not found")
        return ""

    monkeypatch.setattr(publish_tools.git, "run", _fake_run)
    tools = _publish_tools(tmp_path)
    ctx = _ctx(tmp_path)

    async def _run() -> PublishSnapshotResult:
        return await tools["rrt_publish_snapshot"](
            ctx, remote="mirror", branch="main", dry_run=False, confirm=True
        )

    result = asyncio.run(_run())
    assert result.published is False
    assert result.error is not None
    assert "rejected" in result.error
    warned = [call.args[0] for call in ctx.warning.call_args_list]
    assert any("failed to restore branch" in message for message in warned)
    assert any("failed to delete temp branch" in message for message in warned)


def test_rrt_publish_snapshot_cleanup_failure_after_success_still_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A published snapshot is still reported as success even if cleanup fails."""
    monkeypatch.setattr(publish_tools.git, "is_git_repository", lambda root: True)
    monkeypatch.setattr(
        publish_tools.git,
        "remote_url",
        lambda root, name: {"origin": "https://x/a.git", "mirror": "https://x/b.git"}.get(name),
    )
    monkeypatch.setattr(publish_tools.git, "in_progress_operation", lambda root: None)
    monkeypatch.setattr(publish_tools.git, "status_porcelain", lambda root, **kwargs: [])
    monkeypatch.setattr(publish_tools.git, "current_branch", lambda root: "main")
    monkeypatch.setattr(
        publish_tools.git, "unique_snapshot_branch_name", lambda root: "snapshot-tmp"
    )

    def _fake_run(cmd: list[str], root: Path, *, dry_run: bool, label: str) -> str:
        if cmd[:2] == ["git", "checkout"] and "--orphan" not in cmd:
            raise RuntimeError("checkout failed (exit 128): could not restore branch")
        if cmd[:2] == ["git", "branch"]:
            raise RuntimeError("branch failed (exit 1): branch not found")
        return ""

    monkeypatch.setattr(publish_tools.git, "run", _fake_run)
    tools = _publish_tools(tmp_path)
    ctx = _ctx(tmp_path)

    async def _run() -> PublishSnapshotResult:
        return await tools["rrt_publish_snapshot"](
            ctx, remote="mirror", branch="main", dry_run=False, confirm=True
        )

    result = asyncio.run(_run())
    assert result.published is True
    assert result.error is None
    warned = [call.args[0] for call in ctx.warning.call_args_list]
    assert any("failed to restore branch" in message for message in warned)
    assert any("failed to delete temp branch" in message for message in warned)


# ── eol tools ─────────────────────────────────────────────────────────────────


def _eol_tools(tmp_path: Path, config: Any = None) -> tuple[dict[str, Any], MagicMock]:
    mcp = _CaptureMCP()
    register_eol(mcp)  # ty: ignore[invalid-argument-type]
    return mcp._tools, _ctx(tmp_path, config=config)


def test_rrt_eol_default_python_no_config(tmp_path: Path) -> None:
    tools, ctx = _eol_tools(tmp_path)
    with (
        patch(
            "repo_release_tools.commands.eol_check.detect_host_version",
            return_value="3.12.4",
        ),
        patch(
            "repo_release_tools.commands.eol_check.detect_project_minimum",
            return_value="3.12.0",
        ),
        patch("repo_release_tools.commands.eol_check.get_eol_records", return_value=[]),
    ):
        result = tools["rrt_eol"](ctx)
    assert isinstance(result, EolResponse)
    assert result.all_ok is True
    names = {c.name for c in result.checks}
    assert names == {"eol.python.host", "eol.python.minimum"}


def test_rrt_eol_language_param_overrides_config_default(tmp_path: Path) -> None:
    eol_cfg = EolConfig(languages=("go",))
    config = MagicMock(eol=eol_cfg)
    tools, ctx = _eol_tools(tmp_path, config=config)
    with (
        patch(
            "repo_release_tools.commands.eol_check.detect_host_version",
            return_value="20.0.0",
        ),
        patch(
            "repo_release_tools.commands.eol_check.detect_project_minimum",
            return_value="20.0.0",
        ),
        patch("repo_release_tools.commands.eol_check.get_eol_records", return_value=[]),
    ):
        result = tools["rrt_eol"](ctx, language="node")
    names = {c.name for c in result.checks}
    assert names == {"eol.node.host", "eol.node.minimum"}


def test_rrt_eol_reports_error_status(tmp_path: Path) -> None:
    eol_record = EolRecord(
        cycle="3.10",
        release_date=None,
        eol_date=date(2023, 10, 1),
        is_eol=True,
        days_until_eol=None,
    )
    tools, ctx = _eol_tools(tmp_path)
    with (
        patch(
            "repo_release_tools.commands.eol_check.detect_host_version",
            return_value="3.10.0",
        ),
        patch(
            "repo_release_tools.commands.eol_check.detect_project_minimum",
            return_value="3.10.0",
        ),
        patch(
            "repo_release_tools.commands.eol_check.get_eol_records",
            return_value=[eol_record],
        ),
    ):
        result = tools["rrt_eol"](ctx)
    assert result.all_ok is False
    assert any(c.status == "error" for c in result.checks)


def test_rrt_eol_suppresses_stdout(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """run_eol_checks prints unconditionally; the tool must not leak it to stdout."""
    tools, ctx = _eol_tools(tmp_path)
    with (
        patch(
            "repo_release_tools.commands.eol_check.detect_host_version",
            return_value="3.12.4",
        ),
        patch(
            "repo_release_tools.commands.eol_check.detect_project_minimum",
            return_value="3.12.0",
        ),
        patch("repo_release_tools.commands.eol_check.get_eol_records", return_value=[]),
    ):
        tools["rrt_eol"](ctx)
    assert capsys.readouterr().out == ""


# ── release-check tools ──────────────────────────────────────────────────────


def _release_tools(tmp_path: Path) -> dict[str, Any]:
    mcp = _CaptureMCP()
    register_release(mcp)  # ty: ignore[invalid-argument-type]
    return mcp._tools


def _release_group_config(
    tmp_path: Path,
    *,
    pin_targets: list[Any] | None = None,
    global_pin_targets: list[Any] | None = None,
) -> RrtConfig:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "1.0.0"\n', encoding="utf-8"
    )
    (tmp_path / "CHANGELOG.md").write_text("# Changelog\n\n## [Unreleased]\n", encoding="utf-8")
    target = VersionTarget(path=tmp_path / "pyproject.toml", kind="pep621")
    group = VersionGroup(
        name="default",
        release_branch="release/v{version}",
        changelog_file=tmp_path / "CHANGELOG.md",
        lock_command=[],
        generated_files=[],
        version_targets=[target],
        pin_targets=pin_targets or [],
    )
    return RrtConfig(
        root=tmp_path,
        config_file=tmp_path / "pyproject.toml",
        version_groups=[group],
        global_pin_targets=global_pin_targets or [],
    )


def test_rrt_release_check_no_config(tmp_path: Path) -> None:
    tools = _release_tools(tmp_path)
    ctx = _ctx(tmp_path, config=None)
    result = tools["rrt_release_check"](ctx)
    assert isinstance(result, ReleaseCheckResponse)
    assert result.all_ok is False
    assert result.error == "No rrt configuration found."


def test_rrt_release_check_config_error(tmp_path: Path) -> None:
    tools = _release_tools(tmp_path)
    ctx = _ctx(tmp_path, config=None)
    ctx.lifespan_context["config_error"] = "boom"
    result = tools["rrt_release_check"](ctx)
    assert result.all_ok is False
    assert "boom" in (result.error or "")


def test_rrt_release_check_all_ok(tmp_path: Path) -> None:
    tools = _release_tools(tmp_path)
    config = _release_group_config(tmp_path)
    ctx = _ctx(tmp_path, config=config)
    result = tools["rrt_release_check"](ctx)
    assert result.all_ok is True
    assert len(result.groups) == 1
    assert result.groups[0].group == "default"
    assert result.groups[0].ok is True
    assert any(e.message.endswith("CHANGELOG.md exists") for e in result.groups[0].entries)


def test_rrt_release_check_missing_version_target(tmp_path: Path) -> None:
    tools = _release_tools(tmp_path)
    config = _release_group_config(tmp_path)
    (tmp_path / "pyproject.toml").unlink()
    ctx = _ctx(tmp_path, config=config)
    result = tools["rrt_release_check"](ctx)
    assert result.all_ok is False
    assert result.groups[0].ok is False
    assert any(not e.ok and e.severity == "error" for e in result.groups[0].entries)


def test_rrt_release_check_dedupes_pin_targets_across_global_and_group(
    tmp_path: Path,
) -> None:
    action_file = tmp_path / "action.py"
    action_file.write_text("Anselmoo/repo-release-tools@v1.0.0\n", encoding="utf-8")
    pin = PinTarget(
        path=action_file,
        pattern=r"(Anselmoo/repo-release-tools@v)(\d+\.\d+\.\d+)()",
    )
    config = _release_group_config(
        tmp_path,
        pin_targets=[pin],
        global_pin_targets=[pin],
    )
    tools = _release_tools(tmp_path)
    ctx = _ctx(tmp_path, config=config)
    result = tools["rrt_release_check"](ctx)
    pin_entries = [e for e in result.groups[0].entries if "action.py" in e.message]
    assert len(pin_entries) == 1
    assert pin_entries[0].ok is True


def test_rrt_release_check_missing_pin_target_file(tmp_path: Path) -> None:
    pin = PinTarget(path=tmp_path / "missing.md", pattern=r"(v)(\d+\.\d+\.\d+)()")
    config = _release_group_config(tmp_path, pin_targets=[pin])
    tools = _release_tools(tmp_path)
    ctx = _ctx(tmp_path, config=config)
    result = tools["rrt_release_check"](ctx)
    assert result.all_ok is False
    assert result.groups[0].ok is False
    assert any("not found" in e.message and not e.ok for e in result.groups[0].entries)


def test_rrt_release_check_pin_drift_skipped_when_version_target_missing(
    tmp_path: Path,
) -> None:
    """Missing primary version target + configured pins must not crash the tool.

    Regression test: `rrt_release_check` previously called `_check_pin_target`
    with the old 2-arg signature (a CI-breaking merge conflict with the PR
    that added the 3rd `expected_version` arg), and separately,
    `_resolve_expected_version` must not let an unguarded `read_version_string`
    raise `FileNotFoundError` when the primary target file doesn't exist.
    """
    action_file = tmp_path / "action.py"
    action_file.write_text("Anselmoo/repo-release-tools@v9.9.9\n", encoding="utf-8")
    pin = PinTarget(
        path=action_file,
        pattern=r"(Anselmoo/repo-release-tools@v)(\d+\.\d+\.\d+)()",
    )
    config = _release_group_config(tmp_path, pin_targets=[pin])
    (tmp_path / "pyproject.toml").unlink()
    tools = _release_tools(tmp_path)
    ctx = _ctx(tmp_path, config=config)

    result = tools["rrt_release_check"](ctx)

    assert result.all_ok is False  # missing version target is still a reported error
    pin_entries = [e for e in result.groups[0].entries if "action.py" in e.message]
    assert len(pin_entries) == 1
    assert pin_entries[0].message.endswith("match")
    assert "drift" not in pin_entries[0].message


def test_rrt_release_check_warns_on_bad_version_source(tmp_path: Path) -> None:
    """A `version_source` that doesn't match any target surfaces a warning entry."""
    action_file = tmp_path / "action.py"
    action_file.write_text("Anselmoo/repo-release-tools@v1.0.0\n", encoding="utf-8")
    pin = PinTarget(
        path=action_file,
        pattern=r"(Anselmoo/repo-release-tools@v)(\d+\.\d+\.\d+)()",
    )
    config = _release_group_config(tmp_path, pin_targets=[pin])
    group = config.version_groups[0]
    config.version_groups[0] = VersionGroup(
        name=group.name,
        release_branch=group.release_branch,
        changelog_file=group.changelog_file,
        lock_command=group.lock_command,
        generated_files=group.generated_files,
        version_targets=group.version_targets,
        pin_targets=group.pin_targets,
        version_source=tmp_path / "no-such-target.py",
    )
    tools = _release_tools(tmp_path)
    ctx = _ctx(tmp_path, config=config)

    result = tools["rrt_release_check"](ctx)

    warnings = [e for e in result.groups[0].entries if "pin drift check skipped" in e.message]
    assert len(warnings) == 1
    assert warnings[0].ok is True
    assert warnings[0].severity == "warning"
    assert "version_source" in warnings[0].message


def test_rrt_release_check_missing_changelog(tmp_path: Path) -> None:
    config = _release_group_config(tmp_path)
    (tmp_path / "CHANGELOG.md").unlink()
    tools = _release_tools(tmp_path)
    ctx = _ctx(tmp_path, config=config)
    result = tools["rrt_release_check"](ctx)
    assert result.all_ok is False
    assert result.groups[0].ok is False
    assert any(
        e.message.endswith("CHANGELOG.md not found") and not e.ok for e in result.groups[0].entries
    )


# ── sync-check tools ─────────────────────────────────────────────────────────


def _sync_tools(tmp_path: Path) -> dict[str, Any]:
    mcp = _CaptureMCP()
    register_sync(mcp)  # ty: ignore[invalid-argument-type]
    return mcp._tools


def _sync_group_config(
    tmp_path: Path,
    *,
    upstream_package: str | None = "example-pkg",
    upstream_provider: str = "pypi",
    default_group_name: str | None = None,
) -> RrtConfig:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "1.0.0"\n', encoding="utf-8"
    )
    target = VersionTarget(path=tmp_path / "pyproject.toml", kind="pep621")
    group = VersionGroup(
        name="default",
        release_branch="release/v{version}",
        changelog_file=tmp_path / "CHANGELOG.md",
        lock_command=[],
        generated_files=[],
        version_targets=[target],
        upstream_package=upstream_package,
        upstream_provider=upstream_provider,
    )
    return RrtConfig(
        root=tmp_path,
        config_file=tmp_path / "pyproject.toml",
        version_groups=[group],
        default_group_name=default_group_name,
    )


def test_rrt_sync_check_no_config(tmp_path: Path) -> None:
    tools = _sync_tools(tmp_path)
    ctx = _ctx(tmp_path, config=None)
    result = tools["rrt_sync_check"](ctx)
    assert isinstance(result, SyncCheckResponse)
    assert result.error == "No rrt configuration found."


def test_rrt_sync_check_unknown_group(tmp_path: Path) -> None:
    config = _sync_group_config(tmp_path)
    tools = _sync_tools(tmp_path)
    ctx = _ctx(tmp_path, config=config)
    result = tools["rrt_sync_check"](ctx, group="nonexistent")
    assert result.error is not None
    assert "Unknown version group" in result.error


def test_rrt_sync_check_no_upstream_package(tmp_path: Path) -> None:
    config = _sync_group_config(tmp_path, upstream_package=None)
    tools = _sync_tools(tmp_path)
    ctx = _ctx(tmp_path, config=config)
    result = tools["rrt_sync_check"](ctx)
    assert result.group == "default"
    assert result.error == "No [tool.rrt.upstream] package configured."


def test_rrt_sync_check_reports_newer_versions(tmp_path: Path) -> None:
    config = _sync_group_config(tmp_path)
    tools = _sync_tools(tmp_path)
    ctx = _ctx(tmp_path, config=config)
    with patch(
        "repo_release_tools.sync.providers.fetch_versions",
        return_value=["0.9.0", "1.0.0", "1.1.0", "1.2.0", "not-a-version"],
    ) as mock_fetch:
        result = tools["rrt_sync_check"](ctx)
    mock_fetch.assert_called_once_with("example-pkg", "pypi")
    assert result.error is None
    assert result.current == "1.0.0"
    assert result.upstream_package == "example-pkg"
    assert result.upstream_provider == "pypi"
    assert result.newer_versions == ["1.1.0", "1.2.0"]


def test_rrt_sync_check_orders_pre_releases_by_semver_precedence(tmp_path: Path) -> None:
    """rc.10 is reported as newer than rc.2 (SemVer 2.0 section 11), matching the CLI."""
    config = _sync_group_config(tmp_path)
    tools = _sync_tools(tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "1.0.0-rc.2"\n', encoding="utf-8"
    )
    ctx = _ctx(tmp_path, config=config)
    with patch(
        "repo_release_tools.sync.providers.fetch_versions",
        return_value=["1.0.0-rc.10", "1.0.0-rc.1", "1.0.0-rc.2", "1.0.0-rc.3"],
    ):
        result = tools["rrt_sync_check"](ctx)
    assert result.error is None
    assert result.current == "1.0.0-rc.2"
    assert result.newer_versions == ["1.0.0-rc.3", "1.0.0-rc.10"]


def test_rrt_sync_check_no_newer_versions(tmp_path: Path) -> None:
    config = _sync_group_config(tmp_path)
    tools = _sync_tools(tmp_path)
    ctx = _ctx(tmp_path, config=config)
    with patch(
        "repo_release_tools.sync.providers.fetch_versions",
        return_value=["1.0.0"],
    ):
        result = tools["rrt_sync_check"](ctx)
    assert result.newer_versions == []


# ── folder-check tools ───────────────────────────────────────────────────────


def _folder_tools(tmp_path: Path) -> dict[str, Any]:
    mcp = _CaptureMCP()
    register_folder(mcp)  # ty: ignore[invalid-argument-type]
    return mcp._tools


def test_rrt_folder_check_passes_for_python_package_template(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "example"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    (tmp_path / "README.md").write_text("# Example\n", encoding="utf-8")
    (tmp_path / "src" / "package").mkdir(parents=True)
    (tmp_path / "src" / "package" / "__init__.py").write_text(
        '"""Example package."""\n', encoding="utf-8"
    )
    (tmp_path / "tests").mkdir()

    tools = _folder_tools(tmp_path)
    ctx = _ctx(tmp_path)
    result = tools["rrt_folder_check"](ctx, template=["python-package"])
    assert isinstance(result, FolderCheckResponse)
    assert result.ok is True
    assert result.violation_count == 0


def test_rrt_folder_check_reports_violations_for_missing_template_files(
    tmp_path: Path,
) -> None:
    tools = _folder_tools(tmp_path)
    ctx = _ctx(tmp_path)
    result = tools["rrt_folder_check"](ctx, template=["python-package"])
    assert result.ok is False
    assert result.violation_count > 0
    assert any(not t.ok and t.violations for t in result.targets)


# ── docs-check tools ─────────────────────────────────────────────────────────


def _docs_repo(tmp_path: Path) -> Path:
    (tmp_path / "src").mkdir()
    (tmp_path / "pyproject.toml").write_text(
        """
[project]
name = "test-project"
version = "1.0.0"

[tool.rrt.docs]
extraction_mode = "explicit"
formats = ["md", "json"]
languages = ["python"]
src_dir = "src"

[[tool.rrt.version_targets]]
path = "pyproject.toml"
kind = "pep621"
""",
        encoding="utf-8",
    )
    (tmp_path / "src" / "module.py").write_text(
        '# sym: hello\nHELLO_DOC = """\nHello docs.\n"""\n',
        encoding="utf-8",
    )
    return tmp_path


def _generate_docs_lock(repo: Path) -> None:
    from repo_release_tools.commands.docs_cmd import _cmd_generate

    _cmd_generate(argparse.Namespace(root=str(repo), dry_run=False, format="toml", lang=None))


def test_rrt_docs_check_current(tmp_path: Path) -> None:
    repo = _docs_repo(tmp_path)
    _generate_docs_lock(repo)
    config = load_or_autodetect_config(repo)

    mcp = _CaptureMCP()
    register_docs(mcp)  # ty: ignore[invalid-argument-type]
    ctx = _ctx(repo, config=config)
    result = mcp._tools["rrt_docs_check"](ctx)
    assert isinstance(result, DocsCheckResponse)
    assert result.is_current is True
    assert result.messages == []


def test_rrt_docs_check_stale(tmp_path: Path) -> None:
    repo = _docs_repo(tmp_path)
    _generate_docs_lock(repo)
    (repo / "src" / "new_module.py").write_text(
        '# sym: new\nNEW_DOC = """New doc"""\n', encoding="utf-8"
    )
    config = load_or_autodetect_config(repo)

    mcp = _CaptureMCP()
    register_docs(mcp)  # ty: ignore[invalid-argument-type]
    ctx = _ctx(repo, config=config)
    result = mcp._tools["rrt_docs_check"](ctx)
    assert result.is_current is False
    assert result.messages


def test_rrt_docs_check_no_config_uses_default(tmp_path: Path) -> None:
    repo = _docs_repo(tmp_path)
    mcp = _CaptureMCP()
    register_docs(mcp)  # ty: ignore[invalid-argument-type]
    ctx = _ctx(repo, config=None)
    result = mcp._tools["rrt_docs_check"](ctx)
    assert isinstance(result, DocsCheckResponse)

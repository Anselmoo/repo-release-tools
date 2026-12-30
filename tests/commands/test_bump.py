"""Tests for version bumping and changelog update logic."""

from __future__ import annotations

import argparse
import dataclasses
import os
import re
import subprocess
import sys
from argparse import Namespace
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import pytest
from repo_fixtures import commit_as, init_git_repo, init_two_prefix_history

from repo_release_tools import cli
from repo_release_tools.commands.bump import (
    BumpResolutionError,
    Options,
    _cmd_bump_batch,
    apply_bump_files,
    cmd_bump,
    finalize_bump_git,
    git_log_since_latest_tag,
    infer_prerelease_base,
    refresh_bump_generated_assets,
    refresh_bump_lockfile,
    register,
    resolve_bump_target,
    resolve_changelog_mode,
    update_changelog,
)
from repo_release_tools.config import (
    GeneratedAsset,
    PinTarget,
    RrtConfig,
    VersionGroup,
    VersionTarget,
)
from repo_release_tools.conventions import build_registry
from repo_release_tools.preflight import PreflightError
from repo_release_tools.ui import GLYPHS
from repo_release_tools.version.calver import CalVersion
from repo_release_tools.version.semver import Version
from repo_release_tools.version.targets import VersionWriteEvent


def _options(**overrides: object) -> Options:
    """Build an Options with sensible defaults for resolve/apply tests."""
    defaults: dict[str, object] = {
        "bump": "patch",
        "group": None,
        "dry_run": False,
        "force": False,
        "no_commit": False,
        "no_verify": False,
        "no_changelog": False,
        "no_pin_sync": False,
        "no_update": False,
        "include_maintenance": False,
        "changelog_mode": None,
        "base_branch": None,
        "calver_scheme": "YYYY.MM.DD",
        "verbose": 0,
        "prerelease_base": None,
    }
    defaults.update(overrides)
    return Options(**defaults)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]


def _default_group_config(tmp_path: Path) -> tuple[VersionGroup, RrtConfig]:
    target = VersionTarget(path=tmp_path / "pyproject.toml", kind="pep621")
    group = VersionGroup(
        name="default",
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
        default_group_name="default",
    )
    return group, config


def test_resolve_bump_target_unknown_group_raises(tmp_path: Path) -> None:
    """resolve_bump_target raises BumpResolutionError for an unknown group name."""
    _, config = _default_group_config(tmp_path)
    (tmp_path / "pyproject.toml").write_text('version = "1.0.0"\n', encoding="utf-8")
    opts = _options(bump="patch", group="does-not-exist")

    with pytest.raises(BumpResolutionError):
        resolve_bump_target(config, opts)


def test_resolve_bump_target_computes_patch_bump(tmp_path: Path) -> None:
    """resolve_bump_target computes the new version for a plain semver kind."""
    _, config = _default_group_config(tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "1.2.3"\n', encoding="utf-8"
    )
    opts = _options(bump="patch")

    target = resolve_bump_target(config, opts)

    assert isinstance(target.current, Version)
    assert str(target.new) == "1.2.4"
    assert target.group.name == "default"


def test_resolve_bump_target_accepts_explicit_version_string(tmp_path: Path) -> None:
    """resolve_bump_target accepts an explicit semver string as the bump kind."""
    _, config = _default_group_config(tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "1.2.3"\n', encoding="utf-8"
    )
    opts = _options(bump="9.9.9")

    target = resolve_bump_target(config, opts)

    assert str(target.new) == "9.9.9"


def test_resolve_bump_target_release_kind_finalizes_pre_release(tmp_path: Path) -> None:
    """resolve_bump_target's 'release' kind finalizes a pre-release to its stable target."""
    _, config = _default_group_config(tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "2.0.0-beta.2"\n', encoding="utf-8"
    )
    opts = _options(bump="release")

    target = resolve_bump_target(config, opts)

    assert str(target.new) == "2.0.0"


def test_resolve_bump_target_calver_kind_bumps_to_today(tmp_path: Path) -> None:
    """resolve_bump_target's calver branch produces a CalVersion for today."""
    _, config = _default_group_config(tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "1.2.3"\n', encoding="utf-8"
    )
    opts = _options(bump="calver", calver_scheme="YYYY.MM.DD")

    target = resolve_bump_target(config, opts)

    # Non-calver current is treated as a fresh start (matches original inline behavior).
    assert CalVersion.parse(str(target.new)) == CalVersion.today("YYYY.MM.DD")


def test_resolve_bump_target_invalid_bump_value_raises(tmp_path: Path) -> None:
    """resolve_bump_target raises BumpResolutionError for an unparseable bump value."""
    _, config = _default_group_config(tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "1.2.3"\n', encoding="utf-8"
    )
    opts = _options(bump="not-a-version")

    with pytest.raises(BumpResolutionError, match="Invalid bump value"):
        resolve_bump_target(config, opts)


def test_resolve_bump_target_release_kind_on_stable_raises_resolution_error(
    tmp_path: Path,
) -> None:
    """'release' on an already-stable version must surface as BumpResolutionError,

    not an uncaught ValueError from Version.bump() -- cmd_bump only catches the
    former, so an uncaught ValueError would otherwise crash the CLI (see #233 review).
    """
    _, config = _default_group_config(tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "1.2.3"\n', encoding="utf-8"
    )
    opts = _options(bump="release")

    with pytest.raises(BumpResolutionError, match="Cannot finalize a version"):
        resolve_bump_target(config, opts)


def test_resolve_bump_target_pre_release_kind_on_stable_raises_resolution_error(
    tmp_path: Path,
) -> None:
    """Same guard applies to the pre-existing 'pre-release' kind on a stable version."""
    _, config = _default_group_config(tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "1.2.3"\n', encoding="utf-8"
    )
    opts = _options(bump="pre-release")

    with pytest.raises(BumpResolutionError, match="Cannot bump pre-release"):
        resolve_bump_target(config, opts)


def test_cmd_bump_release_on_stable_exits_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """End-to-end: `rrt bump release` on a stable project exits 1 with a message,

    not an uncaught traceback.
    """
    (tmp_path / "pyproject.toml").write_text(
        '[tool.rrt]\nrelease_branch = "release/v{version}"\nlock_command = []\n\n'
        '[[tool.rrt.version_targets]]\npath = "pyproject.toml"\nkind = "pep621"\n\n'
        '[project]\nname = "x"\nversion = "1.2.3"\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    args = argparse.Namespace(**vars(_options(bump="release", dry_run=True)))

    result = cmd_bump(args)

    assert result == 1
    assert "Cannot finalize a version" in capsys.readouterr().err


def test_apply_bump_files_writes_new_version(tmp_path: Path) -> None:
    """apply_bump_files writes the new version into the group's version target."""
    group, config = _default_group_config(tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "1.2.3"\n', encoding="utf-8"
    )

    changed = apply_bump_files(group, Version.parse("1.2.4"), config, dry_run=False)

    assert (tmp_path / "pyproject.toml") in changed
    assert '"1.2.4"' in (tmp_path / "pyproject.toml").read_text(encoding="utf-8")


def test_apply_bump_files_dry_run_does_not_write(tmp_path: Path) -> None:
    """apply_bump_files in dry-run mode reports the target without writing it."""
    group, config = _default_group_config(tmp_path)
    original = '[project]\nname = "x"\nversion = "1.2.3"\n'
    (tmp_path / "pyproject.toml").write_text(original, encoding="utf-8")

    apply_bump_files(group, Version.parse("1.2.4"), config, dry_run=True)

    assert (tmp_path / "pyproject.toml").read_text(encoding="utf-8") == original


def test_refresh_bump_lockfile_runs_the_configured_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """refresh_bump_lockfile runs group.lock_command via git.run."""
    target = VersionTarget(path=tmp_path / "pyproject.toml", kind="pep621")
    group = VersionGroup(
        name="default",
        release_branch="release/v{version}",
        changelog_file=tmp_path / "CHANGELOG.md",
        lock_command=["echo", "lock"],
        generated_files=[],
        version_targets=[target],
        changelog_workflow="incremental",
    )
    calls: list[list[str]] = []
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.run",
        lambda cmd, root, **kwargs: calls.append(cmd),
    )

    refresh_bump_lockfile(group, tmp_path, dry_run=False)

    assert calls == [["echo", "lock"]]


def test_refresh_bump_generated_assets_runs_each_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """refresh_bump_generated_assets runs every asset's command and returns True on success."""
    target = VersionTarget(path=tmp_path / "pyproject.toml", kind="pep621")
    asset = GeneratedAsset(path=tmp_path / "docs/banner.png", command=["generate", "banner"])
    group = VersionGroup(
        name="default",
        release_branch="release/v{version}",
        changelog_file=tmp_path / "CHANGELOG.md",
        lock_command=[],
        generated_files=[],
        version_targets=[target],
        generated_assets=[asset],
        changelog_workflow="incremental",
    )
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], root: Path, **kwargs: object) -> str:
        calls.append(cmd)
        out = tmp_path / "docs" / "banner.png"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("generated", encoding="utf-8")
        return ""

    monkeypatch.setattr("repo_release_tools.commands.bump.git.run", fake_run)

    ok = refresh_bump_generated_assets(group, tmp_path, dry_run=False)

    assert ok is True
    assert calls == [["generate", "banner"]]


def test_refresh_bump_generated_assets_real_failure_returns_false(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A non-dry-run command failure returns False (caller should exit 1)."""
    target = VersionTarget(path=tmp_path / "pyproject.toml", kind="pep621")
    asset = GeneratedAsset(path=tmp_path / "docs/banner.png", command=["generate", "banner"])
    group = VersionGroup(
        name="default",
        release_branch="release/v{version}",
        changelog_file=tmp_path / "CHANGELOG.md",
        lock_command=[],
        generated_files=[],
        version_targets=[target],
        generated_assets=[asset],
        changelog_workflow="incremental",
    )

    def failing_run(cmd: list[str], root: Path, **kwargs: object) -> str:
        raise RuntimeError("boom")

    monkeypatch.setattr("repo_release_tools.commands.bump.git.run", failing_run)

    assert refresh_bump_generated_assets(group, tmp_path, dry_run=False) is False


def test_refresh_bump_generated_assets_dry_run_failure_warns_and_continues(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A dry-run command failure only warns; the stage still reports success."""
    target = VersionTarget(path=tmp_path / "pyproject.toml", kind="pep621")
    asset = GeneratedAsset(path=tmp_path / "docs/banner.png", command=["generate", "banner"])
    group = VersionGroup(
        name="default",
        release_branch="release/v{version}",
        changelog_file=tmp_path / "CHANGELOG.md",
        lock_command=[],
        generated_files=[],
        version_targets=[target],
        generated_assets=[asset],
        changelog_workflow="incremental",
    )

    def failing_run(cmd: list[str], root: Path, **kwargs: object) -> str:
        raise RuntimeError("boom")

    monkeypatch.setattr("repo_release_tools.commands.bump.git.run", failing_run)

    assert refresh_bump_generated_assets(group, tmp_path, dry_run=True) is True


def test_finalize_bump_git_checks_out_stages_and_commits(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """finalize_bump_git checks out the branch, stages files, and commits in order."""
    target = VersionTarget(path=tmp_path / "pyproject.toml", kind="pep621")
    group = VersionGroup(
        name="default",
        release_branch="release/v{version}",
        changelog_file=tmp_path / "CHANGELOG.md",
        lock_command=[],
        generated_files=[],
        version_targets=[target],
        changelog_workflow="incremental",
    )
    calls: list[list[str]] = []
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.run",
        lambda cmd, root, **kwargs: calls.append(cmd),
    )
    opts = _options(bump="patch", no_commit=False)

    finalize_bump_git(
        group,
        Version.parse("1.2.4"),
        [tmp_path / "pyproject.toml"],
        tmp_path,
        branch_name="release/v1.2.4",
        base="main",
        force=False,
        opts=opts,
    )

    checkout_calls = [c for c in calls if c[:2] == ["git", "checkout"]]
    commit_calls = [c for c in calls if c[:2] == ["git", "commit"]]
    assert checkout_calls[0] == ["git", "checkout", "-b", "release/v1.2.4"]
    assert commit_calls
    # Ordering is contract: checkout happens before commit.
    assert calls.index(checkout_calls[0]) < calls.index(commit_calls[0])


def test_finalize_bump_git_no_commit_stages_without_committing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """finalize_bump_git with --no-commit stages files but never commits."""
    target = VersionTarget(path=tmp_path / "pyproject.toml", kind="pep621")
    group = VersionGroup(
        name="default",
        release_branch="release/v{version}",
        changelog_file=tmp_path / "CHANGELOG.md",
        lock_command=[],
        generated_files=[],
        version_targets=[target],
        changelog_workflow="incremental",
    )
    calls: list[list[str]] = []
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.run",
        lambda cmd, root, **kwargs: calls.append(cmd),
    )
    opts = _options(bump="patch", no_commit=True)

    finalize_bump_git(
        group,
        Version.parse("1.2.4"),
        [tmp_path / "pyproject.toml"],
        tmp_path,
        branch_name="release/v1.2.4",
        base="main",
        force=False,
        opts=opts,
    )

    assert not [c for c in calls if c[:2] == ["git", "commit"]]


def test_resolve_changelog_mode_prefers_requested_mode(tmp_path: Path) -> None:
    """Test that resolve_changelog_mode returns the requested mode when provided."""
    target = VersionTarget(path=tmp_path / "pyproject.toml", kind="pep621")
    group = VersionGroup(
        name="default",
        release_branch="release/v{version}",
        changelog_file=tmp_path / "CHANGELOG.md",
        lock_command=[],
        generated_files=[],
        version_targets=[target],
        changelog_workflow="incremental",
    )

    assert resolve_changelog_mode(group, "promote") == "promote"


def test_resolve_changelog_mode_defaults_to_auto_for_incremental(tmp_path: Path) -> None:
    """Test that resolve_changelog_mode defaults to 'auto' for incremental workflow."""
    target = VersionTarget(path=tmp_path / "pyproject.toml", kind="pep621")
    group = VersionGroup(
        name="default",
        release_branch="release/v{version}",
        changelog_file=tmp_path / "CHANGELOG.md",
        lock_command=[],
        generated_files=[],
        version_targets=[target],
        changelog_workflow="incremental",
    )

    assert resolve_changelog_mode(group, None) == "auto"


def test_resolve_changelog_mode_defaults_to_generate_for_squash(tmp_path: Path) -> None:
    """Test that resolve_changelog_mode defaults to 'generate' for squash workflow."""
    target = VersionTarget(path=tmp_path / "pyproject.toml", kind="pep621")
    group = VersionGroup(
        name="default",
        release_branch="release/v{version}",
        changelog_file=tmp_path / "CHANGELOG.md",
        lock_command=[],
        generated_files=[],
        version_targets=[target],
        changelog_workflow="squash",
    )

    assert resolve_changelog_mode(group, None) == "generate"


def test_resolve_changelog_mode_with_multiple_groups_configured(tmp_path: Path) -> None:
    """Regression test for #175: resolving a single group's mode must not require the
    ambiguous multi-group config to pick a default group.
    """
    target = VersionTarget(path=tmp_path / "pyproject.toml", kind="pep621")
    quality_group = VersionGroup(
        name="quality",
        release_branch="release/quality/v{version}",
        changelog_file=tmp_path / "quality" / "CHANGELOG.md",
        lock_command=[],
        generated_files=[],
        version_targets=[target],
        changelog_workflow="incremental",
    )
    compass_group = VersionGroup(
        name="compass",
        release_branch="release/compass/v{version}",
        changelog_file=tmp_path / "compass" / "CHANGELOG.md",
        lock_command=[],
        generated_files=[],
        version_targets=[target],
        changelog_workflow="squash",
    )
    # Multiple groups, no default_group_name -- config.resolve_group() would raise here.
    RrtConfig(
        root=tmp_path,
        config_file=tmp_path / ".rrt.toml",
        version_groups=[quality_group, compass_group],
    )

    assert resolve_changelog_mode(quality_group, None) == "auto"
    assert resolve_changelog_mode(compass_group, None) == "generate"


def test_git_log_since_latest_tag_uses_latest_tag_range(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls: list[list[str]] = []

    def fake_capture(cmd: list[str], root: Path) -> str:
        calls.append(cmd)
        if cmd[:2] == ["git", "tag"]:
            return "v1.2.0\nv1.1.0\n"
        return "feat: add parser\nfix: tighten validation\n"

    monkeypatch.setattr("repo_release_tools.commands.bump.git.capture", fake_capture)

    assert git_log_since_latest_tag(tmp_path) == ["feat: add parser", "fix: tighten validation"]
    assert calls[1] == ["git", "log", "v1.2.0..HEAD", "--pretty=format:%s"]


def test_git_log_since_latest_tag_uses_head_when_no_tags(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls: list[list[str]] = []

    def fake_capture(cmd: list[str], root: Path) -> str:
        calls.append(cmd)
        if cmd[:2] == ["git", "tag"]:
            return ""
        return "feat: add parser\n"

    monkeypatch.setattr("repo_release_tools.commands.bump.git.capture", fake_capture)

    assert git_log_since_latest_tag(tmp_path) == ["feat: add parser"]
    assert calls[1] == ["git", "log", "HEAD", "--pretty=format:%s"]


def test_git_log_since_latest_tag_ignores_other_groups_tags(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A prefixed group anchors its range to its own tag, not a bare v* one (issue #251)."""
    calls: list[list[str]] = []

    def fake_capture(cmd: list[str], root: Path) -> str:
        calls.append(cmd)
        if cmd[:2] == ["git", "tag"]:
            return "v9.0.0\nsdk-v1.2.0\nsdk-v1.1.0\n"
        return "feat: sdk parser\n"

    monkeypatch.setattr("repo_release_tools.commands.bump.git.capture", fake_capture)

    assert git_log_since_latest_tag(tmp_path, "sdk-v") == ["feat: sdk parser"]
    assert calls[1] == ["git", "log", "sdk-v1.2.0..HEAD", "--pretty=format:%s"]


def test_git_log_since_latest_tag_uses_head_when_prefix_matches_no_tag(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls: list[list[str]] = []

    def fake_capture(cmd: list[str], root: Path) -> str:
        calls.append(cmd)
        if cmd[:2] == ["git", "tag"]:
            return "v1.2.0\n"
        return "feat: first sdk commit\n"

    monkeypatch.setattr("repo_release_tools.commands.bump.git.capture", fake_capture)

    assert git_log_since_latest_tag(tmp_path, "sdk-v") == ["feat: first sdk commit"]
    assert calls[1] == ["git", "log", "HEAD", "--pretty=format:%s"]


def test_git_log_since_latest_tag_scopes_to_changelog_paths(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls: list[list[str]] = []

    def fake_capture(cmd: list[str], root: Path) -> str:
        calls.append(cmd)
        if cmd[:2] == ["git", "tag"]:
            return "v1.2.0\n"
        return "feat: sdk only\n"

    monkeypatch.setattr("repo_release_tools.commands.bump.git.capture", fake_capture)

    assert git_log_since_latest_tag(tmp_path, "v", ["sdk/", "shared/api.json"]) == [
        "feat: sdk only"
    ]
    assert calls[1] == [
        "git",
        "log",
        "v1.2.0..HEAD",
        "--pretty=format:%s",
        "--",
        "sdk/",
        "shared/api.json",
    ]


def test_git_log_since_latest_tag_real_repo_resolves_each_group_prefix(tmp_path: Path) -> None:
    """Each group's range starts at its own newest tag by version precedence (T0.3)."""
    init_two_prefix_history(tmp_path)

    assert git_log_since_latest_tag(tmp_path, "sdk-v") == ["feat: sdk after sdk-v2"]
    assert git_log_since_latest_tag(tmp_path) == [
        "feat: sdk after sdk-v2",
        "feat: core after v1",
    ]


def test_git_log_since_latest_tag_prefers_final_over_newer_named_rc(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """``v1.0.0`` anchors the range even though ``git tag`` lists ``rc.2`` after it."""
    calls: list[list[str]] = []

    def fake_capture(cmd: list[str], root: Path) -> str:
        calls.append(cmd)
        if cmd == ["git", "tag"]:
            return "v1.0.0\nv1.0.0-rc.1\nv1.0.0-rc.2\nvnext\n"
        return "fix: after final\n"

    monkeypatch.setattr("repo_release_tools.commands.bump.git.capture", fake_capture)

    assert git_log_since_latest_tag(tmp_path) == ["fix: after final"]
    assert calls == [["git", "tag"], ["git", "log", "v1.0.0..HEAD", "--pretty=format:%s"]]


def test_update_changelog_generate_renders_group_token_in_tag_prefix(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A ``{group}-v`` tag_prefix resolves to the group's own ``sdk-v`` tags."""
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("# Changelog\n\n## [Unreleased]\n\n", encoding="utf-8")
    group = VersionGroup(
        name="sdk",
        release_branch="release/sdk/v{version}",
        changelog_file=changelog,
        lock_command=[],
        generated_files=[],
        version_targets=[VersionTarget(path=tmp_path / "pyproject.toml", kind="pep621")],
        tag_prefix="{group}-v",
    )
    config = RrtConfig(
        root=tmp_path,
        config_file=tmp_path / ".rrt.toml",
        version_groups=[group],
        default_group_name="sdk",
    )
    seen: list[str] = []

    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git_log_since_latest_tag",
        lambda root, prefix, paths: (seen.append(prefix), ["feat: sdk thing"])[1],
    )

    update_changelog(config, "1.3.0", include_maintenance=False, dry_run=False)

    assert seen == ["sdk-v"]


def test_update_changelog_generate_passes_group_tag_prefix_and_paths(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The group's own tag_prefix/changelog_paths reach the git range lookup."""
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("# Changelog\n\n## [Unreleased]\n\n", encoding="utf-8")
    group = VersionGroup(
        name="sdk",
        release_branch="release/sdk/v{version}",
        changelog_file=changelog,
        lock_command=[],
        generated_files=[],
        version_targets=[VersionTarget(path=tmp_path / "pyproject.toml", kind="pep621")],
        tag_prefix="sdk-v",
        changelog_paths=["sdk/"],
    )
    config = RrtConfig(
        root=tmp_path,
        config_file=tmp_path / ".rrt.toml",
        version_groups=[group],
        default_group_name="sdk",
    )
    seen: list[tuple[Path, str, list[str]]] = []

    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git_log_since_latest_tag",
        lambda root, prefix, paths: (seen.append((root, prefix, paths)), ["feat: sdk thing"])[1],
    )

    update_changelog(config, "1.3.0", include_maintenance=False, dry_run=False)

    assert seen == [(tmp_path, "sdk-v", ["sdk/"])]
    assert "feat" not in changelog.read_text(encoding="utf-8").split("[Unreleased]")[0]
    assert "sdk thing" in changelog.read_text(encoding="utf-8")


def test_update_changelog_skips_missing_file(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = VersionTarget(path=tmp_path / "pyproject.toml", kind="pep621")
    group = VersionGroup(
        name="default",
        release_branch="release/v{version}",
        changelog_file=tmp_path / "MISSING.md",
        lock_command=[],
        generated_files=[],
        version_targets=[target],
    )
    config = RrtConfig(
        root=tmp_path,
        config_file=tmp_path / ".rrt.toml",
        version_groups=[group],
        default_group_name="default",
    )

    update_changelog(config, "1.2.3", include_maintenance=False, dry_run=False)

    assert "MISSING.md not found" in capsys.readouterr().out


def test_update_changelog_promote_dry_run_shows_preview(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(
        "# Changelog\n\n## [Unreleased]\n\n### Added\n- parser\n\n## [1.0.0] - 2025-01-01\n",
        encoding="utf-8",
    )
    config = _make_config(tmp_path, changelog)

    update_changelog(
        config,
        "1.1.0",
        include_maintenance=False,
        dry_run=True,
        changelog_mode="promote",
    )

    output = capsys.readouterr().out
    assert "Would update" in output
    assert "promote [Unreleased]" in output
    assert "1.1.0" in output


def test_update_changelog_generate_dry_run_shows_ellipsis_for_long_preview(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git_log_since_latest_tag",
        lambda root, prefix="v", paths=(): [f"feat: item {i}" for i in range(12)],
    )
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("# Changelog\n\n## [Unreleased]\n\n", encoding="utf-8")
    config = _make_config(tmp_path, changelog)

    update_changelog(
        config,
        "1.1.0",
        include_maintenance=True,
        dry_run=True,
        changelog_mode="generate",
    )

    output = capsys.readouterr().out
    assert "Would update" in output
    assert "prepend" in output
    assert "…" in output or "..." in output


def test_cmd_bump_reports_loaded_config_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.load_or_autodetect_config",
        lambda root: (_ for _ in ()).throw(ValueError("broken config")),
    )

    result = cmd_bump(Namespace(force=False))

    assert result == 1
    assert "broken config" in capsys.readouterr().err


def test_cmd_bump_rejects_autodetected_version_mismatch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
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
        config_file=tmp_path / ".rrt.autodetected.toml",
        version_groups=[group],
        default_group_name="default",
        autodetected=True,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.load_or_autodetect_config",
        lambda root: config,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.check_autodetected_version_consistency",
        lambda config: "version mismatch",
    )

    result = cmd_bump(Namespace(force=False))

    assert result == 1
    err = capsys.readouterr().err
    assert "auto-detected" in err
    assert "version mismatch" in err


def test_cmd_bump_stages_changelog_and_commits(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / ".rrt.toml").write_text(
        """\
[tool.rrt]
release_branch = "release/v{version}"
lock_command = []

[[tool.rrt.version_targets]]
path = "package.json"
kind = "package_json"
""",
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text(
        '{\n  "name": "example",\n  "version": "0.1.0"\n}\n',
        encoding="utf-8",
    )
    (tmp_path / "CHANGELOG.md").write_text("# Changelog\n", encoding="utf-8")

    calls: list[list[str]] = []

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean",
        lambda root: True,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists",
        lambda root, branch: False,
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")
    version_calls: list[tuple[list[VersionTarget], str, bool]] = []

    def fake_replace_all_versions_atomic(
        targets: list[VersionTarget],
        new_version: str,
        *,
        dry_run: bool,
    ) -> list[VersionWriteEvent]:
        version_calls.append((targets, new_version, dry_run))
        return [
            VersionWriteEvent(path=t.path, new_version=new_version, dry_run=dry_run)
            for t in targets
        ]

    monkeypatch.setattr(
        "repo_release_tools.commands.bump.replace_all_versions_atomic",
        fake_replace_all_versions_atomic,
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.update_changelog", lambda *a, **k: None)

    def fake_run(
        cmd: list[str],
        root: Path,
        *,
        dry_run: bool,
        label: str,
        suppress_announce: bool = False,
    ) -> str:
        calls.append(cmd)
        return ""

    monkeypatch.setattr("repo_release_tools.commands.bump.git.run", fake_run)

    result = cmd_bump(
        Namespace(
            bump="minor",
            dry_run=False,
            no_commit=False,
            no_changelog=False,
            no_update=True,
            include_maintenance=False,
            base_branch=None,
            group=None,
        ),
    )

    assert result == 0
    assert len(version_calls) == 1
    assert version_calls[0][1] == "0.2.0"
    assert version_calls[0][2] is False
    assert version_calls[0][0][0].path.name == "package.json"
    assert ["git", "checkout", "-b", "release/v0.2.0"] in calls
    assert ["git", "add", "package.json", "CHANGELOG.md"] in calls
    assert ["git", "add", "-u"] in calls
    assert ["git", "commit", "-m", "chore: bump version to v0.2.0"] in calls


def test_cmd_bump_retries_commit_once_after_hook_auto_fix(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A pre-commit hook that auto-regenerates files (e.g. rrt-cli-docs) always
    fails its first pass even though the fix is correct. bump should re-stage
    and retry the commit once instead of aborting the release.
    """
    (tmp_path / ".rrt.toml").write_text(
        """\
[tool.rrt]
release_branch = "release/v{version}"
lock_command = []

[[tool.rrt.version_targets]]
path = "package.json"
kind = "package_json"
""",
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text(
        '{\n  "name": "example",\n  "version": "0.1.0"\n}\n',
        encoding="utf-8",
    )
    (tmp_path / "CHANGELOG.md").write_text("# Changelog\n", encoding="utf-8")

    calls: list[list[str]] = []

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean",
        lambda root: True,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists",
        lambda root, branch: False,
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.replace_all_versions_atomic",
        lambda *a, **k: [],
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.update_changelog", lambda *a, **k: None)

    commit_attempts = 0

    def fake_run(
        cmd: list[str],
        root: Path,
        *,
        dry_run: bool,
        label: str,
        suppress_announce: bool = False,
    ) -> str:
        nonlocal commit_attempts
        calls.append(cmd)
        if cmd[:2] == ["git", "commit"]:
            commit_attempts += 1
            if commit_attempts == 1:
                raise RuntimeError(
                    "git commit failed (exit 1): rrt cli docs - files were modified by this hook"
                )
        return ""

    monkeypatch.setattr("repo_release_tools.commands.bump.git.run", fake_run)

    result = cmd_bump(
        Namespace(
            bump="minor",
            dry_run=False,
            no_commit=False,
            no_changelog=False,
            no_update=True,
            include_maintenance=False,
            base_branch=None,
            group=None,
        ),
    )

    assert result == 0
    assert commit_attempts == 2
    commit_calls = [c for c in calls if c[:2] == ["git", "commit"]]
    assert commit_calls == [["git", "commit", "-m", "chore: bump version to v0.2.0"]] * 2
    # A re-stage must happen between the failed attempt and the retry.
    last_commit_index = (
        len(calls) - 1 - calls[::-1].index(["git", "commit", "-m", "chore: bump version to v0.2.0"])
    )
    first_commit_index = calls.index(["git", "commit", "-m", "chore: bump version to v0.2.0"])
    assert ["git", "add", "-u"] in calls[first_commit_index + 1 : last_commit_index + 1]


def test_cmd_bump_retries_commit_twice_for_cascading_hook_auto_fixes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Two *different* auto-fixing hooks can each trip the "files were
    modified by this hook" failure on successive attempts (e.g. rrt-cli-docs
    regenerates on attempt 1, then rrt-tree-auto-update regenerates on
    attempt 2). A single retry isn't enough here; bump must keep retrying,
    up to _MAX_COMMIT_ATTEMPTS, re-staging before each attempt.
    """
    (tmp_path / ".rrt.toml").write_text(
        """\
[tool.rrt]
release_branch = "release/v{version}"
lock_command = []

[[tool.rrt.version_targets]]
path = "package.json"
kind = "package_json"
""",
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text(
        '{\n  "name": "example",\n  "version": "0.1.0"\n}\n',
        encoding="utf-8",
    )
    (tmp_path / "CHANGELOG.md").write_text("# Changelog\n", encoding="utf-8")

    calls: list[list[str]] = []

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean",
        lambda root: True,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists",
        lambda root, branch: False,
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.replace_all_versions_atomic",
        lambda *a, **k: [],
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.update_changelog", lambda *a, **k: None)

    commit_attempts = 0

    def fake_run(
        cmd: list[str],
        root: Path,
        *,
        dry_run: bool,
        label: str,
        suppress_announce: bool = False,
    ) -> str:
        nonlocal commit_attempts
        calls.append(cmd)
        if cmd[:2] == ["git", "commit"]:
            commit_attempts += 1
            if commit_attempts == 1:
                raise RuntimeError(
                    "git commit failed (exit 1): rrt cli docs - files were modified by this hook"
                )
            if commit_attempts == 2:
                raise RuntimeError(
                    "git commit failed (exit 1): rrt tree auto-update - "
                    "files were modified by this hook"
                )
        return ""

    monkeypatch.setattr("repo_release_tools.commands.bump.git.run", fake_run)

    result = cmd_bump(
        Namespace(
            bump="minor",
            dry_run=False,
            no_commit=False,
            no_changelog=False,
            no_update=True,
            include_maintenance=False,
            base_branch=None,
            group=None,
        ),
    )

    assert result == 0
    assert commit_attempts == 3
    commit_calls = [c for c in calls if c[:2] == ["git", "commit"]]
    assert commit_calls == [["git", "commit", "-m", "chore: bump version to v0.2.0"]] * 3
    assert calls.count(["git", "add", "-u"]) >= 3


def test_cmd_bump_does_not_retry_unrelated_commit_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A commit failure unrelated to a hook auto-fixing files (e.g. author
    identity not configured) must NOT be retried - retrying would mask the
    real problem and waste a second attempt on a failure that can't succeed.
    """
    (tmp_path / ".rrt.toml").write_text(
        """\
[tool.rrt]
release_branch = "release/v{version}"
lock_command = []

[[tool.rrt.version_targets]]
path = "package.json"
kind = "package_json"
""",
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text(
        '{\n  "name": "example",\n  "version": "0.1.0"\n}\n',
        encoding="utf-8",
    )
    (tmp_path / "CHANGELOG.md").write_text("# Changelog\n", encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean",
        lambda root: True,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists",
        lambda root, branch: False,
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.replace_all_versions_atomic",
        lambda *a, **k: [],
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.update_changelog", lambda *a, **k: None)

    commit_attempts = 0

    def fake_run(
        cmd: list[str],
        root: Path,
        *,
        dry_run: bool,
        label: str,
        suppress_announce: bool = False,
    ) -> str:
        nonlocal commit_attempts
        if cmd[:2] == ["git", "commit"]:
            commit_attempts += 1
            raise RuntimeError(
                "git commit failed (exit 128): Author identity unknown - "
                "*** Please tell me who you are."
            )
        return ""

    monkeypatch.setattr("repo_release_tools.commands.bump.git.run", fake_run)

    with pytest.raises(RuntimeError, match="Author identity unknown"):
        cmd_bump(
            Namespace(
                bump="minor",
                dry_run=False,
                no_commit=False,
                no_changelog=False,
                no_update=True,
                include_maintenance=False,
                base_branch=None,
                group=None,
            ),
        )

    assert commit_attempts == 1


def test_cmd_bump_retry_failure_chains_original_hook_error_as_cause(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """If the retried commit also fails, the original hook-triggered failure
    must be preserved as the retry failure's __cause__, so both attempts
    remain visible instead of the first error's context being dropped.
    """
    (tmp_path / ".rrt.toml").write_text(
        """\
[tool.rrt]
release_branch = "release/v{version}"
lock_command = []

[[tool.rrt.version_targets]]
path = "package.json"
kind = "package_json"
""",
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text(
        '{\n  "name": "example",\n  "version": "0.1.0"\n}\n',
        encoding="utf-8",
    )
    (tmp_path / "CHANGELOG.md").write_text("# Changelog\n", encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean",
        lambda root: True,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists",
        lambda root, branch: False,
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.replace_all_versions_atomic",
        lambda *a, **k: [],
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.update_changelog", lambda *a, **k: None)

    commit_attempts = 0

    def fake_run(
        cmd: list[str],
        root: Path,
        *,
        dry_run: bool,
        label: str,
        suppress_announce: bool = False,
    ) -> str:
        nonlocal commit_attempts
        if cmd[:2] == ["git", "commit"]:
            commit_attempts += 1
            if commit_attempts == 1:
                raise RuntimeError(
                    "git commit failed (exit 1): rrt cli docs - files were modified by this hook"
                )
            raise RuntimeError("git commit failed (exit 1): still broken after retry")
        return ""

    monkeypatch.setattr("repo_release_tools.commands.bump.git.run", fake_run)

    with pytest.raises(RuntimeError, match="still broken after retry") as exc_info:
        cmd_bump(
            Namespace(
                bump="minor",
                dry_run=False,
                no_commit=False,
                no_changelog=False,
                no_update=True,
                include_maintenance=False,
                base_branch=None,
                group=None,
            ),
        )

    assert commit_attempts == 2
    assert exc_info.value.__cause__ is not None
    assert "files were modified by this hook" in str(exc_info.value.__cause__)


def test_cmd_bump_no_verify_appends_flag(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / ".rrt.toml").write_text(
        """\
[tool.rrt]
release_branch = "release/v{version}"
lock_command = []

[[tool.rrt.version_targets]]
path = "package.json"
kind = "package_json"
""",
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text(
        '{\n  "name": "example",\n  "version": "0.1.0"\n}\n',
        encoding="utf-8",
    )
    (tmp_path / "CHANGELOG.md").write_text("# Changelog\n", encoding="utf-8")

    calls: list[list[str]] = []

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean",
        lambda root: True,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists",
        lambda root, branch: False,
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.replace_all_versions_atomic",
        lambda *a, **k: [],
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.update_changelog", lambda *a, **k: None)

    def fake_run(
        cmd: list[str],
        root: Path,
        *,
        dry_run: bool,
        label: str,
        suppress_announce: bool = False,
    ) -> str:
        calls.append(cmd)
        return ""

    monkeypatch.setattr("repo_release_tools.commands.bump.git.run", fake_run)

    result = cmd_bump(
        Namespace(
            bump="minor",
            dry_run=False,
            no_commit=False,
            no_verify=True,
            no_changelog=False,
            no_update=True,
            include_maintenance=False,
            base_branch=None,
            group=None,
        ),
    )

    assert result == 0
    assert ["git", "commit", "-m", "chore: bump version to v0.2.0", "--no-verify"] in calls


def test_cmd_bump_dry_run_from_pep621_config(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        """[tool.rrt]
release_branch = \"release/v{version}\"
changelog_file = \"CHANGELOG.md\"
lock_command = [\"uv\", \"lock\", \"-U\"]

[[tool.rrt.version_targets]]
path = \"pyproject.toml\"
kind = \"pep621\"

[project]
name = \"example\"
version = \"0.1.0\"
""",
        encoding="utf-8",
    )

    cwd = Path.cwd()
    os.chdir(tmp_path)
    try:
        args = __import__("argparse").Namespace(
            bump="minor",
            dry_run=True,
            no_commit=True,
            no_changelog=False,
            no_update=False,
            include_maintenance=False,
            base_branch=None,
            group=None,
        )
        result = cmd_bump(args)
    finally:
        os.chdir(cwd)

    captured = capsys.readouterr()
    assert result == 0
    assert "Version bump" in captured.out
    assert "release/v0.2.0" in captured.out
    assert "Would update" in captured.out
    assert "no files were modified" in captured.out


def test_register_bump_parser_sets_handler_and_defaults() -> None:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)

    register(subparsers)

    args = parser.parse_args(["bump", "patch"])
    assert args.command == "bump"
    assert args.bump == "patch"
    assert args.changelog_mode is None
    assert args.handler is cmd_bump


def test_cmd_bump_dry_run_from_rrt_toml_and_package_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / ".rrt.toml").write_text(
        """[tool.rrt]
release_branch = "release/v{version}"

[[tool.rrt.version_targets]]
path = "package.json"
kind = "package_json"
""",
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text(
        """{
  "name": "example",
  "version": "0.1.0"
}
""",
        encoding="utf-8",
    )

    cwd = Path.cwd()
    os.chdir(tmp_path)
    try:
        result = cmd_bump(
            Namespace(
                bump="minor",
                dry_run=True,
                no_commit=True,
                no_changelog=False,
                no_update=False,
                include_maintenance=False,
                base_branch=None,
                group=None,
            ),
        )
    finally:
        os.chdir(cwd)

    captured = capsys.readouterr()
    assert result == 0
    assert "release/v0.2.0" in captured.out
    assert "Would update" in captured.out


def test_cmd_bump_stages_generated_files_from_config(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / ".rrt.toml").write_text(
        """\
[tool.rrt]
lock_command = []
generated_files = ["package-lock.json", "pnpm-lock.yaml"]

[[tool.rrt.version_targets]]
path = "package.json"
kind = "package_json"
""",
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text(
        """{
  "name": "example",
  "version": "0.1.0"
}
""",
        encoding="utf-8",
    )
    (tmp_path / "package-lock.json").write_text("{}", encoding="utf-8")
    (tmp_path / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n", encoding="utf-8")

    calls: list[list[str]] = []

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean",
        lambda root: True,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists",
        lambda root, branch: False,
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")

    def fake_run(cmd: list[str], root: Path, *, dry_run: bool, label: str) -> str:
        calls.append(cmd)
        return ""

    monkeypatch.setattr("repo_release_tools.commands.bump.git.run", fake_run)

    result = cmd_bump(
        Namespace(
            bump="minor",
            dry_run=False,
            no_commit=True,
            no_changelog=True,
            no_update=False,
            include_maintenance=False,
            base_branch=None,
            group=None,
        ),
    )

    add_calls = [cmd for cmd in calls if cmd[:2] == ["git", "add"]]
    assert result == 0
    assert any("package-lock.json" in cmd for cmd in add_calls)
    assert any("pnpm-lock.yaml" in cmd for cmd in add_calls)
    assert not any("uv.lock" in cmd for cmd in add_calls)


def test_cmd_bump_runs_generated_asset_commands_and_stages_outputs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / ".rrt.toml").write_text(
        """\
[tool.rrt]
lock_command = []

[[tool.rrt.generated_assets]]
path = "docs/assets/banner-dark.png"
command = ["generate", "banner"]

[[tool.rrt.generated_assets]]
path = "docs/assets/banner-windows.png"
command = ["generate", "banner-windows"]

[[tool.rrt.version_targets]]
path = "package.json"
kind = "package_json"
""",
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text(
        '{\n  "name": "example",\n  "version": "0.1.0"\n}\n',
        encoding="utf-8",
    )

    calls: list[list[str]] = []

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean",
        lambda root: True,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists",
        lambda root, branch: False,
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")

    def fake_run(
        cmd: list[str],
        root: Path,
        *,
        dry_run: bool,
        label: str,
        suppress_announce: bool = False,
    ) -> str:
        calls.append(cmd)
        if label.startswith("generated asset command"):
            if "banner-windows.png" in label:
                out = tmp_path / "docs" / "assets" / "banner-windows.png"
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text("windows", encoding="utf-8")
            if "banner-dark.png" in label and "windows" not in label:
                out = tmp_path / "docs" / "assets" / "banner-dark.png"
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text("unicode", encoding="utf-8")
        return ""

    monkeypatch.setattr("repo_release_tools.commands.bump.git.run", fake_run)

    result = cmd_bump(
        Namespace(
            bump="minor",
            dry_run=False,
            no_commit=True,
            no_changelog=True,
            no_update=False,
            no_pin_sync=True,
            include_maintenance=False,
            base_branch=None,
            group=None,
        ),
    )

    add_calls = [cmd for cmd in calls if cmd[:2] == ["git", "add"]]
    assert result == 0
    assert ["generate", "banner"] in calls
    assert ["generate", "banner-windows"] in calls
    assert add_calls
    assert "docs/assets/banner-dark.png" in add_calls[-1]
    assert "docs/assets/banner-windows.png" in add_calls[-1]


def test_cmd_bump_generated_asset_failure_policy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / ".rrt.toml").write_text(
        """\
[tool.rrt]
lock_command = []

[[tool.rrt.generated_assets]]
path = "docs/assets/banner-dark.png"
command = ["generate", "banner"]

[[tool.rrt.version_targets]]
path = "package.json"
kind = "package_json"
""",
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text(
        '{\n  "name": "example",\n  "version": "0.1.0"\n}\n',
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean",
        lambda root: True,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists",
        lambda root, branch: False,
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")

    def fake_run(
        cmd: list[str],
        root: Path,
        *,
        dry_run: bool,
        label: str,
        suppress_announce: bool = False,
    ) -> str:
        if label.startswith("generated asset command"):
            raise RuntimeError("asset generation failed")
        return ""

    monkeypatch.setattr("repo_release_tools.commands.bump.git.run", fake_run)

    dry_run_result = cmd_bump(
        Namespace(
            bump="minor",
            dry_run=True,
            no_commit=True,
            no_changelog=True,
            no_update=False,
            no_pin_sync=True,
            include_maintenance=False,
            base_branch=None,
            group=None,
        ),
    )
    dry_run_output = capsys.readouterr().out
    assert dry_run_result == 0
    assert "failed in dry-run" in dry_run_output

    real_run_result = cmd_bump(
        Namespace(
            bump="minor",
            dry_run=False,
            no_commit=True,
            no_changelog=True,
            no_update=False,
            no_pin_sync=True,
            include_maintenance=False,
            base_branch=None,
            group=None,
        ),
    )
    real_run_err = capsys.readouterr().err
    assert real_run_result == 1
    assert "asset generation failed" in real_run_err


def test_cmd_bump_generated_asset_missing_output_policy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / ".rrt.toml").write_text(
        """\
[tool.rrt]
lock_command = []

[[tool.rrt.generated_assets]]
path = "docs/assets/banner-dark.png"
command = ["generate", "banner"]

[[tool.rrt.version_targets]]
path = "package.json"
kind = "package_json"
""",
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text(
        '{\n  "name": "example",\n  "version": "0.1.0"\n}\n',
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean",
        lambda root: True,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists",
        lambda root, branch: False,
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")

    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.run",
        lambda cmd, root, *, dry_run, label, suppress_announce=False: "",
    )

    dry_run_result = cmd_bump(
        Namespace(
            bump="minor",
            dry_run=True,
            no_commit=True,
            no_changelog=True,
            no_update=False,
            no_pin_sync=True,
            include_maintenance=False,
            base_branch=None,
            group=None,
        ),
    )
    dry_run_output = capsys.readouterr().out
    assert dry_run_result == 0
    assert "not found after refresh command" in dry_run_output

    real_run_result = cmd_bump(
        Namespace(
            bump="minor",
            dry_run=False,
            no_commit=True,
            no_changelog=True,
            no_update=False,
            no_pin_sync=True,
            include_maintenance=False,
            base_branch=None,
            group=None,
        ),
    )
    real_run_err = capsys.readouterr().err
    assert real_run_result == 1
    assert "not found after refresh command" in real_run_err


def test_cmd_bump_refuses_existing_release_branch_without_force(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / ".rrt.toml").write_text(
        """\
[tool.rrt]
lock_command = []

[[tool.rrt.version_targets]]
path = "package.json"
kind = "package_json"
""",
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text(
        '{\n  "name": "example",\n  "version": "0.1.0"\n}\n',
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean",
        lambda root: True,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists",
        lambda root, branch: True,
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")

    result = cmd_bump(
        Namespace(
            bump="patch",
            dry_run=False,
            force=False,
            no_commit=True,
            no_changelog=True,
            no_update=True,
            include_maintenance=False,
            base_branch=None,
            group=None,
        ),
    )

    captured = capsys.readouterr()
    assert result == 1
    assert "already exists" in captured.err


def test_cmd_bump_force_resets_existing_release_branch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / ".rrt.toml").write_text(
        """\
[tool.rrt]
lock_command = []

[[tool.rrt.version_targets]]
path = "package.json"
kind = "package_json"
""",
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text(
        '{\n  "name": "example",\n  "version": "0.1.0"\n}\n',
        encoding="utf-8",
    )

    calls: list[list[str]] = []

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean",
        lambda root: True,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists",
        lambda root, branch: True,
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")

    def fake_run(cmd: list[str], root: Path, *, dry_run: bool, label: str) -> str:
        calls.append(cmd)
        return ""

    monkeypatch.setattr("repo_release_tools.commands.bump.git.run", fake_run)

    result = cmd_bump(
        Namespace(
            bump="patch",
            dry_run=False,
            force=True,
            no_commit=True,
            no_changelog=True,
            no_update=True,
            include_maintenance=False,
            base_branch=None,
            group=None,
        ),
    )

    captured = capsys.readouterr()
    assert result == 0
    assert "Resetting it with --force" in captured.out
    assert ["git", "checkout", "-B", "release/v0.1.1"] in calls
    assert ["git", "checkout", "-b", "release/v0.1.1"] not in calls


def test_cmd_bump_accepts_legacy_double_escaped_pattern(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / ".rrt.toml").write_text(
        """[tool.rrt]
release_branch = "release/v{version}"
lock_command = []

[[tool.rrt.version_targets]]
path = "src/example/__init__.py"
pattern = '^(\\\\s*__version__\\\\s*=\\\\s*")([^"]+)(")'
""",
        encoding="utf-8",
    )
    init_file = tmp_path / "src" / "example" / "__init__.py"
    init_file.parent.mkdir(parents=True)
    init_file.write_text('__version__ = "0.1.0"\n', encoding="utf-8")

    cwd = Path.cwd()
    os.chdir(tmp_path)
    try:
        result = cmd_bump(
            Namespace(
                bump="patch",
                dry_run=True,
                no_commit=True,
                no_changelog=True,
                no_update=False,
                include_maintenance=False,
                base_branch=None,
                group=None,
            ),
        )
    finally:
        os.chdir(cwd)

    captured = capsys.readouterr()
    assert result == 0
    assert "release/v0.1.1" in captured.out
    assert "Would update" in captured.out


def test_cmd_bump_requires_group_for_multi_group_config(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / ".rrt.toml").write_text(
        """\
[tool.rrt]

[[tool.rrt.version_groups]]
name = "python"

[[tool.rrt.version_groups.version_targets]]
path = "pyproject.toml"
kind = "pep621"

[[tool.rrt.version_groups]]
name = "web"

[[tool.rrt.version_groups.version_targets]]
path = "package.json"
kind = "package_json"

[project]
name = "example"
version = "0.1.0"
""",
        encoding="utf-8",
    )
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "example"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text('{"name":"example","version":"0.1.0"}', encoding="utf-8")

    cwd = Path.cwd()
    os.chdir(tmp_path)
    try:
        result = cmd_bump(
            Namespace(
                bump="patch",
                dry_run=True,
                no_commit=True,
                no_changelog=True,
                no_update=False,
                include_maintenance=False,
                base_branch=None,
                group=None,
            ),
        )
    finally:
        os.chdir(cwd)

    captured = capsys.readouterr()
    assert result == 1
    assert "Multiple version groups configured" in captured.err


def test_cmd_bump_reports_missing_config_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.load_or_autodetect_config",
        lambda root: (_ for _ in ()).throw(FileNotFoundError("missing")),
    )

    result = cmd_bump(
        Namespace(
            bump="patch",
            dry_run=False,
            no_commit=True,
            no_changelog=True,
            no_update=True,
            no_pin_sync=True,
            include_maintenance=False,
            base_branch=None,
            group=None,
        ),
    )

    assert result == 1
    assert "No supported rrt config file found" in capsys.readouterr().err


def test_cmd_bump_reports_missing_tool_rrt_guidance(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.load_or_autodetect_config",
        lambda root: (_ for _ in ()).throw(
            ValueError("Missing rrt configuration in supported config files: pyproject.toml"),
        ),
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.iter_config_files",
        lambda root: [tmp_path / "pyproject.toml"],
    )

    result = cmd_bump(
        Namespace(
            bump="patch",
            dry_run=False,
            no_commit=True,
            no_changelog=True,
            no_update=True,
            no_pin_sync=True,
            include_maintenance=False,
            base_branch=None,
            group=None,
        ),
    )

    assert result == 1
    assert "No [tool.rrt] configuration found" in capsys.readouterr().err


def test_cmd_bump_reports_runtime_error_loading_config(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.load_or_autodetect_config",
        lambda root: (_ for _ in ()).throw(RuntimeError("broken environment")),
    )

    result = cmd_bump(
        Namespace(
            bump="patch",
            dry_run=False,
            no_commit=True,
            no_changelog=True,
            no_update=True,
            no_pin_sync=True,
            include_maintenance=False,
            base_branch=None,
            group=None,
        ),
    )

    assert result == 1
    assert "broken environment" in capsys.readouterr().err


def test_cmd_bump_rejects_invalid_explicit_version(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / ".rrt.toml").write_text(
        """\
[tool.rrt]
lock_command = []

[[tool.rrt.version_targets]]
path = "package.json"
kind = "package_json"
""",
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text(
        '{"name": "example", "version": "1.0.0"}',
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)

    result = cmd_bump(
        Namespace(
            bump="not-a-version",
            dry_run=True,
            no_commit=True,
            no_changelog=True,
            no_update=True,
            no_pin_sync=True,
            include_maintenance=False,
            base_branch=None,
            group=None,
        ),
    )

    assert result == 1
    assert "Invalid bump value" in capsys.readouterr().err


def test_cmd_bump_refuses_dirty_working_tree(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / ".rrt.toml").write_text(
        """\
[tool.rrt]
lock_command = []

[[tool.rrt.version_targets]]
path = "package.json"
kind = "package_json"
""",
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text(
        '{"name": "example", "version": "1.0.0"}',
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean",
        lambda root: False,
    )

    result = cmd_bump(
        Namespace(
            bump="patch",
            dry_run=False,
            no_commit=True,
            no_changelog=True,
            no_update=True,
            no_pin_sync=True,
            include_maintenance=False,
            base_branch=None,
            group=None,
        ),
    )

    assert result == 1
    assert "Working tree has uncommitted changes" in capsys.readouterr().err


def test_cmd_bump_checks_out_base_branch_before_release_branch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / ".rrt.toml").write_text(
        """\
[tool.rrt]
lock_command = []

[[tool.rrt.version_targets]]
path = "package.json"
kind = "package_json"
""",
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text(
        '{"name": "example", "version": "1.0.0"}',
        encoding="utf-8",
    )

    calls: list[list[str]] = []

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean",
        lambda root: True,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists",
        lambda root, branch: False,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.current_branch",
        lambda root: "feature/current",
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.run",
        lambda cmd, root, *, dry_run, label: calls.append(cmd),
    )

    result = cmd_bump(
        Namespace(
            bump="patch",
            dry_run=False,
            force=False,
            no_commit=True,
            no_changelog=True,
            no_update=True,
            no_pin_sync=True,
            include_maintenance=False,
            base_branch="main",
            group=None,
        ),
    )

    assert result == 0
    assert ["git", "checkout", "main"] in calls


def test_cmd_bump_updates_selected_group_only(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / ".rrt.toml").write_text(
        """\
[tool.rrt]

[[tool.rrt.version_groups]]
name = "python"
version_source = "pyproject.toml"

[[tool.rrt.version_groups.version_targets]]
path = "pyproject.toml"
kind = "pep621"

[[tool.rrt.version_groups]]
name = "web"
release_branch = "release/web/v{version}"
version_source = "package.json"

[[tool.rrt.version_groups.version_targets]]
path = "package.json"
kind = "package_json"
""",
        encoding="utf-8",
    )
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "example"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text('{"name":"example","version":"2.3.4"}', encoding="utf-8")

    cwd = Path.cwd()
    os.chdir(tmp_path)
    try:
        result = cmd_bump(
            Namespace(
                bump="patch",
                dry_run=True,
                no_commit=True,
                no_changelog=True,
                no_update=False,
                include_maintenance=False,
                base_branch=None,
                group="web",
            ),
        )
    finally:
        os.chdir(cwd)

    captured = capsys.readouterr()
    assert result == 0
    assert "release/web/v2.3.5" in captured.out
    assert "Would update" in captured.out


def test_cmd_bump_no_update_skips_lock_command(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """--no-update must prevent the lock command from running."""
    (tmp_path / ".rrt.toml").write_text(
        """\
[tool.rrt]
lock_command = ["npm", "install"]

[[tool.rrt.version_targets]]
path = "package.json"
kind = "package_json"
""",
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text(
        '{\n  "name": "example",\n  "version": "1.0.0"\n}\n',
        encoding="utf-8",
    )

    calls: list[list[str]] = []

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean",
        lambda root: True,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists",
        lambda root, branch: False,
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")

    def fake_run(cmd: list[str], root: Path, *, dry_run: bool, label: str) -> str:
        calls.append(cmd)
        return ""

    monkeypatch.setattr("repo_release_tools.commands.bump.git.run", fake_run)

    result = cmd_bump(
        Namespace(
            bump="patch",
            dry_run=False,
            no_commit=True,
            no_changelog=True,
            no_update=True,
            include_maintenance=False,
            base_branch=None,
            group=None,
        ),
    )

    assert result == 0
    assert not any("npm" in cmd for cmd in calls)


def test_cmd_bump_native_pep621_no_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Bump works on a plain PEP 621 project without [tool.rrt] config."""
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "example"\nversion = "0.3.0"\n',
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean",
        lambda root: True,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists",
        lambda root, branch: False,
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.run",
        lambda cmd, root, *, dry_run, label: "",
    )

    result = cmd_bump(
        Namespace(
            bump="minor",
            dry_run=False,
            no_commit=True,
            no_changelog=True,
            no_update=True,
            include_maintenance=False,
            base_branch=None,
            group=None,
        ),
    )

    assert result == 0
    content = (tmp_path / "pyproject.toml").read_text(encoding="utf-8")
    assert 'version = "0.4.0"' in content


def test_cmd_bump_native_package_json_no_config(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Bump works on a plain JS project (package.json only) without [tool.rrt] config."""
    (tmp_path / "package.json").write_text(
        '{\n  "name": "example",\n  "version": "2.0.0"\n}\n',
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean",
        lambda root: True,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists",
        lambda root, branch: False,
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.run",
        lambda cmd, root, *, dry_run, label: "",
    )

    result = cmd_bump(
        Namespace(
            bump="patch",
            dry_run=False,
            no_commit=True,
            no_changelog=True,
            no_update=True,
            include_maintenance=False,
            base_branch=None,
            group=None,
        ),
    )

    assert result == 0
    import json

    pkg = json.loads((tmp_path / "package.json").read_text(encoding="utf-8"))
    assert pkg["version"] == "2.0.1"


def test_cmd_bump_native_cargo_no_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Bump works on a plain Rust project (Cargo.toml only) without explicit rrt config."""
    (tmp_path / "Cargo.toml").write_text(
        """\
[package]
name = "example"
version = "0.3.0"
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean",
        lambda root: True,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists",
        lambda root, branch: False,
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.run",
        lambda cmd, root, *, dry_run, label: "",
    )

    result = cmd_bump(
        Namespace(
            bump="minor",
            dry_run=False,
            no_commit=True,
            no_changelog=True,
            no_update=True,
            include_maintenance=False,
            base_branch=None,
            group=None,
        ),
    )

    assert result == 0
    content = (tmp_path / "Cargo.toml").read_text(encoding="utf-8")
    assert 'version = "0.4.0"' in content


def test_cmd_bump_python_version_kind_explicit_config(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """bump updates __version__ in a Python file when kind='python_version' is configured."""
    init_file = tmp_path / "src" / "mypkg" / "__init__.py"
    init_file.parent.mkdir(parents=True)
    init_file.write_text('__version__ = "0.1.0"\n', encoding="utf-8")

    (tmp_path / ".rrt.toml").write_text(
        """\
[tool.rrt]
release_branch = "release/v{version}"
lock_command = []

[[tool.rrt.version_targets]]
path = "src/mypkg/__init__.py"
kind = "python_version"
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean",
        lambda root: True,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists",
        lambda root, branch: False,
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.run",
        lambda cmd, root, *, dry_run, label: "",
    )
    result = cmd_bump(
        Namespace(
            bump="minor",
            dry_run=True,
            no_commit=True,
            no_changelog=True,
            no_update=False,
            include_maintenance=False,
            base_branch=None,
            group=None,
        ),
    )

    captured = capsys.readouterr()
    assert result == 0
    assert "release/v0.2.0" in captured.out
    assert "Would update" in captured.out


def test_cmd_bump_python_version_kind_writes_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """bump actually writes the new __version__ when not in dry-run mode."""
    init_file = tmp_path / "src" / "mypkg" / "__init__.py"
    init_file.parent.mkdir(parents=True)
    init_file.write_text('__version__ = "1.0.0"\n', encoding="utf-8")

    (tmp_path / ".rrt.toml").write_text(
        """\
[tool.rrt]
release_branch = "release/v{version}"
lock_command = []

[[tool.rrt.version_targets]]
path = "src/mypkg/__init__.py"
kind = "python_version"
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean",
        lambda root: True,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists",
        lambda root, branch: False,
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.run",
        lambda cmd, root, *, dry_run, label: "",
    )

    result = cmd_bump(
        Namespace(
            bump="patch",
            dry_run=False,
            no_commit=True,
            no_changelog=True,
            no_update=True,
            include_maintenance=False,
            base_branch=None,
            group=None,
        ),
    )

    assert result == 0
    assert '__version__ = "1.0.1"' in init_file.read_text(encoding="utf-8")


def test_cmd_bump_autodetects_python_version_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Zero-config bump auto-detects __version__ in src/<pkg>/__init__.py."""
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "example"\nversion = "0.5.0"\n',
        encoding="utf-8",
    )
    init_file = tmp_path / "src" / "example" / "__init__.py"
    init_file.parent.mkdir(parents=True)
    init_file.write_text('__version__ = "0.5.0"\n', encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean",
        lambda root: True,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists",
        lambda root, branch: False,
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.run",
        lambda cmd, root, *, dry_run, label: "",
    )

    result = cmd_bump(
        Namespace(
            bump="minor",
            dry_run=False,
            no_commit=True,
            no_changelog=True,
            no_update=True,
            include_maintenance=False,
            base_branch=None,
            group=None,
        ),
    )

    assert result == 0
    assert 'version = "0.6.0"' in (tmp_path / "pyproject.toml").read_text(encoding="utf-8")
    assert '__version__ = "0.6.0"' in init_file.read_text(encoding="utf-8")


def test_cmd_bump_go_version_kind(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """bump updates const Version in a Go file when kind='go_version' is configured."""
    ver_file = tmp_path / "internal" / "version" / "version.go"
    ver_file.parent.mkdir(parents=True)
    ver_file.write_text('package version\n\nconst Version = "0.1.0"\n', encoding="utf-8")

    (tmp_path / ".rrt.toml").write_text(
        """\
[tool.rrt]
release_branch = "release/v{version}"
lock_command = []

[[tool.rrt.version_targets]]
path = "internal/version/version.go"
kind = "go_version"
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean",
        lambda root: True,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists",
        lambda root, branch: False,
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.run",
        lambda cmd, root, *, dry_run, label: "",
    )

    result = cmd_bump(
        Namespace(
            bump="major",
            dry_run=False,
            no_commit=True,
            no_changelog=True,
            no_update=True,
            include_maintenance=False,
            base_branch=None,
            group=None,
        ),
    )

    assert result == 0
    assert 'const Version = "1.0.0"' in ver_file.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# update_changelog – empty [Unreleased] and health-mode tests
# ---------------------------------------------------------------------------


def test_update_changelog_inserts_after_empty_unreleased(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """When [Unreleased] exists but is empty, the generated section goes after it."""
    from repo_release_tools.commands.bump import update_changelog
    from repo_release_tools.config import RrtConfig, VersionGroup, VersionTarget

    changelog = tmp_path / "CHANGELOG.md"
    # Simulates state left by promote_unreleased: empty [Unreleased] at the top.
    changelog.write_text(
        "# Changelog\n\n## [Unreleased]\n\n## [1.0.0] - 2025-01-01\n\n### Added\n- init\n",
        encoding="utf-8",
    )

    target = VersionTarget(path=tmp_path / "pyproject.toml", kind="pep621")
    group = VersionGroup(
        name="default",
        release_branch="release/v{version}",
        changelog_file=changelog,
        lock_command=[],
        generated_files=[],
        version_targets=[target],
    )
    config = RrtConfig(
        root=tmp_path,
        config_file=tmp_path / "pyproject.toml",
        version_groups=[group],
        default_group_name="default",
    )

    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git_log_since_latest_tag",
        lambda root, prefix="v", paths=(): ["feat: brand new feature"],
    )

    update_changelog(config, "1.1.0", include_maintenance=False, dry_run=False)

    content = changelog.read_text(encoding="utf-8")
    # [Unreleased] must still be at the top (after the title).
    assert content.index("## [Unreleased]") < content.index("## [1.1.0]")
    # New version must appear before the old version.
    assert content.index("## [1.1.0]") < content.index("## [1.0.0]")


def test_update_changelog_adds_unreleased_placeholder_when_absent(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """When no [Unreleased] section exists the bump adds a health-mode placeholder."""
    from repo_release_tools.changelog import has_unreleased_section
    from repo_release_tools.commands.bump import update_changelog
    from repo_release_tools.config import RrtConfig, VersionGroup, VersionTarget

    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(
        "# Changelog\n\n## [1.0.0] - 2025-01-01\n\n### Added\n- init\n",
        encoding="utf-8",
    )

    target = VersionTarget(path=tmp_path / "pyproject.toml", kind="pep621")
    group = VersionGroup(
        name="default",
        release_branch="release/v{version}",
        changelog_file=changelog,
        lock_command=[],
        generated_files=[],
        version_targets=[target],
    )
    config = RrtConfig(
        root=tmp_path,
        config_file=tmp_path / "pyproject.toml",
        version_groups=[group],
        default_group_name="default",
    )

    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git_log_since_latest_tag",
        lambda root, prefix="v", paths=(): ["feat: something new"],
    )

    update_changelog(config, "1.1.0", include_maintenance=False, dry_run=False)

    content = changelog.read_text(encoding="utf-8")
    # A fresh [Unreleased] placeholder must now be present (health mode).
    assert has_unreleased_section(content)
    # New version must appear before the old version.
    assert content.index("## [1.1.0]") < content.index("## [1.0.0]")


# ---------------------------------------------------------------------------
# update_changelog – changelog_mode tests
# ---------------------------------------------------------------------------


def _make_config(tmp_path: Path, changelog: Path) -> RrtConfig:
    from repo_release_tools.config import RrtConfig, VersionGroup, VersionTarget

    target = VersionTarget(path=tmp_path / "pyproject.toml", kind="pep621")
    group = VersionGroup(
        name="default",
        release_branch="release/v{version}",
        changelog_file=changelog,
        lock_command=[],
        generated_files=[],
        version_targets=[target],
    )
    return RrtConfig(
        root=tmp_path,
        config_file=tmp_path / "pyproject.toml",
        version_groups=[group],
        default_group_name="default",
    )


def test_update_changelog_mode_promote_with_entries(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """promote mode promotes [Unreleased] when entries are present."""
    from repo_release_tools.commands.bump import update_changelog

    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(
        "# Changelog\n\n## [Unreleased]\n\n### Added\n- great thing\n\n## [1.0.0] - 2025-01-01\n",
        encoding="utf-8",
    )
    config = _make_config(tmp_path, changelog)

    update_changelog(
        config,
        "1.1.0",
        include_maintenance=False,
        dry_run=False,
        changelog_mode="promote",
    )

    content = changelog.read_text(encoding="utf-8")
    assert "## [1.1.0]" in content
    assert "great thing" in content
    assert "## [Unreleased]" in content  # fresh placeholder re-inserted


def test_update_changelog_mode_promote_empty_section_warns(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """promote mode with empty [Unreleased] prints a warning and skips writing."""
    from repo_release_tools.commands.bump import update_changelog

    changelog = tmp_path / "CHANGELOG.md"
    original = "# Changelog\n\n## [Unreleased]\n\n## [1.0.0] - 2025-01-01\n"
    changelog.write_text(original, encoding="utf-8")
    config = _make_config(tmp_path, changelog)

    update_changelog(
        config,
        "1.1.0",
        include_maintenance=False,
        dry_run=False,
        changelog_mode="promote",
    )

    assert changelog.read_text(encoding="utf-8") == original  # unchanged


def test_update_changelog_mode_promote_no_section_warns(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """promote mode with no [Unreleased] section prints a warning and skips writing."""
    from repo_release_tools.commands.bump import update_changelog

    changelog = tmp_path / "CHANGELOG.md"
    original = "# Changelog\n\n## [1.0.0] - 2025-01-01\n"
    changelog.write_text(original, encoding="utf-8")
    config = _make_config(tmp_path, changelog)

    update_changelog(
        config,
        "1.1.0",
        include_maintenance=False,
        dry_run=False,
        changelog_mode="promote",
    )

    assert changelog.read_text(encoding="utf-8") == original  # unchanged


def test_update_changelog_mode_generate_ignores_unreleased(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """generate mode always writes from git log, even with a non-empty [Unreleased]."""
    from repo_release_tools.commands.bump import update_changelog

    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git_log_since_latest_tag",
        lambda root, prefix="v", paths=(): ["feat: from git log"],
    )
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(
        "# Changelog\n\n## [Unreleased]\n\n### Added\n- manual entry\n",
        encoding="utf-8",
    )
    config = _make_config(tmp_path, changelog)

    update_changelog(
        config,
        "1.1.0",
        include_maintenance=False,
        dry_run=False,
        changelog_mode="generate",
    )

    content = changelog.read_text(encoding="utf-8")
    assert "from git log" in content
    assert "## [1.1.0]" in content


def test_cmd_bump_defaults_to_generate_for_squash_workflow(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "1.0.0"\n', encoding="utf-8")
    target = VersionTarget(path=tmp_path / "pyproject.toml", kind="pep621")
    group = VersionGroup(
        name="default",
        release_branch="release/v{version}",
        changelog_file=tmp_path / "CHANGELOG.md",
        lock_command=[],
        generated_files=[],
        version_targets=[target],
        changelog_workflow="squash",
    )
    config = RrtConfig(
        root=tmp_path,
        config_file=tmp_path / ".rrt.toml",
        version_groups=[group],
        default_group_name="default",
    )
    changelog_modes: list[str] = []

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.load_or_autodetect_config",
        lambda root: config,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.read_group_current_version_for_scheme",
        lambda grp, scheme_override=None: Version.parse("1.0.0"),
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.replace_all_versions_atomic",
        lambda target, version, dry_run: [],
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.update_changelog",
        lambda config, version, *, include_maintenance, dry_run, changelog_mode: (
            changelog_modes.append(changelog_mode)
        ),
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean",
        lambda root: True,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists",
        lambda root, branch: False,
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.run_preflight",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.run",
        lambda cmd, root, *, dry_run, label: "",
    )

    result = cmd_bump(
        Namespace(
            bump="patch",
            dry_run=False,
            force=False,
            no_commit=True,
            no_changelog=False,
            no_update=True,
            no_pin_sync=True,
            include_maintenance=False,
            base_branch=None,
            group=None,
        ),
    )

    assert result == 0
    assert changelog_modes == ["generate"]


# ---------------------------------------------------------------------------
# update_changelog – RST format
# ---------------------------------------------------------------------------


def test_update_changelog_generates_rst_section(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """For a .rst changelog the generated section must use RST underline notation."""
    from repo_release_tools.changelog import ChangelogFormat, has_unreleased_section
    from repo_release_tools.commands.bump import update_changelog

    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git_log_since_latest_tag",
        lambda root, prefix="v", paths=(): ["feat: rst release"],
    )
    changelog = tmp_path / "CHANGELOG.rst"
    changelog.write_text(
        "Changelog\n=========\n\n1.0.0 - 2025-01-01\n-------------------\n\nAdded\n~~~~~\n\n- init\n",
        encoding="utf-8",
    )
    config = _make_config(tmp_path, changelog)

    update_changelog(config, "1.1.0", include_maintenance=False, dry_run=False)

    content = changelog.read_text(encoding="utf-8")
    assert "## [" not in content
    assert "### " not in content
    assert "1.1.0" in content
    assert has_unreleased_section(content, ChangelogFormat.RST)
    assert content.index("Unreleased") < content.index("1.1.0") < content.index("1.0.0")


def test_update_changelog_generates_txt_section(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """For a .txt changelog the generated section must use RST underline notation."""
    from repo_release_tools.commands.bump import update_changelog

    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git_log_since_latest_tag",
        lambda root, prefix="v", paths=(): ["fix: txt fix"],
    )
    changelog = tmp_path / "CHANGELOG.txt"
    changelog.write_text(
        "Changelog\n=========\n\n1.0.0 - 2025-01-01\n-------------------\n\n- init\n",
        encoding="utf-8",
    )
    config = _make_config(tmp_path, changelog)

    update_changelog(config, "1.1.0", include_maintenance=False, dry_run=False)

    content = changelog.read_text(encoding="utf-8")
    assert "## [" not in content
    assert "txt fix" in content


# ---------------------------------------------------------------------------
# pin_targets — integration with cmd_bump
# ---------------------------------------------------------------------------

_BUMP_CONFIG_WITH_PINS = """\
[tool.rrt]
release_branch = "release/v{{version}}"
changelog_file = "CHANGELOG.md"
lock_command = []

[[tool.rrt.version_targets]]
path = "pyproject.toml"
kind = "pep621"

[[tool.rrt.pin_targets]]
path = "docs/action.md"
pattern = '(Anselmoo/repo-release-tools@v)(\\d+\\.\\d+\\.\\d+)()'

[project]
name = "example"
version = "0.1.0"
"""


def _setup_pin_bump(tmp_path: Path) -> Path:
    """Create a minimal project with a pin_targets doc file."""
    (tmp_path / "pyproject.toml").write_text(_BUMP_CONFIG_WITH_PINS, encoding="utf-8")
    docs = tmp_path / "docs"
    docs.mkdir()
    doc = docs / "action.md"
    doc.write_text("- uses: Anselmoo/repo-release-tools@v0.1.0\n", encoding="utf-8")
    (tmp_path / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [Unreleased]\n\n### Added\n- new feature\n",
        encoding="utf-8",
    )
    return doc


def test_cmd_bump_updates_pin_targets(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    """cmd_bump should update pin_targets files to the new version."""
    doc = _setup_pin_bump(tmp_path)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean",
        lambda root: True,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists",
        lambda root, branch: False,
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.run",
        lambda cmd, root, *, dry_run, label: "",
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git_log_since_latest_tag",
        lambda root, prefix="v", paths=(): [],
    )

    args = Namespace(
        bump="minor",
        dry_run=False,
        no_commit=True,
        no_changelog=True,
        no_update=True,
        no_pin_sync=False,
        include_maintenance=False,
        base_branch=None,
        group=None,
    )
    result = cmd_bump(args)

    assert result == 0
    assert "v0.2.0" in doc.read_text(encoding="utf-8")


def test_cmd_bump_dry_run_does_not_write_pin_targets(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    """In dry-run mode, pin_targets files must not be modified."""
    doc = _setup_pin_bump(tmp_path)
    original_doc = doc.read_text(encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean",
        lambda root: True,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists",
        lambda root, branch: False,
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.run",
        lambda cmd, root, *, dry_run, label: "",
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git_log_since_latest_tag",
        lambda root, prefix="v", paths=(): [],
    )

    args = Namespace(
        bump="minor",
        dry_run=True,
        no_commit=True,
        no_changelog=True,
        no_update=True,
        no_pin_sync=False,
        include_maintenance=False,
        base_branch=None,
        group=None,
    )
    result = cmd_bump(args)

    assert result == 0
    # File must be untouched in dry-run
    assert doc.read_text(encoding="utf-8") == original_doc
    assert "Would update" in capsys.readouterr().out


def test_cmd_bump_no_pin_sync_skips_pin_targets(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """--no-pin-sync must skip all pin_targets updates."""
    doc = _setup_pin_bump(tmp_path)
    original_doc = doc.read_text(encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean",
        lambda root: True,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists",
        lambda root, branch: False,
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.run",
        lambda cmd, root, *, dry_run, label: "",
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git_log_since_latest_tag",
        lambda root, prefix="v", paths=(): [],
    )

    args = Namespace(
        bump="minor",
        dry_run=False,
        no_commit=True,
        no_changelog=True,
        no_update=True,
        no_pin_sync=True,
        include_maintenance=False,
        base_branch=None,
        group=None,
    )
    result = cmd_bump(args)

    assert result == 0
    # Doc file must be untouched when --no-pin-sync is set
    assert doc.read_text(encoding="utf-8") == original_doc


def test_cmd_bump_deduplicates_pin_updates_and_stage_entries(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Duplicate group/global pins should only update and stage once."""
    version_file = tmp_path / "pyproject.toml"
    version_file.write_text('[project]\nname = "example"\nversion = "1.0.0"\n', encoding="utf-8")
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text("# Changelog\n", encoding="utf-8")
    pin_file = tmp_path / "docs" / "action.md"
    pin_file.parent.mkdir(parents=True)
    pin_file.write_text("uses: Anselmoo/repo-release-tools@v1.0.0\n", encoding="utf-8")

    target = VersionTarget(path=version_file, kind="pep621")
    duplicate_pin = PinTarget(
        path=pin_file,
        pattern=r"(Anselmoo/repo-release-tools@v)(\d+\.\d+\.\d+)()",
    )
    group = VersionGroup(
        name="default",
        release_branch="release/v{version}",
        changelog_file=changelog,
        lock_command=[],
        generated_files=[],
        version_targets=[target],
        pin_targets=[duplicate_pin],
    )
    config = RrtConfig(
        root=tmp_path,
        config_file=tmp_path / ".rrt.toml",
        version_groups=[group],
        default_group_name="default",
        global_pin_targets=[duplicate_pin],
    )

    pin_updates: list[tuple[Path, str, bool]] = []
    git_calls: list[list[str]] = []

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.load_or_autodetect_config",
        lambda root: config,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.read_group_current_version_for_scheme",
        lambda grp, scheme_override=None: Version.parse("1.0.0"),
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.replace_all_versions_atomic",
        lambda target, version, dry_run: [],
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.replace_pin_in_file",
        lambda pin, version, dry_run, pin_target_missing="error": pin_updates.append(
            (pin.path, version, dry_run)
        ),
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean",
        lambda root: True,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists",
        lambda root, branch: False,
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.run",
        lambda cmd, root, *, dry_run, label: git_calls.append(cmd),
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.run_preflight",
        lambda *args, **kwargs: None,
    )

    result = cmd_bump(
        Namespace(
            bump="patch",
            dry_run=False,
            force=False,
            no_commit=True,
            no_changelog=True,
            no_update=True,
            no_pin_sync=False,
            include_maintenance=False,
            base_branch=None,
            group=None,
        ),
    )

    assert result == 0
    assert pin_updates == [(pin_file, "1.0.1", False)]
    add_calls = [cmd for cmd in git_calls if cmd[:2] == ["git", "add"]]
    assert add_calls
    assert add_calls[-1].count("docs/action.md") == 1


def test_cmd_bump_uses_inline_lock_spinner(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    version_file_a = tmp_path / "pyproject.toml"
    version_file_b = tmp_path / "src" / "example" / "__init__.py"
    version_file_b.parent.mkdir(parents=True)
    changelog = tmp_path / "CHANGELOG.md"
    pin_file = tmp_path / "docs" / "action.md"
    pin_file_two = tmp_path / "docs" / "guide.md"
    pin_file.parent.mkdir(parents=True)

    version_file_a.write_text('[project]\nname = "example"\nversion = "1.0.0"\n', encoding="utf-8")
    version_file_b.write_text('__version__ = "1.0.0"\n', encoding="utf-8")
    changelog.write_text("# Changelog\n", encoding="utf-8")
    pin_file.write_text("uses: Anselmoo/repo-release-tools@v1.0.0\n", encoding="utf-8")
    pin_file_two.write_text("uses: Anselmoo/repo-release-tools@v1.0.0\n", encoding="utf-8")

    target_a = VersionTarget(path=version_file_a, kind="pep621")
    target_b = VersionTarget(path=version_file_b, kind="python_version")
    pin_target = PinTarget(
        path=pin_file,
        pattern=r"(Anselmoo/repo-release-tools@v)(\d+\.\d+\.\d+)()",
    )
    pin_target_two = PinTarget(
        path=pin_file_two,
        pattern=r"(Anselmoo/repo-release-tools@v)(\d+\.\d+\.\d+)()",
    )
    group = VersionGroup(
        name="default",
        release_branch="release/v{version}",
        changelog_file=changelog,
        lock_command=["uv", "lock", "-U"],
        generated_files=[],
        version_targets=[target_a, target_b],
        pin_targets=[pin_target, pin_target_two],
    )
    config = RrtConfig(
        root=tmp_path,
        config_file=tmp_path / ".rrt.toml",
        version_groups=[group],
        default_group_name="default",
    )

    spinner_calls: list[tuple[str, str | None, object]] = []
    git_calls: list[tuple[list[str], bool]] = []

    @contextmanager
    def fake_spinner_lines(
        label: str,
        *,
        detail: str | None = None,
        file: object = None,
    ) -> Generator[None, None, None]:
        spinner_calls.append((label, detail, file))
        yield

    def fake_git_run(
        cmd: list[str],
        root: Path,
        *,
        dry_run: bool,
        label: str,
        suppress_announce: bool = False,
    ) -> str:
        git_calls.append((cmd, suppress_announce))
        return ""

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.load_or_autodetect_config",
        lambda root: config,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.read_group_current_version_for_scheme",
        lambda grp, scheme_override=None: Version.parse("1.0.0"),
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean",
        lambda root: True,
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists",
        lambda root, branch: False,
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")
    monkeypatch.setattr("repo_release_tools.commands.bump.spinner_lines", fake_spinner_lines)
    monkeypatch.setattr("repo_release_tools.commands.bump.git.run", fake_git_run)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.run_preflight",
        lambda *args, **kwargs: None,
    )

    result = cmd_bump(
        Namespace(
            bump="patch",
            dry_run=False,
            force=False,
            no_commit=True,
            no_changelog=True,
            no_update=False,
            no_pin_sync=False,
            include_maintenance=False,
            base_branch=None,
            group=None,
        ),
    )

    assert result == 0
    assert spinner_calls == [("Running lock command…", "$ uv lock -U", sys.stdout)]
    assert (["uv", "lock", "-U"], True) in git_calls


# ---------------------------------------------------------------------------
# CalVer bump path in cmd_bump
# ---------------------------------------------------------------------------


def test_cmd_bump_calver_from_semver_version(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """bump calver from a semver-style current version uses CalVersion.today()."""
    init_file = tmp_path / "src" / "pkg" / "__init__.py"
    init_file.parent.mkdir(parents=True)
    init_file.write_text('__version__ = "1.0.0"\n', encoding="utf-8")

    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "pkg"\nversion = "1.0.0"\n',
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean", lambda root: True
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists", lambda root, branch: False
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.run", lambda cmd, root, *, dry_run, label: ""
    )

    result = cmd_bump(
        Namespace(
            bump="calver",
            calver_scheme="YYYY.MM.DD",
            dry_run=False,
            no_commit=True,
            no_changelog=True,
            no_update=True,
            include_maintenance=False,
            base_branch=None,
            group=None,
        ),
    )

    assert result == 0
    # The version file should now contain a calver-style version
    new_content = init_file.read_text(encoding="utf-8")
    import re

    assert re.search(r"\d{4}\.\d{2}\.\d{2}", new_content), f"CalVer not found in {new_content!r}"


def test_cmd_bump_calver_from_calver_version(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """bump calver from a calver-style current version calls .bump() (else branch)."""
    init_file = tmp_path / "src" / "pkg" / "__init__.py"
    init_file.parent.mkdir(parents=True)
    init_file.write_text('__version__ = "2026.5.1"\n', encoding="utf-8")

    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "pkg"\nversion = "2026.5.1"\n',
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean", lambda root: True
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists", lambda root, branch: False
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.run", lambda cmd, root, *, dry_run, label: ""
    )

    result = cmd_bump(
        Namespace(
            bump="calver",
            calver_scheme="YYYY.M.D",
            dry_run=False,
            no_commit=True,
            no_changelog=True,
            no_update=True,
            include_maintenance=False,
            base_branch=None,
            group=None,
        ),
    )

    assert result == 0
    new_content = init_file.read_text(encoding="utf-8")
    import re

    assert re.search(r"\d{4}\.\d+\.\d+", new_content), f"CalVer not found in {new_content!r}"


# ---------------------------------------------------------------------------
# Batch `--group a,b,c` (issue #191)
# ---------------------------------------------------------------------------

_BATCH_TOML = """\
[tool.rrt]

[[tool.rrt.version_groups]]
name = "alpha"
release_branch = "release/alpha/v{version}"

[[tool.rrt.version_groups.version_targets]]
path = "alpha.json"
kind = "package_json"

[[tool.rrt.version_groups]]
name = "beta"
release_branch = "release/beta/v{version}"

[[tool.rrt.version_groups.version_targets]]
path = "beta.json"
kind = "package_json"
"""


def _write_batch_config(
    tmp_path: Path, alpha_version: str = "1.0.0", beta_version: str = "2.0.0"
) -> None:
    (tmp_path / ".rrt.toml").write_text(_BATCH_TOML, encoding="utf-8")
    (tmp_path / "alpha.json").write_text(
        f'{{"name":"alpha","version":"{alpha_version}"}}', encoding="utf-8"
    )
    (tmp_path / "beta.json").write_text(
        f'{{"name":"beta","version":"{beta_version}"}}', encoding="utf-8"
    )


def test_cmd_bump_batch_bumps_all_listed_groups(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Dry-run batch bump previews every listed group in one invocation."""
    _write_batch_config(tmp_path)

    cwd = Path.cwd()
    os.chdir(tmp_path)
    try:
        result = cmd_bump(
            Namespace(
                bump="patch",
                dry_run=True,
                no_commit=False,
                no_changelog=True,
                no_update=True,
                include_maintenance=False,
                base_branch=None,
                group="alpha,beta",
            ),
        )
    finally:
        os.chdir(cwd)

    captured = capsys.readouterr()
    assert result == 0
    assert "release/alpha/v1.0.1" in captured.out
    assert "release/beta/v2.0.1" in captured.out
    assert "Groups" in captured.out


def test_cmd_bump_batch_creates_separate_commits_per_group(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Real (non-dry-run) batch bump checks out and commits each group separately."""
    _write_batch_config(tmp_path)

    calls: list[list[str]] = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean", lambda root: True
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists", lambda root, branch: False
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")
    monkeypatch.setattr("repo_release_tools.commands.bump.update_changelog", lambda *a, **k: None)

    def fake_run(
        cmd: list[str], root: Path, *, dry_run: bool, label: str, suppress_announce: bool = False
    ) -> str:
        calls.append(cmd)
        return ""

    monkeypatch.setattr("repo_release_tools.commands.bump.git.run", fake_run)

    result = cmd_bump(
        Namespace(
            bump="patch",
            dry_run=False,
            no_commit=False,
            no_changelog=False,
            no_update=True,
            include_maintenance=False,
            base_branch=None,
            group="alpha,beta",
        ),
    )

    assert result == 0
    checkouts = [c for c in calls if c[:3] == ["git", "checkout", "-b"]]
    commits = [c for c in calls if c[:2] == ["git", "commit"]]
    assert len(checkouts) == 2
    assert len(commits) == 2
    assert any(c[3] == "release/alpha/v1.0.1" for c in checkouts)
    assert any(c[3] == "release/beta/v2.0.1" for c in checkouts)


def test_cmd_bump_batch_unknown_group_in_list_fails_before_any_write(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An unknown group name in the list fails the whole batch before any write."""
    _write_batch_config(tmp_path)

    cwd = Path.cwd()
    os.chdir(tmp_path)
    try:
        result = cmd_bump(
            Namespace(
                bump="patch",
                dry_run=True,
                no_commit=False,
                no_changelog=True,
                no_update=True,
                include_maintenance=False,
                base_branch=None,
                group="alpha,doesnotexist",
            ),
        )
    finally:
        os.chdir(cwd)

    captured = capsys.readouterr()
    assert result == 1
    assert "Unknown version group" in captured.err


def test_cmd_bump_batch_duplicate_group_name_fails_before_any_write(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A repeated group name in the list fails fast with a clear error."""
    _write_batch_config(tmp_path)

    cwd = Path.cwd()
    os.chdir(tmp_path)
    try:
        result = cmd_bump(
            Namespace(
                bump="patch",
                dry_run=True,
                no_commit=False,
                no_changelog=True,
                no_update=True,
                include_maintenance=False,
                base_branch=None,
                group="alpha,alpha,beta",
            ),
        )
    finally:
        os.chdir(cwd)

    captured = capsys.readouterr()
    assert result == 1
    assert "Duplicate group name" in captured.err
    assert "'alpha'" in captured.err


def test_cmd_bump_batch_rejects_no_commit(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--no-commit is rejected outright for a multi-group batch."""
    _write_batch_config(tmp_path)

    cwd = Path.cwd()
    os.chdir(tmp_path)
    try:
        result = cmd_bump(
            Namespace(
                bump="patch",
                dry_run=True,
                no_commit=True,
                no_changelog=True,
                no_update=True,
                include_maintenance=False,
                base_branch=None,
                group="alpha,beta",
            ),
        )
    finally:
        os.chdir(cwd)

    captured = capsys.readouterr()
    assert result == 1
    assert "--no-commit is not supported" in captured.err


def test_cmd_bump_batch_existing_branch_without_force_fails_all(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """One group's pre-existing branch blocks the whole batch (validate-all-then-apply-all)."""
    _write_batch_config(tmp_path)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean", lambda root: True
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists",
        lambda root, branch: "beta" in branch,
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")

    result = cmd_bump(
        Namespace(
            bump="patch",
            dry_run=False,
            force=False,
            no_commit=False,
            no_changelog=True,
            no_update=True,
            include_maintenance=False,
            base_branch=None,
            group="alpha,beta",
        ),
    )

    captured = capsys.readouterr()
    assert result == 1
    assert "already exists" in captured.err
    assert "Version bump" not in captured.out


def test_cmd_bump_single_group_comma_free_unaffected(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A single, comma-free --group value still takes the pre-existing single-group path."""
    _write_batch_config(tmp_path)

    cwd = Path.cwd()
    os.chdir(tmp_path)
    try:
        result = cmd_bump(
            Namespace(
                bump="patch",
                dry_run=True,
                no_commit=True,
                no_changelog=True,
                no_update=True,
                include_maintenance=False,
                base_branch=None,
                group="alpha",
            ),
        )
    finally:
        os.chdir(cwd)

    captured = capsys.readouterr()
    assert result == 0
    assert "release/alpha/v1.0.1" in captured.out
    assert "Groups" not in captured.out


def test_cmd_bump_batch_empty_group_names_fails(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A --group value that is only commas/whitespace fails before any group resolves."""
    _write_batch_config(tmp_path)

    cwd = Path.cwd()
    os.chdir(tmp_path)
    try:
        result = cmd_bump(
            Namespace(
                bump="patch",
                dry_run=True,
                no_commit=False,
                no_changelog=True,
                no_update=True,
                include_maintenance=False,
                base_branch=None,
                group=" , ,",
            ),
        )
    finally:
        os.chdir(cwd)

    captured = capsys.readouterr()
    assert result == 1
    assert "no valid group names" in captured.err


def test_cmd_bump_batch_phase1_preflight_failure_stops_batch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A Phase-1 preflight failure (e.g. unreadable version target) stops the batch."""
    _write_batch_config(tmp_path)
    monkeypatch.chdir(tmp_path)

    def _boom(group: VersionGroup) -> None:
        raise PreflightError(f"boom for {group.name}")

    monkeypatch.setattr("repo_release_tools.commands.bump.check_version_targets_readable", _boom)

    result = cmd_bump(
        Namespace(
            bump="patch",
            dry_run=False,
            force=False,
            no_commit=False,
            no_changelog=True,
            no_update=True,
            include_maintenance=False,
            base_branch=None,
            group="alpha,beta",
        ),
    )

    captured = capsys.readouterr()
    assert result == 1
    assert "boom for alpha" in captured.err


def test_cmd_bump_batch_phase2_preflight_failure_stops_batch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A Phase-2 preflight failure (dirty working tree) stops the batch before any commit."""
    _write_batch_config(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists", lambda root, branch: False
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")
    monkeypatch.setattr("repo_release_tools.workflow.git.working_tree_clean", lambda root: False)

    result = cmd_bump(
        Namespace(
            bump="patch",
            dry_run=False,
            force=False,
            no_commit=False,
            no_changelog=True,
            no_update=True,
            include_maintenance=False,
            base_branch=None,
            group="alpha,beta",
        ),
    )

    captured = capsys.readouterr()
    assert result == 1
    assert "uncommitted changes" in captured.err


def test_cmd_bump_batch_checks_out_base_branch_when_different(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Checks out --base-branch when it differs from the current branch."""
    _write_batch_config(tmp_path)
    calls: list[list[str]] = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean", lambda root: True
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists", lambda root, branch: False
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.current_branch", lambda root: "feature/x"
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.update_changelog", lambda *a, **k: None)

    def fake_run(
        cmd: list[str], root: Path, *, dry_run: bool, label: str, suppress_announce: bool = False
    ) -> str:
        calls.append(cmd)
        return ""

    monkeypatch.setattr("repo_release_tools.commands.bump.git.run", fake_run)

    result = cmd_bump(
        Namespace(
            bump="patch",
            dry_run=False,
            no_commit=False,
            no_changelog=False,
            no_update=True,
            include_maintenance=False,
            base_branch="main",
            group="alpha,beta",
        ),
    )

    assert result == 0
    assert ["git", "checkout", "main"] in calls


def test_cmd_bump_batch_force_resets_existing_branch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--force resets an already-existing release branch for each group."""
    _write_batch_config(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.working_tree_clean", lambda root: True
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.branch_exists", lambda root, branch: True
    )
    monkeypatch.setattr("repo_release_tools.commands.bump.git.current_branch", lambda root: "main")
    monkeypatch.setattr("repo_release_tools.commands.bump.update_changelog", lambda *a, **k: None)
    monkeypatch.setattr(
        "repo_release_tools.commands.bump.git.run",
        lambda cmd, root, *, dry_run, label, suppress_announce=False: "",
    )

    result = cmd_bump(
        Namespace(
            bump="patch",
            dry_run=False,
            force=True,
            no_commit=False,
            no_changelog=False,
            no_update=True,
            include_maintenance=False,
            base_branch=None,
            group="alpha,beta",
        ),
    )

    captured = capsys.readouterr()
    assert result == 0
    assert "Resetting it with --force" in captured.out


def test_cmd_bump_batch_prints_pin_sync_section(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Prints the 'Updating doc pins' section when a group has pin targets."""
    (tmp_path / "alpha.json").write_text('{"name":"alpha","version":"1.0.0"}', encoding="utf-8")
    pin_file = tmp_path / "docs.md"
    pin_file.write_text("version: 1.0.0\n", encoding="utf-8")
    target = VersionTarget(path=tmp_path / "alpha.json", kind="package_json")
    pin = PinTarget(path=pin_file, pattern=r"(version: )(\d+\.\d+\.\d+)()")
    group = VersionGroup(
        name="alpha",
        release_branch="release/alpha/v{version}",
        changelog_file=tmp_path / "CHANGELOG.md",
        lock_command=[],
        generated_files=[],
        version_targets=[target],
        pin_targets=[pin],
    )
    config = RrtConfig(
        root=tmp_path,
        config_file=tmp_path / ".rrt.toml",
        version_groups=[group],
        default_group_name="alpha",
    )
    opts = _options(group="alpha", dry_run=True, no_commit=False, no_changelog=True, no_update=True)

    result = _cmd_bump_batch(opts, config, tmp_path, ["alpha"])

    assert result == 0
    assert "Updating doc pins" in capsys.readouterr().out


def test_cmd_bump_batch_runs_lock_command(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Runs a group's configured lock command when --no-update is not set."""
    (tmp_path / "alpha.json").write_text('{"name":"alpha","version":"1.0.0"}', encoding="utf-8")
    target = VersionTarget(path=tmp_path / "alpha.json", kind="package_json")
    group = VersionGroup(
        name="alpha",
        release_branch="release/alpha/v{version}",
        changelog_file=tmp_path / "CHANGELOG.md",
        lock_command=["true"],
        generated_files=[],
        version_targets=[target],
    )
    config = RrtConfig(
        root=tmp_path,
        config_file=tmp_path / ".rrt.toml",
        version_groups=[group],
        default_group_name="alpha",
    )
    opts = _options(
        group="alpha", dry_run=True, no_commit=False, no_changelog=True, no_update=False
    )

    result = _cmd_bump_batch(opts, config, tmp_path, ["alpha"])

    assert result == 0
    assert "Refreshing lockfiles" in capsys.readouterr().out


def test_cmd_bump_batch_generated_asset_failure_stops_batch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A real generated-asset failure stops the batch (Phase 2 early return)."""
    (tmp_path / "alpha.json").write_text('{"name":"alpha","version":"1.0.0"}', encoding="utf-8")
    target = VersionTarget(path=tmp_path / "alpha.json", kind="package_json")
    asset = GeneratedAsset(path=Path("out.txt"), command=["false"])
    group = VersionGroup(
        name="alpha",
        release_branch="release/alpha/v{version}",
        changelog_file=tmp_path / "CHANGELOG.md",
        lock_command=[],
        generated_files=[],
        version_targets=[target],
        generated_assets=[asset],
    )
    config = RrtConfig(
        root=tmp_path,
        config_file=tmp_path / ".rrt.toml",
        version_groups=[group],
        default_group_name="alpha",
    )
    opts = _options(
        group="alpha", dry_run=True, no_commit=False, no_changelog=True, no_update=False
    )

    monkeypatch.setattr(
        "repo_release_tools.commands.bump.refresh_bump_generated_assets",
        lambda group, root, *, dry_run, verbose=0: False,
    )

    result = _cmd_bump_batch(opts, config, tmp_path, ["alpha"])

    assert result == 1


# ---------------------------------------------------------------------------
# Pre-release base: --base / prerelease_base / "auto" (issue #259, T0.2, D-1)
# ---------------------------------------------------------------------------


def _commit(root: Path, message: str, *, path: str = "history.txt", tag: str | None = None) -> None:
    """Append *message* to *path*, commit it and optionally tag the commit."""
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as fh:
        fh.write(f"{message}\n")
    subprocess.run(["git", "add", path], cwd=root, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", message], cwd=root, check=True, capture_output=True
    )
    if tag is not None:
        subprocess.run(["git", "tag", tag], cwd=root, check=True, capture_output=True)


def _auto_repo(tmp_path: Path, version: str = "1.0.0") -> RrtConfig:
    """Return a default-group config over a fresh git repo at *version*."""
    init_git_repo(tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nname = "x"\nversion = "{version}"\n', encoding="utf-8"
    )
    _, config = _default_group_config(tmp_path)
    return config


@pytest.mark.parametrize(
    ("messages", "expected"),
    [
        pytest.param(["feat: x"], "1.1.0-rc.1", id="feat"),
        pytest.param(["fix: y", "feat!: x"], "2.0.0-rc.1", id="breaking_bang"),
        pytest.param(
            ["fix: y", "fix: x\n\nBREAKING CHANGE: drops the old API"],
            "2.0.0-rc.1",
            id="breaking_footer",
        ),
        pytest.param(["fix: x", "chore: y"], "1.0.1-rc.1", id="fix_only"),
    ],
)
def test_bump_rc_auto_base_follows_conventional_commits_since_last_final_tag(
    tmp_path: Path,
    messages: list[str],
    expected: str,
) -> None:
    """base=auto reads commits since the last FINAL tag: breaking->major, feat->minor."""
    config = _auto_repo(tmp_path)
    # A breaking commit before the final tag must not leak into the range.
    _commit(tmp_path, "feat!: ancient breaking change")
    _commit(tmp_path, "chore: release 1.0.0", tag="v1.0.0")
    for message in messages:
        _commit(tmp_path, message)
    # A later pre-release tag must not reset the range (it is not FINAL).
    _commit(tmp_path, "chore: cut rc", tag="v1.0.1-rc.1")
    _commit(tmp_path, "docs: after the rc tag")

    target = resolve_bump_target(config, _options(bump="rc", prerelease_base="auto"))

    assert str(target.new) == expected
    assert isinstance(target.new, Version)
    assert isinstance(target.current, Version)
    assert target.new > target.current


def test_bump_auto_base_applies_to_every_prerelease_channel(tmp_path: Path) -> None:
    """alpha and beta resolve 'auto' exactly like rc."""
    config = _auto_repo(tmp_path)
    _commit(tmp_path, "chore: release", tag="v1.0.0")
    _commit(tmp_path, "feat: x")

    for channel in ("alpha", "beta"):
        target = resolve_bump_target(config, _options(bump=channel, prerelease_base="auto"))
        assert str(target.new) == f"1.1.0-{channel}.1"


def test_bump_auto_base_without_final_tag_reads_whole_history(tmp_path: Path) -> None:
    """With only a pre-release tag (no FINAL one), the range is all of HEAD."""
    config = _auto_repo(tmp_path)
    _commit(tmp_path, "feat: early feature")
    _commit(tmp_path, "fix: later", tag="v1.0.0-rc.1")

    target = resolve_bump_target(config, _options(bump="rc", prerelease_base="auto"))

    assert str(target.new) == "1.1.0-rc.1"


def test_bump_auto_base_from_group_config_respects_changelog_paths(tmp_path: Path) -> None:
    """A group's own prerelease_base='auto' only reads commits touching its changelog_paths."""
    config = _auto_repo(tmp_path)
    group = dataclasses.replace(
        config.version_groups[0], prerelease_base="auto", changelog_paths=["pkg/"]
    )
    config = dataclasses.replace(config, version_groups=[group])
    _commit(tmp_path, "chore: release", tag="v1.0.0")
    _commit(tmp_path, "feat: other component", path="other/file.txt")
    _commit(tmp_path, "fix: our component", path="pkg/file.txt")

    assert str(resolve_bump_target(config, _options(bump="rc")).new) == "1.0.1-rc.1"

    unscoped = dataclasses.replace(
        config, version_groups=[dataclasses.replace(group, changelog_paths=[])]
    )
    assert str(resolve_bump_target(unscoped, _options(bump="rc")).new) == "1.1.0-rc.1"


def test_bump_auto_base_honours_extra_commit_types(tmp_path: Path) -> None:
    """A breaking project-specific type counts only when it is in extra_commit_types."""
    config = _auto_repo(tmp_path)
    _commit(tmp_path, "chore: release", tag="v1.0.0")
    _commit(tmp_path, "wip!: rewrite the core")
    opts = _options(bump="rc", prerelease_base="auto")

    assert str(resolve_bump_target(config, opts).new) == "1.0.1-rc.1"

    extended = dataclasses.replace(
        config,
        extra_commit_types=("wip",),
        types=build_registry(extra_commit_types=("wip",)),
    )
    assert str(resolve_bump_target(extended, opts).new) == "2.0.0-rc.1"


def test_bump_auto_base_uses_commit_type_bump_impact(tmp_path: Path) -> None:
    """A typed commit type's ``bump`` decides minor vs patch; ``feat`` can be demoted."""
    config = _auto_repo(tmp_path)
    _commit(tmp_path, "chore: release", tag="v1.0.0")
    _commit(tmp_path, "ux: nicer table")
    opts = _options(bump="rc", prerelease_base="auto")

    custom = dataclasses.replace(
        config,
        types=build_registry(commit_types=[{"name": "ux", "description": "UX", "bump": "minor"}]),
    )
    assert str(resolve_bump_target(custom, opts).new) == "1.1.0-rc.1"

    _commit(tmp_path, "feat: small thing")
    demoted = dataclasses.replace(
        config,
        types=build_registry(
            commit_types=[
                {"name": "ux", "description": "UX", "bump": "none"},
                {"name": "feat", "bump": "patch"},
            ]
        ),
    )
    assert str(resolve_bump_target(demoted, opts).new) == "1.0.1-rc.1"


def test_bump_auto_base_uses_rendered_group_tag_prefix(tmp_path: Path) -> None:
    """The range starts at the group's own ``{group}-v`` tag, not an older ``v`` tag."""
    config = _auto_repo(tmp_path)
    group = dataclasses.replace(
        config.version_groups[0], name="sdk", tag_prefix="{group}-v", prerelease_base="auto"
    )
    config = dataclasses.replace(config, version_groups=[group], default_group_name="sdk")
    _commit(tmp_path, "chore: core release", tag="v1.0.0")
    _commit(tmp_path, "feat: before the sdk release")
    _commit(tmp_path, "chore: sdk release", tag="sdk-v1.0.0")
    _commit(tmp_path, "fix: sdk only")

    assert str(resolve_bump_target(config, _options(bump="rc")).new) == "1.0.1-rc.1"


def test_infer_prerelease_base_reads_hyphenated_breaking_footer_and_empty_range(
    tmp_path: Path,
) -> None:
    """``BREAKING-CHANGE:`` counts as breaking; an empty range means patch."""
    init_git_repo(tmp_path)
    _commit(tmp_path, "chore: release", tag="v1.0.0")

    assert infer_prerelease_base(tmp_path, "v") == "patch"

    _commit(tmp_path, "refactor: x\n\nBREAKING-CHANGE: renamed module")
    assert infer_prerelease_base(tmp_path, "v") == "major"


def test_bump_auto_base_on_prerelease_ignores_base_and_skips_git(tmp_path: Path) -> None:
    """Advancing inside a channel never reads git and never changes the core."""
    _, config = _default_group_config(tmp_path)  # not a git repository
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "1.0.1-rc.1"\n', encoding="utf-8"
    )

    for base in ("auto", "major"):
        target = resolve_bump_target(config, _options(bump="rc", prerelease_base=base))
        assert str(target.new) == "1.0.1-rc.2"


def test_bump_explicit_base_wins_over_group_base(tmp_path: Path) -> None:
    """opts.prerelease_base overrides the group's prerelease_base."""
    group, config = _default_group_config(tmp_path)
    config = dataclasses.replace(
        config, version_groups=[dataclasses.replace(group, prerelease_base="major")]
    )
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "1.0.0"\n', encoding="utf-8"
    )

    assert str(resolve_bump_target(config, _options(bump="rc")).new) == "2.0.0-rc.1"
    assert (
        str(resolve_bump_target(config, _options(bump="rc", prerelease_base="minor")).new)
        == "1.1.0-rc.1"
    )
    # Core bump kinds ignore the pre-release base entirely.
    assert (
        str(resolve_bump_target(config, _options(bump="minor", prerelease_base="major")).new)
        == "1.1.0"
    )


def _run_cli(tmp_path: Path, argv: list[str]) -> int:
    """Parse *argv* with the real ``rrt`` parser and run its handler inside *tmp_path*."""
    args = cli.build_parser().parse_args(argv)
    cwd = Path.cwd()
    os.chdir(tmp_path)
    try:
        return args.handler(args)
    finally:
        os.chdir(cwd)


def _write_base_pyproject(tmp_path: Path, version: str, base_line: str) -> Path:
    path = tmp_path / "pyproject.toml"
    path.write_text(
        f"""[tool.rrt]
release_branch = "release/v{{version}}"
changelog_file = "CHANGELOG.md"
{base_line}

[[tool.rrt.version_targets]]
path = "pyproject.toml"
kind = "pep621"

[project]
name = "example"
version = "{version}"
""",
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize(
    ("base_line", "argv_extra", "expected"),
    [
        pytest.param('prerelease_base = "major"', ["--base", "minor"], "1.1.0-rc.1", id="flag"),
        pytest.param('prerelease_base = "major"', [], "2.0.0-rc.1", id="config"),
        pytest.param("", [], "1.0.1-rc.1", id="default"),
    ],
)
def test_cli_bump_rc_base_minor_wins_over_config_and_dry_run_shows_version(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    base_line: str,
    argv_extra: list[str],
    expected: str,
) -> None:
    """`rrt bump rc --base minor --dry-run` beats config and writes nothing."""
    path = _write_base_pyproject(tmp_path, "1.0.0", base_line)
    before = path.read_bytes()

    result = _run_cli(tmp_path, ["bump", "rc", *argv_extra, "--dry-run"])

    out = capsys.readouterr().out
    assert result == 0
    assert f"1.0.0 {GLYPHS.arrow.right} {expected}" in out
    assert f"release/v{expected}" in out
    assert "no files were modified" in out
    assert path.read_bytes() == before


def test_cli_bump_base_is_ignored_on_existing_prerelease(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--base never changes the core of a version already on a pre-release."""
    _write_base_pyproject(tmp_path, "1.0.1-rc.1", "")

    result = _run_cli(tmp_path, ["bump", "rc", "--base", "major", "--dry-run"])

    assert result == 0
    assert f"1.0.1-rc.1 {GLYPHS.arrow.right} 1.0.1-rc.2" in capsys.readouterr().out


def test_cli_bump_batch_applies_each_groups_own_prerelease_base(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`--group a,b` resolves prerelease_base per group."""
    toml = _BATCH_TOML.replace(
        'release_branch = "release/alpha/v{version}"',
        'release_branch = "release/alpha/v{version}"\nprerelease_base = "minor"',
    ).replace(
        'release_branch = "release/beta/v{version}"',
        'release_branch = "release/beta/v{version}"\nprerelease_base = "major"',
    )
    (tmp_path / ".rrt.toml").write_text(toml, encoding="utf-8")
    (tmp_path / "alpha.json").write_text('{"name":"alpha","version":"1.0.0"}', encoding="utf-8")
    (tmp_path / "beta.json").write_text('{"name":"beta","version":"2.0.0"}', encoding="utf-8")

    result = _run_cli(
        tmp_path, ["bump", "rc", "--group", "alpha,beta", "--dry-run", "--no-changelog"]
    )

    out = capsys.readouterr().out
    assert result == 0
    assert "release/alpha/v1.1.0-rc.1" in out
    assert "release/beta/v3.0.0-rc.1" in out


def test_cli_bump_rejects_unknown_base(capsys: pytest.CaptureFixture[str]) -> None:
    """argparse rejects a --base value outside patch|minor|major|auto."""
    with pytest.raises(SystemExit) as excinfo:
        cli.build_parser().parse_args(["bump", "rc", "--base", "bogus"])

    assert excinfo.value.code == 2
    assert "invalid choice: 'bogus'" in capsys.readouterr().err


def test_cli_bump_base_no_longer_abbreviates_base_branch() -> None:
    """--base is its own flag; --base-branch still sets the release base branch."""
    args = cli.build_parser().parse_args(["bump", "major", "--base-branch", "develop"])
    assert args.base_branch == "develop"
    assert args.prerelease_base is None

    args = cli.build_parser().parse_args(["bump", "rc", "--base", "auto"])
    assert args.prerelease_base == "auto"
    assert args.base_branch is None

    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["bump", "major", "--base", "develop"])


def test_bump_help_lists_base_flag_and_example(capsys: pytest.CaptureFixture[str]) -> None:
    """`rrt bump --help` shows the Pre-release group and the --base example."""
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["bump", "--help"])

    out = capsys.readouterr().out
    assert "--base LEVEL" in out
    assert "Overrides [tool.rrt] prerelease_base." in out
    assert "rrt bump rc --base minor --dry-run" in out


@pytest.mark.parametrize(
    ("base_line", "bad"),
    [
        pytest.param('prerelease_base = "huge"', "huge", id="unknown-name"),
        pytest.param('prerelease_base = "prerelease"', "prerelease", id="npm-keyword"),
    ],
)
def test_cli_bump_invalid_config_prerelease_base_is_a_clean_config_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    base_line: str,
    bad: str,
) -> None:
    """An invalid [tool.rrt] prerelease_base stops `rrt bump rc` with a config error, exit 1."""
    path = _write_base_pyproject(tmp_path, "1.0.0", base_line)
    before = path.read_bytes()

    result = _run_cli(tmp_path, ["bump", "rc", "--dry-run"])

    captured = capsys.readouterr()
    assert result == 1
    assert f"prerelease_base must be one of auto, major, minor, patch, got '{bad}'" in captured.err
    assert "Traceback" not in captured.err
    assert path.read_bytes() == before


# ---------------------------------------------------------------------------
# Version scheme: --scheme / version_scheme (issue #259, T1.2, D-4)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("scheme_line", "bad"),
    [
        pytest.param('version_scheme = "semver2"', "semver2", id="unknown-name"),
        pytest.param('version_scheme = "SemVer"', "SemVer", id="wrong-case"),
    ],
)
def test_cmd_bump_invalid_version_scheme_config_exits_1_with_config_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    scheme_line: str,
    bad: str,
) -> None:
    """An invalid [tool.rrt] version_scheme stops `rrt bump` with a config error, exit 1."""
    path = _write_base_pyproject(tmp_path, "1.0.0", scheme_line)
    before = path.read_bytes()

    result = _run_cli(tmp_path, ["bump", "patch", "--dry-run"])

    captured = capsys.readouterr()
    assert result == 1
    assert f"version_scheme must be one of calver, pep440, semver, got '{bad}'" in captured.err
    assert "Traceback" not in captured.err
    assert path.read_bytes() == before


def test_scheme_flag_parses_into_options_and_rejects_unknown_choice(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`--scheme` takes semver|pep440|calver, defaults to None and lands in Options."""
    from repo_release_tools.version.scheme import VERSION_SCHEMES

    parser = cli.build_parser()
    for scheme in VERSION_SCHEMES:
        args = parser.parse_args(["bump", "patch", "--scheme", scheme])
        assert args.version_scheme == scheme
        assert Options.from_args(args).version_scheme == scheme

    args = parser.parse_args(["bump", "patch"])
    assert args.version_scheme is None
    assert Options.from_args(args).version_scheme is None
    # Hand-built sparse Namespaces keep working (None = group config, then inference).
    assert Options.from_args(Namespace(bump="patch")).version_scheme is None

    with pytest.raises(SystemExit) as excinfo:
        parser.parse_args(["bump", "patch", "--scheme", "semver2"])
    assert excinfo.value.code == 2
    assert "invalid choice: 'semver2'" in capsys.readouterr().err

    with pytest.raises(SystemExit):
        parser.parse_args(["bump", "--help"])
    out = capsys.readouterr().out
    assert "--scheme SCHEME" in out
    assert "Overrides [tool.rrt] version_scheme." in out


# ---------------------------------------------------------------------------
# Scheme-aware read path (issue #259, T1.2)
# ---------------------------------------------------------------------------


def test_resolve_bump_target_calver_zero_padded_current_reads_bumps_and_writes(
    tmp_path: Path,
) -> None:
    """A zero-padded CalVer current version (2026.05.15) reads, bumps and writes back.

    Regression test for the bug where read_group_current_version() fed a CalVer
    string straight into Version.parse(), which rejects the leading zero in '05'
    (`rrt bump calver --dry-run --no-commit` used to fail with "Invalid semver:
    '2026.05.15'"). Covers the full resolve -> apply round trip, not just the read.
    """
    group, config = _default_group_config(tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "2026.05.15"\n', encoding="utf-8"
    )
    opts = _options(bump="calver", calver_scheme="YYYY.MM.DD")

    target = resolve_bump_target(config, opts)

    assert isinstance(target.current, CalVersion)
    assert str(target.current) == "2026.05.15"
    new = CalVersion.parse(str(target.new))
    # Same zero-padded scheme; either today's date or a same-day micro bump.
    assert re.match(r"^\d{4}\.\d{2}\.\d{2}(\.\d+)?$", str(new))
    assert new.sort_key() > target.current.sort_key()

    apply_bump_files(group, target.new, config, dry_run=False)

    content = (tmp_path / "pyproject.toml").read_text(encoding="utf-8")
    assert f'version = "{new}"' in content


def test_cmd_bump_calver_scheme_rejects_keyword_kind_with_clean_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A `calver` version_scheme refuses `rrt bump rc`: no such thing as a calver channel."""
    path = _write_base_pyproject(tmp_path, "2026.05.15", 'version_scheme = "calver"')
    before = path.read_bytes()

    result = _run_cli(tmp_path, ["bump", "rc", "--dry-run"])

    captured = capsys.readouterr()
    assert result == 1
    assert "'calver'" in captured.err
    assert "only supports the 'calver' bump kind" in captured.err
    assert "Traceback" not in captured.err
    assert path.read_bytes() == before


def test_cmd_bump_explicit_semver_scheme_rejects_non_semver_current(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An explicit `semver` version_scheme raises cleanly on a non-SemVer current version."""
    path = _write_base_pyproject(tmp_path, "1.0.0a1", 'version_scheme = "semver"')
    before = path.read_bytes()

    result = _run_cli(tmp_path, ["bump", "patch", "--dry-run"])

    captured = capsys.readouterr()
    assert result == 1
    assert "Invalid semver" in captured.err
    assert "Traceback" not in captured.err
    assert path.read_bytes() == before


def test_cmd_bump_scheme_flag_overrides_group_config(tmp_path: Path) -> None:
    """`--scheme pep440` overrides an unset config and reads a PEP 440-only current version."""
    _write_base_pyproject(tmp_path, "1.0.0a1", "")

    result = _run_cli(tmp_path, ["bump", "patch", "--scheme", "pep440", "--dry-run"])

    assert result == 0


def test_resolve_bump_target_refuses_explicit_downgrade_without_force(tmp_path: Path) -> None:
    """An explicit version <= current is refused (I5) unless --force is passed."""
    _, config = _default_group_config(tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "2.0.0"\n', encoding="utf-8"
    )

    with pytest.raises(BumpResolutionError, match=r"not newer than 2\.0\.0.*--force"):
        resolve_bump_target(config, _options(bump="1.0.0"))

    with pytest.raises(BumpResolutionError, match=r"not newer"):
        resolve_bump_target(config, _options(bump="2.0.0"))  # equal counts as a downgrade too

    # --force allows it.
    target = resolve_bump_target(config, _options(bump="1.0.0", force=True))
    assert str(target.new) == "1.0.0"


def test_cmd_bump_explicit_downgrade_is_a_clean_error_and_force_allows_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """CLI-level: `rrt bump 1.0.0` on a 2.0.0 current is refused; `--force` allows it."""
    path = _write_base_pyproject(tmp_path, "2.0.0", "")
    before = path.read_bytes()

    result = _run_cli(tmp_path, ["bump", "1.0.0", "--dry-run"])

    captured = capsys.readouterr()
    assert result == 1
    assert "not newer than 2.0.0" in captured.err
    assert "--force" in captured.err
    assert "Traceback" not in captured.err
    assert path.read_bytes() == before

    result = _run_cli(tmp_path, ["bump", "1.0.0", "--dry-run", "--force"])
    assert result == 0


# ---------------------------------------------------------------------------
# Announcing a generated changelog section (issue #253)
# ---------------------------------------------------------------------------

_EMPTY = "# Changelog\n\n## [Unreleased]\n\n"
_ABSENT = "# Changelog\n\n## [1.0.0] - 2025-01-01\n\n- first\n"
_FILLED = "# Changelog\n\n## [Unreleased]\n\n### Added\n- authored\n"


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(
    ("existing", "mode", "tag", "subjects", "maintenance", "expected"),
    [
        pytest.param(
            _EMPTY,
            "auto",
            "v1.0.0",
            ["feat: a", "fix: b", "chore: c", "no convention"],
            False,
            "2 entries from v1.0.0..HEAD; [Unreleased] was empty",
            id="maintenance_and_unparsable_filtered",
        ),
        pytest.param(
            _EMPTY,
            "auto",
            "v1.0.0",
            ["feat: a", "fix: b", "chore: c"],
            True,
            "3 entries from v1.0.0..HEAD; [Unreleased] was empty",
            id="maintenance_included",
        ),
        pytest.param(
            _ABSENT,
            "auto",
            None,
            ["feat: a"],
            False,
            "1 entry from all of HEAD, no earlier tag; no [Unreleased] section found",
            id="one_entry_without_tag_or_section",
        ),
        pytest.param(
            _EMPTY,
            "auto",
            "v1.0.0",
            ["chore: c"],
            False,
            "0 entries from v1.0.0..HEAD; [Unreleased] was empty",
            id="nothing_left_after_filtering",
        ),
        pytest.param(
            _FILLED,
            "generate",
            "v1.0.0",
            ["feat: a"],
            False,
            "1 entry from v1.0.0..HEAD; changelog mode is 'generate', [Unreleased] is not promoted",
            id="generate_mode",
        ),
    ],
)
def test_update_changelog_announces_a_generated_section(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    existing: str,
    mode: str,
    tag: str | None,
    subjects: list[str],
    maintenance: bool,
    expected: str,
    dry_run: bool,
) -> None:
    init_git_repo(tmp_path)
    commit_as(tmp_path, "chore: seed", tag=tag)
    for subject in subjects:
        commit_as(tmp_path, subject)
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(existing, encoding="utf-8")

    update_changelog(
        _make_config(tmp_path, changelog),
        "1.1.0",
        include_maintenance=maintenance,
        dry_run=dry_run,
        changelog_mode=mode,
    )

    out = capsys.readouterr().out
    if dry_run:
        assert f"{GLYPHS.bullet.warning} would generate {expected}" in out
        assert changelog.read_text(encoding="utf-8") == existing
    else:
        assert f"{GLYPHS.bullet.warning} {changelog} updated (generated {expected})" in out
        section = changelog.read_text(encoding="utf-8").split("## [1.1.0]")[1].split("\n## ")[0]
        assert section.count("\n- ") == int(expected.split()[0])


def test_update_changelog_promoted_line_is_unchanged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(_FILLED, encoding="utf-8")
    update_changelog(
        _make_config(tmp_path, changelog), "1.1.0", include_maintenance=False, dry_run=False
    )
    assert capsys.readouterr().out == (
        f"{GLYPHS.bullet.ok} {changelog} updated (promoted [Unreleased] to [1.1.0])\n"
    )


@pytest.mark.parametrize(
    ("line", "flags"),
    [('version_scheme = "pep440"', []), ("", ["--scheme", "pep440"])],
)
def test_pep440_scheme_spells_the_new_version(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], line: str, flags: list[str]
) -> None:
    """A chosen pep440 scheme reaches the file, the branch, the changelog and the commit."""
    init_git_repo(tmp_path)
    (tmp_path / "CHANGELOG.md").write_text("# Changelog\n\n## [Unreleased]\n\n- x\n")
    path = _write_base_pyproject(tmp_path, "0.2.0a2", line + "\nlock_command = []")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "chore: start"], cwd=tmp_path, check=True)

    assert _run_cli(tmp_path, ["bump", "alpha", *flags]) == 0, capsys.readouterr()

    assert 'version = "0.2.0a3"' in path.read_text(encoding="utf-8")
    assert "## [0.2.0a3]" in (tmp_path / "CHANGELOG.md").read_text(encoding="utf-8")
    log = subprocess.run(
        ["git", "log", "-1", "--format=%D %s"], cwd=tmp_path, capture_output=True, text=True
    ).stdout
    assert "release/v0.2.0a3" in log
    assert "0.2.0-alpha" not in log


def test_inferred_pep440_keeps_the_semver_spelling(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_base_pyproject(tmp_path, "0.2.0a2", "")
    assert _run_cli(tmp_path, ["bump", "alpha", "--dry-run"]) == 0
    assert "0.2.0-alpha.3" in capsys.readouterr().out


def test_pep440_scheme_refuses_a_version_without_that_spelling(tmp_path: Path) -> None:
    _, config = _default_group_config(tmp_path)
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "1.0.0"\n')
    with pytest.raises(BumpResolutionError, match="nightly"):
        resolve_bump_target(config, _options(bump="2.0.0-nightly.1", version_scheme="pep440"))

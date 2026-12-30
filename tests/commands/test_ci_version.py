"""Tests for the ci-version command."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path
from typing import cast

import pytest
from repo_fixtures import init_git_repo

from repo_release_tools.commands.ci_version import (
    ComputeOptions,
    GitHubContext,
    _context_from_opts,
    cmd_ci_version_apply,
    cmd_ci_version_compute,
    cmd_ci_version_sync,
    compute_published_version,
    register,
)
from repo_release_tools.config import MissingRrtConfigError, RrtConfig, VersionGroup, VersionTarget

# NOTE: `pep440_dev_to_semver` (formerly this module's own `to_semver`) now
# lives in and is tested by tests/version/test_pep440.py -- it moved to
# repo_release_tools.version.pep440 so every PEP 440 <-> SemVer conversion
# rrt does live in one place (see issue #229).


# ---------------------------------------------------------------------------
# Unit – compute_published_version
# ---------------------------------------------------------------------------


def _ctx(**kwargs: str) -> GitHubContext:
    defaults = dict(ref="", ref_name="", run_id="0", run_attempt="1")
    defaults.update(kwargs)
    return GitHubContext(**defaults)  # type: ignore[arg-type]


def _ns(**kwargs: object) -> argparse.Namespace:
    defaults: dict[str, object] = {
        "base": None,
        "ref": None,
        "ref_name": None,
        "run_id": None,
        "run_attempt": None,
        "dry_run": False,
        "group": None,
    }
    defaults.update(kwargs)
    return argparse.Namespace(**defaults)


def _make_config(root: Path) -> RrtConfig:
    target = VersionTarget(path=root / "pyproject.toml", kind="pep621")
    group = VersionGroup(
        name="default",
        release_branch="release/v{version}",
        changelog_file=root / "CHANGELOG.md",
        lock_command=[],
        generated_files=[],
        version_targets=[target],
    )
    return RrtConfig(
        root=root,
        config_file=root / "pyproject.toml",
        version_groups=[group],
        default_group_name="default",
        autodetected=False,
    )


def test_context_from_args_prefers_cli_values_over_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_REF", "refs/heads/env")
    monkeypatch.setenv("GITHUB_REF_NAME", "env-name")
    monkeypatch.setenv("GITHUB_RUN_ID", "99")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "3")

    opts = ComputeOptions.from_args(
        _ns(ref="refs/heads/cli", ref_name="", run_id=None, run_attempt="7"),
    )
    ctx = _context_from_opts(opts)

    assert ctx == GitHubContext(
        ref="refs/heads/cli",
        ref_name="env-name",
        run_id="99",
        run_attempt="7",
    )


def test_register_wires_ci_version_subcommands() -> None:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    register(subparsers)

    compute_args = parser.parse_args(
        [
            "ci-version",
            "compute",
            "--base",
            "1.2.3",
            "--ref",
            "refs/heads/main",
            "--run-id",
            "4",
            "--run-attempt",
            "2",
        ],
    )
    assert compute_args.command == "ci-version"
    assert compute_args.ci_version_cmd == "compute"
    assert compute_args.handler is cmd_ci_version_compute
    assert compute_args.base == "1.2.3"
    assert compute_args.ref == "refs/heads/main"

    sync_args = parser.parse_args(
        [
            "ci-version",
            "sync",
            "--base",
            "1.2.3",
            "--dry-run",
            "--run-id",
            "4",
        ],
    )
    assert sync_args.ci_version_cmd == "sync"
    assert sync_args.handler is cmd_ci_version_sync
    assert sync_args.dry_run is True


def test_compute_tag_build() -> None:
    ctx = _ctx(ref="refs/tags/v1.3.0", ref_name="v1.3.0")
    assert compute_published_version("0.9.0", ctx) == "1.3.0"


def test_compute_tag_strips_v_prefix() -> None:
    ctx = _ctx(ref="refs/tags/v2.0.0-rc1", ref_name="v2.0.0-rc1")
    assert compute_published_version("0.9.0", ctx) == "2.0.0-rc1"


def test_compute_main_branch() -> None:
    ctx = _ctx(ref="refs/heads/main", run_id="12345678", run_attempt="1")
    assert compute_published_version("0.2.0", ctx) == "0.2.0.dev1234567801"


def test_compute_main_branch_attempt_padding() -> None:
    ctx = _ctx(ref="refs/heads/main", run_id="100", run_attempt="2")
    assert compute_published_version("0.2.0", ctx) == "0.2.0.dev10002"


def test_compute_other_branch_returns_base() -> None:
    ctx = _ctx(ref="refs/heads/feature/my-feature")
    assert compute_published_version("0.2.0", ctx) == "0.2.0"


def test_compute_empty_ref_returns_base() -> None:
    assert compute_published_version("1.0.0", _ctx()) == "1.0.0"


# ---------------------------------------------------------------------------
# Unit – VersionTarget.ci_format validation
# ---------------------------------------------------------------------------


def test_version_target_valid_ci_formats() -> None:
    for fmt in ("pep440", "semver_pre", None):
        t = VersionTarget(path=Path("x.toml"), kind="pep621", ci_format=fmt)
        t.validate()  # must not raise


def test_version_target_invalid_ci_format_raises() -> None:
    t = VersionTarget(path=Path("x.toml"), kind="pep621", ci_format="bad")
    with pytest.raises(ValueError, match="ci_format"):
        t.validate()


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

_PYPROJECT_MIXED = """\
[tool.rrt]
release_branch = "release/v{version}"
changelog_file = "CHANGELOG.md"
lock_command = []

[[tool.rrt.version_targets]]
path = "pyproject.toml"
kind = "pep621"
ci_format = "pep440"

[[tool.rrt.version_targets]]
path = "Cargo.toml"
section = "package"
field = "version"
ci_format = "semver_pre"

[project]
name = "example"
version = "0.2.0"
"""

_CARGO_TOML = """\
[package]
name = "example"
version = "0.2.0"
"""


def _ns(**kwargs: object) -> argparse.Namespace:
    defaults: dict[str, object] = {
        "base": None,
        "ref": None,
        "ref_name": None,
        "run_id": None,
        "run_attempt": None,
        "dry_run": False,
        "group": None,
    }
    defaults.update(kwargs)
    return argparse.Namespace(**defaults)


@pytest.fixture
def mixed_project(tmp_path: Path) -> Path:
    """A minimal project with one pep440 and one semver_pre version target."""
    (tmp_path / "pyproject.toml").write_text(_PYPROJECT_MIXED, encoding="utf-8")
    (tmp_path / "Cargo.toml").write_text(_CARGO_TOML, encoding="utf-8")
    return tmp_path


# ---------------------------------------------------------------------------
# cmd_ci_version_compute
# ---------------------------------------------------------------------------


def test_cmd_compute_main_branch(
    mixed_project: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(mixed_project)
    result = cmd_ci_version_compute(_ns(ref="refs/heads/main", run_id="12345678", run_attempt="1"))
    captured = capsys.readouterr()
    assert result == 0
    assert captured.out.strip() == "0.2.0.dev1234567801"


def test_cmd_compute_tag_build(
    mixed_project: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(mixed_project)
    result = cmd_ci_version_compute(_ns(ref="refs/tags/v1.0.0", ref_name="v1.0.0"))
    captured = capsys.readouterr()
    assert result == 0
    assert captured.out.strip() == "1.0.0"


def test_cmd_compute_explicit_base(
    mixed_project: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(mixed_project)
    result = cmd_ci_version_compute(
        _ns(base="1.3.0", ref="refs/heads/main", run_id="7", run_attempt="1"),
    )
    captured = capsys.readouterr()
    assert result == 0
    assert captured.out.strip() == "1.3.0.dev701"


def test_cmd_compute_reads_env(
    mixed_project: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Env vars are used when no CLI flags are provided."""
    monkeypatch.chdir(mixed_project)
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    result = cmd_ci_version_compute(_ns())
    captured = capsys.readouterr()
    assert result == 0
    assert captured.out.strip() == "0.2.0.dev4201"


def test_cmd_compute_no_config_no_base_fails(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    result = cmd_ci_version_compute(_ns())
    captured = capsys.readouterr()
    assert result == 1
    assert "No supported rrt config file found." in captured.err


def test_cmd_compute_reads_base_from_autodetected_package_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "package.json").write_text(
        """{
  "name": "example",
  "version": "0.2.0"
}
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    result = cmd_ci_version_compute(_ns(ref="refs/heads/main", run_id="12", run_attempt="1"))
    captured = capsys.readouterr()
    assert result == 0
    assert captured.out.strip() == "0.2.0.dev1201"
    assert "Using auto-detected version targets: package.json (version)." in captured.err


def test_cmd_compute_autodetect_mismatch_fails(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "example"\nversion = "0.2.0"\n',
        encoding="utf-8",
    )
    (tmp_path / "Cargo.toml").write_text(
        '[package]\nname = "example"\nversion = "0.3.0"\n',
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    result = cmd_ci_version_compute(_ns(ref="refs/heads/main", run_id="12", run_attempt="1"))
    captured = capsys.readouterr()
    assert result == 1
    assert "Auto-detected version files do not agree" in captured.err


def test_cmd_compute_reads_base_from_rrt_toml(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / ".rrt.toml").write_text(
        """\
[tool.rrt]

[[tool.rrt.version_targets]]
path = "package.json"
kind = "package_json"
""",
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text(
        """{
  "name": "example",
  "version": "0.2.0"
}
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    result = cmd_ci_version_compute(_ns(ref="refs/heads/main", run_id="12", run_attempt="1"))
    captured = capsys.readouterr()
    assert result == 0
    assert captured.out.strip() == "0.2.0.dev1201"


def test_cmd_compute_from_subdir_uses_repo_root(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resolves the repo root before loading config from a nested working directory."""
    repo_root = tmp_path / "repo"
    nested = repo_root / "nested"
    nested.mkdir(parents=True)
    (repo_root / ".rrt.toml").write_text("", encoding="utf-8")
    (repo_root / "pyproject.toml").write_text(
        '[project]\nname = "example"\nversion = "1.2.3"\n',
        encoding="utf-8",
    )
    (repo_root / "CHANGELOG.md").write_text("# Changelog\n", encoding="utf-8")
    conf = _make_config(repo_root)
    monkeypatch.chdir(nested)

    def _load(root: Path) -> RrtConfig:
        assert root == repo_root
        return conf

    monkeypatch.setattr(
        "repo_release_tools.commands.ci_version.load_or_autodetect_config",
        _load,
    )

    result = cmd_ci_version_compute(_ns(ref="refs/heads/main", run_id="12", run_attempt="1"))
    captured = capsys.readouterr()
    assert result == 0
    assert captured.out.strip() == "1.2.3.dev1201"


@pytest.mark.parametrize(
    ("exc_type", "exc_args", "expected_error"),
    [
        (FileNotFoundError, ("missing config",), "No supported rrt config file found."),
        (
            MissingRrtConfigError,
            ("Missing [tool.rrt] configuration in pyproject.toml",),
            "No [tool.rrt] configuration found.",
        ),
        (ValueError, ("bad config",), "bad config"),
        (RuntimeError, ("boom",), "boom"),
    ],
)
def test_cmd_compute_and_apply_error_paths(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    exc_type: type[Exception],
    exc_args: tuple[object, ...],
    expected_error: str,
) -> None:
    monkeypatch.chdir(tmp_path)

    def raise_exc(*args: object, **kwargs: object) -> None:
        raise exc_type(*exc_args)

    monkeypatch.setattr(
        "repo_release_tools.commands.ci_version.load_or_autodetect_config",
        raise_exc,
    )

    compute_result = cmd_ci_version_compute(_ns())
    compute_captured = capsys.readouterr()
    assert compute_result == 1
    assert expected_error in compute_captured.err

    apply_result = cmd_ci_version_apply(_ns(version="1.0.0"))
    apply_captured = capsys.readouterr()
    assert apply_result == 1
    assert expected_error in apply_captured.err


def test_cmd_sync_no_config_fails(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)

    result = cmd_ci_version_sync(_ns())
    captured = capsys.readouterr()

    assert result == 1
    assert "No supported rrt config file found." in captured.err


# ---------------------------------------------------------------------------
# cmd_ci_version_apply
# ---------------------------------------------------------------------------


def test_cmd_apply_dry_run(
    mixed_project: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(mixed_project)
    result = cmd_ci_version_apply(argparse.Namespace(version="0.2.0.dev12345601", dry_run=True))
    captured = capsys.readouterr()
    assert result == 0
    assert "Would update" in captured.out
    assert "no files were modified" in captured.out
    # Files must be unchanged in dry-run mode
    assert "0.2.0" in (mixed_project / "pyproject.toml").read_text(encoding="utf-8")
    assert "0.2.0" in (mixed_project / "Cargo.toml").read_text(encoding="utf-8")


def test_cmd_apply_writes_correct_formats(
    mixed_project: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(mixed_project)
    result = cmd_ci_version_apply(argparse.Namespace(version="0.2.0.dev12345601", dry_run=False))
    assert result == 0
    pyproject_text = (mixed_project / "pyproject.toml").read_text(encoding="utf-8")
    cargo_text = (mixed_project / "Cargo.toml").read_text(encoding="utf-8")
    # Python target → PEP 440 unchanged
    assert "0.2.0.dev12345601" in pyproject_text
    # Cargo target → SemVer prerelease
    assert "0.2.0-dev.12345601" in cargo_text


def test_cmd_apply_release_version_no_conversion(
    mixed_project: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plain release version (no .dev suffix) is written as-is to all targets."""
    monkeypatch.chdir(mixed_project)
    result = cmd_ci_version_apply(argparse.Namespace(version="1.0.0", dry_run=False))
    assert result == 0
    assert "1.0.0" in (mixed_project / "pyproject.toml").read_text(encoding="utf-8")
    assert "1.0.0" in (mixed_project / "Cargo.toml").read_text(encoding="utf-8")


def test_cmd_apply_no_ci_targets_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        """\
[tool.rrt]
release_branch = "release/v{version}"
lock_command = []

[[tool.rrt.version_targets]]
path = "pyproject.toml"
kind = "pep621"

[project]
name = "example"
version = "1.0.0"
""",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    result = cmd_ci_version_apply(argparse.Namespace(version="1.0.0.dev1", dry_run=False))
    captured = capsys.readouterr()
    assert result == 1
    assert "ci_format" in captured.err


def test_cmd_apply_autodetects_python_and_rust_without_config(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "example"\nversion = "0.2.0"\n',
        encoding="utf-8",
    )
    (tmp_path / "Cargo.toml").write_text(
        '[package]\nname = "example"\nversion = "0.2.0"\n',
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    result = cmd_ci_version_apply(argparse.Namespace(version="0.2.0.dev12345601", dry_run=False))
    captured = capsys.readouterr()

    assert result == 0
    assert "Using auto-detected version targets:" in captured.err
    assert "0.2.0.dev12345601" in (tmp_path / "pyproject.toml").read_text(encoding="utf-8")
    assert "0.2.0-dev.12345601" in (tmp_path / "Cargo.toml").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# cmd_ci_version_sync
# ---------------------------------------------------------------------------


def test_cmd_sync_dry_run(
    mixed_project: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(mixed_project)
    result = cmd_ci_version_sync(
        _ns(ref="refs/heads/main", run_id="77", run_attempt="1", dry_run=True),
    )
    captured = capsys.readouterr()
    assert result == 0
    # sync prints the version it is about to apply
    assert "0.2.0.dev7701" in captured.out
    # dry-run apply output
    assert "Would update" in captured.out
    assert "no files were modified" in captured.out


def test_cmd_sync_writes_files(
    mixed_project: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(mixed_project)
    result = cmd_ci_version_sync(
        _ns(ref="refs/heads/main", run_id="99", run_attempt="1", dry_run=False),
    )
    assert result == 0
    assert "0.2.0.dev9901" in (mixed_project / "pyproject.toml").read_text(encoding="utf-8")
    assert "0.2.0-dev.9901" in (mixed_project / "Cargo.toml").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# CLI smoke test – ci-version is registered
# ---------------------------------------------------------------------------


def test_cli_ci_version_in_help() -> None:
    import subprocess
    import sys

    result = subprocess.run(
        [sys.executable, "-m", "repo_release_tools", "--help"],
        capture_output=True,
        check=False,
        text=True,
    )
    assert result.returncode == 0
    assert "ci-version" in result.stdout


# ---------------------------------------------------------------------------
# New tests for review-comment fixes
# ---------------------------------------------------------------------------


def test_compute_tag_ref_without_ref_name() -> None:
    """--ref alone (no --ref-name) must still extract the tag version."""
    ctx = _ctx(ref="refs/tags/v1.7.2", ref_name="")
    assert compute_published_version("0.9.0", ctx) == "1.7.2"


def test_compute_tag_ref_name_takes_priority() -> None:
    """When both ref and ref_name are set, ref_name is preferred."""
    ctx = _ctx(ref="refs/tags/v1.7.2", ref_name="v1.7.2")
    assert compute_published_version("0.9.0", ctx) == "1.7.2"


def test_compute_invalid_run_attempt_raises() -> None:
    """A non-integer run_attempt must raise ValueError with a clear message."""
    ctx = _ctx(ref="refs/heads/main", run_id="1", run_attempt="not-a-number")
    with pytest.raises(ValueError, match="GITHUB_RUN_ATTEMPT"):
        compute_published_version("0.2.0", ctx)


def test_cmd_compute_invalid_run_attempt_returns_error(
    mixed_project: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(mixed_project)
    result = cmd_ci_version_compute(
        _ns(base="0.2.0", ref="refs/heads/main", run_id="1", run_attempt="bad"),
    )
    captured = capsys.readouterr()
    assert result == 1
    assert "GITHUB_RUN_ATTEMPT" in captured.err


def test_cmd_sync_invalid_run_attempt_returns_error(
    mixed_project: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(mixed_project)
    result = cmd_ci_version_sync(
        _ns(ref="refs/heads/main", run_id="1", run_attempt="bad", dry_run=False),
    )
    captured = capsys.readouterr()
    assert result == 1
    assert "GITHUB_RUN_ATTEMPT" in captured.err


def test_version_target_non_string_ci_format_raises() -> None:
    """A TOML array/object value for ci_format should give a clear error."""
    # Simulate a mis-configured list value coming from TOML
    t = VersionTarget(
        path=Path("x.toml"),
        kind="pep621",
        ci_format=cast("str | None", ["pep440"]),
    )
    with pytest.raises(ValueError, match="must be a string"):
        t.validate()


def test_version_target_pep621_with_pattern_raises() -> None:
    """A target must not mix kind and pattern selectors."""
    t = VersionTarget(
        path=Path("pyproject.toml"),
        kind="pep621",
        pattern=r'^(version\s*=\s*")([^"]+)(")',
    )
    with pytest.raises(ValueError, match="mutually exclusive"):
        t.validate()


def test_cmd_apply_nonstandard_dev_suffix_rejected(
    mixed_project: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dev suffix with no build number ('0.2.0.dev') is valid PEP 440 (so the
    pep440 target accepts it), but has no digits for the semver_pre target to
    convert -- it must be rejected there instead.
    """
    monkeypatch.chdir(mixed_project)
    result = cmd_ci_version_apply(argparse.Namespace(version="0.2.0.dev", dry_run=False))
    captured = capsys.readouterr()
    assert result == 1
    assert "Cannot convert" in captured.err


def test_cmd_apply_invalid_pep440_order_rejected_before_semver_conversion(
    mixed_project: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """'0.2.0.dev1.post2' has its .dev and .post segments in the wrong PEP 440
    order (post must precede dev) -- the pep440 target's write validation
    catches it before the semver_pre target's conversion is ever attempted.
    """
    monkeypatch.chdir(mixed_project)
    result = cmd_ci_version_apply(argparse.Namespace(version="0.2.0.dev1.post2", dry_run=False))
    captured = capsys.readouterr()
    assert result == 1
    assert "not a valid PEP 440 version identifier" in captured.err


def test_cmd_apply_package_json_updates_top_level_version_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / ".rrt.toml").write_text(
        """\
[tool.rrt]

[[tool.rrt.version_targets]]
path = "package.json"
kind = "package_json"
ci_format = "pep440"
""",
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text(
        """{
  "config": {
    "version": "nested"
  },
  "version": "0.2.0"
}
""",
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    result = cmd_ci_version_apply(argparse.Namespace(version="1.0.0", dry_run=False))

    updated = (tmp_path / "package.json").read_text(encoding="utf-8")
    assert result == 0
    assert '"version": "nested"' in updated
    assert updated.count('"version": "1.0.0"') == 1


def test_cmd_apply_package_json_same_version_returns_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / ".rrt.toml").write_text(
        """\
[tool.rrt]

[[tool.rrt.version_targets]]
path = "package.json"
kind = "package_json"
ci_format = "pep440"
""",
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text('{"name":"example","version":"1.0.0"}', encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    result = cmd_ci_version_apply(argparse.Namespace(version="1.0.0", dry_run=False))
    captured = capsys.readouterr()

    assert result == 1
    assert "version replacement had no effect" in captured.err
    assert (tmp_path / "package.json").read_text(
        encoding="utf-8",
    ) == '{"name":"example","version":"1.0.0"}'


def test_cmd_compute_requires_group_for_multi_group_config(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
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
version = "0.2.0"
""",
        encoding="utf-8",
    )
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "example"\nversion = "0.2.0"\n',
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text('{"name":"example","version":"0.2.0"}', encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    result = cmd_ci_version_compute(
        _ns(ref="refs/heads/main", run_id="12", run_attempt="1", group=None),
    )
    captured = capsys.readouterr()

    assert result == 1
    assert "Multiple version groups configured" in captured.err


def test_cmd_compute_uses_selected_group_from_multi_group_config(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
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
version_source = "package.json"

[[tool.rrt.version_groups.version_targets]]
path = "package.json"
kind = "package_json"
""",
        encoding="utf-8",
    )
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "example"\nversion = "0.2.0"\n',
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text('{"name":"example","version":"1.5.0"}', encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    result = cmd_ci_version_compute(
        _ns(ref="refs/heads/main", run_id="12", run_attempt="1", group="web"),
    )
    captured = capsys.readouterr()

    assert result == 0
    assert captured.out.strip() == "1.5.0.dev1201"


def test_cmd_apply_updates_selected_group_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / ".rrt.toml").write_text(
        """\
[tool.rrt]

[[tool.rrt.version_groups]]
name = "python"

[[tool.rrt.version_groups.version_targets]]
path = "pyproject.toml"
kind = "pep621"
ci_format = "pep440"

[[tool.rrt.version_groups]]
name = "web"

[[tool.rrt.version_groups.version_targets]]
path = "package.json"
kind = "package_json"
ci_format = "pep440"
""",
        encoding="utf-8",
    )
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "example"\nversion = "0.2.0"\n',
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text('{"name":"example","version":"1.5.0"}', encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    result = cmd_ci_version_apply(
        argparse.Namespace(version="1.6.0.dev1201", dry_run=False, group="web"),
    )

    assert result == 0
    assert 'version = "0.2.0"' in (tmp_path / "pyproject.toml").read_text(encoding="utf-8")
    assert '"version": "1.6.0.dev1201"' in (tmp_path / "package.json").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# cmd_ci_version_apply – error paths
# ---------------------------------------------------------------------------


def test_cmd_ci_version_apply_no_ci_format_targets(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """apply should fail when no version targets have ci_format configured."""
    (tmp_path / "pyproject.toml").write_text(
        """\
[tool.rrt]

[[tool.rrt.version_targets]]
path = "pyproject.toml"
kind = "pep621"

[project]
name = "example"
version = "1.0.0"
""",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    result = cmd_ci_version_apply(
        argparse.Namespace(version="1.0.0.dev100", dry_run=False, group=None),
    )

    assert result == 1


def test_cmd_ci_version_apply_semver_pre_non_dev_version_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    """apply should fail when semver_pre conversion cannot handle the version."""
    (tmp_path / "Cargo.toml").write_text('[package]\nname = "eg"\nversion = "0.1.0"\n')
    (tmp_path / "pyproject.toml").write_text(
        """\
[tool.rrt]

[[tool.rrt.version_targets]]
path = "Cargo.toml"
kind = "pep621"
ci_format = "semver_pre"

[project]
name = "example"
version = "1.0.0"
""",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    # ".dev" in version but to_semver() leaves it unchanged → should fail
    result = cmd_ci_version_apply(
        argparse.Namespace(version="1.0.0.devABC", dry_run=False, group=None),
    )

    assert result == 1


# ---------------------------------------------------------------------------
# cmd_ci_version_compute – error paths
# ---------------------------------------------------------------------------


def test_cmd_ci_version_compute_no_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """compute should return 1 when no config is available."""
    monkeypatch.chdir(tmp_path)

    result = cmd_ci_version_compute(_ns(ref="refs/heads/main", run_id="999", run_attempt="1"))

    assert result == 1


def test_cmd_ci_version_compute_with_base(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    """compute --base should print the computed version."""
    monkeypatch.chdir(tmp_path)

    args = argparse.Namespace(
        base="2.0.0",
        ref="refs/tags/v2.0.0",
        ref_name="v2.0.0",
        run_id="0",
        run_attempt="1",
        dry_run=False,
        group=None,
    )
    result = cmd_ci_version_compute(args)

    assert result == 0
    assert "2.0.0" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# cmd_ci_version_sync
# ---------------------------------------------------------------------------


def test_cmd_ci_version_sync_with_base_tag(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    """sync should compute the version and call apply."""
    (tmp_path / "pyproject.toml").write_text(
        """\
[tool.rrt]

[[tool.rrt.version_targets]]
path = "pyproject.toml"
kind = "pep621"
ci_format = "pep440"

[project]
name = "example"
version = "0.9.0"
""",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    args = argparse.Namespace(
        base="1.0.0",
        ref="refs/tags/v1.0.0",
        ref_name="v1.0.0",
        run_id="0",
        run_attempt="1",
        dry_run=True,
        group=None,
    )
    result = cmd_ci_version_sync(args)

    assert result == 0
    out = capsys.readouterr().out
    assert "1.0.0" in out


def test_cmd_ci_version_sync_invalid_run_attempt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """sync should return 1 when run_attempt is not an integer on main."""
    monkeypatch.chdir(tmp_path)

    args = argparse.Namespace(
        base="1.0.0",
        ref="refs/heads/main",
        ref_name="main",
        run_id="12345",
        run_attempt="not-a-number",
        dry_run=False,
        group=None,
    )
    result = cmd_ci_version_sync(args)

    assert result == 1


def test_cmd_apply_uses_shared_progress_line(
    mixed_project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    updates: list[tuple[float, object]] = []
    clears: list[int] = []

    class _FakeProgressLine:
        def __init__(self, *, file: object = None) -> None:
            self.file = file

        def update_bar(self, value: float, *, width: int = 20) -> None:
            updates.append((value, self.file))

        def clear(self) -> None:
            clears.append(1)

    monkeypatch.chdir(mixed_project)
    monkeypatch.setattr("repo_release_tools.commands.ci_version.ProgressLine", _FakeProgressLine)

    result = cmd_ci_version_apply(
        argparse.Namespace(version="0.2.0.dev12345601", dry_run=False, group=None),
    )

    assert result == 0
    assert updates == [(0.5, sys.stdout), (1.0, sys.stdout)]
    assert (
        len(clears) == 2
    )  # clear() called before the second iteration and once more after the final update


def test_cmd_apply_clears_progress_on_semver_error(
    mixed_project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """progress.clear() must be called before returning 1 on semver conversion failure."""
    clears: list[int] = []

    class _FakeProgressLine:
        def __init__(self, *, file: object = None) -> None:
            self.file = file

        def update_bar(self, value: float, *, width: int = 20) -> None:
            pass

        def clear(self) -> None:
            clears.append(1)

    monkeypatch.chdir(mixed_project)
    monkeypatch.setattr("repo_release_tools.commands.ci_version.ProgressLine", _FakeProgressLine)

    # An un-convertible '.dev' version triggers the semver_pre early-return path.
    result = cmd_ci_version_apply(
        argparse.Namespace(version="0.2.0.devABC", dry_run=False, group=None),
    )

    assert result == 1
    assert len(clears) == 1  # clear() called exactly once before the early return


def test_cmd_apply_clears_progress_on_file_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """progress.clear() must be called before returning 1 on a file write error."""
    (tmp_path / "pyproject.toml").write_text(
        """\
[tool.rrt]

[[tool.rrt.version_targets]]
path = "missing_file.toml"
kind = "pep621"
ci_format = "pep440"

[project]
name = "example"
version = "0.1.0"
""",
        encoding="utf-8",
    )

    clears: list[int] = []

    class _FakeProgressLine:
        def __init__(self, *, file: object = None) -> None:
            self.file = file

        def update_bar(self, value: float, *, width: int = 20) -> None:
            pass

        def clear(self) -> None:
            clears.append(1)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("repo_release_tools.commands.ci_version.ProgressLine", _FakeProgressLine)

    result = cmd_ci_version_apply(argparse.Namespace(version="0.2.0", dry_run=False, group=None))

    assert result == 1
    assert len(clears) == 1  # clear() called exactly once before the early return


# ---------------------------------------------------------------------------
# Unit – --dev-number commit-time
# ---------------------------------------------------------------------------


def test_dev_versions_can_count_by_commit_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    init_git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    options = _ns(base="1.2.0", dev_number="commit-time")
    assert cmd_ci_version_compute(options) == 1
    assert "Cannot read the time" in capsys.readouterr().err
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-12-30T18:59:40+02:00")
    subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "x"], cwd=tmp_path, check=True)
    assert cmd_ci_version_compute(options) == 0
    assert capsys.readouterr().out == "1.2.0.dev20261230165940\n"
    options.ref = "refs/heads/other"
    assert cmd_ci_version_compute(options) == 0
    assert capsys.readouterr().out == "1.2.0\n"

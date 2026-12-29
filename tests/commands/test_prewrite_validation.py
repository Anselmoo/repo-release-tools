"""No surface writes a file when one version target cannot be written (issue #271 F25)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from repo_fixtures import commit_as, init_git_repo

from repo_release_tools import cli

_CONFIG = """\
[tool.rrt]

[[tool.rrt.version_groups]]
name = "app"
release_branch = "release/app/v{version}"

[[tool.rrt.version_groups.version_targets]]
path = "package.json"
kind = "package_json"

[[tool.rrt.version_groups]]
name = "server"
release_branch = "release/server/v{version}"

[[tool.rrt.version_groups.version_targets]]
path = "server.json"
kind = "mcp_server_json"
"""


def _write_server_json(path: Path, *, version: str = "1.0.0", tag: str = "latest") -> None:
    """Write a server.json with one image package."""
    package = {"registryType": "oci", "identifier": f"ghcr.io/x/y:{tag}"}
    path.write_text(json.dumps({"version": version, "packages": [package]}), encoding="utf-8")


def _git(root: Path, *args: str) -> str:
    """Run git in *root* and return its output."""
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit_all(root: Path, message: str) -> None:
    """Commit every change in *root*."""
    _git(root, "add", "-A")
    commit_as(root, message)


def _rrt(argv: list[str]) -> int:
    """Run the ``rrt`` command line and return its exit code."""
    with patch("sys.argv", ["rrt", *argv]), pytest.raises(SystemExit) as excinfo:
        cli.main()
    assert isinstance(excinfo.value.code, int)
    return excinfo.value.code


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Return a committed repo whose second group has an image tag that cannot be moved."""
    init_git_repo(tmp_path, branch="main")
    (tmp_path / ".rrt.toml").write_text(_CONFIG, encoding="utf-8")
    (tmp_path / "package.json").write_text('{"version": "1.0.0"}\n', encoding="utf-8")
    _write_server_json(tmp_path / "server.json")
    _commit_all(tmp_path, "chore: start")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _assert_untouched(root: Path) -> None:
    """Assert that the work tree and the current branch are as committed."""
    assert _git(root, "status", "--porcelain") == ""
    assert _git(root, "branch", "--format=%(refname:short)") == "main"


@pytest.mark.parametrize("group", ["server", "app,server"])
@pytest.mark.parametrize("flags", [["--dry-run"], []])
def test_bump_refuses_before_the_first_write(
    repo: Path, capsys: pytest.CaptureFixture[str], group: str, flags: list[str]
) -> None:
    """A healthy first group of a batch is not bumped when the second one cannot be."""
    assert _rrt(["bump", "patch", "--group", group, *flags]) == 1

    captured = capsys.readouterr()
    assert "'ghcr.io/x/y:latest'" in captured.err
    assert "expected tag '1.0.0'" in captured.err
    assert "Would" not in captured.out
    _assert_untouched(repo)


@pytest.mark.parametrize("flags", [["--dry-run"], []])
def test_workspace_bump_refuses_before_the_first_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
) -> None:
    """The error names the package, and the package before it stays as it was."""
    for name in ("api", "server"):
        (tmp_path / name).mkdir()
    (tmp_path / "api" / "package.json").write_text('{"version": "1.0.0"}\n', encoding="utf-8")
    (tmp_path / "server" / ".rrt.toml").write_text(
        '[tool.rrt]\n[[tool.rrt.version_targets]]\npath = "server.json"\nkind = "mcp_server_json"\n',
        encoding="utf-8",
    )
    _write_server_json(tmp_path / "server" / "server.json")
    monkeypatch.chdir(tmp_path)

    assert _rrt(["workspace", "bump", "minor", "--packages", "api,server", *flags]) == 1

    captured = capsys.readouterr()
    assert "server: " in captured.err
    assert "'ghcr.io/x/y:latest'" in captured.err
    assert "Would" not in captured.out
    assert (tmp_path / "api" / "package.json").read_text() == '{"version": "1.0.0"}\n'


def test_ci_version_apply_refuses_before_the_first_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The target listed before the server.json keeps its version."""
    init_git_repo(tmp_path, branch="main")
    (tmp_path / ".rrt.toml").write_text(
        "[tool.rrt]\n"
        '[[tool.rrt.version_targets]]\npath = "package.json"\nkind = "package_json"\n'
        'ci_format = "semver_pre"\n'
        '[[tool.rrt.version_targets]]\npath = "server.json"\nkind = "mcp_server_json"\n'
        'ci_format = "semver_pre"\n',
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text('{"version": "1.0.0"}\n', encoding="utf-8")
    _write_server_json(tmp_path / "server.json")
    monkeypatch.chdir(tmp_path)

    assert _rrt(["ci-version", "apply", "1.0.1.dev7"]) == 1

    assert "'ghcr.io/x/y:latest'" in capsys.readouterr().err
    assert (tmp_path / "package.json").read_text() == '{"version": "1.0.0"}\n'


@pytest.fixture
def release_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Return a repo on a release branch at 1.1.0, cut from main at 1.0.0."""
    init_git_repo(tmp_path, branch="main")
    (tmp_path / ".rrt.toml").write_text(
        "[tool.rrt]\n"
        '[[tool.rrt.version_targets]]\npath = "package.json"\nkind = "package_json"\n'
        '[[tool.rrt.version_targets]]\npath = "server.json"\nkind = "mcp_server_json"\n',
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text('{"version": "1.0.0"}\n', encoding="utf-8")
    (tmp_path / "CHANGELOG.md").write_text("# Changelog\n\n## [Unreleased]\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _cut_release(root: Path) -> str:
    """Commit main, then a release branch whose own files are all valid; return its head."""
    _commit_all(root, "chore: start")
    _git(root, "checkout", "-q", "-b", "release/v1.1.0")
    (root / "package.json").write_text('{"version": "1.1.0"}\n', encoding="utf-8")
    _write_server_json(root / "server.json", version="1.1.0", tag="1.1.0")
    (root / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [Unreleased]\n\n## [1.1.0] - 2026-01-01\n\n- x\n", encoding="utf-8"
    )
    _commit_all(root, "chore: bump version to v1.1.0")
    return _git(root, "rev-parse", "HEAD")


@pytest.mark.parametrize("flags", [[], ["--yes"]])
def test_repair_recreate_checks_the_base_ref_before_the_reset(
    release_repo: Path, capsys: pytest.CaptureFixture[str], flags: list[str]
) -> None:
    """The image tag is only wrong at the base ref, which is where the bump is replayed."""
    _write_server_json(release_repo / "server.json", tag="latest")
    head = _cut_release(release_repo)

    assert _rrt(["release", "repair", "--from", "main", *flags]) == 1

    captured = capsys.readouterr()
    assert "Repair refused" in captured.err
    assert "'ghcr.io/x/y:latest'" in captured.err
    assert _git(release_repo, "rev-parse", "HEAD") == head
    assert _git(release_repo, "status", "--porcelain") == ""
    assert "backup" not in _git(release_repo, "branch", "--list")


def test_repair_recreate_replays_a_target_missing_at_the_base(release_repo: Path) -> None:
    """A target that the base ref does not have yet, or already has at the version, is fine."""
    (release_repo / "package.json").write_text('{"version": "1.1.0"}\n', encoding="utf-8")
    _cut_release(release_repo)

    assert _rrt(["release", "repair", "--from", "main", "--yes"]) == 0

    assert _git(release_repo, "log", "--format=%s", "-1") == "chore: bump version to v1.1.0"


def test_batch_dry_run_reports_a_missing_version_file(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A file that cannot be read stops the batch like one that cannot be updated."""
    (repo / ".rrt.toml").write_text(
        _CONFIG.replace('"server.json"', '"gone.json"').replace("mcp_server_json", "package_json")
        + "[[tool.rrt.version_groups.version_targets]]\n"
        'path = "gone-too.json"\nkind = "package_json"\n',
        encoding="utf-8",
    )
    (repo / "gone.json").write_text('{"version": "1.0.0"}', encoding="utf-8")

    assert _rrt(["bump", "patch", "--group", "app,server", "--dry-run"]) == 1

    captured = capsys.readouterr()
    assert "gone-too.json" in captured.err
    assert "Would" not in captured.out


def test_bump_refuses_before_it_switches_to_the_base_branch(repo: Path) -> None:
    """The refusal leaves the user on the branch they were on."""
    _git(repo, "branch", "develop")
    assert _rrt(["bump", "patch", "--group", "server", "--base-branch", "develop"]) == 1
    assert _git(repo, "branch", "--show-current") == "main"


def _bump_state(root: Path) -> tuple[str, str, str]:
    """Return the current branch, its files' status and all branch names."""
    return (
        _git(root, "branch", "--show-current"),
        _git(root, "status", "--porcelain"),
        _git(root, "branch", "--format=%(refname:short)"),
    )


@pytest.mark.parametrize("group", ["server", "app,server"])
def test_bump_checks_the_files_of_the_base_branch(
    repo: Path, capsys: pytest.CaptureFixture[str], group: str
) -> None:
    """A good file here does not hide the bad one that the bump would edit on the base."""
    _git(repo, "checkout", "-q", "-b", "feat/x")
    _write_server_json(repo / "server.json", tag="1.0.0")
    _commit_all(repo, "fix: tag")
    before = _bump_state(repo)

    assert _rrt(["bump", "patch", "--group", group, "--base-branch", "main"]) == 1

    assert "found tag 'latest'" in capsys.readouterr().err
    assert _bump_state(repo) == before


def test_bump_ignores_a_bad_file_that_the_base_branch_does_not_have(repo: Path) -> None:
    _write_server_json(repo / "server.json", tag="1.0.0")
    _commit_all(repo, "fix: tag")
    _git(repo, "checkout", "-q", "-b", "feat/x")
    _write_server_json(repo / "server.json", tag="latest")
    _commit_all(repo, "chore: break")

    argv = ["bump", "patch", "--group", "server", "--base-branch", "main", "--no-changelog"]
    assert _rrt(argv) == 0

    assert "ghcr.io/x/y:1.0.1" in (repo / "server.json").read_text(encoding="utf-8")

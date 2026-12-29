"""End-to-end tests for ``pin_policy`` across bump, sync, release check and repair.

Every test runs the real command against a real git repository (issue #271 F24, D-6).
"""

from __future__ import annotations

import argparse
import subprocess
from pathlib import Path

import pytest
from repo_fixtures import init_git_repo

from repo_release_tools.cli import build_parser
from repo_release_tools.commands import sync_cmd

PATTERN = r"(Anselmoo/repo-release-tools(?:/[\w.-]+)*@v)(\d+\.\d+\.\d+)()"
PREFIX = "uses: Anselmoo/repo-release-tools@v"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty git repository that is also the working directory."""
    init_git_repo(tmp_path, branch="main")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _write(
    repo: Path, *, version: str = "1.18.0", pin: str = "1.18.0", rrt: str = "", pin_extra: str = ""
) -> Path:
    """Write and commit a project at *version* whose README holds two pins; return it."""
    (repo / ".rrt.toml").write_text(
        f"""\
[tool.rrt]
lock_command = []
{rrt}
[[tool.rrt.version_targets]]
path = "package.json"
kind = "package_json"

[[tool.rrt.pin_targets]]
path = "README.md"
pattern = '{PATTERN}'
{pin_extra}
""",
        encoding="utf-8",
    )
    (repo / "package.json").write_text(f'{{"version": "{version}"}}\n', encoding="utf-8")
    (repo / "CHANGELOG.md").write_text(
        f"# Changelog\n\n## [Unreleased]\n\n## [{version}] - 2026-01-01\n\n### Added\n\n- x\n",
        encoding="utf-8",
    )
    readme = repo / "README.md"
    readme.write_text(f"{PREFIX}{pin}\nSee {PREFIX}{pin}.\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "chore: seed")
    return readme


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


def _rrt(*argv: str) -> int:
    args = build_parser().parse_args(argv)
    return args.handler(args)


def _pins(version: str) -> str:
    return f"{PREFIX}{version}\nSee {PREFIX}{version}.\n"


def _committed(repo: Path) -> set[str]:
    return set(_git(repo, "show", "--name-only", "--format=", "HEAD").split())


def test_final_only_keeps_pins_through_the_rcs_and_moves_them_at_the_final(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    readme = _write(repo)
    for _ in range(2):
        assert _rrt("bump", "rc") == 0
        assert readme.read_text(encoding="utf-8") == _pins("1.18.0")
        assert "README.md" not in _committed(repo)
    out = capsys.readouterr().out
    assert (
        out.count('2 pins kept: 1.18.1-rc.1 is not a final release and the pin policy is "fi') == 1
    )
    assert out.count("2 pins kept: 1.18.1-rc.2") == 1

    assert _rrt("bump", "release") == 0
    assert readme.read_text(encoding="utf-8") == _pins("1.18.1")
    assert "README.md" in _committed(repo)
    assert "kept" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "setting",
    [
        {"rrt": 'pin_policy = "all"'},
        {"pin_extra": 'policy = "all"'},
        {"rrt": 'pin_policy = "final-only"', "pin_extra": 'policy = "all"'},
    ],
    ids=["global", "per-target", "per-target-wins"],
)
def test_all_moves_pins_on_every_bump_without_residue(repo: Path, setting: dict[str, str]) -> None:
    readme = _write(repo, **setting)
    for kind, expected in (("rc", "1.18.1-rc.1"), ("rc", "1.18.1-rc.2"), ("release", "1.18.1")):
        assert _rrt("bump", kind) == 0
        assert readme.read_text(encoding="utf-8") == _pins(expected)


def test_per_target_final_only_wins_over_global_all(repo: Path) -> None:
    readme = _write(repo, rrt='pin_policy = "all"', pin_extra='policy = "final-only"')
    assert _rrt("bump", "rc") == 0
    assert readme.read_text(encoding="utf-8") == _pins("1.18.0")


@pytest.mark.parametrize(
    ("kind", "flag", "policy", "expected"),
    [
        ("rc", "--pin-sync", "final-only", "1.18.1-rc.1"),
        ("rc", "--no-pin-sync", "all", "1.18.0"),
        ("patch", "--pin-sync", "final-only", "1.18.1"),
        ("patch", "--no-pin-sync", "final-only", "1.18.0"),
    ],
)
@pytest.mark.parametrize("group", [(), ("--group", "default,")], ids=["single", "batch"])
def test_pin_sync_flags_override_the_policy(
    repo: Path, kind: str, flag: str, policy: str, expected: str, group: tuple[str, ...]
) -> None:
    readme = _write(repo, pin_extra=f'policy = "{policy}"')
    assert _rrt("bump", kind, flag, *group) == 0
    assert readme.read_text(encoding="utf-8") == _pins(expected)


def test_pin_sync_flags_are_mutually_exclusive(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        _rrt("bump", "rc", "--pin-sync", "--no-pin-sync")
    assert exc.value.code == 2
    assert "not allowed with" in capsys.readouterr().err


def test_dry_run_of_an_rc_says_that_pins_are_kept(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    readme = _write(repo)
    assert _rrt("bump", "rc", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "2 pins kept: 1.18.1-rc.1" in out
    assert "README.md" not in out
    assert readme.read_text(encoding="utf-8") == _pins("1.18.0")


def test_one_kept_pin_is_singular_and_a_missing_file_counts_none(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    readme = _write(repo)
    readme.write_text(f"{PREFIX}1.18.0\n", encoding="utf-8")
    assert _rrt("bump", "rc", "--dry-run") == 0
    assert "1 pin kept: " in capsys.readouterr().out
    readme.unlink()
    assert _rrt("bump", "rc", "--dry-run") == 0
    assert "0 pins kept: " in capsys.readouterr().out


def test_final_bump_heals_a_corrupted_pin(repo: Path) -> None:
    readme = _write(repo, version="1.19.0-rc.2", pin="1.19.0-rc.2-rc.1")
    assert _rrt("bump", "release") == 0
    assert readme.read_text(encoding="utf-8") == _pins("1.19.0")


@pytest.mark.parametrize(
    ("current", "bump", "expected"),
    [
        ("2026.05.15", "2026.05.16", "2026.05.16"),
        ("2026.05.15", "2026.05.15.1", "2026.05.15.1"),
        ("2026.05.15.1", "2026.05.15.2", "2026.05.15.2"),
        ("2026.05.15.2", "2026.05.16", "2026.05.16"),
    ],
)
def test_calver_bumps_move_pins(repo: Path, current: str, bump: str, expected: str) -> None:
    """CalVer is never a pre-release, so ``final-only`` moves its pins."""
    readme = _write(repo, version=current, pin=current)
    assert _rrt("bump", bump, "--scheme", "calver") == 0
    assert readme.read_text(encoding="utf-8") == _pins(expected)


def test_calver_keyword_bump_moves_pins(repo: Path) -> None:
    import json

    readme = _write(repo, version="2020.01.02.3", pin="2020.01.02.3")
    assert _rrt("bump", "calver") == 0
    new = json.loads((repo / "package.json").read_text(encoding="utf-8"))["version"]
    assert new != "2020.01.02.3"
    assert readme.read_text(encoding="utf-8") == _pins(new)


def test_sync_bump_follows_the_configured_policy(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    readme = _write(repo, rrt='upstream = { package = "ruff" }')
    args = argparse.Namespace(bump=True)
    monkeypatch.setattr(sync_cmd, "fetch_versions", lambda pkg, provider: ["1.19.0-rc.1"])
    assert sync_cmd.cmd_sync(args) == 0
    assert readme.read_text(encoding="utf-8") == _pins("1.18.0")
    assert "2 pins kept: 1.19.0-rc.1" in capsys.readouterr().out

    monkeypatch.setattr(sync_cmd, "fetch_versions", lambda pkg, provider: ["1.19.0"])
    assert sync_cmd.cmd_sync(args) == 0
    assert readme.read_text(encoding="utf-8") == _pins("1.19.0")


@pytest.mark.parametrize(
    ("version", "pin", "message"),
    [
        ("1.19.0", "1.19.0", None),
        ("1.19.0", "1.19.0-rc.2-rc.1", "pin has '1.19.0-rc.2-rc.1', expected '1.19.0'"),
        ("1.19.0-rc.2", "1.18.0", None),
        (
            "1.19.0-rc.2",
            "1.19.0-rc.2-rc.1",
            "pin has '1.19.0-rc.2-rc.1', expected 'a final release before 1.19.0-rc.2'",
        ),
        ("1.19.0-rc.2", "1.20.0", "pin has '1.20.0'"),
    ],
)
def test_release_check_compares_the_full_pin_under_the_policy(
    repo: Path, capsys: pytest.CaptureFixture[str], version: str, pin: str, message: str | None
) -> None:
    _write(repo, version=version, pin=pin)
    assert _rrt("release", "check") == 0
    out = capsys.readouterr().out
    if message is None:
        assert "README.md match" in out
        assert "drift" not in out
    else:
        assert f"README.md drift: {message}" in out


def test_release_check_uses_the_per_target_policy(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(repo, version="1.19.0-rc.1", pin="1.18.0", pin_extra='policy = "all"')
    assert _rrt("release", "check") == 0
    assert "drift: pin has '1.18.0', expected '1.19.0-rc.1'" in capsys.readouterr().out


def test_repair_finds_no_drift_with_an_rc_canonical_and_final_pins(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(repo, version="1.19.0-rc.1", pin="1.18.0")
    head = _git(repo, "rev-parse", "HEAD")
    assert _rrt("release", "repair", "--yes") == 0
    assert "No drift detected." in capsys.readouterr().out
    assert _git(repo, "rev-parse", "HEAD") == head


def test_repair_heals_a_corrupted_pin_for_a_final(repo: Path) -> None:
    readme = _write(repo, version="1.19.0", pin="1.19.0-rc.2-rc.1")
    assert _rrt("release", "repair", "--yes") == 0
    assert readme.read_text(encoding="utf-8") == _pins("1.19.0")
    assert _committed(repo) == {"README.md"}


def test_repair_reports_but_cannot_move_a_stale_pin_during_an_rc(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Writing the rc into the pin would break ``final-only``; nothing is committed."""
    readme = _write(repo, version="1.19.0-rc.2", pin="1.19.0-rc.2-rc.1")
    head = _git(repo, "rev-parse", "HEAD")
    assert _rrt("release", "repair", "--yes") == 1
    out = capsys.readouterr().out
    assert "[pin_target] README.md" in out
    assert "1 stale pin target(s) left as they are" in out
    assert readme.read_text(encoding="utf-8") == _pins("1.19.0-rc.2-rc.1")
    assert _git(repo, "rev-parse", "HEAD") == head


def test_repair_fixes_the_rest_next_to_a_stale_pin_it_cannot_move(repo: Path) -> None:
    readme = _write(repo, version="1.19.0-rc.2", pin="1.19.0-rc.1")
    changelog = repo / "CHANGELOG.md"
    changelog.write_text(
        changelog.read_text(encoding="utf-8").replace(
            "## [Unreleased]\n", "## [Unreleased]\n\n### Added\n\n- stray\n"
        ),
        encoding="utf-8",
    )
    _git(repo, "commit", "-am", "chore: dirty unreleased")
    assert _rrt("release", "repair", "--yes") == 1
    assert "stray" not in changelog.read_text(encoding="utf-8")
    assert readme.read_text(encoding="utf-8") == _pins("1.19.0-rc.1")
    assert _committed(repo) == {"CHANGELOG.md"}


def test_repair_recreate_keeps_final_pins_during_an_rc(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    readme = _write(repo)
    assert _rrt("bump", "rc") == 0
    assert _rrt("release", "repair", "--from", "main", "--yes") == 0
    assert readme.read_text(encoding="utf-8") == _pins("1.18.0")
    assert "2 pins kept: 1.18.1-rc.1" in capsys.readouterr().out.split("(recreate)")[1]

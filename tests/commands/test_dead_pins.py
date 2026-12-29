"""A pin target that matches nothing in any of its files is its own diagnostic (#271 F31)."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from repo_fixtures import commit_as, init_git_repo

from repo_release_tools import cli
from repo_release_tools.config import PinTarget, load_or_autodetect_config
from repo_release_tools.version.targets import DeadPinTarget, split_dead_pins

PATTERN = r"(app@v)(\d+\.\d+\.\d+)()"


def _write_repo(
    root: Path,
    files: dict[str, str],
    *,
    paths: tuple[str, ...] = ("docs/*.md",),
    missing: str = "warn",
) -> None:
    """Commit a project at 1.0.0 with pinned *files* and one pin target per entry of *paths*."""
    init_git_repo(root, branch="main")
    for name, text in {
        **files,
        "package.json": '{"version": "1.0.0"}\n',
        "CHANGELOG.md": "# Changelog\n\n## [Unreleased]\n",
        ".rrt.toml": f'[tool.rrt]\npin_target_missing = "{missing}"\n'
        '[[tool.rrt.version_targets]]\npath = "package.json"\nkind = "package_json"\n'
        + "".join(
            f"[[tool.rrt.pin_targets]]\npath = \"{path}\"\npattern = '{PATTERN}'\n"
            for path in paths
        ),
    }.items():
        (root / name).parent.mkdir(exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    commit_as(root, "chore: start")


def _rrt(argv: list[str]) -> int:
    """Run the ``rrt`` command line and return its exit code."""
    with patch("sys.argv", ["rrt", *argv]), pytest.raises(SystemExit) as excinfo:
        cli.main()
    assert isinstance(excinfo.value.code, int)
    return excinfo.value.code


def _status(root: Path) -> str:
    """Return the paths that differ from the last commit."""
    return subprocess.run(
        ["git", "status", "--porcelain"], cwd=root, check=True, capture_output=True, text=True
    ).stdout


# ---------------------------------------------------------------------------
# split_dead_pins
# ---------------------------------------------------------------------------


def _pins(root: Path, files: dict[str, str | None], origin: str | None) -> list[PinTarget]:
    """Write *files* (None: leave it missing) and return a pin target for each."""
    pins = []
    for name, text in files.items():
        if text is not None:
            (root / name).write_text(text, encoding="utf-8")
        pins.append(PinTarget(root / name, PATTERN, origin=origin))
    return pins


@pytest.mark.parametrize(
    ("files", "dead_files"),
    [
        ({"a": "-", "b": "-"}, 2),
        ({"a": "-"}, 1),
        ({"a": "app@v1.0.0", "b": "-"}, None),
        ({"a": "-", "b": None}, None),
        ({"a": None}, None),
    ],
)
def test_a_target_is_dead_when_none_of_its_files_has_a_pin(
    tmp_path: Path, files: dict[str, str | None], dead_files: int | None
) -> None:
    """A missing file has its own diagnostic, so its target is not called dead."""
    pins = _pins(tmp_path, files, origin="*")
    live, dead = split_dead_pins(pins)
    if dead_files is None:
        assert (live, dead) == (pins, [])
    else:
        assert (live, dead) == ([], [DeadPinTarget("*", PATTERN, dead_files, None)])


def test_dead_pin_message_counts_files() -> None:
    """The wording is stable, so scripts can look for it."""
    assert (
        DeadPinTarget("docs/*.md", PATTERN, 11, None).message
        == "docs/*.md: pin target matched 0 pins across 11 files"
    )
    assert DeadPinTarget("a.md", PATTERN, 1, None).message.endswith("0 pins across 1 file")


def test_targets_are_judged_one_by_one(tmp_path: Path) -> None:
    """A dead target stays visible next to a live one that covers the same file."""
    [dead_pin] = _pins(tmp_path, {"a": "-"}, origin="a")
    live_pins = _pins(tmp_path, {"a": "-", "b": "app@v1.0.0"}, origin="*")
    live, dead = split_dead_pins([dead_pin, *live_pins, dead_pin])
    assert live == live_pins
    assert dead == [DeadPinTarget("a", PATTERN, 1, None)]


def test_a_pin_without_origin_is_its_own_target_and_a_bad_pattern_is_not_dead(
    tmp_path: Path,
) -> None:
    [first, second] = _pins(tmp_path, {"a": "-", "b": "app@v1.0.0"}, origin=None)
    bad = PinTarget(tmp_path / "a", "(")
    live, dead = split_dead_pins([first, second, bad])
    assert live == [second, bad]
    assert dead == [DeadPinTarget(str(tmp_path / "a"), PATTERN, 1, None)]


def test_origin_is_loaded_but_takes_no_part_in_equality(tmp_path: Path) -> None:
    _write_repo(tmp_path, {"docs/a.md": "-", "b.md": "-"}, paths=("docs/*.md", "b.md"))
    pins = load_or_autodetect_config(tmp_path).global_pin_targets
    assert [pin.origin for pin in pins] == ["docs/*.md", "b.md"]
    assert pins[1] == PinTarget((tmp_path / "b.md").resolve(), PATTERN)


# ---------------------------------------------------------------------------
# rrt release check
# ---------------------------------------------------------------------------


def test_release_check_reports_a_dead_target_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """One warning for the glob instead of one per file, and still exit 0."""
    _write_repo(tmp_path, {"docs/a.md": "-", "docs/b.md": "-"})
    monkeypatch.chdir(tmp_path)
    assert _rrt(["release", "check"]) == 0
    out = capsys.readouterr().out
    assert out.count("docs/*.md: pin target matched 0 pins across 2 files") == 1
    assert "no match" not in out


def test_release_check_keeps_the_per_file_message_for_a_live_glob(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_repo(tmp_path, {"docs/a.md": "-", "docs/b.md": "app@v1.0.0"})
    monkeypatch.chdir(tmp_path)
    assert _rrt(["release", "check"]) == 0
    out = capsys.readouterr().out
    assert "docs/a.md no match" in out
    assert "docs/b.md match" in out
    assert "matched 0 pins" not in out


# ---------------------------------------------------------------------------
# rrt bump
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("flags", [["--dry-run"], ["--no-commit", "--no-update"]])
@pytest.mark.parametrize("kind", ["patch", "rc"])
def test_bump_warns_once_about_a_dead_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    kind: str,
    flags: list[str],
) -> None:
    """Also on an rc bump, whose pin policy would not have moved the pins anyway."""
    _write_repo(tmp_path, {"docs/a.md": "-", "docs/b.md": "-"})
    monkeypatch.chdir(tmp_path)
    assert _rrt(["bump", kind, *flags]) == 0
    captured = capsys.readouterr()
    text = captured.out + captured.err
    assert text.count("docs/*.md: pin target matched 0 pins across 2 files") == 1
    assert "did not match" not in text


@pytest.mark.parametrize("flags", [["--dry-run"], []])
@pytest.mark.parametrize(
    ("files", "paths", "message"),
    [
        (
            {"docs/a.md": "-", "docs/b.md": "-"},
            ("docs/*.md",),
            r"docs/\*\.md: pin target matched 0 pins across 2 files",
        ),
        (
            {"docs/a.md": "-", "docs/b.md": "app@v1.0.0"},
            ("docs/*.md",),
            r"Pin pattern did not match in .*a\.md",
        ),
        ({"docs/a.md": "app@v1.0.0"}, ("docs/gone.md",), r"gone\.md.* does not exist"),
    ],
)
def test_bump_error_policy_decides_before_the_first_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    files: dict[str, str],
    paths: tuple[str, ...],
    message: str,
    flags: list[str],
) -> None:
    _write_repo(tmp_path, files, paths=paths, missing="error")
    monkeypatch.chdir(tmp_path)
    assert _rrt(["bump", "patch", *flags]) == 1
    captured = capsys.readouterr()
    assert re.search(message, captured.err)
    assert "Would update" not in captured.out
    assert _status(tmp_path) == ""


def test_bump_error_policy_only_warns_when_the_policy_keeps_the_pins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An rc bump would not write the pins, so nothing about them can fail it."""
    _write_repo(tmp_path, {"docs/a.md": "-"}, missing="error")
    monkeypatch.chdir(tmp_path)
    assert _rrt(["bump", "rc", "--dry-run"]) == 0
    assert "docs/*.md: pin target matched 0 pins across 1 file" in capsys.readouterr().out


def test_no_pin_sync_ignores_a_dead_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_repo(tmp_path, {"docs/a.md": "-"}, missing="error")
    monkeypatch.chdir(tmp_path)
    assert _rrt(["bump", "patch", "--dry-run", "--no-pin-sync"]) == 0
    assert "matched 0 pins" not in capsys.readouterr().out

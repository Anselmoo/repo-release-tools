"""Tests for the rename-aware name-status diff model in ``workflow/git.py``."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from repo_fixtures import init_git_repo

from repo_release_tools.workflow import git
from repo_release_tools.workflow.git import (
    DiffEntry,
    diff_name_status,
    existing_directories,
    parse_name_status_z,
)


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return result.stdout.strip()


@pytest.fixture(autouse=True)
def _isolated_git(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "commit.gpgsign")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "false")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    init_git_repo(root, branch="main")
    return root


def _write(root: Path, rel: str, text: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _commit_all(root: Path, message: str) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD")


def test_parse_all_status_letters() -> None:
    data = b"A\0new.txt\0M\0mod.txt\0D\0gone.txt\0T\0link\0R087\0old.md\0moved.md\0C100\0src.py\0dup.py\0"

    assert parse_name_status_z(data) == [
        DiffEntry("added", "new.txt"),
        DiffEntry("modified", "mod.txt"),
        DiffEntry("deleted", "gone.txt"),
        DiffEntry("type-changed", "link"),
        DiffEntry("renamed", "moved.md", from_path="old.md", score=87),
        DiffEntry("copied", "dup.py", from_path="src.py", score=100),
    ]


def test_parse_empty_input_is_empty() -> None:
    assert parse_name_status_z(b"") == []


def test_parse_rename_without_score_has_no_score() -> None:
    assert parse_name_status_z(b"R\0a\0b\0") == [DiffEntry("renamed", "b", from_path="a")]


def test_parse_unknown_letter_raises() -> None:
    with pytest.raises(RuntimeError, match="'X'"):
        parse_name_status_z(b"X\0weird.txt\0")


def test_parse_truncated_input_raises() -> None:
    with pytest.raises(RuntimeError, match="truncated"):
        parse_name_status_z(b"R090\0only-old.md\0")


def test_parse_malformed_score_raises() -> None:
    with pytest.raises(RuntimeError, match="malformed"):
        parse_name_status_z(b"Rxx\0a\0b\0")


@pytest.mark.parametrize("status", [b"R\xc2\xb2", b"C\xd9\xa3", b"A5", b"M5", b"D5", b"T5"])
def test_parse_rejects_non_ascii_digits_and_scores_on_non_copy_letters(status: bytes) -> None:
    """Only R and C carry a score, and only ASCII digits count as one."""
    paths = b"\0a\0b\0" if status[:1] in (b"R", b"C") else b"\0a\0"
    with pytest.raises(RuntimeError, match="malformed"):
        parse_name_status_z(status + paths)


def test_parse_copy_with_score() -> None:
    assert parse_name_status_z(b"C075\0a\0b\0") == [
        DiffEntry("copied", "b", from_path="a", score=75)
    ]


def test_parse_name_status_z_odd_names() -> None:
    data = b"A\0a b.txt\0A\0new\nline.md\0A\0pipe|tick`.md\0A\0caf\xe9.txt\0"

    entries = parse_name_status_z(data)

    assert [entry.path for entry in entries[:3]] == ["a b.txt", "new\nline.md", "pipe|tick`.md"]
    assert entries[3].path == os.fsdecode(b"caf\xe9.txt")
    assert os.fsencode(entries[3].path) == b"caf\xe9.txt"


def test_rename_with_edit_parses_as_one_rename(repo: Path) -> None:
    _git(repo, "config", "diff.renames", "false")
    body = "".join(f"line {i} of the document\n" for i in range(30))
    _write(repo, "docs/a.md", body)
    base = _commit_all(repo, "base")
    (repo / "notes").mkdir()
    _git(repo, "mv", "docs/a.md", "notes/a.md")
    edited = body.splitlines(keepends=True)
    edited[:9] = [f"changed {i}\n" for i in range(9)]
    _write(repo, "notes/a.md", "".join(edited))
    _commit_all(repo, "move and edit")

    entries = diff_name_status(repo, base)

    assert len(entries) == 1
    assert entries[0].change == "renamed"
    assert entries[0].path == "notes/a.md"
    assert entries[0].from_path == "docs/a.md"
    assert entries[0].score is not None
    assert entries[0].score < 100


def test_unrelated_delete_and_add_stay_separate(repo: Path) -> None:
    _write(repo, "old.txt", "".join(f"alpha {i}\n" for i in range(20)))
    base = _commit_all(repo, "base")
    (repo / "old.txt").unlink()
    _write(repo, "fresh.txt", "".join(f"omega {i * 7}\n" for i in range(20)))
    _commit_all(repo, "swap")

    entries = diff_name_status(repo, base)

    assert sorted((entry.change, entry.path) for entry in entries) == [
        ("added", "fresh.txt"),
        ("deleted", "old.txt"),
    ]
    assert all(entry.from_path is None and entry.score is None for entry in entries)


def test_index_mode_includes_staged_arrival(repo: Path) -> None:
    _write(repo, "a.txt", "one\n")
    base = _commit_all(repo, "base")
    _write(repo, "staged.txt", "new\n")
    _git(repo, "add", "staged.txt")

    assert diff_name_status(repo, base) == []
    assert diff_name_status(repo, base, index=True) == [DiffEntry("added", "staged.txt")]


def test_empty_diff_returns_empty_list(repo: Path) -> None:
    _write(repo, "a.txt", "one\n")
    base = _commit_all(repo, "base")

    assert diff_name_status(repo, base) == []


def test_diff_rejects_option_like_base(repo: Path) -> None:
    with pytest.raises(ValueError, match="must not start with '-'"):
        diff_name_status(repo, "--output=x")


def test_diff_failure_raises_runtime_error(repo: Path) -> None:
    _write(repo, "a.txt", "one\n")
    _commit_all(repo, "base")

    with pytest.raises(RuntimeError, match="git diff failed"):
        diff_name_status(repo, "deadbeef" * 5)


def test_diff_git_unavailable_raises_runtime_error(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _missing(*args: object, **kwargs: object) -> object:
        raise FileNotFoundError("git")

    monkeypatch.setattr(git.subprocess, "run", _missing)

    with pytest.raises(RuntimeError, match="could not run"):
        diff_name_status(repo, "HEAD")
    with pytest.raises(RuntimeError, match="could not run"):
        existing_directories(repo, "HEAD", ["src"])


def test_existing_directories_at_rev(repo: Path) -> None:
    _write(repo, "src/old/mod.py", "x = 1\n")
    _write(repo, "weird [x]/a b/file.txt", "x\n")
    base = _commit_all(repo, "base")
    _write(repo, "src/new/mod.py", "x = 2\n")
    _commit_all(repo, "later")

    found = existing_directories(repo, base, ["src/old/", "src/new", "weird [x]/a b", "weird *"])

    assert found == {"src/old/", "weird [x]/a b"}
    assert existing_directories(repo, "HEAD", ["src/new"]) == {"src/new"}


def test_existing_directories_reports_parent_and_child_together(repo: Path) -> None:
    _write(repo, "src/a/b.py", "x = 1\n")
    _write(repo, "src/other.py", "x = 1\n")
    _commit_all(repo, "base")

    found = existing_directories(repo, "HEAD", ["src", "src/a", "src/a/missing", "src/b"])

    assert found == {"src", "src/a"}


def test_existing_directories_ignores_files(repo: Path) -> None:
    _write(repo, "docs/readme.md", "x\n")
    _commit_all(repo, "base")

    assert existing_directories(repo, "HEAD", ["docs/readme.md"]) == set()


def test_existing_directories_empty_input_runs_no_git(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _forbidden(*args: object, **kwargs: object) -> object:
        raise AssertionError("git must not run")

    monkeypatch.setattr(git.subprocess, "run", _forbidden)

    assert existing_directories(repo, "HEAD", []) == set()


def test_existing_directories_rejects_option_like_rev(repo: Path) -> None:
    with pytest.raises(ValueError, match="must not start with '-'"):
        existing_directories(repo, "--output=x", ["src"])


def test_existing_directories_unknown_rev_raises(repo: Path) -> None:
    _write(repo, "a.txt", "one\n")
    _commit_all(repo, "base")

    with pytest.raises(RuntimeError, match="git ls-tree failed"):
        existing_directories(repo, "deadbeef" * 5, ["src"])

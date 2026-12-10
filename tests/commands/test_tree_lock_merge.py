"""Real-git merges of concurrently changed tree locks.

Each test builds a throwaway repository, snapshots the tree with
``rrt tree --snapshot`` on two diverging branches and merges them with the
real ``git`` binary. Lock lines are ordered by ``tree_lock_sort_key`` (a
hash), so which paths share an insertion point is a property of the
hashes. The tests therefore compute their sample paths from the sort key
and assert that choice, so a future ordering change fails loudly instead of
silently testing nothing.
"""

from __future__ import annotations

import argparse
import shlex
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest
from repo_fixtures import init_git_repo

from repo_release_tools.commands import tree
from repo_release_tools.state import tree_lock_path, tree_lock_sort_key

_SRC = Path(__file__).resolve().parents[2] / "src"
_LOCK_REL = ".rrt/tree.lock.toml"
_DRIVER = "rrt-tree-lock"


@pytest.fixture(autouse=True)
def _isolated_git(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hide the user's git config and make the merge driver importable."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("PYTHONPATH", str(_SRC))


def _git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=root, check=check, capture_output=True, text=True)


def _tree_args(**overrides: object) -> argparse.Namespace:
    values: dict[str, object] = {
        "format": "classic",
        "max_depth": None,
        "dirs_only": False,
        "show_hidden": False,
        "root": ".",
        "inject": None,
        "anchor": None,
        "dry_run": False,
        "snapshot": False,
        "check": False,
        "strict": False,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def _snapshot() -> None:
    assert tree.cmd_tree(_tree_args(snapshot=True)) == 0


def _check_strict() -> int:
    return tree.cmd_tree(_tree_args(check=True, strict=True))


def _write(root: Path, rel: str, text: str = "x\n") -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _commit(root: Path, message: str) -> None:
    _git(root, "add", "-A")
    _git(root, "-c", "commit.gpgsign=false", "commit", "-q", "-m", message)


def _gap(lock_paths: Sequence[str], path: str) -> int:
    """Return the insertion point of *path* among *lock_paths* in lock order."""
    return sum(tree_lock_sort_key(item) < tree_lock_sort_key(path) for item in lock_paths)


def _pick_pair(
    lock_paths: Sequence[str],
    lefts: Sequence[str],
    rights: Sequence[str],
    *,
    same_gap: bool,
) -> tuple[str, str]:
    """Return the first ``(left, right)`` whose insertion points match *same_gap*."""
    for left in lefts:
        for right in rights:
            if left != right and (_gap(lock_paths, left) == _gap(lock_paths, right)) is same_gap:
                return left, right
    raise AssertionError("no candidate pair with the requested lock positions")


def _names(template: str) -> list[str]:
    return [template.format(n=n) for n in range(1, 201)]


def _base_repo(root: Path, files: Sequence[str], *, driver: bool = False) -> None:
    """Create a repo on ``main`` holding *files* and a committed tree snapshot.

    With *driver*, ``.gitattributes`` binds the tree lock to a merge driver
    running the ``lock-merge`` hook through the current interpreter.
    """
    init_git_repo(root, branch="main")
    for rel in files:
        _write(root, rel)
    if driver:
        _write(root, ".gitattributes", f"{_LOCK_REL} merge={_DRIVER}\n")
        command = f"{shlex.quote(sys.executable)} -m repo_release_tools.workflow.hooks lock-merge"
        _git(root, "config", f"merge.{_DRIVER}.driver", f"{command} %O %A %B %P")
    _git(root, "add", "-A")
    _snapshot()
    _commit(root, "base")


def _branch_adding(root: Path, branch: str, rel: str, *, start: str) -> None:
    """Branch off *start*, add *rel*, re-snapshot and commit."""
    _git(root, "checkout", "-q", "-b", branch, start)
    _write(root, rel)
    _git(root, "add", "-A")
    _snapshot()
    _commit(root, f"add {rel}")


def _branch_removing(root: Path, branch: str, rel: str, *, start: str) -> None:
    """Branch off *start*, delete *rel*, re-snapshot and commit."""
    _git(root, "checkout", "-q", "-b", branch, start)
    _git(root, "rm", "-q", rel)
    _snapshot()
    _git(root, "add", "-A")
    _commit(root, f"remove {rel}")


def _merge(root: Path, other: str) -> subprocess.CompletedProcess[str]:
    return _git(root, "-c", "commit.gpgsign=false", "merge", "--no-edit", other, check=False)


def _lock_lines(root: Path) -> list[str]:
    return (root / _LOCK_REL).read_text(encoding="utf-8").splitlines()


def test_parallel_branches_adding_files_in_different_dirs_merge_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = ["a/x.py", "b/y.py"]
    left, right = _pick_pair(base, _names("a/new{n}.py"), _names("b/new{n}.py"), same_gap=False)
    assert _gap(base, left) != _gap(base, right)
    monkeypatch.chdir(tmp_path)
    _base_repo(tmp_path, ["a/x.py", "b/y.py"])

    _branch_adding(tmp_path, "one", left, start="main")
    _branch_adding(tmp_path, "two", right, start="main")
    _git(tmp_path, "checkout", "-q", "one")
    result = _merge(tmp_path, "two")

    assert result.returncode == 0, result.stdout + result.stderr
    assert not any(line.startswith(("<<<<<<<", ">>>>>>>")) for line in _lock_lines(tmp_path))
    assert (tmp_path / left).exists()
    assert (tmp_path / right).exists()
    assert _check_strict() == 0


def test_noop_resnapshot_branch_merges_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _base_repo(tmp_path, ["a/x.py", "b/y.py"])
    lock_before = (tmp_path / _LOCK_REL).read_bytes()

    _git(tmp_path, "checkout", "-q", "-b", "one", "main")
    _write(tmp_path, "a/x.py", "x = 2\n")
    _git(tmp_path, "add", "-A")
    _snapshot()
    assert (tmp_path / _LOCK_REL).read_bytes() == lock_before
    _commit(tmp_path, "edit content only")
    assert _git(tmp_path, "diff", "--name-only", "main", "one").stdout.split() == ["a/x.py"]

    _branch_adding(tmp_path, "two", "b/added.py", start="main")
    _git(tmp_path, "checkout", "-q", "one")
    result = _merge(tmp_path, "two")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "b/added.py" in (tmp_path / _LOCK_REL).read_text(encoding="utf-8")
    assert _check_strict() == 0


def test_neighbouring_new_files_merge_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = ["notes/0001.md"]
    candidates = _names("notes/{n:04d}.md")[1:]
    left, right = _pick_pair(base, candidates, candidates, same_gap=False)
    assert _gap(base, left) != _gap(base, right)
    monkeypatch.chdir(tmp_path)
    _base_repo(tmp_path, ["notes/0001.md"])

    _branch_adding(tmp_path, "one", left, start="main")
    _branch_adding(tmp_path, "two", right, start="main")
    _git(tmp_path, "checkout", "-q", "one")
    result = _merge(tmp_path, "two")

    assert result.returncode == 0, result.stdout + result.stderr
    assert _check_strict() == 0


def _diverge_at_same_spot(root: Path, *, driver: bool) -> subprocess.CompletedProcess[str]:
    """Merge two branches whose new lock lines share one insertion point."""
    base = ["notes/0001.md"]
    candidates = _names("notes/{n:04d}.md")[1:]
    left, right = _pick_pair(base, candidates, candidates, same_gap=True)
    assert _gap(base, left) == _gap(base, right)
    _base_repo(root, ["notes/0001.md"], driver=driver)
    _branch_adding(root, "one", left, start="main")
    _branch_adding(root, "two", right, start="main")
    _git(root, "checkout", "-q", "one")
    return _merge(root, "two")


def test_same_spot_insertions_conflict_without_the_driver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    result = _diverge_at_same_spot(tmp_path, driver=False)
    assert result.returncode != 0
    assert any(line.startswith("<<<<<<<") for line in _lock_lines(tmp_path))
    assert tree_lock_path(tmp_path).exists()


def test_merge_driver_resolves_same_spot_insertions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    result = _diverge_at_same_spot(tmp_path, driver=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not any(line.startswith(("<<<<<<<", ">>>>>>>")) for line in _lock_lines(tmp_path))
    assert _check_strict() == 0


def test_branches_deleting_different_children_leave_no_stale_directory_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _base_repo(tmp_path, ["d/x", "d/y", "keep.py"], driver=True)
    _branch_removing(tmp_path, "one", "d/x", start="main")
    _branch_removing(tmp_path, "two", "d/y", start="main")
    _git(tmp_path, "checkout", "-q", "one")

    result = _merge(tmp_path, "two")

    assert result.returncode == 0, result.stdout + result.stderr
    assert not (tmp_path / "d").exists()
    assert not any(line.startswith(("<<<<<<<", ">>>>>>>")) for line in _lock_lines(tmp_path))
    assert _check_strict() == 0


def test_branch_removing_a_directory_merges_with_a_branch_adding_a_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _base_repo(tmp_path, ["d/x", "keep.py"], driver=True)
    _branch_removing(tmp_path, "one", "d/x", start="main")
    _branch_adding(tmp_path, "two", "d/y", start="main")
    _git(tmp_path, "checkout", "-q", "one")

    result = _merge(tmp_path, "two")

    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "d" / "y").exists()
    assert not (tmp_path / "d" / "x").exists()
    assert not any(line.startswith(("<<<<<<<", ">>>>>>>")) for line in _lock_lines(tmp_path))
    assert _check_strict() == 0

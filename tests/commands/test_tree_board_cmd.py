"""Tests for `rrt tree board`: the shared core, the exit codes and every output mode."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from repo_fixtures import init_git_repo

from repo_release_tools import cli
from repo_release_tools.commands import tree_board
from repo_release_tools.commands._tree_board import (
    BaseResolution,
    Board,
    BoardRow,
    RowReason,
)
from repo_release_tools.commands.tree_board import (
    board_exit_code,
    cmd_tree_board,
    declare,
    run_board,
)
from repo_release_tools.state import gates_path, tree_lock_sort_key, write_gates

_CONFIG = (
    '[project]\nname = "example"\nversion = "0.1.0"\n\n[tool.rrt]\n\n'
    '[[tool.rrt.version_targets]]\npath = "pyproject.toml"\nkind = "pep621"\n\n'
    '[tool.rrt.tree]\ngates = ["tests/**", "docs/**"]\n\n'
    '[tool.rrt.architecture]\nroot = "src/acme"\ntop_level_files = ["__init__.py"]\n\n'
    '[[tool.rrt.architecture.units]]\nname = "core"\n'
)
_UNTRACKED_ONE = "1 untracked file: declare, ignore or delete"
_BASE_ENV = (
    "CI_MERGE_REQUEST_TARGET_BRANCH_SHA",
    "CI_MERGE_REQUEST_DIFF_BASE_SHA",
    "GITHUB_BASE_SHA",
    "GITHUB_EVENT_PATH",
)


@pytest.fixture(autouse=True)
def _isolated_git(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Hide the user's git config and any CI base variable of the host."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "commit.gpgsign")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "false")
    for name in _BASE_ENV:
        monkeypatch.delenv(name, raising=False)


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def _write(root: Path, rel: str, text: str = "x\n") -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _commit_all(root: Path, message: str) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD")


def _make_repo(root: Path, config: str | None = _CONFIG) -> str:
    """Create a repository with one commit on ``main`` and return that commit's sha."""
    root.mkdir(parents=True, exist_ok=True)
    init_git_repo(root, branch="main")
    if config is not None:
        _write(root, "pyproject.toml", config)
    _write(root, "src/acme/__init__.py", "")
    _write(root, "src/acme/core/__init__.py", "")
    return _commit_all(root, "init")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path.resolve() / "repo"
    _make_repo(root)
    monkeypatch.chdir(root)
    return root


@pytest.fixture
def base(repo: Path) -> str:
    """Return the sha of the first commit and move to a feature branch."""
    sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "-q", "-c", "feat/sample")
    return sha


def _parse(*argv: str) -> argparse.Namespace:
    return cli.build_parser().parse_args(["tree", "board", *argv])


def _run(*argv: str) -> int:
    return cmd_tree_board(_parse(*argv))


def _json(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert isinstance(payload, dict)
    return payload


def _rows(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    return list(payload["rows"])


# ---------------------------------------------------------------------------
# Acceptance: merges, strictness, fixes
# ---------------------------------------------------------------------------


def _gap(keys: Sequence[str], path: str) -> int:
    return sum(tree_lock_sort_key(item) < tree_lock_sort_key(path) for item in keys)


def _pick_pair(keys: Sequence[str]) -> tuple[str, str]:
    """Return two names that insert at different places of the hash-ordered exceptions file."""
    names = [f"note{n}.md" for n in range(1, 100)]
    for left in names:
        for right in names:
            if _gap(keys, left) != _gap(keys, right):
                return left, right
    raise AssertionError("no candidate pair with different insertion points")


def _own_paths(capsys: pytest.CaptureFixture[str], fork: str) -> set[str]:
    assert _run("--base", fork, "--strict", "--json") == 0
    rows = _rows(_json(capsys))
    return {row["path"] for row in rows if row["group"] != "regenerated"}


def test_two_branches_each_board_lists_only_its_own_arrivals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path.resolve() / "repo"
    _make_repo(root)
    monkeypatch.chdir(root)
    existing = {f"base{n}.md": "Base" for n in range(6)}
    write_gates(gates_path(root), existing)
    for name in existing:
        _write(root, name)
    fork = _commit_all(root, "base")
    left, right = _pick_pair(list(existing))
    _git(root, "switch", "-q", "-c", "feat/one")
    _write(root, "tests/test_one.py")
    _write(root, left)
    assert declare(root, left, "Left", arch=None, dry_run=False)
    one = _commit_all(root, "one")
    _git(root, "switch", "-q", "main")
    _git(root, "switch", "-q", "-c", "feat/two")
    _write(root, "tests/test_two.py")
    _write(root, right)
    assert declare(root, right, "Right", arch=None, dry_run=False)
    _commit_all(root, "two")

    assert _own_paths(capsys, fork) == {"tests/test_two.py", right}
    _git(root, "switch", "-q", "feat/one")
    assert _own_paths(capsys, fork) == {"tests/test_one.py", left}
    _git(root, "switch", "-q", "feat/two")
    _git(root, "merge", "-q", "--no-edit", one)
    assert _own_paths(capsys, fork) == {"tests/test_one.py", left, "tests/test_two.py", right}


def test_strict_undeclared_root_file_fails_in_text_and_json(
    repo: Path, base: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(repo, "NOTES.md")
    _commit_all(repo, "notes")

    assert _run("--base", base, "--strict") == 1
    text = capsys.readouterr().out
    assert 'rrt tree declare NOTES.md "<purpose>"' in text
    assert "git rm -- NOTES.md" in text

    assert _run("--base", base, "--strict", "--json") == 1
    payload = _json(capsys)
    (row,) = _rows(payload)
    assert payload["status"] == "undeclared"
    assert payload["exit_code"] == 1
    assert row["fix"] == {
        "command": 'rrt tree declare NOTES.md "<purpose>"',
        "touches": [".rrt/gates.toml"],
    }
    assert row["alt_fix"] == {"command": "git rm -- NOTES.md", "touches": ["NOTES.md"]}


def test_new_folder_with_several_files_gets_one_folder_declaration(
    repo: Path, base: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(repo, "scripts/run.sh")
    _write(repo, "scripts/ci/lint.sh")
    _commit_all(repo, "scripts")

    assert _run("--base", base, "--strict", "--json") == 1
    rows = _rows(_json(capsys))

    assert {row["path"] for row in rows} == {"scripts/run.sh", "scripts/ci/lint.sh"}
    for row in rows:
        assert row["fix"] == {
            "command": 'rrt tree declare scripts/ "<purpose>"',
            "touches": [".rrt/gates.toml"],
        }
        assert row["alt_fix"]["command"] == f"git rm -- {row['path']}"
    assert _run("--base", base, "--strict") == 1
    text = capsys.readouterr().out
    assert text.count('rrt tree declare scripts/ "<purpose>"') == 1


def test_new_file_in_an_existing_ungated_folder_is_declared_as_a_file(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(repo, "tools/old.sh")
    base_sha = _commit_all(repo, "tools")
    _git(repo, "switch", "-q", "-c", "feat/tools")
    _write(repo, "tools/new.sh")
    _commit_all(repo, "more tools")

    assert _run("--base", base_sha, "--json") == 0
    (row,) = _rows(_json(capsys))

    assert row["path"] == "tools/new.sh"
    assert row["fix"]["command"] == 'rrt tree declare tools/new.sh "<purpose>"'


def test_new_subfolder_of_an_existing_ungated_folder_declares_only_the_subfolder(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(repo, "scripts/old.sh")
    base_sha = _commit_all(repo, "scripts")
    _git(repo, "switch", "-q", "-c", "feat/tools")
    _write(repo, "scripts/tools/run.sh")
    _commit_all(repo, "more scripts")

    assert _run("--base", base_sha, "--json") == 0
    (row,) = _rows(_json(capsys))

    assert row["path"] == "scripts/tools/run.sh"
    assert row["fix"]["command"] == 'rrt tree declare scripts/tools/ "<purpose>"'


def test_advisory_default_exits_zero_with_same_rows(
    repo: Path, base: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(repo, "NOTES.md")
    _commit_all(repo, "notes")

    assert _run("--base", base, "--strict", "--json") == 1
    strict_rows = _rows(_json(capsys))
    assert _run("--base", base, "--json") == 0
    advisory = _json(capsys)

    assert _rows(advisory) == strict_rows
    assert advisory["status"] == "undeclared"
    assert advisory["strict"] is False
    assert advisory["exit_code"] == 0


def test_config_board_strict_and_no_strict_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path.resolve() / "repo"
    fork = _make_repo(
        root, _CONFIG.replace('gates = ["tests/**", "docs/**"]', "board_strict = true")
    )
    monkeypatch.chdir(root)
    _git(root, "switch", "-q", "-c", "feat/sample")
    _write(root, "NOTES.md")
    _commit_all(root, "notes")

    assert _run("--base", fork, "--json") == 1
    assert _json(capsys)["strict"] is True
    assert _run("--base", fork, "--no-strict", "--json") == 0
    assert _json(capsys)["strict"] is False


def test_module_outside_arch_layers_fails_strict(
    repo: Path, base: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(repo, "src/acme/stray/mod.py")
    _commit_all(repo, "stray")

    assert _run("--base", base, "--strict", "--json") == 1
    payload = _json(capsys)

    assert payload["status"] == "forbidden-gate"
    assert [row["reason"] for row in _rows(payload) if not row["allowed"]] == ["arch-undeclared"]


def test_rename_shows_one_gate_change_row(
    repo: Path, base: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(repo, "tests/test_a.py", "".join(f"line {n}\n" for n in range(40)))
    first = _commit_all(repo, "add")
    (repo / "docs").mkdir()
    _git(repo, "mv", "tests/test_a.py", "docs/test_a.py")
    _write(repo, "docs/test_a.py", "".join(f"line {n}\n" for n in range(36)) + "changed\n" * 4)
    _commit_all(repo, "move")

    assert _run("--base", first, "--json") == 0
    (row,) = _rows(_json(capsys))

    assert (row["group"], row["change"]) == ("gate-change", "renamed")
    assert (row["from"], row["path"]) == ("tests/test_a.py", "docs/test_a.py")


def test_gitlab_env_base_used(
    repo: Path, base: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(repo, "tests/test_a.py")
    _commit_all(repo, "a")
    monkeypatch.setenv("CI_MERGE_REQUEST_DIFF_BASE_SHA", base)

    assert _run("--json") == 0
    payload = _json(capsys)

    assert payload["base"]["source"] == "gitlab-mr"
    assert payload["base"]["sha"] == base
    assert [row["path"] for row in _rows(payload)] == ["tests/test_a.py"]


# ---------------------------------------------------------------------------
# Untracked files
# ---------------------------------------------------------------------------


def test_untracked_files_only_warn(
    repo: Path, base: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(repo, "scratch.md")
    _write(repo, "more/one.md")
    _write(repo, "more/two.md")

    assert _run("--base", base, "--strict") == 0
    text = capsys.readouterr().out
    assert "3 untracked files: declare, ignore or delete" in text
    assert text.count("untracked") == 1

    assert _run("--base", base, "--strict", "--json") == 0
    payload = _json(capsys)
    assert payload["untracked"] == ["more/one.md", "more/two.md", "scratch.md"]
    assert payload["rows"] == []
    assert payload["status"] == "ok"


def test_one_untracked_file_uses_the_singular(
    repo: Path, base: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(repo, "scratch.md")

    assert _run("--base", base) == 0

    assert _UNTRACKED_ONE in capsys.readouterr().out


def test_untracked_warning_goes_to_stderr_in_machine_modes(
    repo: Path, base: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(repo, "scratch.md")

    assert _run("--base", base, "--json") == 0
    captured = capsys.readouterr()
    assert _UNTRACKED_ONE in captured.err
    assert "untracked file" not in captured.out.replace('"untracked"', "")

    assert _run("--base", base, "--markdown") == 0
    captured = capsys.readouterr()
    assert _UNTRACKED_ONE in captured.err
    assert "scratch.md" in captured.out


# ---------------------------------------------------------------------------
# Unreachable base
# ---------------------------------------------------------------------------


def test_base_unreachable_exits_one_even_when_advisory(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = "0" * 40

    assert _run("--base", missing) == 1
    captured = capsys.readouterr()
    assert "not reachable" in captured.err
    assert "fetch-depth: 0" in captured.err
    assert captured.out == ""

    assert _run("--base", missing, "--json") == 1
    payload = _json(capsys)
    assert payload["status"] == "base-unreachable"
    assert payload["exit_code"] == 1
    assert payload["rows"] == []


def test_allow_unreachable_base_exits_zero_with_warning(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = "0" * 40

    assert _run("--base", missing, "--allow-unreachable-base", "--json") == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["status"] == "base-unreachable"
    assert payload["exit_code"] == 0
    assert "--allow-unreachable-base" in captured.err

    assert _run("--base", missing, "--allow-unreachable-base") == 0
    captured = capsys.readouterr()
    assert "--allow-unreachable-base" in captured.out
    assert captured.err == ""


def test_no_default_branch_and_no_flag_is_unreachable(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run("--json") == 1
    payload = _json(capsys)

    assert payload["status"] == "base-unreachable"
    assert "no base found" in payload["problems"][0]


# ---------------------------------------------------------------------------
# Output modes
# ---------------------------------------------------------------------------


def test_json_stdout_is_one_object_on_every_path(
    tmp_path: Path, repo: Path, base: str, capsys: pytest.CaptureFixture[str]
) -> None:
    keys = None
    _write(repo, "tests/test_a.py")
    _commit_all(repo, "a")
    cases: list[tuple[list[str], int, str]] = [
        (["--base", base], 0, "ok"),
        (["--base", "0" * 40], 1, "base-unreachable"),
    ]
    for argv, code, status in cases:
        assert _run(*argv, "--json") == code
        captured = capsys.readouterr()
        payload = json.loads(captured.out)
        assert payload["status"] == status
        assert payload["exit_code"] == code
        keys = keys or set(payload)
        assert set(payload) == keys

    _write(repo, "NOTES.md")
    _commit_all(repo, "notes")
    assert _run("--base", base, "--strict", "--json") == 1
    payload = _json(capsys)
    assert (payload["status"], payload["exit_code"]) == ("undeclared", 1)
    assert set(payload) == keys

    _write(repo, "pyproject.toml", "[tool.rrt\n")
    assert _run("--base", base, "--json") == 1
    payload = _json(capsys)
    assert (payload["status"], payload["exit_code"], payload["ok"]) == ("error", 1, False)
    assert "Failed to load rrt configuration" in payload["problems"][0]
    assert set(payload) == keys

    outside = tmp_path / "outside"
    outside.mkdir()
    os.chdir(outside)
    assert _run("--json") == 1
    payload = _json(capsys)
    assert (payload["status"], payload["exit_code"]) == ("error", 1)
    assert payload["problems"] == ["not inside a git repository"]
    assert set(payload) == keys


def test_markdown_stdout_is_only_markdown(
    repo: Path, base: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(repo, "NOTES.md")
    _commit_all(repo, "notes")
    _write(repo, "scratch.md")

    assert _run("--base", base, "--markdown", "--strict") == 1
    captured = capsys.readouterr()

    assert captured.out.startswith("rrt board: 1 arrivals, 0 departures, 1 undeclared at ")
    assert "<details>" in captured.out
    assert "\x1b" not in captured.out
    assert "untracked file" in captured.err


def test_markdown_full_drops_the_details_block(
    repo: Path, base: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(repo, "tests/test_a.py")
    _commit_all(repo, "a")

    assert _run("--base", base, "--markdown", "--full") == 0

    out = capsys.readouterr().out
    assert "<details>" not in out
    assert "tests/test_a.py" in out


def test_markdown_error_still_prints_one_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)

    assert _run("--markdown") == 1

    captured = capsys.readouterr()
    assert captured.out.startswith("rrt board: 0 arrivals, 0 departures, 0 undeclared at unknown")
    assert "Status: `error` · not inside a git repository" in captured.out
    assert "base unreachable" not in captured.out
    assert "not inside a git repository" in captured.err


def test_json_and_markdown_are_mutually_exclusive(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        _parse("--json", "--markdown")

    assert caught.value.code == 2
    assert "not allowed with argument" in capsys.readouterr().err


def test_text_output_has_no_error_on_stdout_for_a_missing_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)

    assert _run() == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "not inside a git repository" in captured.err


# ---------------------------------------------------------------------------
# Staged, subdirectory, no config
# ---------------------------------------------------------------------------


def test_staged_includes_index_arrivals(
    repo: Path, base: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(repo, "tests/test_a.py")
    _git(repo, "add", "tests/test_a.py")

    assert _run("--base", base, "--json") == 0
    assert _rows(_json(capsys)) == []

    assert _run("--base", base, "--staged", "--json") == 0
    assert [row["path"] for row in _rows(_json(capsys))] == ["tests/test_a.py"]


def test_staged_with_an_unmerged_index_reports_an_error(
    repo: Path, base: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(repo, "shared.txt", "base\n")
    fork = _commit_all(repo, "shared")
    _git(repo, "switch", "-q", "-c", "feat/left")
    _write(repo, "shared.txt", "left\n")
    left = _commit_all(repo, "left")
    _git(repo, "switch", "-q", "-c", "feat/right", fork)
    _write(repo, "shared.txt", "right\n")
    _commit_all(repo, "right")
    merge = subprocess.run(["git", "merge", "--no-edit", left], cwd=repo, capture_output=True)
    assert merge.returncode != 0

    assert _run("--base", base, "--staged", "--json") == 1
    captured = capsys.readouterr()
    payload = json.loads(captured.out)

    assert payload["status"] == "error"
    assert payload["exit_code"] == 1
    assert "unmerged" in payload["problems"][0]
    assert "Traceback" not in captured.err


def test_run_from_subdirectory(repo: Path, base: str, capsys: pytest.CaptureFixture[str]) -> None:
    _write(repo, "tests/test_a.py")
    _commit_all(repo, "a")
    os.chdir(repo / "src" / "acme")

    assert _run("--base", base, "--json") == 0

    assert [row["path"] for row in _rows(_json(capsys))] == ["tests/test_a.py"]


def test_board_in_repo_without_rrt_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path.resolve() / "bare"
    fork = _make_repo(root, config=None)
    monkeypatch.chdir(root)
    _write(root, "lib/util.py")
    _write(root, "NOTES.md")
    _commit_all(root, "more")

    assert _run("--base", fork, "--strict", "--json") == 1
    payload = _json(capsys)

    assert payload["status"] == "undeclared"
    assert {(row["path"], row["gate"], row["reason"]) for row in _rows(payload)} == {
        ("lib/util.py", "(unconfigured)", "unconfigured"),
        ("NOTES.md", "(repo root)", "undeclared-root-file"),
    }
    assert payload["hint"].startswith("No gates configured; only root files are checked.")
    assert payload["problems"] == ["NOTES.md: undeclared-root-file"]
    assert payload["ok"] is False


def test_new_source_directory_without_a_purpose_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path.resolve() / "mapped"
    config = _CONFIG + '[tool.rrt.docs.map]\nroot = "src"\n'
    fork = _make_repo(root, config)
    monkeypatch.chdir(root)
    _write(root, "src/acme/core/new.py")
    _write(root, "src/acme/extra/__init__.py")
    _commit_all(root, "extra")

    assert _run("--base", fork, "--json") == 0
    payload = _json(capsys)

    reasons = {row["path"]: row["reason"] for row in _rows(payload)}
    assert reasons["src/acme/extra/"] == "purpose-missing"


def test_the_declare_fix_of_a_purpose_missing_row_clears_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path.resolve() / "mapped"
    config = _CONFIG + '[tool.rrt.docs.map]\nroot = "src"\n'
    fork = _make_repo(root, config)
    monkeypatch.chdir(root)
    _write(root, "src/other/pkg/mod.py")
    _commit_all(root, "other")
    assert _run("--base", fork, "--json") == 0
    (row,) = [r for r in _rows(_json(capsys)) if r["reason"] == "purpose-missing"]
    assert row["fix"] == {
        "command": 'rrt tree declare src/other/pkg/ "<purpose>"',
        "touches": [".rrt/gates.toml"],
    }

    assert declare(root, "src/other/pkg/", "Other package", arch=None, dry_run=False)
    assert _run("--base", fork, "--json") == 0

    assert [r for r in _rows(_json(capsys)) if r["reason"] == "purpose-missing"] == []


def test_docs_map_alone_still_reports_a_missing_purpose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path.resolve() / "mapped"
    config = (
        '[project]\nname = "example"\nversion = "0.1.0"\n\n[tool.rrt]\n\n'
        '[[tool.rrt.version_targets]]\npath = "pyproject.toml"\nkind = "pep621"\n\n'
        '[tool.rrt.docs.map]\nroot = "src"\n'
    )
    fork = _make_repo(root, config)
    monkeypatch.chdir(root)
    _write(root, "src/acme/extra/__init__.py")
    _commit_all(root, "extra")

    assert _run("--base", fork, "--json") == 0
    payload = _json(capsys)

    reasons = {row["path"]: row["reason"] for row in _rows(payload)}
    assert reasons["src/acme/extra/"] == "purpose-missing"
    assert payload["hint"].startswith("No gates configured; only root files are checked.")


# ---------------------------------------------------------------------------
# Determinism and error paths of the shared core
# ---------------------------------------------------------------------------

_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}|\d{2}:\d{2}:\d{2}")


def test_no_timestamps_in_any_output_file(
    repo: Path, base: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert declare(repo, "NOTES.md", "Notes", arch=None, dry_run=False)
    _write(repo, "NOTES.md")
    _write(repo, "tests/test_a.py")
    _commit_all(repo, "a")
    outputs = [gates_path(repo).read_text(encoding="utf-8")]
    for flags in ((), ("--json",), ("--markdown",)):
        assert _run("--base", base, *flags) == 0
        outputs.append(capsys.readouterr().out)

    assert all(out.strip() for out in outputs)
    for out in outputs:
        assert _TIMESTAMP.search(out) is None


def test_run_board_returns_a_board_and_prints_nothing(
    repo: Path, base: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(repo, "NOTES.md")
    _commit_all(repo, "notes")

    board = run_board(repo, base_flag=base, env={}, staged=False, strict=None)

    assert isinstance(board, Board)
    assert board.strict is False
    assert board.head == _git(repo, "rev-parse", "HEAD")
    assert [row.path for row in board.rows] == ["NOTES.md"]
    assert capsys.readouterr() == ("", "")
    strict = run_board(repo, base_flag=base, env={}, staged=False, strict=True)
    assert strict.strict is True


def test_run_board_turns_a_config_error_into_an_error_board(repo: Path, base: str) -> None:
    _write(repo, "pyproject.toml", "[tool.rrt\n")

    board = run_board(repo, base_flag=base, env={}, staged=False, strict=True)

    assert board.status == "error"
    assert board.strict is True
    assert board.error is not None and "rrt configuration" in board.error


@pytest.mark.parametrize("failing", ["diff_name_status", "dirty_entries", "existing_directories"])
def test_run_board_turns_a_git_failure_into_an_error_board(
    repo: Path, base: str, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    _write(repo, "tests/test_a.py")
    _commit_all(repo, "a")

    def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError(f"git {failing} failed: boom")

    monkeypatch.setattr(tree_board.git, failing, boom)

    board = run_board(repo, base_flag=base, env={}, staged=False, strict=None)

    assert board.status == "error"
    assert board.error is not None and "boom" in board.error


@pytest.mark.parametrize(
    "error", [OSError("disk gone"), RuntimeError("git failed"), ValueError("bad entry")]
)
@pytest.mark.parametrize("failing", ["diff_name_status", "existing_directories"])
def test_failure_after_the_base_resolves_keeps_base_head_and_untracked(
    repo: Path, base: str, monkeypatch: pytest.MonkeyPatch, failing: str, error: Exception
) -> None:
    _write(repo, "tests/test_a.py")
    _commit_all(repo, "a")
    _write(repo, "scratch.md")

    def boom(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(tree_board.git, failing, boom)

    board = run_board(repo, base_flag=base, env={}, staged=False, strict=None)

    assert board.status == "error"
    assert board.error == str(error)
    assert board.base.sha == base
    assert board.head == _git(repo, "rev-parse", "HEAD")
    assert board.untracked == ("scratch.md",)


def test_head_failure_gives_an_error_board_with_the_base(
    repo: Path, base: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = tree_board.git.resolve_commit

    def boom(cwd: Path, ref: str) -> str | None:
        if ref == "HEAD":
            raise OSError("cannot read HEAD")
        return real(cwd, ref)

    monkeypatch.setattr(tree_board.git, "resolve_commit", boom)

    board = run_board(
        repo, base_flag=None, env={"GITHUB_BASE_SHA": base}, staged=False, strict=None
    )

    assert board.status == "error"
    assert board.error == "cannot read HEAD"
    assert board.head is None
    assert board.base.sha == base


def test_run_board_at_finds_the_root_from_a_subdirectory(repo: Path, base: str) -> None:
    _write(repo, "src/acme/core/new.py")
    _commit_all(repo, "new")

    board = tree_board.run_board_at(
        repo / "src" / "acme", base_flag=base, env={}, staged=False, strict=None
    )

    assert board.status != "error"
    assert [row.path for row in board.rows] == ["src/acme/core/new.py"]


def test_run_board_at_outside_a_repository_is_an_error_board(tmp_path: Path) -> None:
    board = tree_board.run_board_at(
        tmp_path.resolve(), base_flag=None, env={}, staged=False, strict=True
    )

    assert (board.status, board.strict) == ("error", True)
    assert board.error == "not inside a git repository"


def test_run_board_survives_git_missing(
    repo: Path, base: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("git not found")

    monkeypatch.setattr(tree_board, "resolve_base", boom)

    board = run_board(repo, base_flag=base, env={}, staged=False, strict=None)

    assert board.status == "error"
    assert board.error == "git not found"


def _board(
    status_error: str | None, *, strict: bool, reachable: bool, row: BoardRow | None
) -> Board:
    resolution = BaseResolution("a" * 40 if reachable else None, "flag", None, False, None)
    return Board(resolution, None, (row,) if row else (), (), strict, status_error)


def _failing_row(reason: RowReason) -> BoardRow:
    return BoardRow(
        "arrivals",
        "x",
        "added",
        None,
        "(no gate)",
        None,
        False,
        reason,
        None,
        None,
        None,
    )


@pytest.mark.parametrize(
    ("make", "allow", "expected"),
    [
        (lambda: _board("boom", strict=False, reachable=True, row=None), False, 1),
        (lambda: _board("boom", strict=False, reachable=True, row=None), True, 1),
        (lambda: _board(None, strict=False, reachable=False, row=None), False, 1),
        (lambda: _board(None, strict=False, reachable=False, row=None), True, 0),
        (lambda: _board(None, strict=True, reachable=True, row=None), False, 0),
        (
            lambda: _board(None, strict=True, reachable=True, row=_failing_row("outside-gates")),
            False,
            1,
        ),
        (
            lambda: _board(None, strict=True, reachable=True, row=_failing_row("arch-undeclared")),
            False,
            1,
        ),
        (
            lambda: _board(None, strict=False, reachable=True, row=_failing_row("outside-gates")),
            False,
            0,
        ),
    ],
)
def test_board_exit_code(make: Callable[[], Board], allow: bool, expected: int) -> None:
    assert board_exit_code(make(), allow_unreachable_base=allow) == expected


def test_parser_defaults() -> None:
    args = _parse()

    assert args.handler is cmd_tree_board
    assert (args.base, args.strict, args.json, args.markdown) == (None, None, False, False)
    assert (args.full, args.staged, args.allow_unreachable_base) == (False, False, False)
    assert _parse("--no-strict").strict is False
    assert _parse("--strict").strict is True


def test_configured_repo_has_a_null_hint(
    repo: Path, base: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run("--base", base, "--json") == 0

    assert _json(capsys)["hint"] is None


def test_unconfigured_text_shows_the_hint_under_the_title(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path.resolve() / "bare"
    fork = _make_repo(root, config=None)
    monkeypatch.chdir(root)
    _write(root, "lib/util.py")
    _commit_all(root, "more")

    assert _run("--base", fork, "--strict") == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines[1].endswith("No gates configured; only root files are checked. " + _HINT_TAIL)


_HINT_TAIL = "Add [tool.rrt.tree] gates or [tool.rrt.architecture] to check folders."


def test_primary_remote_anchors_the_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bare = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    root = tmp_path.resolve() / "work"
    config = _CONFIG.replace("[tool.rrt]\n", '[tool.rrt]\nprimary_remote = "upstream"\n', 1)
    fork = _make_repo(root, config)
    _git(root, "remote", "add", "upstream", str(bare))
    _git(root, "push", "-q", "upstream", "main")
    _git(root, "fetch", "-q", "upstream")
    monkeypatch.chdir(root)
    _git(root, "switch", "-q", "-c", "feat/sample")
    _write(root, "tests/test_a.py")
    _commit_all(root, "a")

    assert _run("--json") == 0
    payload = _json(capsys)

    assert payload["status"] == "ok"
    assert payload["base"]["sha"] == fork
    assert payload["base"]["default_ref"] == "upstream/main"
    assert [row["path"] for row in _rows(payload)] == ["tests/test_a.py"]


def test_git_failure_after_the_base_resolved_keeps_base_and_head(
    repo: Path, base: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("git diff failed: boom")

    monkeypatch.setattr(tree_board.git, "diff_name_status", boom)

    assert _run("--base", base, "--json") == 1
    payload = _json(capsys)

    assert payload["status"] == "error"
    assert payload["base"]["sha"] == base
    assert payload["head"] == _git(repo, "rev-parse", "HEAD")
    assert payload["problems"] == ["git diff failed: boom"]
    assert _run("--base", base) == 1
    assert f"base {base[:12]}" in capsys.readouterr().err


def test_unmerged_index_error_keeps_base_and_head(
    repo: Path, base: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(repo, "shared.txt", "base\n")
    fork = _commit_all(repo, "shared")
    _git(repo, "switch", "-q", "-c", "feat/left")
    _write(repo, "shared.txt", "left\n")
    left = _commit_all(repo, "left")
    _git(repo, "switch", "-q", "-c", "feat/right", fork)
    _write(repo, "shared.txt", "right\n")
    _commit_all(repo, "right")
    subprocess.run(["git", "merge", "--no-edit", left], cwd=repo, capture_output=True)

    assert _run("--base", base, "--staged", "--json") == 1
    payload = _json(capsys)

    assert payload["status"] == "error"
    assert payload["base"]["sha"] == base
    assert payload["head"] == _git(repo, "rev-parse", "HEAD")


def test_allow_unreachable_base_in_a_shallow_diverged_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bare = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    seed = tmp_path / "seed"
    fork = _make_repo(seed)
    _git(seed, "remote", "add", "origin", str(bare))
    _git(seed, "push", "-q", "origin", "main")
    _write(seed, "mainline.txt")
    _commit_all(seed, "mainline")
    _git(seed, "push", "-q", "origin", "main")
    shallow = tmp_path / "shallow"
    _git(tmp_path, "clone", "-q", "--depth", "1", f"file://{bare}", str(shallow))
    _git(shallow, "config", "user.email", "t@example.com")
    _git(shallow, "config", "user.name", "Tester")
    monkeypatch.chdir(shallow)
    monkeypatch.setenv("CI_MERGE_REQUEST_DIFF_BASE_SHA", fork)

    assert _run("--allow-unreachable-base", "--json") == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)

    assert (payload["status"], payload["exit_code"]) == ("base-unreachable", 0)
    assert "fetch-depth: 0" in payload["problems"][0]
    assert "continuing because --allow-unreachable-base is set" in captured.err
    assert "✖" not in captured.err
    assert _run("--json") == 1
    assert json.loads(capsys.readouterr().out)["exit_code"] == 1


def test_allow_unreachable_base_text_prints_only_warnings(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run("--base", "0" * 40, "--allow-unreachable-base") == 0

    out = capsys.readouterr().out
    assert "✖" not in out
    assert out.count("▲") == 2

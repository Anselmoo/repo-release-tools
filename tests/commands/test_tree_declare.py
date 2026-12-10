"""Tests for `rrt tree declare` and the verb routing of `rrt tree`."""

from __future__ import annotations

import argparse
import os
import subprocess
import tomllib
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from repo_fixtures import init_git_repo

from repo_release_tools import cli
from repo_release_tools.commands import tree, tree_board
from repo_release_tools.commands._tree_board import classify_path, load_gate_policy
from repo_release_tools.commands.tree_board import (
    TREE_VERBS,
    cmd_tree_board,
    cmd_tree_declare,
    declare,
    install_tree_verbs,
    normalize_declared_path,
)
from repo_release_tools.config import ArchitectureConfig
from repo_release_tools.config.arch_config import _load_architecture_config
from repo_release_tools.state import (
    GATES_DEFAULT,
    gates_path,
    read_gates,
    render_gates,
    tree_lock_sort_key,
    write_gates,
)

SURROGATE = "bad\udce9name.md"

_CONFIG = (
    '[project]\nname = "example"\nversion = "0.1.0"\n\n[tool.rrt]\n\n'
    '[[tool.rrt.version_targets]]\npath = "pyproject.toml"\nkind = "pep621"\n\n'
)
_ARCH = (
    '[tool.rrt.architecture]\nroot = "src/acme"\n'
    'top_level_files = ["__init__.py"]\n\n[[tool.rrt.architecture.units]]\nname = "core"\n'
)


@pytest.fixture(autouse=True)
def _isolated_git(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hide the user's git config so the repositories below are self-contained."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path.resolve() / "repo"
    root.mkdir()
    init_git_repo(root, branch="main")
    monkeypatch.chdir(root)
    return root


def make_arch(root: str = "src/acme") -> ArchitectureConfig:
    arch = _load_architecture_config(
        {
            "root": root,
            "top_level_files": ["__init__.py"],
            "layers": [],
            "units": [{"name": "core"}],
        }
    )
    assert arch is not None
    return arch


def _args(path: str, purpose: str, *, dry_run: bool = False) -> argparse.Namespace:
    return argparse.Namespace(path=path, purpose=purpose, dry_run=dry_run)


def _git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=root, check=check, capture_output=True, text=True)


# ---------------------------------------------------------------------------
# normalize_declared_path
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("NOTES.md", "NOTES.md"),
        ("./NOTES.md", "NOTES.md"),
        ("scripts/", "scripts/"),
        ("./scripts//", "scripts/"),
        ("a/./b/../c.md", "a/c.md"),
    ],
)
def test_normalize_makes_paths_repo_relative(tmp_path: Path, raw: str, expected: str) -> None:
    assert normalize_declared_path(raw, repo_root=tmp_path, cwd=tmp_path) == expected


def test_normalize_resolves_against_the_working_directory(tmp_path: Path) -> None:
    sub = tmp_path / "sub" / "dir"
    sub.mkdir(parents=True)
    got = normalize_declared_path("../x.md", repo_root=tmp_path, cwd=sub)
    assert got == "sub/x.md"
    assert normalize_declared_path("tools/", repo_root=tmp_path, cwd=sub) == "sub/dir/tools/"


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("", "must not be empty"),
        ("/etc/passwd", "relative"),
        ("../outside.md", "escapes"),
        ("sub/../../outside.md", "escapes"),
        ("..", "escapes"),
        (".", "repository root"),
        ("./", "repository root"),
        (SURROGATE, "name is not valid UTF-8; rename or git rm it"),
    ],
)
def test_declare_rejects_escape_and_absolute(tmp_path: Path, raw: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        normalize_declared_path(raw, repo_root=tmp_path, cwd=tmp_path)


def test_normalize_rejects_a_working_directory_outside_the_repository(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    with pytest.raises(ValueError, match="outside the repository"):
        normalize_declared_path("x.md", repo_root=root, cwd=tmp_path)


def test_declare_rejects_non_utf8_name(repo: Path) -> None:
    with pytest.raises(ValueError, match="not valid UTF-8") as caught:
        declare(repo, SURROGATE, "Purpose", arch=None, dry_run=False)
    assert "bad" not in str(caught.value)
    assert not gates_path(repo).exists()


# ---------------------------------------------------------------------------
# declare
# ---------------------------------------------------------------------------


def test_declare_writes_one_line(repo: Path) -> None:
    assert declare(repo, "NOTES.md", "Maintainer notes", arch=None, dry_run=False) is True
    assert read_gates(gates_path(repo)) == {"NOTES.md": "Maintainer notes"}
    text = gates_path(repo).read_text(encoding="utf-8")
    assert text == render_gates({"NOTES.md": "Maintainer notes"})


def test_declare_twice_does_not_rewrite(repo: Path) -> None:
    declare(repo, "NOTES.md", "Maintainer notes", arch=None, dry_run=False)
    os.utime(gates_path(repo), (1_000_000, 1_000_000))
    assert declare(repo, "NOTES.md", "Maintainer notes", arch=None, dry_run=False) is False
    assert gates_path(repo).stat().st_mtime == 1_000_000


def test_declare_changes_purpose(repo: Path) -> None:
    declare(repo, "NOTES.md", "Old", arch=None, dry_run=False)
    declare(repo, "scripts/", "Helpers", arch=None, dry_run=False)
    assert declare(repo, "NOTES.md", "New", arch=None, dry_run=False) is True
    assert read_gates(gates_path(repo)) == {"NOTES.md": "New", "scripts/": "Helpers"}


def test_declare_folder_entry(repo: Path) -> None:
    declare(repo, "scripts/", "Developer helper scripts", arch=None, dry_run=False)
    assert read_gates(gates_path(repo)) == {"scripts/": "Developer helper scripts"}
    assert load_gate_policy(repo).exceptions == {"scripts/": "Developer helper scripts"}


def test_declare_an_existing_directory_is_a_folder_key(repo: Path) -> None:
    (repo / "scripts").mkdir()
    assert cmd_tree_declare(_args("scripts", "Helpers")) == 0
    assert read_gates(gates_path(repo)) == {"scripts/": "Helpers"}


@pytest.mark.parametrize("raw", ["scripts/.", "./scripts/./", "scripts/", "scripts"])
def test_normalize_keeps_a_folder_a_folder(repo: Path, raw: str) -> None:
    (repo / "scripts").mkdir()
    assert normalize_declared_path(raw, repo_root=repo, cwd=repo) == "scripts/"


def test_normalize_keeps_a_file_and_a_missing_name_a_file(repo: Path) -> None:
    (repo / "NOTES.md").write_text("x", encoding="utf-8")
    assert normalize_declared_path("NOTES.md", repo_root=repo, cwd=repo) == "NOTES.md"
    assert normalize_declared_path("missing", repo_root=repo, cwd=repo) == "missing"


def test_normalize_keeps_a_symlink_to_a_directory_a_file(repo: Path) -> None:
    (repo / "real").mkdir()
    (repo / "link").symlink_to(repo / "real", target_is_directory=True)
    assert normalize_declared_path("link", repo_root=repo, cwd=repo) == "link"


def test_declare_a_folder_covers_its_children(repo: Path) -> None:
    (repo / "scripts").mkdir()
    cmd_tree_declare(_args("scripts", "Helpers"))
    assert load_gate_policy(repo).exceptions == {"scripts/": "Helpers"}
    assert classify_path("scripts/run.sh", load_gate_policy(repo)).allowed is True


def test_declare_survives_a_corrupt_architecture_baseline(repo: Path) -> None:
    baseline = repo / ".rrt" / "architecture.baseline.toml"
    baseline.parent.mkdir(parents=True)
    baseline.write_text("<<<<<<< ours\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text(_CONFIG + _ARCH, encoding="utf-8")
    assert cmd_tree_declare(_args("NOTES.md", "Notes")) == 0
    assert read_gates(gates_path(repo)) == {"NOTES.md": "Notes"}
    with pytest.raises(ValueError, match="architecture baseline"):
        load_gate_policy(repo)


def test_cmd_declare_without_a_tool_rrt_table_still_declares(repo: Path) -> None:
    (repo / "pyproject.toml").write_text('[project]\nname = "example"\n', encoding="utf-8")
    assert cmd_tree_declare(_args("NOTES.md", "Notes")) == 0
    assert read_gates(gates_path(repo)) == {"NOTES.md": "Notes"}


def test_cmd_declare_reports_an_invalid_rrt_config(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / "pyproject.toml").write_text("[tool.rrt]\nbogus = [", encoding="utf-8")
    assert cmd_tree_declare(_args("NOTES.md", "Notes")) == 1
    assert "Failed to load rrt configuration" in capsys.readouterr().err


def test_declare_dry_run_writes_nothing(repo: Path) -> None:
    assert declare(repo, "NOTES.md", "Notes", arch=None, dry_run=True) is True
    assert not gates_path(repo).exists()
    declare(repo, "NOTES.md", "Notes", arch=None, dry_run=False)
    assert declare(repo, "NOTES.md", "Notes", arch=None, dry_run=True) is False


@pytest.mark.parametrize(
    "path", ["src/acme/stray.py", "src/acme/", "src/acme/core/deep/x.py", "./src/acme/x.py"]
)
def test_declare_rejects_arch_root_path(repo: Path, path: str) -> None:
    normalized = normalize_declared_path(path, repo_root=repo, cwd=repo)
    with pytest.raises(ValueError, match=r"declare it in \[tool\.rrt\.architecture\] instead"):
        declare(repo, normalized, "Purpose", arch=make_arch(), dry_run=False)
    assert not gates_path(repo).exists()


def test_declare_allows_a_sibling_of_the_arch_root(repo: Path) -> None:
    assert declare(repo, "src/acme2/x.py", "Purpose", arch=make_arch(), dry_run=False) is True
    assert declare(repo, "src/", "Purpose", arch=make_arch(), dry_run=False) is True


def test_declare_with_dot_arch_root_keeps_root_files_declarable(repo: Path) -> None:
    arch = make_arch(".")
    assert declare(repo, "NOTES.md", "Notes", arch=arch, dry_run=False) is True
    with pytest.raises(ValueError, match="architecture"):
        declare(repo, "scripts/run.sh", "Notes", arch=arch, dry_run=False)


@pytest.mark.parametrize(
    "purpose", ["", "   ", "two\nlines", "carriage\rreturn", "tab\there", "bell\x07", "sur\udce9"]
)
def test_declare_rejects_multiline_purpose(repo: Path, purpose: str) -> None:
    with pytest.raises(ValueError, match="purpose"):
        declare(repo, "NOTES.md", purpose, arch=None, dry_run=False)
    assert not gates_path(repo).exists()


def test_declare_keeps_other_exceptions_and_hash_order(repo: Path) -> None:
    for name in ("notes/0001.md", "notes/0002.md", "notes/0003.md"):
        declare(repo, name, "Note", arch=None, dry_run=False)
    keys = [line.split('"')[1] for line in gates_path(repo).read_text().splitlines()[4:]]
    assert keys == sorted(keys, key=tree_lock_sort_key)


# ---------------------------------------------------------------------------
# cmd_tree_declare
# ---------------------------------------------------------------------------


def test_cmd_declare_prints_and_writes(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cmd_tree_declare(_args("NOTES.md", "Maintainer notes")) == 0
    assert f"Declared NOTES.md in {GATES_DEFAULT}" in capsys.readouterr().out
    assert cmd_tree_declare(_args("./NOTES.md", "Maintainer notes")) == 0
    assert "NOTES.md is already declared" in capsys.readouterr().out
    assert read_gates(gates_path(repo)) == {"NOTES.md": "Maintainer notes"}


def test_declare_from_subdirectory_is_repo_relative(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (repo / "sub").mkdir()
    monkeypatch.chdir(repo / "sub")
    assert cmd_tree_declare(_args("notes.md", "Notes")) == 0
    assert read_gates(gates_path(repo)) == {"sub/notes.md": "Notes"}


def test_cmd_declare_dry_run_writes_nothing(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cmd_tree_declare(_args("NOTES.md", "Notes", dry_run=True)) == 0
    out = capsys.readouterr().out
    assert "NOTES.md" in out and "dry-run" in out
    assert not gates_path(repo).exists()


def test_cmd_declare_dry_run_for_a_known_declaration_says_so(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cmd_tree_declare(_args("NOTES.md", "Notes"))
    capsys.readouterr()
    assert cmd_tree_declare(_args("NOTES.md", "Notes", dry_run=True)) == 0
    assert "already declared" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("path", "purpose", "message"),
    [
        ("../x.md", "P", "escapes"),
        ("NOTES.md", "two\nlines", "purpose"),
        (SURROGATE, "P", "not valid UTF-8"),
    ],
)
def test_cmd_declare_reports_errors_on_stderr(
    repo: Path, capsys: pytest.CaptureFixture[str], path: str, purpose: str, message: str
) -> None:
    assert cmd_tree_declare(_args(path, purpose)) == 1
    captured = capsys.readouterr()
    assert message in captured.err
    assert captured.out == ""


def test_cmd_declare_rejects_an_architecture_path(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / "pyproject.toml").write_text(_CONFIG + _ARCH, encoding="utf-8")
    assert cmd_tree_declare(_args("src/acme/stray.py", "P")) == 1
    assert "[tool.rrt.architecture]" in capsys.readouterr().err


def test_cmd_declare_outside_a_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bare = tmp_path / "bare"
    bare.mkdir()
    monkeypatch.chdir(bare)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    assert cmd_tree_declare(_args("NOTES.md", "Notes")) == 1
    assert "git repository" in capsys.readouterr().err


def test_cmd_declare_reports_an_unreadable_exceptions_file(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = gates_path(repo)
    path.parent.mkdir(parents=True)
    path.write_text("<<<<<<< ours\n", encoding="utf-8")
    assert cmd_tree_declare(_args("NOTES.md", "Notes")) == 1
    assert "exceptions file" in capsys.readouterr().err
    assert path.read_text(encoding="utf-8") == "<<<<<<< ours\n"


def test_cmd_declare_reports_a_write_failure(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(path: Path, exceptions: Any) -> bool:
        raise OSError("disk full")

    monkeypatch.setattr(tree_board, "write_gates", boom)
    assert cmd_tree_declare(_args("NOTES.md", "Notes")) == 1
    assert "disk full" in capsys.readouterr().err


def test_load_gate_policy_honors_declarations_without_rrt_config(repo: Path) -> None:
    declare(repo, "NOTES.md", "Notes", arch=None, dry_run=False)
    assert not (repo / "pyproject.toml").exists()
    assert load_gate_policy(repo).exceptions == {"NOTES.md": "Notes"}


def test_load_gate_policy_reports_an_unreadable_exceptions_file(repo: Path) -> None:
    gates_path(repo).parent.mkdir(parents=True)
    gates_path(repo).write_text('[exceptions]\n"a" = 1\n', encoding="utf-8")
    with pytest.raises(ValueError, match="exceptions file"):
        load_gate_policy(repo)


def test_cmd_tree_board_is_a_placeholder(capsys: pytest.CaptureFixture[str]) -> None:
    assert cmd_tree_board(argparse.Namespace()) == 1
    assert "not available yet" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Real git merges
# ---------------------------------------------------------------------------


def _gap(keys: Sequence[str], path: str) -> int:
    return sum(tree_lock_sort_key(item) < tree_lock_sort_key(path) for item in keys)


def _pick_pair(keys: Sequence[str]) -> tuple[str, str]:
    """Return two candidate names that insert at different gaps of *keys*."""
    names = [f"note{n}.md" for n in range(1, 100)]
    for left in names:
        for right in names:
            if left != right and _gap(keys, left) != _gap(keys, right):
                return left, right
    raise AssertionError("no candidate pair with different insertion points")


def _commit(root: Path, message: str) -> None:
    _git(root, "add", "-A")
    _git(root, "-c", "commit.gpgsign=false", "commit", "-q", "-m", message)


def test_two_branches_declaring_different_files_merge_cleanly(repo: Path) -> None:
    base = {f"base{n}.md": "Base" for n in range(6)}
    left, right = _pick_pair(list(base))
    assert _gap(list(base), left) != _gap(list(base), right)
    write_gates(gates_path(repo), base)
    _commit(repo, "base")
    _git(repo, "checkout", "-q", "-b", "one")
    assert cmd_tree_declare(_args(left, "Left")) == 0
    _commit(repo, "declare left")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "checkout", "-q", "-b", "two")
    assert cmd_tree_declare(_args(right, "Right")) == 0
    _commit(repo, "declare right")

    merged = _git(repo, "-c", "commit.gpgsign=false", "merge", "--no-edit", "one", check=False)

    assert merged.returncode == 0, merged.stdout + merged.stderr
    expected = {**base, left: "Left", right: "Right"}
    assert read_gates(gates_path(repo)) == expected
    assert gates_path(repo).read_text(encoding="utf-8") == render_gates(expected)


# ---------------------------------------------------------------------------
# Parser routing
# ---------------------------------------------------------------------------


def _parse(*argv: str) -> argparse.Namespace:
    return cli.build_parser().parse_args(list(argv))


def test_tree_positional_path_still_works() -> None:
    args = _parse("tree", "src")
    assert args.path == "src"
    assert args.tree_action is None
    assert args.handler is tree.cmd_tree
    assert args.format == "classic"


def test_tree_without_arguments_still_works() -> None:
    args = _parse("tree")
    assert (args.path, args.tree_action, args.handler) == (None, None, tree.cmd_tree)


def test_tree_path_with_options_after() -> None:
    args = _parse("tree", "src", "--max-depth", "1")
    assert (args.path, args.max_depth, args.tree_action) == ("src", 1, None)


def test_tree_options_before_a_path_named_like_a_verb() -> None:
    args = _parse("tree", "--format", "ascii", "board")
    assert (args.path, args.format, args.tree_action) == ("board", "ascii", None)


def test_tree_dot_slash_board_is_a_path() -> None:
    args = _parse("tree", "./board")
    assert (args.path, args.tree_action) == ("./board", None)


def test_tree_declare_parses() -> None:
    args = _parse("tree", "declare", "NOTES.md", "Notes")
    assert args.tree_action == "declare"
    assert (args.path, args.purpose, args.dry_run) == ("NOTES.md", "Notes", False)
    assert args.handler is cmd_tree_declare


def test_tree_declare_accepts_dry_run() -> None:
    assert _parse("tree", "declare", "--dry-run", "NOTES.md", "Notes").dry_run is True


def test_tree_board_parses_to_the_placeholder() -> None:
    args = _parse("tree", "board")
    assert (args.tree_action, args.handler) == ("board", cmd_tree_board)


def test_tree_declare_requires_both_arguments(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        _parse("tree", "declare", "NOTES.md")
    assert caught.value.code == 2
    assert "PURPOSE" in capsys.readouterr().err


def test_tree_unknown_option_is_still_an_error() -> None:
    with pytest.raises(SystemExit) as caught:
        _parse("tree", "--bogus")
    assert caught.value.code == 2


def test_verb_parsers_are_named_after_rrt_tree() -> None:
    parser = cli.build_parser()
    subparsers = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    verbs = next(
        a for a in subparsers.choices["tree"]._actions if isinstance(a, argparse._SubParsersAction)
    )
    assert verbs.choices["declare"].prog == "rrt tree declare"
    assert verbs.choices["board"].prog == "rrt tree board"


def test_tree_verbs_constant() -> None:
    assert TREE_VERBS == ("board", "declare")


@pytest.mark.parametrize(
    "argv", [["tree", "--help"], ["tree", "src", "-h"], ["tree", "declare", "-h"]]
)
def test_tree_help_lists_verbs(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        _parse(*argv)
    assert caught.value.code == 0
    out = capsys.readouterr().out
    if argv[1] == "declare":
        assert "PURPOSE" in out and "--dry-run" in out
    else:
        assert "declare" in out and "board" in out


def test_tree_parse_known_args_without_arguments_reads_sys_argv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parser = cli.build_parser()
    subparsers = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    monkeypatch.setattr("sys.argv", ["rrt", "src"])
    namespace, extras = subparsers.choices["tree"].parse_known_args()
    assert (namespace.path, namespace.tree_action, extras) == ("src", None, [])


def test_install_tree_verbs_builds_a_fresh_twin_per_call() -> None:
    def add(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("path", nargs="?")
        parser.set_defaults(handler="h")

    parser = argparse.ArgumentParser(prog="x tree")
    add(parser)
    install_tree_verbs(parser, add)
    namespace, extras = parser.parse_known_args(["declare", "a", "b"])
    assert (namespace.tree_action, namespace.path) == ("declare", "a")
    assert extras == []
    namespace, _ = parser.parse_known_args(["src"])
    assert (namespace.path, namespace.tree_action, namespace.handler) == ("src", None, "h")


def _script(shell: str) -> str:
    return cli._generate_completion(shell, cli.build_parser())


def test_completion_includes_tree_verbs_in_bash() -> None:
    tree_case = _script("bash").split("tree)")[1].split(";;")[0]
    assert "declare" in tree_case and "board" in tree_case
    assert "--format" in tree_case
    assert "--dry-run" in tree_case


def test_completion_offers_verbs_to_fish_as_arguments_not_flags() -> None:
    lines = _script("fish").splitlines()
    guard = "-n '__fish_seen_subcommand_from tree'"
    assert f"complete -c rrt {guard} -a declare -d 'verb'" in lines
    assert f"complete -c rrt {guard} -a board -d 'verb'" in lines
    assert not [line for line in lines if " -l declare" in line or " -l board" in line]
    assert not [line for line in lines if " -l new " in line or " -l rescue " in line]


def test_completion_offers_verbs_to_zsh_as_a_positional_spec() -> None:
    tree_case = _script("zsh").split("(tree)")[1].split(";;")[0]
    assert "'1:verb:(board declare)'" in tree_case
    assert "'--format'" in tree_case
    assert "'declare'" not in tree_case.replace("(board declare)", "")


def test_completion_gives_verbs_to_every_command_with_subparsers() -> None:
    zsh_branch = _script("zsh").split("(branch)")[1].split(";;")[0]
    assert "'1:verb:(" in zsh_branch and "new" in zsh_branch
    bash_branch = _script("bash").split("branch)")[1].split(";;")[0]
    assert "new" in bash_branch


def test_completion_without_verbs_has_no_verb_spec() -> None:
    assert "'1:verb:" not in _script("zsh").split("(bump)")[1].split(";;")[0]


def test_gates_file_round_trips_through_tomllib(repo: Path) -> None:
    cmd_tree_declare(_args("NOTES.md", 'Say "hi"'))
    with gates_path(repo).open("rb") as handle:
        assert tomllib.load(handle)["exceptions"] == {"NOTES.md": 'Say "hi"'}

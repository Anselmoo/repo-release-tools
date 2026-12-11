"""Tests for `rrt-hooks tree-update`, `rrt-hooks lock-merge` and their wiring files."""

from __future__ import annotations

import argparse
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from repo_fixtures import init_git_repo

from repo_release_tools import state
from repo_release_tools.commands import tree_board
from repo_release_tools.state import (
    merge_tree_lock_paths,
    read_lock,
    render_tree_lock,
    tree_lock_path,
    tree_lock_sort_key,
)
from repo_release_tools.workflow import hooks

_REPO_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# merge_tree_lock_paths
# ---------------------------------------------------------------------------


def test_merge_both_sides_add_distinct_paths() -> None:
    merged = merge_tree_lock_paths({"a"}, {"a", "b"}, {"a", "c"})
    assert sorted(merged) == ["a", "b", "c"]


def test_merge_one_side_deletes_while_other_adds_a_neighbour() -> None:
    merged = merge_tree_lock_paths({"a", "b"}, {"a"}, {"a", "b", "c"})
    assert sorted(merged) == ["a", "c"]


def test_merge_both_delete_the_same_path() -> None:
    merged = merge_tree_lock_paths({"a", "b"}, {"a"}, {"a"})
    assert merged == ["a"]


def test_merge_add_add_with_empty_base_unions_both_sides() -> None:
    merged = merge_tree_lock_paths(set(), {"a", "b"}, {"b", "c"})
    assert sorted(merged) == ["a", "b", "c"]


def test_merge_one_side_deleting_wins_over_unchanged_other_side() -> None:
    assert merge_tree_lock_paths({"a", "b"}, {"a", "b"}, {"a"}) == ["a"]


def test_merge_result_is_sorted_and_unique() -> None:
    merged = merge_tree_lock_paths({"z"}, {"z", "m", "a"}, {"z", "a"})
    assert merged == sorted(set(merged))
    assert merged == ["a", "m", "z"]


# ---------------------------------------------------------------------------
# rrt-hooks lock-merge
# ---------------------------------------------------------------------------

_LEGACY_LOCK = (
    '[meta]\ngenerated_at = "2026-01-01"\n\n[snapshot]\nentry_count = 1\ntree_hash = "x"\n'
)


def _write(path: Path, paths: set[str]) -> Path:
    path.write_text(render_tree_lock(paths), encoding="utf-8")
    return path


def _lock_paths(path: Path) -> set[str]:
    return set(read_lock(path)["snapshot"]["paths"])


def test_lock_merge_writes_merged_lock_into_ours_and_exits_zero(tmp_path: Path) -> None:
    base = _write(tmp_path / "base", {"a", "b"})
    ours = _write(tmp_path / "ours", {"a", "b", "c"})
    theirs = _write(tmp_path / "theirs", {"a", "d"})
    rc = hooks.main(["lock-merge", str(base), str(ours), str(theirs), ".rrt/tree.lock.toml"])
    assert rc == 0
    assert _lock_paths(ours) == {"a", "c", "d"}
    assert ours.read_text(encoding="utf-8") == render_tree_lock({"a", "c", "d"})


def test_lock_merge_path_argument_is_optional(tmp_path: Path) -> None:
    base = _write(tmp_path / "base", {"a"})
    ours = _write(tmp_path / "ours", {"a", "b"})
    theirs = _write(tmp_path / "theirs", {"a", "c"})
    assert hooks.main(["lock-merge", str(base), str(ours), str(theirs)]) == 0
    assert _lock_paths(ours) == {"a", "b", "c"}


def test_lock_merge_missing_base_counts_as_empty_set(tmp_path: Path) -> None:
    ours = _write(tmp_path / "ours", {"a"})
    theirs = _write(tmp_path / "theirs", {"b"})
    assert hooks.main(["lock-merge", str(tmp_path / "absent"), str(ours), str(theirs)]) == 0
    assert _lock_paths(ours) == {"a", "b"}


def test_lock_merge_empty_base_file_counts_as_empty_set(tmp_path: Path) -> None:
    base = tmp_path / "base"
    base.write_text("", encoding="utf-8")
    ours = _write(tmp_path / "ours", {"a"})
    theirs = _write(tmp_path / "theirs", {"b"})
    assert hooks.main(["lock-merge", str(base), str(ours), str(theirs)]) == 0
    assert _lock_paths(ours) == {"a", "b"}


@pytest.mark.parametrize(
    ("broken", "content"),
    [
        (broken, content)
        for broken in ("ours", "theirs", "base")
        for content in ("this is = [not toml", "[meta]\nschema = 2\n")
    ]
    + [("ours", _LEGACY_LOCK), ("theirs", _LEGACY_LOCK)],
)
def test_lock_merge_refuses_legacy_or_garbage_input_and_keeps_ours(
    tmp_path: Path, broken: str, content: str, capsys: pytest.CaptureFixture[str]
) -> None:
    files = {
        "base": _write(tmp_path / "base", {"a"}),
        "ours": _write(tmp_path / "ours", {"a", "b"}),
        "theirs": _write(tmp_path / "theirs", {"a", "c"}),
    }
    files[broken].write_text(content, encoding="utf-8")
    before = files["ours"].read_bytes()
    rc = hooks.main(["lock-merge", str(files["base"]), str(files["ours"]), str(files["theirs"])])
    assert rc == 1
    assert files["ours"].read_bytes() == before
    assert "lock-merge" in capsys.readouterr().err


def test_lock_merge_legacy_base_counts_as_empty_set(tmp_path: Path) -> None:
    base = tmp_path / "base"
    base.write_text(_LEGACY_LOCK, encoding="utf-8")
    ours = _write(tmp_path / "ours", {"a", "b"})
    theirs = _write(tmp_path / "theirs", {"b", "c"})
    assert hooks.main(["lock-merge", str(base), str(ours), str(theirs)]) == 0
    assert _lock_paths(ours) == {"a", "b", "c"}


def test_lock_merge_legacy_side_fails_with_the_snapshot_repair_in_the_message(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = tmp_path / "base"
    base.write_text(_LEGACY_LOCK, encoding="utf-8")
    ours = tmp_path / "ours"
    ours.write_text(_LEGACY_LOCK, encoding="utf-8")
    theirs = _write(tmp_path / "theirs", {"c"})
    before = ours.read_bytes()
    assert hooks.main(["lock-merge", str(base), str(ours), str(theirs)]) == 1
    assert ours.read_bytes() == before
    err = capsys.readouterr().err
    assert "legacy format" in err
    assert "rrt tree --snapshot" in err


def test_lock_merge_refuses_non_string_paths(tmp_path: Path) -> None:
    base = _write(tmp_path / "base", set())
    ours = _write(tmp_path / "ours", {"a"})
    theirs = tmp_path / "theirs"
    theirs.write_text("[meta]\nschema = 2\n\n[snapshot]\npaths = [1, 2]\n", encoding="utf-8")
    before = ours.read_bytes()
    assert hooks.main(["lock-merge", str(base), str(ours), str(theirs)]) == 1
    assert ours.read_bytes() == before


def test_lock_merge_missing_theirs_exits_one_and_keeps_ours(tmp_path: Path) -> None:
    base = _write(tmp_path / "base", {"a"})
    ours = _write(tmp_path / "ours", {"a", "b"})
    before = ours.read_bytes()
    assert hooks.main(["lock-merge", str(base), str(ours), str(tmp_path / "absent")]) == 1
    assert ours.read_bytes() == before


def test_lock_merge_unwritable_ours_exits_one_and_keeps_ours(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    base = _write(tmp_path / "base", {"a"})
    ours = _write(tmp_path / "ours", {"a", "b"})
    theirs = _write(tmp_path / "theirs", {"a", "c"})
    before = ours.read_bytes()

    def boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(state.os, "replace", boom)
    assert hooks.main(["lock-merge", str(base), str(ours), str(theirs), "x.lock"]) == 1
    assert ours.read_bytes() == before
    assert sorted(item.name for item in tmp_path.iterdir()) == ["base", "ours", "theirs"]
    assert "disk full" in capsys.readouterr().err


def test_lock_merge_extra_argument_exits_two_and_keeps_ours(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = _write(tmp_path / "base", {"a"})
    ours = _write(tmp_path / "ours", {"a", "b"})
    theirs = _write(tmp_path / "theirs", {"a", "c"})
    before = ours.read_bytes()
    with pytest.raises(SystemExit) as raised:
        hooks.main(["lock-merge", str(base), str(ours), str(theirs), "p", "extra"])
    assert raised.value.code == 2
    assert ours.read_bytes() == before
    assert "unrecognized arguments" in capsys.readouterr().err


def test_lock_merge_non_utf8_input_exits_one(tmp_path: Path) -> None:
    base = _write(tmp_path / "base", {"a"})
    ours = _write(tmp_path / "ours", {"a"})
    theirs = tmp_path / "theirs"
    theirs.write_bytes(b"\xff\xfe\x00bad")
    before = ours.read_bytes()
    assert hooks.main(["lock-merge", str(base), str(ours), str(theirs)]) == 1
    assert ours.read_bytes() == before


def _git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=env
    )
    return result.stdout


def _adjacent_new_paths(base: set[str]) -> tuple[str, str]:
    """Return two new paths that sort into the same gap of *base* in lock order."""
    ordered = sorted(base, key=tree_lock_sort_key)

    def gap(path: str) -> int:
        return sum(tree_lock_sort_key(item) < tree_lock_sort_key(path) for item in ordered)

    seen: dict[int, str] = {}
    for index in range(1000):
        candidate = f"new/{index:04d}.md"
        if seen.setdefault(gap(candidate), candidate) != candidate:
            return seen[gap(candidate)], candidate
    raise AssertionError("no adjacent pair found")


def _merge_diverged_locks(repo: Path, *, with_driver: bool) -> subprocess.CompletedProcess[str]:
    """Build two branches inserting at the same lock position and merge them."""
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    env["PYTHONPATH"] = str(_REPO_ROOT / "src")
    base = {f"notes/{i:04d}.md" for i in range(1, 6)}
    left, right = _adjacent_new_paths(base)
    repo.mkdir()
    _git(repo, "init", "-b", "main", env=env)
    _git(repo, "config", "user.email", "a@example.com", env=env)
    _git(repo, "config", "user.name", "A", env=env)
    _git(repo, "config", "commit.gpgsign", "false", env=env)
    lock = repo / ".rrt" / "tree.lock.toml"
    lock.parent.mkdir()
    _write(lock, base)
    (repo / ".gitattributes").write_text(".rrt/tree.lock.toml merge=rrt-tree-lock\n")
    if with_driver:
        driver = f"{sys.executable} -m repo_release_tools.workflow.hooks lock-merge %O %A %B %P"
        _git(repo, "config", "merge.rrt-tree-lock.driver", driver, env=env)
    _git(repo, "add", "-A", env=env)
    _git(repo, "commit", "-m", "base", env=env)
    _git(repo, "checkout", "-b", "feature", env=env)
    _write(lock, base | {left})
    _git(repo, "commit", "-am", "feature", env=env)
    _git(repo, "checkout", "main", env=env)
    _write(lock, base | {right})
    _git(repo, "commit", "-am", "main", env=env)
    return subprocess.run(
        ["git", "merge", "feature", "-m", "merge"],
        cwd=repo,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def test_git_conflicts_on_same_position_inserts_without_the_driver(tmp_path: Path) -> None:
    """Control: the scenario really conflicts under git's default text merge."""
    assert _merge_diverged_locks(tmp_path / "repo", with_driver=False).returncode != 0


def test_lock_merge_resolves_a_real_git_merge(tmp_path: Path) -> None:
    """Registered as a merge driver, the hook resolves what git alone cannot."""
    repo = tmp_path / "repo"
    result = _merge_diverged_locks(repo, with_driver=True)
    assert result.returncode == 0, result.stdout + result.stderr
    paths = _lock_paths(repo / ".rrt" / "tree.lock.toml")
    assert len(paths) == 7
    assert (repo / ".rrt" / "tree.lock.toml").read_text(encoding="utf-8") == render_tree_lock(paths)


# ---------------------------------------------------------------------------
# rrt-hooks tree-update
# ---------------------------------------------------------------------------


def _tracked_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    _git(root, "init", "-b", "main", env=env)
    _git(root, "add", "a.py", env=env)
    return root


def test_tree_update_creates_lock_and_second_run_leaves_it_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _tracked_repo(tmp_path / "repo")
    monkeypatch.chdir(repo)
    lock = tree_lock_path(repo)
    assert hooks.main(["tree-update"]) == 0
    assert "a.py" in _lock_paths(lock)
    os.utime(lock, ns=(1_000_000_000, 1_000_000_000))
    before = lock.stat().st_mtime_ns
    assert hooks.main(["tree-update"]) == 0
    assert lock.stat().st_mtime_ns == before


def test_tree_update_then_tree_check_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _tracked_repo(tmp_path / "repo")
    monkeypatch.chdir(repo)
    assert hooks.main(["tree-update"]) == 0
    assert hooks.main(["tree-check"]) == 0


def test_tree_check_reports_a_lock_with_conflict_markers_without_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _tracked_repo(tmp_path / "repo")
    monkeypatch.chdir(repo)
    lock = tree_lock_path(repo)
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(
        "[meta]\nschema = 2\n\n[snapshot]\npaths = [\n<<<<<<< HEAD\n"
        '    "a.py",\n=======\n    "b.py",\n>>>>>>> feature\n]\n',
        encoding="utf-8",
    )

    assert hooks.main(["tree-check"]) == 1

    err = capsys.readouterr().err
    assert "Traceback" not in err
    assert "Lock file .rrt/tree.lock.toml is unreadable (merge conflict markers?)" in err
    assert "Fix: rrt tree --snapshot (rewrites: .rrt/tree.lock.toml)" in err


# ---------------------------------------------------------------------------
# Wiring files
# ---------------------------------------------------------------------------


def _manifest_block(hook_id: str) -> str:
    text = (_REPO_ROOT / ".pre-commit-hooks.yaml").read_text(encoding="utf-8")
    return text.split(f"- id: {hook_id}\n", 1)[1].split("\n\n", 1)[0]


def test_pre_commit_manifest_publishes_tree_update() -> None:
    block = _manifest_block("rrt-tree-update")
    assert "entry: rrt-hooks tree-update" in block
    assert "stages: [pre-commit]" in block
    assert "pass_filenames: false" in block
    assert "always_run: true" in block


@pytest.mark.parametrize("hook_id", ["rrt-docs-map-update", "rrt-docs-map-check"])
def test_docs_map_hook_descriptions_no_longer_mention_a_lock(hook_id: str) -> None:
    block = _manifest_block(hook_id)
    assert "docs_map.lock" not in block
    assert "lockfile" not in block


def test_lefthook_tree_update_is_a_plain_snapshot() -> None:
    text = (_REPO_ROOT / "lefthook.yml").read_text(encoding="utf-8")
    assert "run: rrt tree --snapshot && git add .rrt/tree.lock.toml" in text


def test_action_declares_tree_and_docs_map_inputs_and_steps() -> None:
    text = (_REPO_ROOT / "action.yml").read_text(encoding="utf-8")
    assert "  check-tree:\n" in text
    assert "  check-docs-map:\n" in text
    assert "rrt-hooks ${_rrt_verbose_flag:-} tree-check" in text
    assert "rrt-hooks ${_rrt_verbose_flag:-} docs-map-check" in text
    assert "if: inputs.check-tree == 'true'" in text
    assert "if: inputs.check-docs-map == 'true'" in text
    assert "Run 'rrt tree --snapshot'" in text
    assert "Run 'rrt docs map'" in text
    for name in ("check-tree", "check-docs-map"):
        block = re.split(r"\n  (?=\S)", text.split(f"  {name}:\n", 1)[1], maxsplit=1)[0]
        assert 'default: "false"' in block


def test_hook_docs_state_driver_config_is_per_clone() -> None:
    doc = hooks.PRE_COMMIT_DOC
    assert ".git/config" in doc
    assert "Every\nclone must run" in doc
    assert "falls back to its normal text merge" in doc
    assert 'echo ".rrt/tree.lock.toml' not in doc


def test_hook_docstring_table_lists_new_hooks_and_current_snapshot_flag() -> None:
    doc = hooks.PRE_COMMIT_DOC
    assert "`rrt-tree-update`" in doc
    assert "`rrt-hooks lock-merge`" in doc
    assert "rrt tree --lock" not in doc
    assert "rrt tree --snapshot" in doc


def test_hook_docs_promise_rare_conflicts_and_name_the_repair() -> None:
    doc = hooks.PRE_COMMIT_DOC
    assert "never conflict" not in doc
    assert "never conflicts" not in doc
    assert "rarely conflict" in doc
    assert "leave git's normal conflict" in doc
    assert "rrt tree --snapshot" in doc


def test_hook_docs_give_the_uvx_driver_for_pre_commit_users() -> None:
    doc = hooks.PRE_COMMIT_DOC
    assert "uvx --from repo-release-tools rrt-hooks lock-merge %O %A %B %P" in doc


# ---------------------------------------------------------------------------
# tree-board hook, manifest entry and action input
# ---------------------------------------------------------------------------

_BOARD_ENV = (
    "CI_MERGE_REQUEST_TARGET_BRANCH_SHA",
    "CI_MERGE_REQUEST_DIFF_BASE_SHA",
    "GITHUB_BASE_SHA",
    "GITHUB_EVENT_PATH",
)


@pytest.fixture
def board_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    """Return a repository with one commit, no remote and one staged undeclared root file."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in _BOARD_ENV:
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / "repo"
    root.mkdir()
    init_git_repo(root, branch="main")
    (root / "README.md").write_text("# demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=root, check=True)
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()
    (root / "NOTES.md").write_text("notes\n", encoding="utf-8")
    subprocess.run(["git", "add", "NOTES.md"], cwd=root, check=True)
    monkeypatch.chdir(root)
    return root, sha


def test_hook_tree_board_advisory_exits_zero_with_undeclared_file(
    board_repo: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    _root, base = board_repo

    assert hooks.main(["tree-board", "--staged", "--base", base]) == 0

    out = capsys.readouterr().out
    assert "NOTES.md" in out
    assert 'rrt tree declare NOTES.md "<purpose>"' in out


def test_hook_tree_board_strict_exits_one(
    board_repo: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    _root, base = board_repo

    assert hooks.main(["tree-board", "--staged", "--base", base, "--strict"]) == 1

    assert "NOTES.md" in capsys.readouterr().out


def test_manifest_hook_stays_advisory_when_the_config_sets_board_strict(
    board_repo: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    root, base = board_repo
    (root / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\n\n[tool.rrt]\n\n'
        '[[tool.rrt.version_targets]]\npath = "pyproject.toml"\nkind = "pep621"\n\n'
        "[tool.rrt.tree]\nboard_strict = true\n",
        encoding="utf-8",
    )
    argv = [*shlex.split(_manifest_entry("rrt-tree-board"))[1:], "--base", base]

    assert hooks.main(["tree-board", "--staged", "--base", base]) == 1
    capsys.readouterr()
    assert hooks.main(argv) == 0

    assert "NOTES.md" in capsys.readouterr().out


def test_hook_allow_unreachable_base_warns_and_exits_zero(
    board_repo: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert hooks.main(["tree-board", "--staged", "--allow-unreachable-base"]) == 0

    captured = capsys.readouterr()
    assert "continuing because --allow-unreachable-base is set" in captured.out + captured.err
    assert hooks.main(["tree-board", "--staged"]) == 1


def test_hook_runs_the_manifest_entry_in_a_clone_without_origin(
    board_repo: tuple[Path, str],
) -> None:
    entry = _manifest_entry("rrt-tree-board")

    assert hooks.main(shlex.split(entry)[1:]) == 0


def test_hook_parser_shares_cli_spec(capsys: pytest.CaptureFixture[str]) -> None:
    from repo_release_tools.cli import build_parser

    def options(argv: list[str], run: Callable[[list[str]], object]) -> set[str]:
        with pytest.raises(SystemExit):
            run(argv)
        return set(re.findall(r"(?<![\w-])--[a-z][a-z-]*", capsys.readouterr().out))

    hook = options(["tree-board", "--help"], hooks.main)
    cli = options(["tree", "board", "--help"], build_parser().parse_args)

    assert cli >= {"--base", "--strict", "--no-strict", "--json", "--markdown", "--staged"}
    assert hook == cli


def test_hook_parser_does_not_load_the_board_engine() -> None:
    code = (
        "import sys\n"
        "from repo_release_tools.workflow import hooks\n"
        "try:\n"
        "    hooks.main(['tree-board', '--help'])\n"
        "except SystemExit:\n"
        "    pass\n"
        "heavy = ('_tree_board', 'tree_board', '_tree_board_render', 'git_inspect', 'docs_map')\n"
        "loaded = [n for n in heavy if f'repo_release_tools.commands.{n}' in sys.modules]\n"
        "print(loaded)\n"
        "assert 'repo_release_tools.commands._tree_board_args' in sys.modules\n"
    )

    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "[]"


def test_hook_namespace_matches_the_cli_namespace(
    board_repo: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from repo_release_tools.cli import build_parser

    seen: list[argparse.Namespace] = []
    monkeypatch.setattr(tree_board, "cmd_tree_board", lambda args: seen.append(args) or 0)

    assert hooks.main(["tree-board"]) == 0

    cli = vars(build_parser().parse_args(["tree", "board"]))
    shared = {"base", "strict", "json", "markdown", "full", "staged", "allow_unreachable_base"}
    assert {key: vars(seen[0])[key] for key in shared} == {key: cli[key] for key in shared}


def _manifest_entry(hook_id: str) -> str:
    line = next(
        row for row in _manifest_block(hook_id).splitlines() if row.strip().startswith("entry:")
    )
    return line.split("entry:", 1)[1].strip()


def test_precommit_manifest_has_tree_board() -> None:
    block = _manifest_block("rrt-tree-board")

    assert "entry: rrt-hooks tree-board --staged --no-strict --allow-unreachable-base" in block
    assert "stages: [pre-commit]" in block
    assert "pass_filenames: false" in block
    assert "always_run: true" in block
    assert re.search(r"^  verbose: true$", block, re.MULTILINE)
    assert (
        "Does not block a commit for undeclared files or a missing base; "
        "invalid config or a git failure still fails."
    ) in " ".join(block.split())


def test_action_has_check_tree_board_input_and_step() -> None:
    text = (_REPO_ROOT / "action.yml").read_text(encoding="utf-8")
    block = re.split(r"\n  (?=\S)", text.split("  check-tree-board:\n", 1)[1], maxsplit=1)[0]

    assert 'default: "false"' in block
    assert "if: inputs.check-tree-board == 'true'" in text
    assert "tree-board --strict --markdown" in text
    assert "GITHUB_STEP_SUMMARY" in text
    assert "rrt-tree-board.md" in text


def test_hook_docs_list_the_tree_board_hook() -> None:
    assert "| `rrt-tree-board` | pre-commit |" in hooks.PRE_COMMIT_DOC


def test_tree_board_hook_docs_explain_why_the_manifest_is_verbose() -> None:
    assert "`verbose: true`" in hooks.PRE_COMMIT_DOC

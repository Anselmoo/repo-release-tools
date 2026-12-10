"""Tests for the tracked-path, write-on-change tree snapshot and check."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest
from repo_fixtures import init_git_repo

from repo_release_tools.commands import tree
from repo_release_tools.state import hash_content, tree_lock_path, tree_lock_sort_key
from repo_release_tools.workflow import git

LOCK_REL = Path(".rrt") / "tree.lock.toml"


def _args(**overrides: object) -> argparse.Namespace:
    values: dict[str, object] = {
        "format": "classic",
        "max_depth": None,
        "dirs_only": False,
        "show_hidden": False,
        "root": ".",
        "inject": None,
        "anchor": None,
        "dry_run": False,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def _write(root: Path, rel: str, text: str = "x\n") -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def _repo(tmp_path: Path, files: list[str]) -> Path:
    init_git_repo(tmp_path)
    for rel in files:
        _write(tmp_path, rel)
    _git(tmp_path, "add", "-A")
    return tmp_path


def _lock_paths(root: Path) -> list[str]:
    data = tomllib.loads((root / LOCK_REL).read_text(encoding="utf-8"))
    paths: list[str] = data["snapshot"]["paths"]
    return paths


def test_tracked_paths_lists_index_entries(tmp_path: Path) -> None:
    _repo(tmp_path, ["a.py", "src/b.py"])
    _write(tmp_path, "untracked.txt")
    assert git.tracked_paths(tmp_path) == {"a.py", "src/b.py"}


def test_tracked_paths_none_outside_git(tmp_path: Path) -> None:
    assert git.tracked_paths(tmp_path) is None


def test_snapshot_ignores_untracked_and_ignored_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo(tmp_path, ["a.py", ".gitignore"])
    (tmp_path / ".gitignore").write_text(".venv/\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    monkeypatch.chdir(tmp_path)

    assert tree.cmd_tree(_args(snapshot=True)) == 0
    assert "Tree snapshot written to .rrt/tree.lock.toml (1 entries)" in capsys.readouterr().out
    before = (tmp_path / LOCK_REL).read_bytes()

    _write(tmp_path, "untracked.txt")
    _write(tmp_path, ".venv/x")
    assert tree.cmd_tree(_args(snapshot=True)) == 0

    assert "Tree snapshot already up to date (1 entries)" in capsys.readouterr().out
    assert (tmp_path / LOCK_REL).read_bytes() == before


def test_snapshot_lock_has_schema_and_no_volatile_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo(tmp_path, ["a.py"])
    monkeypatch.chdir(tmp_path)
    assert tree.cmd_tree(_args(snapshot=True)) == 0

    data = tomllib.loads((tmp_path / LOCK_REL).read_text(encoding="utf-8"))
    assert data == {"meta": {"schema": 2}, "snapshot": {"paths": ["a.py"]}}


def test_snapshot_includes_staged_new_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repo(tmp_path, ["a.py"])
    monkeypatch.chdir(tmp_path)
    tree.cmd_tree(_args(snapshot=True))

    _write(tmp_path, "new.py")
    _git(tmp_path, "add", "new.py")
    tree.cmd_tree(_args(snapshot=True))

    assert _lock_paths(tmp_path) == sorted(["a.py", "new.py"], key=tree_lock_sort_key)


def test_snapshot_from_subdirectory_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repo(tmp_path, ["top.py", "src/app.py", "src/pkg/mod.py"])
    _write(tmp_path, "src/loose.py")
    monkeypatch.chdir(tmp_path)

    assert tree.cmd_tree(_args(snapshot=True, root="src")) == 0

    lock = tmp_path / "src" / LOCK_REL
    data = tomllib.loads(lock.read_text(encoding="utf-8"))
    assert data["snapshot"]["paths"] == sorted(["app.py", "pkg/mod.py"], key=tree_lock_sort_key)


def test_max_depth_keeps_directories_with_deep_tracked_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo(tmp_path, ["a/b/c.py"])
    _write(tmp_path, "empty/.keep-not-tracked-dir/x")
    monkeypatch.chdir(tmp_path)

    assert tree.cmd_tree(_args(snapshot=True, max_depth=1)) == 0

    assert _lock_paths(tmp_path) == ["a/"]


def test_snapshot_lists_leaves_only_and_counts_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo(tmp_path, ["d/x", "d/y", "top.py"])
    monkeypatch.chdir(tmp_path)

    assert tree.cmd_tree(_args(snapshot=True)) == 0

    assert _lock_paths(tmp_path) == sorted(["d/x", "d/y", "top.py"], key=tree_lock_sort_key)
    assert "Tree snapshot written to .rrt/tree.lock.toml (3 entries)" in capsys.readouterr().out


def test_check_passes_for_a_lock_that_still_lists_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo(tmp_path, ["d/x"])
    (tmp_path / ".rrt").mkdir()
    (tmp_path / LOCK_REL).write_text(
        '[meta]\nschema = 2\n\n[snapshot]\npaths = ["d/", "d/x"]\n', encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)

    assert tree.cmd_tree(_args(check=True, strict=True)) == 0


def test_snapshot_rewrites_a_lock_that_lists_directories_as_leaves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo(tmp_path, ["d/x"])
    (tmp_path / ".rrt").mkdir()
    (tmp_path / LOCK_REL).write_text(
        '[meta]\nschema = 2\n\n[snapshot]\npaths = ["d/", "d/x"]\n', encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)

    assert tree.cmd_tree(_args(snapshot=True)) == 0

    assert _lock_paths(tmp_path) == ["d/x"]


def test_dirs_only_snapshot_lists_tracked_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo(tmp_path, ["a/b/c.py", "top.py"])
    (tmp_path / "ghost").mkdir()
    monkeypatch.chdir(tmp_path)

    assert tree.cmd_tree(_args(snapshot=True, dirs_only=True)) == 0

    assert _lock_paths(tmp_path) == ["a/b/"]


def test_check_reports_added_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo(tmp_path, ["a.py"])
    monkeypatch.chdir(tmp_path)
    tree.cmd_tree(_args(snapshot=True))
    capsys.readouterr()

    _write(tmp_path, "added.py")
    _git(tmp_path, "add", "added.py")

    assert tree.cmd_tree(_args(check=True, strict=True)) == 1
    captured = capsys.readouterr()
    assert "+ added.py" in captured.out + captured.err


def test_check_passes_when_only_untracked_files_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo(tmp_path, ["a.py"])
    monkeypatch.chdir(tmp_path)
    tree.cmd_tree(_args(snapshot=True))
    _write(tmp_path, "scratch.txt")
    capsys.readouterr()

    assert tree.cmd_tree(_args(check=True, strict=True)) == 0
    out = capsys.readouterr().out
    assert "No tree structure drift detected." in out
    assert "legacy format" not in out


def test_check_legacy_lock_passes_with_migration_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo(tmp_path, ["a.py", "src/b.py"])
    _write(tmp_path, "untracked.txt")
    monkeypatch.chdir(tmp_path)
    entries = tree._build_entries(
        tmp_path,
        root=tmp_path,
        repo_root=git.repository_root(tmp_path),
        depth=1,
        max_depth=None,
        dirs_only=False,
        show_hidden=False,
        ignore_cache={},
        warnings=[],
    )
    lock = tree_lock_path(tmp_path)
    lock.parent.mkdir()
    lock.write_text(
        "[meta]\n"
        'generated_at = "2026-01-01T00:00:00+00:00"\n'
        'rrt_version = "1.0.0"\n'
        "\n"
        "[snapshot]\n"
        f"entry_count = {tree._entry_count(entries)}\n"
        f'tree_hash = "{hash_content(tree._canonical_entry_repr(entries))}"\n',
        encoding="utf-8",
    )

    assert tree.cmd_tree(_args(check=True, strict=True)) == 0

    out = capsys.readouterr().out
    assert "No tree structure drift detected." in out
    assert (
        "Lock uses the legacy format; run 'rrt tree --snapshot' to migrate to the mergeable format."
        in out
    )


def test_check_legacy_lock_drift_appends_manifest_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo(tmp_path, ["a.py"])
    monkeypatch.chdir(tmp_path)
    lock = tree_lock_path(tmp_path)
    lock.parent.mkdir()
    lock.write_text(
        '[meta]\ngenerated_at = "x"\n\n[snapshot]\nentry_count = 9\ntree_hash = "sha256:old"\n',
        encoding="utf-8",
    )
    called: list[bool] = []
    monkeypatch.setattr(tree, "_append_manifest_diff_summary", lambda *a, **k: called.append(True))

    assert tree.cmd_tree(_args(check=True, strict=True)) == 1
    assert called == [True]


def test_check_legacy_lock_with_drift_also_prints_the_migration_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo(tmp_path, ["a.py"])
    monkeypatch.chdir(tmp_path)
    lock = tree_lock_path(tmp_path)
    lock.parent.mkdir()
    lock.write_text(
        '[meta]\ngenerated_at = "x"\n\n[snapshot]\nentry_count = 9\ntree_hash = "sha256:old"\n',
        encoding="utf-8",
    )

    assert tree.cmd_tree(_args(check=True, strict=True)) == 1

    captured = capsys.readouterr()
    assert "Tree structure drift detected" in captured.err
    assert "Lock uses the legacy format; run 'rrt tree --snapshot' to migrate" in captured.out


def test_check_schema2_drift_does_not_print_the_migration_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo(tmp_path, ["a.py"])
    monkeypatch.chdir(tmp_path)
    tree.cmd_tree(_args(snapshot=True))
    _write(tmp_path, "b.py")
    _git(tmp_path, "add", "b.py")
    capsys.readouterr()

    assert tree.cmd_tree(_args(check=True, strict=True)) == 1

    captured = capsys.readouterr()
    assert "legacy format" not in captured.out + captured.err


@pytest.mark.parametrize("mode", ["snapshot", "check"])
def test_warns_when_git_ls_files_fails_inside_a_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
) -> None:
    _repo(tmp_path, ["a.py"])
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(git, "tracked_paths", lambda repo_root: None)

    tree.cmd_tree(_args(**{mode: True}))

    captured = capsys.readouterr()
    assert "git ls-files failed; lock uses the filesystem walk" in captured.out + captured.err


def test_no_ls_files_warning_outside_a_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(tmp_path, "a.py")
    monkeypatch.chdir(tmp_path)

    assert tree.cmd_tree(_args(snapshot=True)) == 0

    captured = capsys.readouterr()
    assert "git ls-files failed" not in captured.out + captured.err


def test_check_schema2_drift_skips_manifest_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo(tmp_path, ["a.py"])
    monkeypatch.chdir(tmp_path)
    tree.cmd_tree(_args(snapshot=True))
    _write(tmp_path, "b.py")
    _git(tmp_path, "add", "b.py")
    called: list[bool] = []
    monkeypatch.setattr(tree, "_append_manifest_diff_summary", lambda *a, **k: called.append(True))

    assert tree.cmd_tree(_args(check=True, strict=True)) == 1
    assert called == []


def test_non_git_directory_uses_filesystem_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path, "a.py")
    _write(tmp_path, "pkg/b.py")
    _write(tmp_path, ".hidden")
    monkeypatch.chdir(tmp_path)

    assert tree.cmd_tree(_args(snapshot=True)) == 0

    assert _lock_paths(tmp_path) == sorted(["a.py", "pkg/b.py"], key=tree_lock_sort_key)


def test_lock_paths_gitlink_directory_is_kept() -> None:
    entries: list[tree.TreeEntry] = [("vendor", True, [("inner.py", False, None)])]
    root = Path("/repo")
    kept = tree._lock_paths(entries, root=root, repo_root=root, tracked={"vendor"})
    assert kept == ["vendor/"]


def test_lock_paths_without_tracked_keeps_everything() -> None:
    entries: list[tree.TreeEntry] = [("d", True, [("f", False, None)]), ("g", False, None)]
    root = Path("/repo")
    assert tree._lock_paths(entries, root=root, repo_root=None, tracked=None) == ["d/f", "g"]
    assert tree._lock_paths(entries, root=root, repo_root=root, tracked=None) == ["d/f", "g"]


def test_lock_paths_root_outside_repo_keeps_everything() -> None:
    entries: list[tree.TreeEntry] = [("f", False, None)]
    kept = tree._lock_paths(
        entries, root=Path("/elsewhere"), repo_root=Path("/repo"), tracked=set()
    )
    assert kept == ["f"]


def test_tracked_paths_none_when_git_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _boom(*_a: object, **_k: object) -> object:
        raise FileNotFoundError("git")

    monkeypatch.setattr(subprocess, "run", _boom)
    assert git.tracked_paths(tmp_path) is None


def _fake_ls_files(stdout: bytes) -> object:
    def _run(cmd: list[str], **_k: object) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr=b"")

    return _run


def test_tracked_paths_decodes_non_utf8_with_surrogateescape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(subprocess, "run", _fake_ls_files(b"caf\xe9.txt\0ok.py\0"))
    assert git.tracked_paths(tmp_path) == {os.fsdecode(b"caf\xe9.txt"), "ok.py"}


def test_lock_paths_drops_non_utf8_names_with_warning(tmp_path: Path) -> None:
    bad = os.fsdecode(b"caf\xe9.txt")
    entries: list[tree.TreeEntry] = [("ok.py", False, None), (bad, False, None)]
    warnings: list[str] = []

    kept = tree._lock_paths(
        entries, root=tmp_path, repo_root=tmp_path, tracked={"ok.py", bad}, warnings=warnings
    )

    assert kept == ["ok.py"]
    assert warnings == [
        "Skipped 1 path(s) with non-UTF-8 names; they cannot be stored in the tree lock."
    ]


def test_lock_paths_non_utf8_without_warnings_sink_is_dropped(tmp_path: Path) -> None:
    entries: list[tree.TreeEntry] = [(os.fsdecode(b"x\xff"), False, None)]
    assert tree._lock_paths(entries, root=tmp_path, repo_root=None, tracked=None) == []


def test_snapshot_survives_tracked_non_utf8_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo(tmp_path, ["a.py"])
    bad = os.fsdecode(b"caf\xe9.txt")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(git, "tracked_paths", lambda _root: {"a.py", bad})
    monkeypatch.setattr(
        tree,
        "_build_entries",
        lambda *a, **k: [("a.py", False, None), (bad, False, None)],
    )

    assert tree.cmd_tree(_args(snapshot=True)) == 0

    assert _lock_paths(tmp_path) == ["a.py"]
    assert "Skipped 1 path(s) with non-UTF-8 names" in capsys.readouterr().out
    assert tree.cmd_tree(_args(check=True, strict=True)) == 0


_TREE_FIX = "Fix: rrt tree --snapshot (rewrites: .rrt/tree.lock.toml)"


def _drifted_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repo(tmp_path, ["a.py"])
    monkeypatch.chdir(tmp_path)
    tree.cmd_tree(_args(snapshot=True))
    _write(tmp_path, "added.py")
    _git(tmp_path, "add", "added.py")


@pytest.mark.parametrize(("strict", "rc"), [(True, 1), (False, 0)])
def test_check_json_failure_is_one_object_and_keeps_exit_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    strict: bool,
    rc: int,
) -> None:
    _drifted_repo(tmp_path, monkeypatch)
    capsys.readouterr()

    assert tree.cmd_tree(_args(check=True, strict=strict, json=True)) == rc

    payload = json.loads(capsys.readouterr().out)
    assert payload["check"] == "tree"
    assert payload["ok"] is False
    assert any("added.py" in problem for problem in payload["problems"])
    assert payload["fix"] == {
        "command": "rrt tree --snapshot",
        "touches": [".rrt/tree.lock.toml"],
    }


def test_check_json_pass_reports_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo(tmp_path, ["a.py"])
    monkeypatch.chdir(tmp_path)
    tree.cmd_tree(_args(snapshot=True))
    capsys.readouterr()

    assert tree.cmd_tree(_args(check=True, strict=True, json=True)) == 0

    assert json.loads(capsys.readouterr().out) == {
        "check": "tree",
        "ok": True,
        "problems": [],
        "fix": None,
    }


@pytest.mark.parametrize(("strict", "rc"), [(True, 1), (False, 0)])
def test_check_text_failure_prints_fix_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    strict: bool,
    rc: int,
) -> None:
    _drifted_repo(tmp_path, monkeypatch)
    capsys.readouterr()

    assert tree.cmd_tree(_args(check=True, strict=strict)) == rc

    err = capsys.readouterr().err
    assert err.count("Fix:") == 1
    assert _TREE_FIX in err


def test_check_fix_command_repeats_path_and_scope_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo(tmp_path, ["pkg/a.py", "pkg/sub/b.py"])
    monkeypatch.chdir(tmp_path)
    scoped = {"root": "pkg", "max_depth": 2, "dirs_only": True, "show_hidden": True}
    tree.cmd_tree(_args(snapshot=True, **scoped))
    _write(tmp_path, "pkg/other/c.py")
    _git(tmp_path, "add", "pkg/other/c.py")
    capsys.readouterr()

    assert tree.cmd_tree(_args(check=True, strict=True, json=True, **scoped)) == 1

    payload = json.loads(capsys.readouterr().out)
    assert payload["fix"]["command"] == (
        "rrt tree --snapshot --root pkg --max-depth 2 --dirs-only --show-hidden"
    )
    assert payload["fix"]["touches"] == ["pkg/.rrt/tree.lock.toml"]


def test_check_fix_command_quotes_path_with_spaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo(tmp_path, ["my dir/a.py"])
    monkeypatch.chdir(tmp_path)
    tree.cmd_tree(_args(snapshot=True, root="my dir"))
    _write(tmp_path, "my dir/b.py")
    _git(tmp_path, "add", "my dir/b.py")
    capsys.readouterr()

    assert tree.cmd_tree(_args(check=True, strict=True, json=True, root="my dir")) == 1

    command = json.loads(capsys.readouterr().out)["fix"]["command"]
    assert command == "rrt tree --snapshot --root 'my dir'"


def test_check_positional_path_is_used_in_fix_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo(tmp_path, ["pkg/a.py"])
    monkeypatch.chdir(tmp_path)
    tree.cmd_tree(_args(snapshot=True, path="pkg"))
    _write(tmp_path, "pkg/b.py")
    _git(tmp_path, "add", "pkg/b.py")
    capsys.readouterr()

    assert tree.cmd_tree(_args(check=True, strict=True, json=True, path="pkg")) == 1

    command = json.loads(capsys.readouterr().out)["fix"]["command"]
    assert command == "rrt tree --snapshot --root pkg"


def test_json_without_check_is_inert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo(tmp_path, ["a.py"])
    monkeypatch.chdir(tmp_path)

    assert tree.cmd_tree(_args(snapshot=True, json=True)) == 0

    assert "Tree snapshot written" in capsys.readouterr().out


def test_hook_tree_check_namespace_without_json_prints_fix_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from repo_release_tools.workflow.hooks import main as hooks_main

    _drifted_repo(tmp_path, monkeypatch)
    capsys.readouterr()

    assert hooks_main(["tree-check"]) == 1

    assert _TREE_FIX in capsys.readouterr().err


def _json_error(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    """Parse all of stdout as one error object and check its fixed fields."""
    payload = json.loads(capsys.readouterr().out)
    assert payload["check"] == "tree"
    assert payload["ok"] is False
    assert payload["fix"] is None
    return payload


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"inject": "README.md"}, "--inject and --anchor must be used together."),
        ({"root": "nonexistent-dir"}, "Root path does not exist"),
        ({"root": "a-file.txt"}, "Root path is not a directory"),
    ],
)
def test_check_json_early_errors_emit_one_object(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    overrides: dict[str, object],
    expected: str,
) -> None:
    (tmp_path / "a-file.txt").write_text("x", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert tree.cmd_tree(_args(check=True, json=True, **overrides)) == 1

    problems = _json_error(capsys)["problems"]
    assert isinstance(problems, list)
    assert expected in problems[0]


def test_check_json_strict_empty_dirs_emits_one_object(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo(tmp_path, ["a.py"])
    (tmp_path / "src" / "icons").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)

    rc = tree.cmd_tree(_args(check=True, json=True, strict_empty_dirs=True))

    assert rc == 1
    problems = _json_error(capsys)["problems"]
    assert isinstance(problems, list)
    assert "src/icons" in problems[0]


def test_check_json_fix_empty_dirs_emits_one_object(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo(tmp_path, ["a.py"])
    (tmp_path / "src" / "icons").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("builtins.input", lambda *_: "n")

    rc = tree.cmd_tree(_args(check=True, json=True, fix_empty_dirs=True, dry_run=True, yes=True))

    payload = json.loads(capsys.readouterr().out)
    assert payload["check"] == "tree"
    assert payload["ok"] is (rc == 0)


def test_check_json_fix_empty_dirs_failure_reports_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo(tmp_path, ["a.py"])
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("repo_release_tools.commands._tree_fix.fix_empty_dirs", lambda *a, **k: 3)

    assert tree.cmd_tree(_args(check=True, json=True, fix_empty_dirs=True)) == 3

    problems = _json_error(capsys)["problems"]
    assert isinstance(problems, list)
    assert "fix-empty-dirs" in problems[0]


def test_snapshot_with_check_and_json_emits_ok_object(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo(tmp_path, ["a.py"])
    monkeypatch.chdir(tmp_path)

    assert tree.cmd_tree(_args(snapshot=True, check=True, json=True)) == 0

    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"check": "tree", "ok": True, "problems": [], "fix": None}
    assert "Tree snapshot written" in captured.err


_CONFLICTED = "<<<<<<< HEAD\n[meta]\nschema = 2\n=======\n[meta]\nschema = 1\n>>>>>>> branch\n"


def _conflicted_tree_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _repo(tmp_path, ["a.py"])
    monkeypatch.chdir(tmp_path)
    tree.cmd_tree(_args(snapshot=True))
    lock = tmp_path / LOCK_REL
    lock.write_text(_CONFLICTED, encoding="utf-8")
    return lock


@pytest.mark.parametrize(("strict", "rc"), [(True, 1), (False, 0)])
def test_check_unreadable_lock_text_reports_fix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    strict: bool,
    rc: int,
) -> None:
    _conflicted_tree_lock(tmp_path, monkeypatch)
    capsys.readouterr()

    assert tree.cmd_tree(_args(check=True, strict=strict)) == rc

    err = capsys.readouterr().err
    assert "Lock file .rrt/tree.lock.toml is unreadable (merge conflict markers?)" in err
    assert err.count("Fix:") == 1
    assert _TREE_FIX in err


def test_check_unreadable_lock_json_reports_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _conflicted_tree_lock(tmp_path, monkeypatch)
    capsys.readouterr()

    assert tree.cmd_tree(_args(check=True, strict=True, json=True)) == 1

    assert json.loads(capsys.readouterr().out) == {
        "check": "tree",
        "ok": False,
        "problems": ["Lock file .rrt/tree.lock.toml is unreadable (merge conflict markers?)"],
        "fix": {"command": "rrt tree --snapshot", "touches": [".rrt/tree.lock.toml"]},
    }


def test_check_non_utf8_lock_is_reported_as_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    lock = _conflicted_tree_lock(tmp_path, monkeypatch)
    lock.write_bytes(b"\xff\xfe\x00 not utf-8")
    capsys.readouterr()

    assert tree.cmd_tree(_args(check=True, strict=True, json=True)) == 1

    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert "is unreadable" in payload["problems"][0]


def test_snapshot_repairs_conflicted_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    lock = _conflicted_tree_lock(tmp_path, monkeypatch)

    assert tree.cmd_tree(_args(snapshot=True)) == 0

    assert "<<<<<<<" not in lock.read_text(encoding="utf-8")
    assert _lock_paths(tmp_path) == ["a.py"]
    capsys.readouterr()
    assert tree.cmd_tree(_args(check=True, strict=True)) == 0


def test_tree_docs_tell_users_to_migrate_on_the_default_branch_first() -> None:
    doc = tree.__doc__ or ""
    assert "Migrate on the default branch first, then merge it into open branches." in doc
    assert "uvx --from repo-release-tools rrt-hooks lock-merge %O %A %B %P" in doc


def test_batch_ignored_matches_byte_and_non_ascii_names_in_a_real_repo(tmp_path: Path) -> None:
    init_git_repo(tmp_path)
    _write(tmp_path, ".gitignore", "*.txt\n")
    byte_name = os.fsdecode(b"caf\xe9.txt")
    names = [byte_name, "café.txt", "plain.txt", "keep.py", "has space.txt"]

    ignored = tree._batch_ignored_by_git(names, repo_root=tmp_path)

    assert ignored == {byte_name, "café.txt", "plain.txt", "has space.txt"}


def _spy_tracked_paths(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    calls: list[Path] = []
    real = git.tracked_paths

    def spy(repo_root: Path) -> set[str] | None:
        calls.append(repo_root)
        return real(repo_root)

    monkeypatch.setattr(git, "tracked_paths", spy)
    return calls


@pytest.mark.parametrize("mode", ["render", "json", "output", "inject"])
def test_plain_rendering_and_inject_never_read_the_git_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    _repo(tmp_path, ["a.py", "sub/b.py"])
    (tmp_path / "doc.md").write_text(
        "<!-- rrt:auto:start:tree -->\n<!-- rrt:auto:end:tree -->\n", encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)
    calls = _spy_tracked_paths(monkeypatch)
    variants: dict[str, dict[str, object]] = {
        "render": {},
        "json": {"format": "json"},
        "output": {"output": str(tmp_path / "out.txt")},
        "inject": {"inject": "doc.md", "anchor": "tree"},
    }
    overrides = variants[mode]

    assert tree.cmd_tree(_args(**overrides)) == 0

    assert calls == []


@pytest.mark.parametrize("flag", ["snapshot", "check"])
def test_snapshot_and_check_read_the_git_index_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    _repo(tmp_path, ["a.py"])
    monkeypatch.chdir(tmp_path)
    if flag == "check":
        assert tree.cmd_tree(_args(snapshot=True)) == 0
    calls = _spy_tracked_paths(monkeypatch)

    assert tree.cmd_tree(_args(**{flag: True})) == 0

    assert len(calls) == 1


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
@pytest.mark.parametrize("snapshot_with_target", [True, False])
def test_tracked_symlink_is_a_leaf_whether_or_not_its_target_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, snapshot_with_target: bool
) -> None:
    _repo(tmp_path, ["a.py", "keep/b.py"])
    os.symlink("shared", tmp_path / "link")
    if snapshot_with_target:
        (tmp_path / "shared").mkdir()
    _git(tmp_path, "add", "link")
    monkeypatch.chdir(tmp_path)

    assert tree.cmd_tree(_args(snapshot=True)) == 0
    assert "link" in _lock_paths(tmp_path)
    assert "link/" not in _lock_paths(tmp_path)

    if snapshot_with_target:
        (tmp_path / "shared").rmdir()
    else:
        (tmp_path / "shared").mkdir()
    assert tree.cmd_tree(_args(check=True, strict=True)) == 0


def _lock_made_a_directory(lock: Path) -> None:
    lock.unlink()
    lock.mkdir()


def test_check_lock_that_cannot_be_opened_is_one_json_failure_without_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _lock_made_a_directory(_conflicted_tree_lock(tmp_path, monkeypatch))
    capsys.readouterr()

    assert tree.cmd_tree(_args(check=True, strict=True, json=True)) == 1

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["check"] == "tree"
    assert payload["ok"] is False
    assert payload["fix"] is None
    assert len(payload["problems"]) == 1
    assert payload["problems"][0].startswith("Lock file .rrt/tree.lock.toml cannot be read:")
    assert "Fix:" not in captured.err


@pytest.mark.skipif(
    os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="chmod 000 does not block this user",
)
def test_check_permission_denied_lock_is_one_json_failure_without_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    lock = _conflicted_tree_lock(tmp_path, monkeypatch)
    lock.chmod(0)
    capsys.readouterr()

    try:
        assert tree.cmd_tree(_args(check=True, strict=False, json=True)) == 0
    finally:
        lock.chmod(0o644)

    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["fix"] is None
    assert "Permission denied" in payload["problems"][0]


def test_check_text_for_a_lock_that_cannot_be_opened_prints_no_fix_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _lock_made_a_directory(_conflicted_tree_lock(tmp_path, monkeypatch))
    capsys.readouterr()

    assert tree.cmd_tree(_args(check=True, strict=True)) == 1

    err = capsys.readouterr().err
    assert "Lock file .rrt/tree.lock.toml cannot be read:" in err
    assert "Fix:" not in err


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_dirs_only_leaves_a_symlink_to_a_directory_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo(tmp_path, ["pkg/a.py"])
    (tmp_path / "shared").mkdir()
    os.symlink("shared", tmp_path / "link")
    monkeypatch.chdir(tmp_path)

    assert tree.cmd_tree(_args(dirs_only=True, format="flat")) == 0

    out = capsys.readouterr().out
    assert "pkg" in out
    assert "link" not in out

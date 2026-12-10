"""`rrt git generated` lists the paths rrt owns in a repository."""

from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from repo_fixtures import init_git_repo

from repo_release_tools.commands import git_inspect
from repo_release_tools.workflow import git

_PYPROJECT = """\
[project]
name = "example"
version = "0.1.0"

[tool.rrt]

[[tool.rrt.version_targets]]
path = "pyproject.toml"
kind = "pep621"
{extra}
"""


def _repo(tmp_path: Path, *, extra: str = "", commit: bool = True) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    init_git_repo(root, branch="main")
    (root / "pyproject.toml").write_text(_PYPROJECT.format(extra=extra))
    (root / "HANDOFF.md").write_text("head: one\n")
    (root / "app.py").write_text("print('one')\n")
    if commit:
        subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-q", "-m", "init"], cwd=root, check=True, capture_output=True
        )
    return root


def _run(*, as_json: bool = False) -> int:
    return git_inspect.cmd_generated(argparse.Namespace(verbose=0, json=as_json))


def _json(capsys: pytest.CaptureFixture[str]) -> dict[str, object]:
    out = capsys.readouterr().out
    assert out.count("\n") == 1
    loaded = json.loads(out)
    assert isinstance(loaded, dict)
    return loaded


def test_lists_only_tracked_paths_matching_a_pattern(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(tmp_path, extra='\n[tool.rrt.git]\ngenerated = ["*.md", "gen/**"]\n')
    (root / "gen").mkdir()
    (root / "gen" / "b.txt").write_text("b\n")
    (root / "gen" / "a.txt").write_text("a\n")
    subprocess.run(["git", "add", "gen"], cwd=root, check=True, capture_output=True)
    (root / "UNTRACKED.md").write_text("not tracked\n")
    monkeypatch.chdir(root)

    assert _run() == 0

    assert capsys.readouterr().out == "HANDOFF.md\ngen/a.txt\ngen/b.txt\n"


def test_no_patterns_and_no_state_prints_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(tmp_path)
    monkeypatch.chdir(root)

    assert _run() == 0

    assert capsys.readouterr().out == ""


def test_lock_files_are_listed_with_source_rrt_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(tmp_path)
    (root / ".rrt").mkdir()
    (root / ".rrt" / "tree.lock.toml").write_text("a = 1\n")
    (root / ".rrt" / "docs_map.lock.toml").write_text("a = 1\n")
    (root / ".rrt" / "notes.txt").write_text("not toml\n")
    monkeypatch.chdir(root)

    assert _run(as_json=True) == 0

    assert _json(capsys)["paths"] == [
        {"path": ".rrt/docs_map.lock.toml", "source": "rrt-lock"},
        {"path": ".rrt/tree.lock.toml", "source": "rrt-lock"},
    ]


def test_docs_map_targets_are_listed_when_they_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(
        tmp_path,
        extra='\n[tool.rrt.docs.map]\nroot = "src"\nfile_name = "PURPOSE.md"\n',
    )
    for name in ("alpha", "beta"):
        (root / "src" / name).mkdir(parents=True)
        (root / "src" / name / "m.py").write_text("x = 1\n")
    (root / "src" / "alpha" / "PURPOSE.md").write_text("purpose\n")
    monkeypatch.chdir(root)

    assert _run(as_json=True) == 0

    assert _json(capsys)["paths"] == [{"path": "src/alpha/PURPOSE.md", "source": "docs-map"}]


def test_docs_map_without_config_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(tmp_path)
    (root / "src" / "alpha").mkdir(parents=True)
    (root / "src" / "alpha" / "m.py").write_text("x = 1\n")
    (root / "src" / "alpha" / "README.md").write_text("purpose\n")
    monkeypatch.chdir(root)

    assert _run() == 0

    assert capsys.readouterr().out == ""


def test_json_shape_is_exact_and_sorted_by_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(
        tmp_path,
        extra=(
            '\n[tool.rrt.git]\ngenerated = ["HANDOFF.md"]\n\n[tool.rrt.docs.map]\nroot = "src"\n'
        ),
    )
    (root / ".rrt").mkdir()
    (root / ".rrt" / "tree.lock.toml").write_text("a = 1\n")
    (root / "src" / "alpha").mkdir(parents=True)
    (root / "src" / "alpha" / "m.py").write_text("x = 1\n")
    (root / "src" / "alpha" / "README.md").write_text("purpose\n")
    monkeypatch.chdir(root)

    assert _run(as_json=True) == 0

    assert _json(capsys) == {
        "patterns": ["HANDOFF.md"],
        "paths": [
            {"path": ".rrt/tree.lock.toml", "source": "rrt-lock"},
            {"path": "HANDOFF.md", "source": "git.generated"},
            {"path": "src/alpha/README.md", "source": "docs-map"},
        ],
    }


def test_json_with_no_config_has_empty_patterns_and_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "bare"
    root.mkdir()
    init_git_repo(root, branch="main")
    monkeypatch.chdir(root)

    assert _run(as_json=True) == 0

    assert _json(capsys) == {"patterns": [], "paths": []}


def test_path_matching_several_sources_appears_once_with_first_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(
        tmp_path,
        extra=(
            '\n[tool.rrt.git]\ngenerated = [".rrt/*.toml", "src/**/README.md"]\n'
            '\n[tool.rrt.docs.map]\nroot = "src"\n'
        ),
    )
    (root / ".rrt").mkdir()
    (root / ".rrt" / "tree.lock.toml").write_text("a = 1\n")
    (root / "src" / "alpha").mkdir(parents=True)
    (root / "src" / "alpha" / "m.py").write_text("x = 1\n")
    (root / "src" / "alpha" / "README.md").write_text("purpose\n")
    subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
    monkeypatch.chdir(root)

    assert _run(as_json=True) == 0

    assert _json(capsys)["paths"] == [
        {"path": ".rrt/tree.lock.toml", "source": "git.generated"},
        {"path": "src/alpha/README.md", "source": "git.generated"},
    ]


def test_lock_file_wins_over_docs_map_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(
        tmp_path,
        extra='\n[tool.rrt.docs.map]\nroot = ".rrt"\nfile_name = "tree.lock.toml"\n',
    )
    (root / ".rrt").mkdir()
    (root / ".rrt" / "tree.lock.toml").write_text("a = 1\n")
    (root / ".rrt" / "m.py").write_text("x = 1\n")
    monkeypatch.chdir(root)

    assert _run(as_json=True) == 0

    assert _json(capsys)["paths"] == [{"path": ".rrt/tree.lock.toml", "source": "rrt-lock"}]


def test_outside_a_git_repository_exits_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))

    assert _run(as_json=True) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "is not inside a Git work tree." in captured.err


def test_invalid_config_exits_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(tmp_path, extra='\n[tool.rrt.git]\ngenerated = "not-a-list"\n')
    monkeypatch.chdir(root)

    assert _run() == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.strip()


def test_git_failure_exits_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(tmp_path, extra='\n[tool.rrt.git]\ngenerated = ["*.md"]\n')
    monkeypatch.chdir(root)

    def boom(*_args: object, **_kwargs: object) -> list[str]:
        raise RuntimeError("git ls-files failed")

    monkeypatch.setattr(git, "tracked_paths_matching", boom)

    assert _run() == 1

    assert "git ls-files failed" in capsys.readouterr().err


def test_tracked_paths_matching_raises_when_git_fails(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="git ls-files"):
        git.tracked_paths_matching(tmp_path, ["*.md"])


def test_tracked_paths_matching_raises_when_git_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing(*_args: object, **_kwargs: object) -> object:
        raise FileNotFoundError("git")

    monkeypatch.setattr(subprocess, "run", missing)

    with pytest.raises(RuntimeError, match="could not run"):
        git.tracked_paths_matching(tmp_path, ["*.md"])


def test_tracked_paths_matching_without_patterns_matches_nothing(tmp_path: Path) -> None:
    assert git.tracked_paths_matching(tmp_path, []) == []


def test_parser_registers_generated_subcommand_with_json_flag() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers()
    git_inspect.register_inspect(sub)

    args = parser.parse_args(["generated", "--json"])

    assert args.json is True
    assert args.handler is git_inspect.cmd_generated
    assert parser.parse_args(["generated"]).json is False


def test_options_default_without_attributes() -> None:
    opts = git_inspect.GeneratedOptions.from_args(argparse.Namespace())

    assert opts.verbose == 0
    assert opts.json is False


def test_config_file_without_rrt_section_is_treated_as_unconfigured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "plain"
    root.mkdir()
    init_git_repo(root, branch="main")
    (root / "pyproject.toml").write_text('[tool.other]\nkey = "value"\n')
    monkeypatch.chdir(root)

    assert _run(as_json=True) == 0

    assert _json(capsys) == {"patterns": [], "paths": []}


def test_subdirectory_run_matches_the_repository_root_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _repo(
        tmp_path,
        extra=(
            '\n[tool.rrt.git]\ngenerated = ["HANDOFF.md"]\n\n[tool.rrt.docs.map]\nroot = "src"\n'
        ),
    )
    (root / ".rrt").mkdir()
    (root / ".rrt" / "tree.lock.toml").write_text("a = 1\n")
    (root / "src" / "alpha").mkdir(parents=True)
    (root / "src" / "alpha" / "m.py").write_text("x = 1\n")
    (root / "src" / "alpha" / "README.md").write_text("purpose\n")
    monkeypatch.chdir(root)
    assert _run(as_json=True) == 0
    from_root = _json(capsys)

    monkeypatch.chdir(root / "src" / "alpha")
    assert _run(as_json=True) == 0
    from_subdirectory = _json(capsys)

    assert from_root["paths"] == [
        {"path": ".rrt/tree.lock.toml", "source": "rrt-lock"},
        {"path": "HANDOFF.md", "source": "git.generated"},
        {"path": "src/alpha/README.md", "source": "docs-map"},
    ]
    assert from_subdirectory == from_root


def test_repository_root_returns_none_outside_a_work_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))

    assert git.repository_root(tmp_path) is None


def test_repository_root_returns_none_when_git_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing(*_args: object, **_kwargs: object) -> object:
        raise FileNotFoundError("git")

    monkeypatch.setattr(subprocess, "run", missing)

    assert git.repository_root(tmp_path) is None


def test_tracked_paths_returns_none_when_git_fails(tmp_path: Path) -> None:
    assert git.tracked_paths(tmp_path) is None


def test_text_mode_writes_non_utf8_names_as_raw_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path)
    monkeypatch.chdir(root)
    name = os.fsdecode(b"odd-\xff.md")
    monkeypatch.setattr(git, "tracked_paths_matching", lambda *_a, **_k: [name])
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="utf-8"))

    assert _run() == 0

    assert raw.getvalue() == b"odd-\xff.md\n"


def test_text_mode_without_a_byte_buffer_never_raises_on_non_utf8_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path)
    monkeypatch.chdir(root)
    name = os.fsdecode(b"odd-\xff.md")
    monkeypatch.setattr(git, "tracked_paths_matching", lambda *_a, **_k: [name])
    stream = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stream)

    assert _run() == 0

    assert stream.getvalue() == "odd-�.md\n"

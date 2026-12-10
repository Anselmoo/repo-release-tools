"""`rrt git catch-up` plan, preview and refusal, against real repositories with a bare origin.

Conflict prediction, the merge and rebase states and the fetch are git behaviours,
so these tests drive git. Monkeypatching is limited to a git that lacks
``merge-tree --write-tree`` and to spying on the subprocess calls.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from repo_fixtures import init_git_repo

from repo_release_tools import cli
from repo_release_tools.commands import git_catch_up
from repo_release_tools.commands.git_catch_up import (
    CatchUpError,
    CatchUpOptions,
    CatchUpPlan,
    Owner,
    Regenerator,
    cmd_catch_up,
    owner_of,
    plan_catch_up,
    regenerators_for,
)
from repo_release_tools.config import MissingRrtConfigError, RrtConfig, load_config
from repo_release_tools.workflow import git

_PYPROJECT = """\
[project]
name = "x"
version = "0.1.0"

[tool.rrt]

[[tool.rrt.version_targets]]
path = "pyproject.toml"
kind = "pep621"

[tool.rrt.git]
generated = ["gen/**"]

[[tool.rrt.artifact_targets]]
path = "gen/api/**"
command = ["python", "tools/gen_api.py"]

[[tool.rrt.generated_assets]]
path = "gen/schema.json"
command = ["python", "tools/gen_schema.py"]
"""

_DOCS_MAP_CONFIG = _PYPROJECT + '\n[tool.rrt.docs.map]\nroot = "src"\n'


@pytest.fixture(autouse=True)
def _isolated_git(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Hide the user's git config, force unsigned commits and never open an editor."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_EDITOR", "true")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "commit.gpgsign")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "false")


def _git(cwd: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, check=check, capture_output=True, text=True)
    return result.stdout.strip()


def _commit(root: Path, files: dict[str, str], message: str) -> str:
    for rel, text in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD")


@dataclass(frozen=True)
class Rig:
    """A working clone on ``feat/x`` with a bare ``origin`` and a second clone to push from."""

    origin: Path
    work: Path
    other: Path

    def advance_origin(self, files: dict[str, str], message: str = "chore: upstream") -> None:
        """Commit *files* on ``main`` in the second clone and push them to origin."""
        _commit(self.other, files, message)
        _git(self.other, "push", "-q", "origin", "main")


def _build_rig(tmp_path: Path, pyproject: str = _PYPROJECT) -> Rig:
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "-q", "--bare", "-b", "main")
    work = tmp_path / "work"
    work.mkdir()
    init_git_repo(work, branch="main")
    _commit(work, {"pyproject.toml": pyproject, "README.md": "one\n", "gen/a.txt": "a\n"}, "init")
    _git(work, "remote", "add", "origin", str(origin))
    _git(work, "push", "-q", "-u", "origin", "main")
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", str(origin), str(other))
    _git(other, "config", "user.email", "t@example.com")
    _git(other, "config", "user.name", "Tester")
    _git(work, "switch", "-q", "-c", "feat/x")
    return Rig(origin=origin, work=work, other=other)


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Rig:
    built = _build_rig(tmp_path)
    monkeypatch.chdir(built.work)
    return built


def _readme_conflict(rig: Rig) -> None:
    """Edit ``README.md`` on both sides so the merge of origin/main conflicts."""
    rig.advance_origin({"README.md": "upstream\n"}, "docs: upstream readme")
    _commit(rig.work, {"README.md": "mine\n"}, "docs: local readme")


def _config(rig: Rig) -> RrtConfig:
    return load_config(rig.work)


def _args(*argv: str) -> argparse.Namespace:
    return cli.build_parser().parse_args(["git", "catch-up", *argv])


def _snapshot(root: Path) -> dict[str, str]:
    """Capture everything a preview must leave alone."""
    git_dir = root / ".git"
    return {
        "head": _git(root, "rev-parse", "HEAD"),
        "branch": _git(root, "branch", "--show-current"),
        "status": _git(root, "status", "--porcelain"),
        "index": _git(root, "ls-files", "-s"),
        "stash": _git(root, "stash", "list"),
        "merge_head": str((git_dir / "MERGE_HEAD").exists()),
        "readme": (root / "README.md").read_text(encoding="utf-8"),
    }


# ---------------------------------------------------------------------------
# workflow/git.py helpers
# ---------------------------------------------------------------------------


def test_predict_merge_conflicts_clean_and_conflicting(rig: Rig) -> None:
    rig.advance_origin({"other.txt": "o\n"})
    _commit(rig.work, {"README.md": "mine\n"}, "docs: local readme")
    _git(rig.work, "fetch", "-q", "origin")
    assert git.predict_merge_conflicts(rig.work, "HEAD", "origin/main") == []

    rig.advance_origin({"README.md": "upstream\n", "extra.txt": "e\n"}, "docs: upstream")
    _git(rig.work, "fetch", "-q", "origin")
    assert git.predict_merge_conflicts(rig.work, "HEAD", "origin/main") == ["README.md"]


def test_predict_merge_conflicts_lists_every_conflicted_path(rig: Rig) -> None:
    rig.advance_origin({"README.md": "up\n", "gen/a.txt": "up\n"})
    _commit(rig.work, {"README.md": "me\n", "gen/a.txt": "me\n"}, "docs: local")
    _git(rig.work, "fetch", "-q", "origin")
    found = git.predict_merge_conflicts(rig.work, "HEAD", "origin/main")
    assert found is not None
    assert sorted(found) == ["README.md", "gen/a.txt"]


def test_predict_merge_conflicts_does_not_touch_the_repository(rig: Rig) -> None:
    _readme_conflict(rig)
    _git(rig.work, "fetch", "-q", "origin")
    before = _snapshot(rig.work)
    assert git.predict_merge_conflicts(rig.work, "HEAD", "origin/main") == ["README.md"]
    assert _snapshot(rig.work) == before


def test_predict_merge_conflicts_unsupported_returns_none(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(cmd, 129, b"", b"usage: git merge-tree")

    monkeypatch.setattr(git.subprocess, "run", fake_run)
    assert git.predict_merge_conflicts(rig.work, "HEAD", "origin/main") is None


def test_predict_merge_conflicts_unknown_ref_is_none_not_a_conflict(rig: Rig) -> None:
    """git exits 1 with empty output for a ref it cannot merge; that is not a conflict."""
    assert git.predict_merge_conflicts(rig.work, "HEAD", "no-such-ref") is None


def test_predict_merge_conflicts_git_missing_is_none(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        raise FileNotFoundError("git")

    monkeypatch.setattr(git.subprocess, "run", boom)
    assert git.predict_merge_conflicts(rig.work, "HEAD", "origin/main") is None


def test_predict_merge_conflicts_rejects_option_like_refs(rig: Rig) -> None:
    with pytest.raises(ValueError, match="must not start with '-'"):
        git.predict_merge_conflicts(rig.work, "HEAD", "--strategy=ours")


def test_unmerged_paths_during_conflict(rig: Rig) -> None:
    assert git.unmerged_paths(rig.work) == []
    _readme_conflict(rig)
    _git(rig.work, "fetch", "-q", "origin")
    _git(rig.work, "merge", "--no-commit", "--no-ff", "origin/main", check=False)
    assert git.unmerged_paths(rig.work) == ["README.md"]


def test_unmerged_paths_failure_raises(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="git diff"):
        git.unmerged_paths(tmp_path)


# ---------------------------------------------------------------------------
# owner_of and regenerators_for
# ---------------------------------------------------------------------------


def test_owner_of_maps_every_source() -> None:
    sources = {
        "gen/a.txt": "git.generated",
        "docs/README.md": "docs-map",
        ".rrt/tree.lock.toml": "rrt-lock",
        "gen/both.txt": "git.generated",
    }
    expected = {
        ".rrt/tree.lock.toml": "tree-lock",
        ".rrt/gates.toml": "gates",
        ".rrt/artifacts.lock.toml": "artifacts-lock",
        ".rrt/drift.lock.toml": "drift-lock",
        ".rrt/health.lock.toml": "health-lock",
        ".rrt/docs.lock.toml": "rrt-state",
        ".rrt/docs_map.lock.toml": "rrt-state",
        ".rrt/nested/anything.json": "rrt-state",
        "docs/README.md": "docs-map",
        "gen/a.txt": "git-generated",
        "README.md": None,
        "src/.rrt/tree.lock.toml": None,
    }
    assert {path: owner_of(path, sources, None) for path in expected} == expected


def test_owner_of_falls_back_to_configured_patterns(rig: Rig) -> None:
    """A path that only the other side added is not tracked yet, but its pattern still claims it."""
    config = _config(rig)
    assert owner_of("gen/new.txt", {}, config) == "git-generated"
    assert owner_of("README.md", {}, config) is None
    assert owner_of("gen/new.txt", {}, None) is None


_ALL_OWNED: list[tuple[str, Owner]] = [
    ("gen/a.txt", "git-generated"),
    (".rrt/tree.lock.toml", "tree-lock"),
    (".rrt/gates.toml", "gates"),
    (".rrt/health.lock.toml", "health-lock"),
    (".rrt/drift.lock.toml", "drift-lock"),
    (".rrt/artifacts.lock.toml", "artifacts-lock"),
    ("docs/README.md", "docs-map"),
    (".rrt/docs.lock.toml", "rrt-state"),
]


def test_regenerators_order_and_always_run_set() -> None:
    every = {path for path, _ in _ALL_OWNED}
    conflicted = regenerators_for(_ALL_OWNED, None, conflicted=every)
    assert [item.owner for item in conflicted] == [
        "git-generated",
        "rrt-state",
        "docs-map",
        "artifacts-lock",
        "drift-lock",
        "health-lock",
        "gates",
        "tree-lock",
    ]
    assert {item.owner: item.argv for item in conflicted} == {
        "git-generated": None,
        "rrt-state": None,
        "docs-map": ("docs", "map"),
        "artifacts-lock": ("artifacts", "--snapshot"),
        "drift-lock": ("drift", "generate"),
        "health-lock": ("doctor", "--snapshot"),
        "gates": None,
        "tree-lock": ("tree", "--snapshot"),
    }

    quiet = regenerators_for(_ALL_OWNED, None, conflicted=set())
    assert quiet == [
        Regenerator("docs-map", ("docs", "map"), ("docs/README.md",)),
        Regenerator("tree-lock", ("tree", "--snapshot"), (".rrt/tree.lock.toml",)),
    ]


def test_regenerators_run_a_writer_only_for_its_own_conflict() -> None:
    plan = regenerators_for(_ALL_OWNED, None, conflicted={".rrt/drift.lock.toml"})
    assert [item.owner for item in plan] == ["docs-map", "drift-lock", "tree-lock"]
    gates = regenerators_for(_ALL_OWNED, None, conflicted={".rrt/gates.toml"})
    assert Regenerator("gates", None, (".rrt/gates.toml",)) in gates


def test_regenerators_skip_the_tree_lock_when_the_repository_has_none() -> None:
    owned: list[tuple[str, Owner]] = [("gen/a.txt", "git-generated")]
    assert regenerators_for(owned, None, conflicted=set()) == []


def test_regenerators_run_the_docs_map_when_it_is_configured(tmp_path: Path) -> None:
    root = tmp_path / "mapped"
    root.mkdir()
    _commit_config(root, _DOCS_MAP_CONFIG)
    config = load_config(root)
    assert regenerators_for([], config, conflicted=set()) == [
        Regenerator("docs-map", ("docs", "map"), ())
    ]
    assert regenerators_for([], None, conflicted=set()) == []


def _commit_config(root: Path, text: str) -> None:
    init_git_repo(root, branch="main")
    _commit(root, {"pyproject.toml": text}, "init")


def test_generated_path_with_artifact_command_gets_that_generator(rig: Rig) -> None:
    config = _config(rig)
    owned: list[tuple[str, Owner]] = [
        ("gen/api/a.json", "git-generated"),
        ("gen/api/b.json", "git-generated"),
        ("gen/schema.json", "git-generated"),
        ("gen/a.txt", "git-generated"),
    ]
    conflicted = {"gen/api/a.json", "gen/schema.json", "gen/a.txt"}
    plan = regenerators_for(owned, config, conflicted=conflicted)
    assert plan == [
        Regenerator("git-generated", None, ("gen/a.txt",)),
        Regenerator(
            "git-generated",
            ("python", "tools/gen_api.py"),
            ("gen/api/a.json", "gen/api/b.json"),
        ),
        Regenerator("git-generated", ("python", "tools/gen_schema.py"), ("gen/schema.json",)),
    ]


def test_generated_path_with_a_generator_is_untouched_without_a_conflict(rig: Rig) -> None:
    config = _config(rig)
    owned: list[tuple[str, Owner]] = [
        ("gen/api/a.json", "git-generated"),
        ("gen/a.txt", "git-generated"),
    ]
    assert regenerators_for(owned, config, conflicted=set()) == []


# ---------------------------------------------------------------------------
# plan_catch_up
# ---------------------------------------------------------------------------


def test_plan_reports_base_behind_and_clean_prediction(rig: Rig) -> None:
    rig.advance_origin({"other.txt": "o\n"})
    rig.advance_origin({"other2.txt": "o\n"})
    _commit(rig.work, {"mine.txt": "m\n"}, "feat: mine")
    plan = plan_catch_up(rig.work, CatchUpOptions(base=None, apply=False))
    assert isinstance(plan, CatchUpPlan)
    assert plan.base_ref == "origin/main"
    assert plan.behind == 2
    assert plan.base_sha == _git(rig.work, "rev-parse", "origin/main")
    assert plan.head_sha == _git(rig.work, "rev-parse", "HEAD")
    assert plan.root == rig.work.resolve()
    assert plan.predicted_conflicts == []
    assert plan.refused == []
    assert plan.notes == []
    assert ("gen/a.txt", "git-generated") in plan.owned


def test_plan_separates_owned_conflicts_from_refused(rig: Rig) -> None:
    rig.advance_origin({"README.md": "up\n", "gen/a.txt": "up\n"})
    _commit(rig.work, {"README.md": "me\n", "gen/a.txt": "me\n"}, "docs: local")
    plan = plan_catch_up(rig.work, CatchUpOptions(base=None, apply=False))
    assert plan.predicted_conflicts is not None
    assert sorted(plan.predicted_conflicts) == ["README.md", "gen/a.txt"]
    assert plan.refused == ["README.md"]
    assert Regenerator("git-generated", None, ("gen/a.txt",)) in plan.regenerators


def test_plan_notes_when_prediction_is_unavailable(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(git_catch_up.git, "predict_merge_conflicts", lambda *a, **k: None)
    plan = plan_catch_up(rig.work, CatchUpOptions(base=None, apply=False))
    assert plan.predicted_conflicts is None
    assert plan.refused == []
    assert plan.notes == ["conflict prediction unavailable (git < 2.38)"]


def test_plan_uses_the_configured_primary_remote(tmp_path: Path) -> None:
    config = _PYPROJECT.replace("[tool.rrt]\n", '[tool.rrt]\nprimary_remote = "upstream"\n', 1)
    rig = _build_rig(tmp_path, config)
    _git(rig.work, "remote", "rename", "origin", "upstream")
    rig.advance_origin({"other.txt": "o\n"})
    plan = plan_catch_up(rig.work, CatchUpOptions(base=None, apply=False))
    assert plan.base_ref == "upstream/main"
    assert plan.behind == 1


def test_default_base_uses_origin_default_branch(rig: Rig) -> None:
    _git(rig.other, "switch", "-q", "-c", "develop")
    _commit(rig.other, {"dev.txt": "d\n"}, "feat: develop")
    _git(rig.other, "push", "-q", "origin", "develop")
    _git(rig.work, "fetch", "-q", "origin")
    _git(rig.work, "remote", "set-head", "origin", "develop")
    plan = plan_catch_up(rig.work, CatchUpOptions(base=None, apply=False))
    assert plan.base_ref == "origin/develop"
    assert plan.behind == 1


def test_explicit_base_is_used(rig: Rig) -> None:
    _git(rig.work, "branch", "release", "origin/main")
    plan = plan_catch_up(rig.work, CatchUpOptions(base="release", apply=False))
    assert plan.base_ref == "release"
    assert plan.behind == 0


def test_unknown_default_branch_asks_for_a_base(rig: Rig) -> None:
    _git(rig.work, "remote", "remove", "origin")
    with pytest.raises(CatchUpError, match="default branch") as caught:
        plan_catch_up(rig.work, CatchUpOptions(base=None, apply=False))
    assert any("--base" in line for line in caught.value.details)


def test_unresolvable_base_is_refused(rig: Rig) -> None:
    with pytest.raises(CatchUpError, match="Cannot resolve") as caught:
        plan_catch_up(rig.work, CatchUpOptions(base="origin/nope", apply=False, fetch=False))
    assert caught.value.details == []


def test_option_like_base_is_refused(rig: Rig) -> None:
    with pytest.raises(CatchUpError, match="Cannot resolve"):
        plan_catch_up(rig.work, CatchUpOptions(base="--upload-pack=x", apply=False))


def test_no_commits_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "empty"
    root.mkdir()
    init_git_repo(root, branch="main")
    with pytest.raises(CatchUpError, match="no commits"):
        plan_catch_up(root, CatchUpOptions(base="main", apply=False, fetch=False))


def test_fetch_failure_is_reported_with_a_hint(rig: Rig) -> None:
    _git(rig.work, "remote", "set-url", "origin", str(rig.origin.parent / "missing.git"))
    with pytest.raises(CatchUpError, match="fetch") as caught:
        plan_catch_up(rig.work, CatchUpOptions(base="origin/main", apply=False))
    assert any("--no-fetch" in line for line in caught.value.details)


def test_config_error_is_refused(rig: Rig) -> None:
    (rig.work / "pyproject.toml").write_text("[tool.rrt\n", encoding="utf-8")
    _git(rig.work, "commit", "-q", "-am", "chore: break config")
    with pytest.raises(CatchUpError, match="configuration"):
        plan_catch_up(rig.work, CatchUpOptions(base=None, apply=False))


def test_repository_without_rrt_config_plans_with_defaults(tmp_path: Path) -> None:
    rig = _build_rig(tmp_path, "[project]\nname = 'x'\nversion = '0.1.0'\n")
    rig.advance_origin({"other.txt": "o\n"})
    plan = plan_catch_up(rig.work, CatchUpOptions(base=None, apply=False))
    assert plan.base_ref == "origin/main"
    assert plan.behind == 1
    assert plan.regenerators == []


def test_repository_with_no_config_file_plans_with_defaults(tmp_path: Path) -> None:
    rig = _build_rig(tmp_path)
    _git(rig.work, "rm", "-q", "pyproject.toml")
    _git(rig.work, "commit", "-q", "-m", "chore: drop config")
    rig.advance_origin({"other.txt": "o\n"})
    plan = plan_catch_up(rig.work, CatchUpOptions(base=None, apply=False))
    assert plan.base_ref == "origin/main"
    assert plan.owned == []


def test_config_without_an_rrt_section_plans_with_defaults(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing(root: Path) -> RrtConfig:
        raise MissingRrtConfigError("pyproject.toml has no [tool.rrt] section")

    monkeypatch.setattr(git_catch_up, "load_config", missing)
    plan = plan_catch_up(rig.work, CatchUpOptions(base=None, apply=False))
    assert plan.base_ref == "origin/main"


def test_unlistable_owned_paths_are_refused(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(root: Path) -> object:
        raise RuntimeError("git ls-files failed")

    monkeypatch.setattr(git_catch_up, "collect_generated_paths", broken)
    with pytest.raises(CatchUpError, match="ls-files"):
        plan_catch_up(rig.work, CatchUpOptions(base=None, apply=False))


def test_many_dirty_files_are_summarised(rig: Rig) -> None:
    for index in range(13):
        (rig.work / f"scratch{index}.txt").write_text("x\n", encoding="utf-8")
    with pytest.raises(CatchUpError, match="uncommitted changes") as caught:
        plan_catch_up(rig.work, CatchUpOptions(base=None, apply=False))
    assert "... and 3 more" in caught.value.details
    assert len(caught.value.details) == 12


def test_gates_conflict_is_previewed_as_an_in_process_merge(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    (rig.work / ".rrt").mkdir()
    _commit(
        rig.work, {".rrt/gates.toml": "base\n", ".rrt/docs.lock.toml": "base\n"}, "chore: gates"
    )
    _git(rig.work, "push", "-q", "origin", "feat/x:main")
    _git(rig.other, "pull", "-q", "origin", "main")
    rig.advance_origin({".rrt/gates.toml": "up\n", ".rrt/docs.lock.toml": "up\n"})
    _commit(rig.work, {".rrt/gates.toml": "me\n", ".rrt/docs.lock.toml": "me\n"}, "chore: mine")
    assert cmd_catch_up(_args()) == 0
    out = capsys.readouterr().out
    assert "merge the exceptions of both sides: .rrt/gates.toml" in out
    assert "take the base branch version: .rrt/docs.lock.toml" in out


def test_not_a_work_tree_is_refused(tmp_path: Path) -> None:
    with pytest.raises(CatchUpError, match="not inside a Git work tree"):
        plan_catch_up(tmp_path, CatchUpOptions(base=None, apply=False))


def test_refuses_dirty_worktree(rig: Rig) -> None:
    (rig.work / "README.md").write_text("dirty\n", encoding="utf-8")
    with pytest.raises(CatchUpError, match="uncommitted changes") as caught:
        plan_catch_up(rig.work, CatchUpOptions(base=None, apply=False))
    assert any("README.md" in line for line in caught.value.details)


def test_refuses_untracked_files(rig: Rig) -> None:
    (rig.work / "scratch.txt").write_text("x\n", encoding="utf-8")
    with pytest.raises(CatchUpError, match="uncommitted changes"):
        plan_catch_up(rig.work, CatchUpOptions(base=None, apply=False))


def test_refuses_rebase_in_progress(rig: Rig) -> None:
    _readme_conflict(rig)
    _git(rig.work, "fetch", "-q", "origin")
    _git(rig.work, "rebase", "origin/main", check=False)
    assert git.in_progress_operation(rig.work) == "rebase"
    before = _git(rig.work, "status", "--porcelain")
    with pytest.raises(CatchUpError, match="rebase is already in progress"):
        plan_catch_up(rig.work, CatchUpOptions(base=None, apply=False))
    assert git.in_progress_operation(rig.work) == "rebase"
    assert _git(rig.work, "status", "--porcelain") == before


# ---------------------------------------------------------------------------
# cmd_catch_up
# ---------------------------------------------------------------------------


def test_preview_changes_nothing(rig: Rig, capsys: pytest.CaptureFixture[str]) -> None:
    rig.advance_origin({"other.txt": "o\n"})
    _commit(rig.work, {"mine.txt": "m\n"}, "feat: mine")
    before = _snapshot(rig.work)
    assert cmd_catch_up(_args()) == 0
    assert _snapshot(rig.work) == before
    out = capsys.readouterr().out
    assert "origin/main" in out
    assert "no changes made" in out


def test_preview_lists_regenerators_and_conflict_groups(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.advance_origin({"README.md": "up\n", "gen/a.txt": "up\n"})
    _commit(rig.work, {"README.md": "me\n", "gen/a.txt": "me\n"}, "docs: local")
    assert cmd_catch_up(_args()) == 1
    captured = capsys.readouterr()
    assert "regenerated by rrt" in captured.out
    assert "gen/a.txt" in captured.out
    assert "refused" in captured.out
    assert "README.md" in captured.out
    assert "take the base branch version" in captured.out


def test_preview_shows_the_regenerator_commands(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    (rig.work / ".rrt").mkdir()
    _commit(rig.work, {".rrt/tree.lock.toml": "x\n"}, "chore: lock")
    rig.advance_origin({"other.txt": "o\n"})
    assert cmd_catch_up(_args()) == 0
    out = capsys.readouterr().out
    assert "rrt tree --snapshot" in out


def test_preview_when_already_up_to_date(rig: Rig, capsys: pytest.CaptureFixture[str]) -> None:
    assert cmd_catch_up(_args()) == 0
    assert "up to date" in capsys.readouterr().out


def test_preview_predicts_refusal_for_non_rrt_conflict(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    _readme_conflict(rig)
    assert cmd_catch_up(_args("--json")) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["refused"] == ["README.md"]
    assert payload["dry_run"] is True
    assert payload["merged"] is False
    assert payload["error"] is None


def test_json_shape_of_a_clean_preview(rig: Rig, capsys: pytest.CaptureFixture[str]) -> None:
    rig.advance_origin({"other.txt": "o\n"})
    assert cmd_catch_up(_args("--json")) == 0
    payload = json.loads(capsys.readouterr().out)
    assert list(payload) == [
        "base",
        "dry_run",
        "merged",
        "conflicts_resolved",
        "refused",
        "regenerated",
        "warnings",
        "commit",
        "error",
    ]
    assert payload["base"] == "origin/main"
    assert payload["refused"] == []
    assert payload["commit"] is None


def test_json_lists_owned_conflicts_and_regenerated_paths(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    (rig.work / ".rrt").mkdir()
    _commit(rig.work, {".rrt/tree.lock.toml": "x\n"}, "chore: lock")
    rig.advance_origin({"gen/a.txt": "up\n"})
    _commit(rig.work, {"gen/a.txt": "me\n"}, "docs: local")
    assert cmd_catch_up(_args("--json")) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["conflicts_resolved"] == ["gen/a.txt"]
    assert payload["regenerated"] == [".rrt/tree.lock.toml"]


def test_json_reports_unavailable_prediction_as_a_warning(
    rig: Rig, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(git_catch_up.git, "predict_merge_conflicts", lambda *a, **k: None)
    assert cmd_catch_up(_args("--json")) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["warnings"] == ["conflict prediction unavailable (git < 2.38)"]


def test_text_preview_prints_the_unavailable_note(
    rig: Rig, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(git_catch_up.git, "predict_merge_conflicts", lambda *a, **k: None)
    assert cmd_catch_up(_args()) == 0
    assert "conflict prediction unavailable" in capsys.readouterr().out


def test_refuses_during_existing_merge_and_leaves_it_intact(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    _readme_conflict(rig)
    _git(rig.work, "fetch", "-q", "origin")
    _git(rig.work, "merge", "--no-commit", "--no-ff", "origin/main", check=False)
    merge_head = rig.work / ".git" / "MERGE_HEAD"
    assert merge_head.exists()
    marked = (rig.work / "README.md").read_text(encoding="utf-8")
    assert "<<<<<<<" in marked
    before = merge_head.read_text(encoding="utf-8")

    assert cmd_catch_up(_args()) == 1

    assert merge_head.read_text(encoding="utf-8") == before
    assert (rig.work / "README.md").read_text(encoding="utf-8") == marked
    assert git.unmerged_paths(rig.work) == ["README.md"]
    assert "merge is already in progress" in capsys.readouterr().err


def test_refuses_dirty_worktree_through_the_command(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    (rig.work / "README.md").write_text("dirty\n", encoding="utf-8")
    assert cmd_catch_up(_args("--json")) == 1
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert "uncommitted changes" in payload["error"]
    assert payload["merged"] is False
    assert payload["base"] is None
    assert "uncommitted changes" in captured.err
    assert (rig.work / "README.md").read_text(encoding="utf-8") == "dirty\n"


def test_error_in_text_mode_prints_details_on_stderr(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    (rig.work / "README.md").write_text("dirty\n", encoding="utf-8")
    assert cmd_catch_up(_args()) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "README.md" in captured.err


def test_base_flag_is_echoed_in_an_error_payload(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cmd_catch_up(_args("--base", "origin/nope", "--no-fetch", "--json")) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["base"] == "origin/nope"
    assert "Cannot resolve" in payload["error"]


def test_runtime_error_from_git_is_an_error_exit(
    rig: Rig, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: object, **kwargs: object) -> object:
        raise RuntimeError("git exploded")

    monkeypatch.setattr(git_catch_up, "plan_catch_up", boom)
    assert cmd_catch_up(_args("--json")) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "git exploded"


def test_no_fetch_skips_fetch(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []
    real = subprocess.run

    def spy(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        seen.append(list(cmd))
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy)
    assert cmd_catch_up(_args("--no-fetch")) == 0
    assert not [cmd for cmd in seen if "fetch" in cmd]
    assert [cmd for cmd in seen if cmd[:2] == ["git", "merge-tree"]]


def test_fetch_runs_for_a_remote_base_by_default(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    rig.advance_origin({"other.txt": "o\n"})
    seen: list[list[str]] = []
    real = subprocess.run

    def spy(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        seen.append(list(cmd))
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy)
    plan = plan_catch_up(rig.work, CatchUpOptions(base=None, apply=False))
    assert ["git", "fetch", "--", "origin", "main"] in seen
    assert plan.behind == 1
    assert not [cmd for cmd in seen if "push" in cmd]


def test_a_local_base_is_not_fetched(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []
    real = subprocess.run

    def spy(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        seen.append(list(cmd))
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy)
    plan_catch_up(rig.work, CatchUpOptions(base="main", apply=False))
    assert not [cmd for cmd in seen if "fetch" in cmd]


def test_apply_is_not_available_yet(rig: Rig) -> None:
    before = _snapshot(rig.work)
    with pytest.raises(NotImplementedError, match="--apply"):
        cmd_catch_up(_args("--apply"))
    assert _snapshot(rig.work) == before


def test_catch_up_is_registered_with_its_flags() -> None:
    args = _args("--base", "origin/dev", "--no-fetch", "--json")
    assert (args.base, args.apply, args.no_fetch, args.json) == ("origin/dev", False, True, True)
    assert args.handler is cmd_catch_up

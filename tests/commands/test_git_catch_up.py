"""`rrt git catch-up` plan, preview and refusal, against real repositories with a bare origin.

Conflict prediction, the merge and rebase states and the fetch are git behaviours,
so these tests drive git. Monkeypatching is limited to a git that lacks
``merge-tree --write-tree`` and to spying on the subprocess calls.
"""

from __future__ import annotations

import argparse
import bisect
import dataclasses
import json
import os
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Callable, Sequence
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
from repo_release_tools.state import read_gates, render_gates, tree_lock_sort_key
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
        ".rrt/architecture.baseline.toml": "rrt-state",
        ".rrt/tree.manifest.json": "rrt-state",
        ".rrt/tree.manifest.json.gz": "rrt-state",
        ".rrt/templates/unit.py.tmpl": None,
        ".rrt/nested/anything.json": None,
        ".rrt/custom.toml": None,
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


@pytest.mark.parametrize(
    ("lock_file", "owned", "not_owned"),
    [
        ("custom-docs.lock.toml", ".rrt/custom-docs.lock.toml", ".rrt/docs.lock.toml.bak"),
        (".rrt/moved/docs.lock.toml", ".rrt/moved/docs.lock.toml", ".rrt/moved/other.toml"),
        ("../escape.toml", None, "escape.toml"),
    ],
)
def test_owner_of_claims_a_configured_docs_lock_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lock_file: str,
    owned: str | None,
    not_owned: str,
) -> None:
    pyproject = _PYPROJECT + f'\n[tool.rrt.docs]\nlock_file = "{lock_file}"\n'
    rig = _build_rig(tmp_path, pyproject)
    monkeypatch.chdir(rig.work)
    config = _config(rig)

    if owned is not None:
        assert owner_of(owned, {}, config) == "rrt-state"
    assert owner_of(not_owned, {}, config) is None
    assert owner_of(".rrt/custom-docs.lock.toml", {}, None) is None


def test_owner_of_claims_a_configured_retired_docs_map_lock_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pyproject = (
        _PYPROJECT + '\n[tool.rrt.docs.map]\nroot = "src"\nlock_file = "old-map.lock.toml"\n'
    )
    rig = _build_rig(tmp_path, pyproject)
    monkeypatch.chdir(rig.work)

    assert owner_of(".rrt/old-map.lock.toml", {}, _config(rig)) == "rrt-state"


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
    monkeypatch.setattr(git_catch_up.git, "predict_merge", lambda *a, **k: None)
    plan = plan_catch_up(rig.work, CatchUpOptions(base=None, apply=False))
    assert plan.predicted_conflicts is None
    assert plan.refused == []
    assert plan.notes == ["conflict prediction unavailable"]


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
    base = {"notes/": "notes"}
    (rig.work / ".rrt").mkdir()
    _commit(
        rig.work,
        {".rrt/gates.toml": render_gates(base), ".rrt/docs.lock.toml": "base\n"},
        "chore: gates",
    )
    _git(rig.work, "push", "-q", "origin", "feat/x:main")
    _git(rig.other, "pull", "-q", "origin", "main")
    rig.advance_origin(
        {
            ".rrt/gates.toml": render_gates({**base, "scripts/": "tools"}),
            ".rrt/docs.lock.toml": "up\n",
        }
    )
    _commit(
        rig.work,
        {".rrt/gates.toml": render_gates({**base, "acme/": "demo"}), ".rrt/docs.lock.toml": "me\n"},
        "chore: mine",
    )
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
    assert "rrt cannot resolve these conflicts" in captured.out + captured.err
    assert "does not own" not in captured.out + captured.err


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
    monkeypatch.setattr(git_catch_up.git, "predict_merge", lambda *a, **k: None)
    assert cmd_catch_up(_args("--json")) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["warnings"] == ["conflict prediction unavailable"]


def test_text_preview_prints_the_unavailable_note(
    rig: Rig, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(git_catch_up.git, "predict_merge", lambda *a, **k: None)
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


def test_an_apply_that_fails_while_planning_reports_dry_run_false(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    (rig.work / "README.md").write_text("dirty\n", encoding="utf-8")

    assert cmd_catch_up(_args("--apply", "--json")) == 1
    applied = json.loads(capsys.readouterr().out)
    assert cmd_catch_up(_args("--json")) == 1
    previewed = json.loads(capsys.readouterr().out)

    assert applied["dry_run"] is False
    assert "uncommitted changes" in applied["error"]
    assert previewed["dry_run"] is True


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


def test_dry_run_is_an_explicit_preview(rig: Rig, capsys: pytest.CaptureFixture[str]) -> None:
    rig.advance_origin({"other.txt": "o\n"})
    before = _snapshot(rig.work)

    args = _args("--dry-run", "--json")
    assert (args.dry_run, args.apply) == (True, False)
    assert cmd_catch_up(args) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert payload["merged"] is False
    assert _snapshot(rig.work) == before


def test_dry_run_and_apply_are_mutually_exclusive(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        _args("--dry-run", "--apply")

    assert exc.value.code == 2
    assert "not allowed with argument" in capsys.readouterr().err


def test_catch_up_is_registered_with_its_flags() -> None:
    args = _args("--base", "origin/dev", "--no-fetch", "--json")
    assert (args.base, args.apply, args.no_fetch, args.json) == ("origin/dev", False, True, True)
    assert args.handler is cmd_catch_up


# ---------------------------------------------------------------------------
# --apply
# ---------------------------------------------------------------------------

_APPLY_TOOLS = ("push", "rebase")


def _rrt(root: Path, *argv: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run ``rrt <argv>`` in *root* with the interpreter of the test run."""
    return subprocess.run(
        [sys.executable, "-m", "repo_release_tools", *argv],
        cwd=root,
        check=check,
        capture_output=True,
        text=True,
    )


def _parents(root: Path, rev: str = "HEAD") -> list[str]:
    return _git(root, "rev-list", "--parents", "-n", "1", rev).split()[1:]


def _merge_head(root: Path) -> Path:
    return root / ".git" / "MERGE_HEAD"


def _adjacent_pair(existing: list[str], prefix: str, suffix: str = "") -> tuple[str, str]:
    """Return two new names that sort next to each other among *existing* by tree-lock key."""
    ordered = sorted(existing, key=tree_lock_sort_key)

    def slot(name: str) -> int:
        return bisect.bisect(
            [tree_lock_sort_key(item) for item in ordered], tree_lock_sort_key(name)
        )

    first = f"{prefix}0001{suffix}"
    for number in range(2, 500):
        second = f"{prefix}{number:04d}{suffix}"
        if slot(second) == slot(first):
            return first, second
    raise AssertionError("no adjacent pair found")


def _lock_rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Rig:
    """A rig whose ``main`` has a committed tree lock."""
    built = _build_rig(tmp_path)
    monkeypatch.chdir(built.work)
    _rrt(built.work, "tree", "--snapshot")
    _commit(built.work, {}, "chore: lock")
    _git(built.work, "push", "-q", "origin", "feat/x:main")
    _git(built.other, "pull", "-q", "origin", "main")
    return built


def _lock_paths(root: Path) -> list[str]:
    data = tomllib.loads((root / ".rrt" / "tree.lock.toml").read_text(encoding="utf-8"))
    paths: list[str] = data["snapshot"]["paths"]
    return paths


def _tree_lock_conflict(rig: Rig) -> tuple[str, str]:
    """Add one file on each side so that both lock lines land in the same spot."""
    ours, theirs = _adjacent_pair(_lock_paths(rig.work), "notes/")
    (rig.other / "notes").mkdir(exist_ok=True)
    _commit(rig.other, {theirs: "t\n"}, "feat: theirs")
    _rrt(rig.other, "tree", "--snapshot")
    _commit(rig.other, {}, "chore: theirs lock")
    _git(rig.other, "push", "-q", "origin", "main")
    _commit(rig.work, {ours: "o\n"}, "feat: ours")
    _rrt(rig.work, "tree", "--snapshot")
    _commit(rig.work, {}, "chore: ours lock")
    _git(rig.work, "fetch", "-q", "origin")
    assert git.predict_merge_conflicts(rig.work, "HEAD", "origin/main") == [".rrt/tree.lock.toml"]
    return ours, theirs


def test_clean_catch_up_creates_one_merge_commit(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.advance_origin({"other.txt": "o\n"})
    _commit(rig.work, {"mine.txt": "m\n"}, "feat: mine")
    remote_before = _git(rig.origin, "rev-parse", "main")
    head_before = _git(rig.work, "rev-parse", "HEAD")

    assert cmd_catch_up(_args("--apply")) == 0

    assert _parents(rig.work)[0] == head_before
    assert len(_parents(rig.work)) == 2
    assert _git(rig.work, "log", "-1", "--format=%s").startswith("Merge")
    assert _git(rig.origin, "rev-parse", "main") == remote_before
    assert _git(rig.work, "status", "--porcelain") == ""
    assert not _merge_head(rig.work).exists()
    assert "nothing pushed" in capsys.readouterr().out


def test_tree_lock_conflict_is_regenerated_inside_the_merge_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rig = _lock_rig(tmp_path, monkeypatch)
    ours, theirs = _tree_lock_conflict(rig)

    assert cmd_catch_up(_args("--apply", "--json")) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["merged"] is True
    assert payload["conflicts_resolved"] == [".rrt/tree.lock.toml"]
    assert payload["regenerated"] == [".rrt/tree.lock.toml"]
    assert payload["commit"] == _git(rig.work, "rev-parse", "HEAD")
    assert ".rrt/tree.lock.toml" in _git(rig.work, "diff", "--name-only", "HEAD^1", "HEAD")
    assert {ours, theirs} <= set(_lock_paths(rig.work))
    assert _git(rig.work, "status", "--porcelain") == ""
    assert _rrt(rig.work, "tree", "--check", "--strict", check=False).returncode == 0


def test_a_resolved_conflict_leaves_no_comment_lines_in_the_merge_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = _lock_rig(tmp_path, monkeypatch)
    _tree_lock_conflict(rig)

    assert cmd_catch_up(_args("--apply")) == 0

    message = _git(rig.work, "log", "-1", "--format=%B")
    assert message.startswith("Merge")
    assert [line for line in message.splitlines() if line.startswith("#")] == []


def test_tree_lock_that_only_the_base_has_is_regenerated(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    (rig.other / "other.txt").write_text("o\n", encoding="utf-8")
    _git(rig.other, "add", "other.txt")
    _rrt(rig.other, "tree", "--snapshot")
    _commit(rig.other, {}, "chore: theirs lock")
    _git(rig.other, "push", "-q", "origin", "main")
    _commit(rig.work, {"mine.txt": "m\n"}, "feat: mine")

    assert cmd_catch_up(_args()) == 0
    assert "rrt tree --snapshot" in capsys.readouterr().out

    assert cmd_catch_up(_args("--apply")) == 0
    assert "mine.txt" in _lock_paths(rig.work)
    assert "other.txt" in _lock_paths(rig.work)
    assert _git(rig.work, "status", "--porcelain") == ""
    assert _rrt(rig.work, "tree", "--check", "--strict", check=False).returncode == 0


def test_non_rrt_conflict_refuses_and_aborts(rig: Rig, capsys: pytest.CaptureFixture[str]) -> None:
    _readme_conflict(rig)
    before = _snapshot(rig.work)

    assert cmd_catch_up(_args("--apply", "--json")) == 1

    payload = json.loads(capsys.readouterr().out)
    assert payload["refused"] == ["README.md"]
    assert payload["merged"] is False
    assert payload["dry_run"] is False
    assert payload["commit"] is None
    assert not _merge_head(rig.work).exists()
    assert _snapshot(rig.work) == before


def test_refusal_in_text_mode_names_the_path_and_the_abort(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    _readme_conflict(rig)
    assert cmd_catch_up(_args("--apply")) == 1
    captured = capsys.readouterr()
    assert "README.md" in captured.out
    assert "Conflicts rrt cannot resolve; nothing was merged." in captured.err
    assert "aborted" in captured.err


def _gates_rig(rig: Rig) -> list[str]:
    """Commit a gates file with one declared path on ``main`` and return its keys."""
    (rig.work / ".rrt").mkdir()
    base = {"notes/": "notes"}
    _commit(rig.work, {".rrt/gates.toml": render_gates(base)}, "chore: gates")
    _git(rig.work, "push", "-q", "origin", "feat/x:main")
    _git(rig.other, "pull", "-q", "origin", "main")
    return list(base)


def test_gates_conflict_union_merged(rig: Rig, capsys: pytest.CaptureFixture[str]) -> None:
    keys = _gates_rig(rig)
    ours, theirs = _adjacent_pair(keys, "acme", "/")
    rig.advance_origin({".rrt/gates.toml": render_gates({"notes/": "notes", theirs: "up"})})
    _commit(
        rig.work, {".rrt/gates.toml": render_gates({"notes/": "notes", ours: "me"})}, "chore: g"
    )
    _git(rig.work, "fetch", "-q", "origin")
    assert git.predict_merge_conflicts(rig.work, "HEAD", "origin/main") == [".rrt/gates.toml"]

    assert cmd_catch_up(_args("--apply", "--json")) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["conflicts_resolved"] == [".rrt/gates.toml"]
    assert payload["regenerated"] == []
    assert read_gates(rig.work / ".rrt" / "gates.toml") == {
        "notes/": "notes",
        ours: "me",
        theirs: "up",
    }
    assert len(_parents(rig.work)) == 2


def _gates_purpose_conflict(rig: Rig) -> None:
    _gates_rig(rig)
    rig.advance_origin({".rrt/gates.toml": render_gates({"notes/": "up"})})
    _commit(rig.work, {".rrt/gates.toml": render_gates({"notes/": "me"})}, "chore: g")


def test_gates_conflicting_purpose_refused(rig: Rig, capsys: pytest.CaptureFixture[str]) -> None:
    _gates_purpose_conflict(rig)
    before = _snapshot(rig.work)
    assert cmd_catch_up(_args("--apply", "--json")) == 1
    assert json.loads(capsys.readouterr().out)["refused"] == [".rrt/gates.toml"]
    assert not _merge_head(rig.work).exists()
    assert _snapshot(rig.work) == before


def _docs_map_rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Rig:
    """A rig whose ``main`` holds a generated purpose doc with a line of prose above it."""
    built = _build_rig(tmp_path, _DOCS_MAP_CONFIG)
    monkeypatch.chdir(built.work)
    _commit(built.work, {"src/pkg/mod.py": '"""Mod."""\n'}, "feat: package")
    _rrt(built.work, "docs", "map")
    readme = built.work / "src" / "pkg" / "README.md"
    _commit(
        built.work,
        {"src/pkg/README.md": "Intro: base\n\n" + readme.read_text("utf-8")},
        "docs: map",
    )
    _git(built.work, "push", "-q", "origin", "feat/x:main")
    _git(built.other, "pull", "-q", "origin", "main")
    return built


def _docs_map_anchor_conflict(rig: Rig) -> None:
    _commit(rig.other, {"src/pkg/b.py": '"""B."""\n'}, "feat: b")
    _rrt(rig.other, "docs", "map")
    _commit(rig.other, {}, "docs: theirs map")
    _git(rig.other, "push", "-q", "origin", "main")
    _commit(rig.work, {"src/pkg/a.py": '"""A."""\n'}, "feat: a")
    _rrt(rig.work, "docs", "map")
    _commit(rig.work, {}, "docs: ours map")


def _docs_map_prose_conflict(rig: Rig) -> None:
    readme = "src/pkg/README.md"
    for root, word in ((rig.other, "up"), (rig.work, "me")):
        text = (root / readme).read_text(encoding="utf-8").replace("Intro: base", f"Intro: {word}")
        _commit(root, {readme: text}, "docs: intro")
    _git(rig.other, "push", "-q", "origin", "main")


def test_docs_map_conflict_inside_anchor_regenerated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rig = _docs_map_rig(tmp_path, monkeypatch)
    _docs_map_anchor_conflict(rig)

    assert cmd_catch_up(_args()) == 0
    capsys.readouterr()
    assert cmd_catch_up(_args("--apply", "--json")) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["conflicts_resolved"] == ["src/pkg/README.md"]
    text = (rig.work / "src/pkg/README.md").read_text(encoding="utf-8")
    assert "a.py" in text
    assert "b.py" in text
    assert "<<<<<<<" not in text
    assert _git(rig.work, "status", "--porcelain") == ""
    assert _rrt(rig.work, "docs", "map", "--check", check=False).returncode == 0


def test_docs_map_conflict_in_prose_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rig = _docs_map_rig(tmp_path, monkeypatch)
    _docs_map_prose_conflict(rig)
    before = _snapshot(rig.work)
    assert cmd_catch_up(_args("--apply", "--json")) == 1
    assert json.loads(capsys.readouterr().out)["refused"] == ["src/pkg/README.md"]
    assert not _merge_head(rig.work).exists()
    assert _snapshot(rig.work) == before


@pytest.mark.parametrize("kind", ["gates", "docs-map"])
def test_preview_and_apply_agree_on_a_refusal_the_owner_cannot_resolve(
    kind: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if kind == "gates":
        rig = _build_rig(tmp_path)
        monkeypatch.chdir(rig.work)
        _gates_purpose_conflict(rig)
        path = ".rrt/gates.toml"
    else:
        rig = _docs_map_rig(tmp_path, monkeypatch)
        _docs_map_prose_conflict(rig)
        path = "src/pkg/README.md"

    assert cmd_catch_up(_args("--json")) == 1
    preview = json.loads(capsys.readouterr().out)
    assert cmd_catch_up(_args("--apply", "--json")) == 1
    applied = json.loads(capsys.readouterr().out)

    assert preview["refused"] == applied["refused"] == [path]
    assert preview["conflicts_resolved"] == []
    assert preview["dry_run"] is True
    assert applied["dry_run"] is False


def test_preview_and_apply_agree_on_what_is_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rig = _docs_map_rig(tmp_path, monkeypatch)
    _docs_map_anchor_conflict(rig)
    assert cmd_catch_up(_args("--json")) == 0
    preview = json.loads(capsys.readouterr().out)
    assert cmd_catch_up(_args("--apply", "--json")) == 0
    applied = json.loads(capsys.readouterr().out)
    assert preview["conflicts_resolved"] == applied["conflicts_resolved"]
    assert preview["refused"] == applied["refused"] == []


def _docs_map_new_directory(rig: Rig) -> None:
    """Add a directory on ``main`` that has sources but no purpose doc, and a local commit."""
    rig.advance_origin({"src/pkg/sub/c.py": '"""C."""\n'}, "feat: sub package")
    _commit(rig.work, {"mine.txt": "m\n"}, "feat: mine")


def test_a_purpose_doc_for_a_directory_the_base_added_is_in_the_merge_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rig = _docs_map_rig(tmp_path, monkeypatch)
    _docs_map_new_directory(rig)
    head_before = _git(rig.work, "rev-parse", "HEAD")

    assert cmd_catch_up(_args("--apply", "--json")) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["merged"] is True
    readme = "src/pkg/sub/README.md"
    assert (rig.work / readme).is_file()
    assert _parents(rig.work)[0] == head_before
    assert readme in _git(rig.work, "diff", "--name-only", "HEAD^1", "HEAD").splitlines()
    assert _git(rig.work, "status", "--porcelain") == ""
    assert _rrt(rig.work, "docs", "map", "--check", check=False).returncode == 0


def test_a_regenerated_file_that_is_not_staged_aborts_before_the_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rig = _docs_map_rig(tmp_path, monkeypatch)
    _docs_map_new_directory(rig)
    before = _snapshot(rig.work)
    monkeypatch.setattr(git_catch_up, "_stage", lambda root, paths: None)

    assert cmd_catch_up(_args("--apply", "--json")) == 1

    payload = json.loads(capsys.readouterr().out)
    assert payload["merged"] is False
    assert payload["commit"] is None
    assert payload["error"].startswith("Regenerated files would be missing from the merge commit")
    assert "src/pkg/sub/README.md" in payload["error"]
    assert "src/pkg/README.md" in payload["error"]
    assert payload["refused"] == []
    assert not _merge_head(rig.work).exists()
    assert not (rig.work / "src/pkg/sub/README.md").exists()
    assert _snapshot(rig.work) == before


def test_a_configuration_the_merge_broke_aborts_the_merge(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.advance_origin({"pyproject.toml": _PYPROJECT + "\n[tool.rrt.git]\ngenerated = 3\n"})
    _commit(rig.work, {"mine.txt": "m\n"}, "feat: mine")
    before = _snapshot(rig.work)
    plan = plan_catch_up(rig.work, CatchUpOptions(base=None, apply=True))

    outcome = git_catch_up.apply_catch_up(plan)

    assert outcome.merged is False
    assert outcome.error is not None
    assert outcome.error.startswith("Failed to load rrt configuration")
    assert not _merge_head(rig.work).exists()
    assert _snapshot(rig.work) == before
    capsys.readouterr()


def test_owned_paths_that_cannot_be_listed_after_the_merge_abort_it(rig: Rig) -> None:
    rig.advance_origin({"other.txt": "o\n"})
    _commit(rig.work, {"mine.txt": "m\n"}, "feat: mine")
    before = _snapshot(rig.work)
    plan = plan_catch_up(rig.work, CatchUpOptions(base=None, apply=True))

    def boom(root: Path) -> tuple[tuple[str, ...], list[tuple[str, str]]]:
        raise RuntimeError("git ls-files failed: boom")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(git_catch_up, "collect_generated_paths", boom)
        outcome = git_catch_up.apply_catch_up(plan)

    assert outcome.merged is False
    assert outcome.error == "git ls-files failed: boom"
    assert not _merge_head(rig.work).exists()
    assert _snapshot(rig.work) == before


def test_a_failed_run_drops_the_warnings_it_added_and_keeps_the_plan_notes(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.advance_origin({"gen/a.txt": "up\n"})
    _commit(rig.work, {"gen/a.txt": "me\n"}, "docs: local")
    for name in ("pre-merge-commit", "pre-commit"):
        hook = rig.work / ".git" / "hooks" / name
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
    plan = dataclasses.replace(
        plan_catch_up(rig.work, CatchUpOptions(base=None, apply=True)), notes=["a plan note"]
    )

    outcome = git_catch_up.apply_catch_up(plan)

    assert outcome.error is not None
    assert outcome.error.startswith("git commit failed")
    assert outcome.warnings == ["a plan note"]
    assert (rig.work / "gen/a.txt").read_text(encoding="utf-8") == "me\n"
    capsys.readouterr()


def test_a_new_file_a_generator_emits_under_a_generated_glob_is_in_the_merge_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _PYPROJECT.replace(
        '["python", "tools/gen_api.py"]', f'["{sys.executable}", "tools/gen_api.py"]'
    )
    rig = _build_rig(tmp_path, config)
    monkeypatch.chdir(rig.work)
    script = (
        "from pathlib import Path\n"
        "Path('gen/api').mkdir(parents=True, exist_ok=True)\n"
        "Path('gen/api/x.txt').write_text('built\\n')\n"
        "Path('gen/api/y.txt').write_text('new\\n')\n"
    )
    _commit(rig.work, {"tools/gen_api.py": script, "gen/api/x.txt": "base\n"}, "chore: gen")
    _git(rig.work, "push", "-q", "origin", "feat/x:main")
    _git(rig.other, "pull", "-q", "origin", "main")
    rig.advance_origin({"gen/api/x.txt": "up\n"})
    _commit(rig.work, {"gen/api/x.txt": "me\n"}, "docs: local")

    assert cmd_catch_up(_args("--apply", "--json")) == 0

    assert json.loads(capsys.readouterr().out)["merged"] is True
    changed = _git(rig.work, "diff", "--name-only", "HEAD^1", "HEAD").splitlines()
    assert "gen/api/y.txt" in changed
    assert _git(rig.work, "status", "--porcelain") == ""


@pytest.mark.parametrize("kind", ["untracked", "tracked"])
def test_a_writer_that_leaves_a_file_outside_every_owned_glob_aborts_the_merge(
    kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = _lock_rig(tmp_path, monkeypatch)
    rig.advance_origin({"other.txt": "o\n"})
    _commit(rig.work, {"mine.txt": "m\n"}, "feat: mine")
    before = _snapshot(rig.work)
    plan = plan_catch_up(rig.work, CatchUpOptions(base=None, apply=True))

    def stray(argv: Sequence[str], root: Path) -> int:
        target = "stray/new.txt" if kind == "untracked" else "mine.txt"
        (root / target).parent.mkdir(parents=True, exist_ok=True)
        (root / target).write_text("left out\n", encoding="utf-8")
        return 0

    outcome = git_catch_up.apply_catch_up(plan, runner=stray)

    assert outcome.merged is False
    assert outcome.commit is None
    expected = "stray/new.txt" if kind == "untracked" else "mine.txt"
    assert outcome.error == f"Regenerated files would be missing from the merge commit: {expected}"
    assert not _merge_head(rig.work).exists()
    assert (rig.work / "mine.txt").read_text(encoding="utf-8") == "m\n"
    if kind == "untracked":
        # rrt does not own the file, so the abort leaves it in place and says so.
        assert (rig.work / "stray" / "new.txt").read_text(encoding="utf-8") == "left out\n"
        assert any("stray/new.txt" in warning for warning in outcome.warnings)
        shutil.rmtree(rig.work / "stray")
    else:
        assert not any("left in place" in warning for warning in outcome.warnings)
    assert _snapshot(rig.work) == before
    assert _git(rig.work, "status", "--porcelain") == ""


_FILE_PROTOCOL = ("-c", "protocol.file.allow=always")


def _submodule_rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Rig, str]:
    """A rig whose ``main`` bumps an initialized submodule pointer; returns the new commit."""
    built = _build_rig(tmp_path)
    monkeypatch.chdir(built.work)
    lib = tmp_path / "lib"
    lib.mkdir()
    init_git_repo(lib, branch="main")
    _commit(lib, {"a.txt": "1\n"}, "init")
    _git(built.work, *_FILE_PROTOCOL, "submodule", "add", "-q", str(lib), "vendor/lib")
    _git(built.work, "commit", "-q", "-m", "chore: add submodule")
    _git(built.work, "push", "-q", "origin", "feat/x:main")
    _git(built.other, "pull", "-q", "origin", "main")
    _git(built.other, *_FILE_PROTOCOL, "submodule", "update", "-q", "--init")
    newest = _commit(lib, {"a.txt": "2\n"}, "feat: more")
    _git(built.other / "vendor" / "lib", "fetch", "-q", "origin")
    _git(built.other / "vendor" / "lib", "checkout", "-q", newest)
    _git(built.other, "add", "vendor/lib")
    _git(built.other, "commit", "-q", "-m", "chore: bump submodule")
    _git(built.other, "push", "-q", "origin", "main")
    _git(built.work, *_FILE_PROTOCOL, "submodule", "update", "-q", "--init")
    _commit(built.work, {"mine.txt": "m\n"}, "feat: mine")
    return built, newest


def test_a_merge_that_moves_a_submodule_pointer_is_committed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rig, newest = _submodule_rig(tmp_path, monkeypatch)

    assert cmd_catch_up(_args("--apply", "--json")) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["merged"] is True
    assert len(_parents(rig.work)) == 2
    assert _git(rig.work, "rev-parse", "HEAD:vendor/lib") == newest
    assert not _merge_head(rig.work).exists()


def test_a_hidden_untracked_file_refuses_the_run_up_front(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rig = _build_rig(tmp_path)
    monkeypatch.chdir(rig.work)
    _git(rig.work, "config", "status.showUntrackedFiles", "no")
    rig.advance_origin({"other.txt": "o\n"})
    _commit(rig.work, {"mine.txt": "m\n"}, "feat: mine")
    scratch = rig.work / "gen" / "scratch.txt"
    scratch.write_text("keep me\n", encoding="utf-8")
    assert _git(rig.work, "status", "--porcelain") == ""

    assert cmd_catch_up(_args("--apply", "--json")) == 1

    payload = json.loads(capsys.readouterr().out)
    assert payload["merged"] is False
    assert "uncommitted changes" in payload["error"]
    assert scratch.read_text(encoding="utf-8") == "keep me\n"
    assert not _merge_head(rig.work).exists()
    assert _parents(rig.work) != [] and len(_parents(rig.work)) == 1


def test_untracked_files_from_before_the_run_are_never_owned_or_flagged(rig: Rig) -> None:
    scratch = rig.work / "gen" / "scratch.txt"
    scratch.write_text("keep me\n", encoding="utf-8")
    config = _config(rig)
    base = _git(rig.work, "rev-parse", "HEAD")

    owned = {path for path, _ in git_catch_up._owned_paths(rig.work, config, [], base)}
    assert "gen/scratch.txt" in owned
    excluded = {
        path
        for path, _ in git_catch_up._owned_paths(
            rig.work, config, [], base, exclude={"gen/scratch.txt"}
        )
    }
    assert "gen/scratch.txt" not in excluded
    assert git_catch_up._left_out(rig.work) == ["gen/scratch.txt"]
    assert git_catch_up._left_out(rig.work, {"gen/scratch.txt"}) == []


def test_a_status_that_cannot_run_is_reported_as_an_error(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(cwd: Path, **kwargs: Any) -> list[str]:
        raise RuntimeError("git status --short failed (exit 128)")

    monkeypatch.setattr(git_catch_up.git, "status_porcelain", boom)
    with pytest.raises(CatchUpError, match="git status --short failed"):
        plan_catch_up(rig.work, CatchUpOptions(base=None, apply=False))


def test_generated_path_without_generator_takes_theirs_with_warning(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.advance_origin({"gen/a.txt": "up\n"})
    _commit(rig.work, {"gen/a.txt": "me\n"}, "docs: local")

    assert cmd_catch_up(_args("--apply", "--json")) == 0

    payload = json.loads(capsys.readouterr().out)
    assert (rig.work / "gen/a.txt").read_text(encoding="utf-8") == "up\n"
    assert payload["warnings"] == [
        "gen/a.txt: no generator configured; kept the default branch version"
    ]
    assert payload["conflicts_resolved"] == ["gen/a.txt"]
    assert payload["regenerated"] == []


def test_generated_path_with_a_generator_is_rebuilt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _PYPROJECT.replace(
        '["python", "tools/gen_api.py"]', f'["{sys.executable}", "tools/gen_api.py"]'
    )
    rig = _build_rig(tmp_path, config)
    monkeypatch.chdir(rig.work)
    script = "from pathlib import Path\nPath('gen/api').mkdir(parents=True, exist_ok=True)\nPath('gen/api/x.txt').write_text('built\\n')\n"
    _commit(rig.work, {"tools/gen_api.py": script, "gen/api/x.txt": "base\n"}, "chore: gen")
    _git(rig.work, "push", "-q", "origin", "feat/x:main")
    _git(rig.other, "pull", "-q", "origin", "main")
    rig.advance_origin({"gen/api/x.txt": "up\n"})
    _commit(rig.work, {"gen/api/x.txt": "me\n"}, "docs: local")

    assert cmd_catch_up(_args("--apply", "--json")) == 0

    payload = json.loads(capsys.readouterr().out)
    assert (rig.work / "gen/api/x.txt").read_text(encoding="utf-8") == "built\n"
    assert payload["regenerated"] == ["gen/api/x.txt"]
    assert payload["warnings"] == []
    assert _git(rig.work, "status", "--porcelain") == ""


def test_state_path_taken_from_the_base_is_warned_about(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    (rig.work / ".rrt").mkdir()
    _commit(rig.work, {".rrt/docs.lock.toml": "base\n"}, "chore: lock")
    _git(rig.work, "push", "-q", "origin", "feat/x:main")
    _git(rig.other, "pull", "-q", "origin", "main")
    rig.advance_origin({".rrt/docs.lock.toml": "up\n"})
    _commit(rig.work, {".rrt/docs.lock.toml": "me\n"}, "chore: mine")

    assert cmd_catch_up(_args("--apply", "--json")) == 0

    payload = json.loads(capsys.readouterr().out)
    assert (rig.work / ".rrt/docs.lock.toml").read_text(encoding="utf-8") == "up\n"
    assert len(payload["warnings"]) == 1
    assert payload["warnings"][0].startswith(".rrt/docs.lock.toml: ")


def test_hand_written_rrt_file_conflict_is_refused_not_overwritten(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    template = ".rrt/templates/unit.py.tmpl"
    _commit(rig.work, {template: "base\n"}, "chore: template")
    _git(rig.work, "push", "-q", "origin", "feat/x:main")
    _git(rig.other, "pull", "-q", "origin", "main")
    rig.advance_origin({template: "up\n"})
    _commit(rig.work, {template: "me\n"}, "chore: mine")
    before = _snapshot(rig.work)

    assert cmd_catch_up(_args("--apply", "--json")) == 1

    payload = json.loads(capsys.readouterr().out)
    assert payload["refused"] == [template]
    assert payload["merged"] is False
    assert (rig.work / template).read_text(encoding="utf-8") == "me\n"
    assert _snapshot(rig.work) == before


def test_state_path_the_base_deleted_is_deleted(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    (rig.work / ".rrt").mkdir()
    _commit(rig.work, {".rrt/docs.lock.toml": "base\n"}, "chore: lock")
    _git(rig.work, "push", "-q", "origin", "feat/x:main")
    _git(rig.other, "pull", "-q", "origin", "main")
    _git(rig.other, "rm", "-q", ".rrt/docs.lock.toml")
    _git(rig.other, "commit", "-q", "-m", "chore: drop lock")
    _git(rig.other, "push", "-q", "origin", "main")
    _commit(rig.work, {".rrt/docs.lock.toml": "me\n"}, "chore: mine")

    assert cmd_catch_up(_args("--apply")) == 0
    capsys.readouterr()
    assert not (rig.work / ".rrt/docs.lock.toml").exists()
    assert _git(rig.work, "status", "--porcelain") == ""


def test_regenerator_failure_aborts_merge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = _lock_rig(tmp_path, monkeypatch)
    _tree_lock_conflict(rig)
    before = _snapshot(rig.work)
    plan = plan_catch_up(rig.work, CatchUpOptions(base=None, apply=True))

    outcome = git_catch_up.apply_catch_up(plan, runner=lambda argv, root: 1)

    assert outcome.merged is False
    assert outcome.error == "rrt tree --snapshot failed (exit 1)"
    assert outcome.conflicts_resolved == []
    assert not _merge_head(rig.work).exists()
    assert _snapshot(rig.work) == before


def test_abort_removes_what_rrt_owns_and_keeps_every_other_new_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = _lock_rig(tmp_path, monkeypatch)
    (rig.work / ".git" / "info" / "exclude").write_text("*.keep\n", encoding="utf-8")
    rig.advance_origin({"other.txt": "o\n"})
    _commit(rig.work, {"mine.txt": "m\n"}, "feat: mine")
    before = _snapshot(rig.work)
    plan = plan_catch_up(rig.work, CatchUpOptions(base=None, apply=True))

    def messy(argv: Sequence[str], root: Path) -> int:
        (root / "mine.txt").write_text("changed\n", encoding="utf-8")
        (root / ".rrt").mkdir(exist_ok=True)
        (root / ".rrt" / "docs.lock.toml").write_text("owned\n", encoding="utf-8")
        (root / "gen" / "deep").mkdir(parents=True)
        (root / "gen" / "deep" / "made.txt").write_text("owned\n", encoding="utf-8")
        (root / "stray" / "deep").mkdir(parents=True)
        (root / "stray" / "deep" / "new.txt").write_text("another process\n", encoding="utf-8")
        (root / "stray" / "cache.keep").write_text("ignored\n", encoding="utf-8")
        (root / "other").mkdir()
        (root / "other" / "new.txt").write_text("another process\n", encoding="utf-8")
        return 1

    outcome = git_catch_up.apply_catch_up(plan, runner=messy)

    assert outcome.error is not None
    assert not (rig.work / ".rrt" / "docs.lock.toml").exists()
    assert not (rig.work / "gen" / "deep").exists()
    assert (rig.work / "stray" / "deep" / "new.txt").read_text(
        encoding="utf-8"
    ) == "another process\n"
    assert (rig.work / "stray" / "cache.keep").exists()
    assert (rig.work / "other" / "new.txt").exists()
    assert (rig.work / "mine.txt").read_text(encoding="utf-8") == "m\n"
    (warning,) = [item for item in outcome.warnings if "left in place" in item]
    assert "stray/deep/new.txt" in warning
    assert "other/new.txt" in warning
    assert "docs.lock.toml" not in warning
    assert "gen/deep" not in warning
    assert "cache.keep" not in warning
    assert _git(rig.work, "status", "--porcelain").splitlines() == ["?? other/", "?? stray/"]
    shutil.rmtree(rig.work / "stray")
    shutil.rmtree(rig.work / "other")
    assert _snapshot(rig.work) == before


def test_empty_parents_are_removed_up_to_but_never_including_the_root(tmp_path: Path) -> None:
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "kept").mkdir()
    (tmp_path / "kept" / "file.txt").write_text("x\n", encoding="utf-8")

    git_catch_up._remove_empty_parents(tmp_path, ["a/b/gone.txt", "kept/gone.txt", "top.txt"])

    assert not (tmp_path / "a").exists()
    assert (tmp_path / "kept" / "file.txt").exists()
    assert tmp_path.exists()


def test_abort_keeps_everything_new_when_ownership_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = _lock_rig(tmp_path, monkeypatch)
    rig.advance_origin({"other.txt": "o\n"})
    plan = plan_catch_up(rig.work, CatchUpOptions(base=None, apply=True))
    real = git_catch_up.collect_generated_paths
    broken = {"now": False}

    def listing(root: Path) -> Any:
        if broken["now"]:
            raise RuntimeError("git ls-files failed: boom")
        return real(root)

    def writer(argv: Sequence[str], root: Path) -> int:
        (root / "gen" / "made.txt").write_text("owned, but unreadable now\n", encoding="utf-8")
        broken["now"] = True
        return 0

    monkeypatch.setattr(git_catch_up, "collect_generated_paths", listing)

    outcome = git_catch_up.apply_catch_up(plan, runner=writer)

    assert outcome.error == "git ls-files failed: boom"
    assert not _merge_head(rig.work).exists()
    assert (rig.work / "gen" / "made.txt").exists()
    (warning,) = [item for item in outcome.warnings if "left in place" in item]
    assert "gen/made.txt" in warning


def test_an_unexpected_error_reading_ownership_still_aborts_the_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = _lock_rig(tmp_path, monkeypatch)
    _tree_lock_conflict(rig)
    before = _snapshot(rig.work)
    plan = plan_catch_up(rig.work, CatchUpOptions(base=None, apply=True))

    def unreadable(*args: object) -> set[str]:
        raise OSError("config unreadable")

    monkeypatch.setattr(git_catch_up, "_owned_in_merge", unreadable)

    outcome = git_catch_up.apply_catch_up(plan, runner=lambda argv, root: 1)

    assert outcome.error == "rrt tree --snapshot failed (exit 1)"
    assert not _merge_head(rig.work).exists()
    assert _snapshot(rig.work) == before


def test_interrupt_aborts_the_merge_and_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = _lock_rig(tmp_path, monkeypatch)
    rig.advance_origin({"other.txt": "o\n"})
    before = _snapshot(rig.work)
    plan = plan_catch_up(rig.work, CatchUpOptions(base=None, apply=True))

    def interrupted(argv: Sequence[str], root: Path) -> int:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        git_catch_up.apply_catch_up(plan, runner=interrupted)
    assert not _merge_head(rig.work).exists()
    assert _snapshot(rig.work) == before


def test_commit_hook_failure_aborts_merge(rig: Rig, capsys: pytest.CaptureFixture[str]) -> None:
    rig.advance_origin({"other.txt": "o\n"})
    _commit(rig.work, {"mine.txt": "m\n"}, "feat: mine")
    hook = rig.work / ".git" / "hooks" / "pre-merge-commit"
    hook.write_text("#!/bin/sh\necho blocked >&2\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    pre_commit = rig.work / ".git" / "hooks" / "pre-commit"
    pre_commit.write_text("#!/bin/sh\necho blocked >&2\nexit 1\n", encoding="utf-8")
    pre_commit.chmod(0o755)
    before = _snapshot(rig.work)

    assert cmd_catch_up(_args("--apply", "--json")) == 1

    payload = json.loads(capsys.readouterr().out)
    assert payload["merged"] is False
    assert payload["commit"] is None
    assert payload["error"].startswith("git commit failed: ")
    assert not _merge_head(rig.work).exists()
    assert _snapshot(rig.work) == before


def _failing_hook(rig: Rig, name: str) -> None:
    """Install a hook that prints on both streams, including an escape character, and fails."""
    hook = rig.work / ".git" / "hooks" / name
    hook.write_text(
        "#!/bin/sh\n"
        "echo 'hook: formatter changed 2 files'\n"
        "echo 'hook: run it again' >&2\n"
        "printf 'hook: colour \\033[31mred\\033[0m\\n' >&2\n"
        "echo 'hook: files were modified by this hook' >&2\n"
        "exit 1\n",
        encoding="utf-8",
    )
    hook.chmod(0o755)


def test_a_noisy_commit_hook_keeps_only_the_last_lines() -> None:
    lines = [f"line {n}" for n in range(100)]
    result = subprocess.CompletedProcess(
        ["git", "commit"], 1, b"", ("\n".join(lines) + "\n").encode()
    )

    message = git_catch_up._commit_failure(result)

    assert message.startswith("git commit failed: line 99")
    assert "  (60 earlier lines omitted)" in message
    assert "  line 59\n" not in message
    assert "  line 60\n" in message
    assert message.count("\n  line ") == git_catch_up._COMMIT_OUTPUT_LINES


@pytest.mark.parametrize("name", ["commit-msg", "pre-commit"])
def test_a_failing_commit_hook_shows_its_full_output(
    name: str, rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.advance_origin({"other.txt": "o\n"})
    _commit(rig.work, {"mine.txt": "m\n"}, "feat: mine")
    _failing_hook(rig, name)
    before = _snapshot(rig.work)

    assert cmd_catch_up(_args("--apply")) == 1

    captured = capsys.readouterr()
    assert captured.out.count("hook:") == 0
    assert "git commit failed: hook: files were modified by this hook" in captured.err
    assert "Output of the commit and its hooks:" in captured.err
    for line in ("formatter changed 2 files", "run it again", "colour \\x1b[31mred\\x1b[0m"):
        assert f"hook: {line}" in captured.err
    assert "\x1b" not in captured.err
    assert not _merge_head(rig.work).exists()
    assert _snapshot(rig.work) == before


def test_a_failing_commit_hook_error_carries_the_output_in_json(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.advance_origin({"other.txt": "o\n"})
    _commit(rig.work, {"mine.txt": "m\n"}, "feat: mine")
    _failing_hook(rig, "commit-msg")

    assert cmd_catch_up(_args("--apply", "--json")) == 1

    payload = json.loads(capsys.readouterr().out)
    lines = payload["error"].splitlines()
    assert lines[0] == "git commit failed: hook: files were modified by this hook"
    assert "  hook: formatter changed 2 files" in lines
    assert "  hook: run it again" in lines
    assert not any("\x1b" in line for line in lines)


@pytest.mark.parametrize(
    ("base", "subject"),
    [
        ("origin/main", "Merge remote-tracking branch 'origin/main' into feat/x"),
        ("side", "Merge branch 'side' into feat/x"),
        ("v9", "Merge tag 'v9' into feat/x"),
    ],
)
def test_the_merge_commit_gets_gits_usual_subject_and_merges_the_exact_sha(
    base: str, subject: str, rig: Rig
) -> None:
    rig.advance_origin({"other.txt": "o\n"})
    _commit(rig.work, {"mine.txt": "m\n"}, "feat: mine")
    _git(rig.work, "fetch", "-q", "origin")
    tip = _git(rig.work, "rev-parse", "origin/main")
    _git(rig.work, "branch", "side", tip)
    _git(rig.work, "tag", "v9", tip)

    assert cmd_catch_up(_args("--apply", "--no-fetch", "--base", base)) == 0

    assert _git(rig.work, "log", "-1", "--format=%s") == subject
    assert _parents(rig.work)[1] == tip
    assert _git(rig.work, "status", "--porcelain") == ""


def test_a_base_that_is_not_a_named_ref_keeps_gits_own_subject(rig: Rig) -> None:
    rig.advance_origin({"other.txt": "o\n"})
    _commit(rig.work, {"mine.txt": "m\n"}, "feat: mine")
    _git(rig.work, "fetch", "-q", "origin")
    tip = _git(rig.work, "rev-parse", "origin/main")

    assert cmd_catch_up(_args("--apply", "--no-fetch", "--base", tip)) == 0

    assert _git(rig.work, "log", "-1", "--format=%s") == f"Merge commit '{tip}' into feat/x"
    assert _parents(rig.work)[1] == tip


def test_an_up_to_date_preview_lists_no_writers_and_does_not_ask_for_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rig = _lock_rig(tmp_path, monkeypatch)
    plan = plan_catch_up(rig.work, CatchUpOptions(base=None, apply=False))
    assert plan.behind == 0
    assert plan.regenerators == []

    assert cmd_catch_up(_args()) == 0

    out = capsys.readouterr().out
    assert out.count("nothing to merge") == 1
    assert "Already up to date; nothing to merge." in out
    assert "Would run" not in out
    assert "Regenerators" not in out
    assert "rrt tree --snapshot" not in out
    assert "--apply" not in out
    assert "no changes made" in out


def preview_outcome_of(rig: Rig) -> git_catch_up.CatchUpOutcome:
    return git_catch_up.preview_outcome(
        plan_catch_up(rig.work, CatchUpOptions(base=None, apply=False))
    )


def test_an_up_to_date_json_preview_regenerates_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rig = _lock_rig(tmp_path, monkeypatch)
    assert cmd_catch_up(_args("--json")) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["regenerated"] == []
    assert payload["merged"] is False
    assert payload["error"] is None
    assert preview_outcome_of(rig).regenerated == []


def test_already_up_to_date(rig: Rig, capsys: pytest.CaptureFixture[str]) -> None:
    before = _snapshot(rig.work)
    assert cmd_catch_up(_args("--apply", "--json")) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["merged"] is False
    assert payload["commit"] is None
    assert payload["error"] is None
    assert _snapshot(rig.work) == before
    assert cmd_catch_up(_args("--apply")) == 0
    assert "up to date" in capsys.readouterr().out


def test_never_pushes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rig = _lock_rig(tmp_path, monkeypatch)
    _tree_lock_conflict(rig)
    refs_before = _git(rig.origin, "for-each-ref")
    seen: list[list[str]] = []
    real_run = subprocess.run

    def spy(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append([str(item) for item in cmd])
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy)
    assert cmd_catch_up(_args("--apply")) == 0
    capsys.readouterr()

    git_verbs = {cmd[1] for cmd in seen if cmd[0] == "git" and len(cmd) > 1}
    assert {"merge", "commit"} <= git_verbs
    assert not git_verbs & set(_APPLY_TOOLS)
    assert _git(rig.origin, "for-each-ref") == refs_before


def test_merge_is_committed_without_ever_opening_an_editor(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig.advance_origin({"other.txt": "o\n"})
    _commit(rig.work, {"mine.txt": "m\n"}, "feat: mine")
    seen: list[dict[str, str]] = []
    real_run = subprocess.run

    def spy(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        if cmd[:2] == ["git", "commit"]:
            seen.append(dict(kwargs["env"]))
            assert "--no-edit" in cmd
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy)
    assert cmd_catch_up(_args("--apply")) == 0
    assert seen[0]["GIT_EDITOR"] == "true"


def test_apply_json_shape(rig: Rig, capsys: pytest.CaptureFixture[str]) -> None:
    rig.advance_origin({"other.txt": "o\n"})
    assert cmd_catch_up(_args("--apply", "--json")) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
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
    assert payload["merged"] is True
    assert payload["dry_run"] is False
    assert len(payload["commit"]) == 40
    assert len(captured.out.splitlines()) == 1


def test_apply_refuses_during_a_merge_it_did_not_start(rig: Rig) -> None:
    _readme_conflict(rig)
    _git(rig.work, "fetch", "-q", "origin")
    _git(rig.work, "merge", "--no-commit", "--no-ff", "origin/main", check=False)
    marked = (rig.work / "README.md").read_text(encoding="utf-8")
    head = _merge_head(rig.work).read_text(encoding="utf-8")

    assert cmd_catch_up(_args("--apply")) == 1

    assert _merge_head(rig.work).read_text(encoding="utf-8") == head
    assert (rig.work / "README.md").read_text(encoding="utf-8") == marked


def test_apply_refuses_when_the_worktree_changed_after_planning(rig: Rig) -> None:
    rig.advance_origin({"other.txt": "o\n"})
    plan = plan_catch_up(rig.work, CatchUpOptions(base=None, apply=True))
    (rig.work / "stray.txt").write_text("x\n", encoding="utf-8")

    outcome = git_catch_up.apply_catch_up(plan)

    assert outcome.error is not None
    assert "uncommitted changes" in outcome.error
    assert "stray.txt" in outcome.error
    assert not _merge_head(rig.work).exists()
    assert (rig.work / "stray.txt").exists()


def _unrelated_base(rig: Rig) -> None:
    _git(rig.work, "switch", "-q", "--orphan", "island")
    _commit(rig.work, {"island.txt": "i\n"}, "chore: island")
    _git(rig.work, "switch", "-q", "feat/x")


def test_unrelated_histories_are_blocked_in_preview_and_apply(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    _unrelated_base(rig)
    before = _snapshot(rig.work)

    assert cmd_catch_up(_args("--base", "island", "--no-fetch")) == 1
    out = capsys.readouterr().out
    assert "unrelated histories" in out
    assert "no changes made" in out

    assert cmd_catch_up(_args("--base", "island", "--no-fetch", "--apply", "--json")) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["merged"] is False
    assert "unrelated histories" in payload["error"]
    assert _snapshot(rig.work) == before


def test_a_blocked_preview_carries_the_blocking_reason_as_its_error(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    _unrelated_base(rig)

    outcome = git_catch_up.preview_outcome(
        plan_catch_up(rig.work, CatchUpOptions(base="island", apply=False, fetch=False))
    )
    assert outcome.error is not None
    assert outcome.error.startswith("The merge cannot run: ")
    assert "unrelated histories" in outcome.error

    assert cmd_catch_up(_args("--base", "island", "--no-fetch", "--json")) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert payload["error"] == outcome.error


def test_a_failing_git_merge_is_an_error_and_changes_nothing(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.advance_origin({"other.txt": "o\n"})
    before = _snapshot(rig.work)
    real = git_catch_up._git

    def failing_merge(root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
        if args[0] == "merge":
            return subprocess.CompletedProcess(args, 1, b"", b"error: boom\n")
        return real(root, *args)

    monkeypatch.setattr(git_catch_up, "_git", failing_merge)
    assert cmd_catch_up(_args("--apply", "--json")) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "git merge failed: error: boom"
    assert _snapshot(rig.work) == before


def test_a_taken_file_that_holds_conflict_markers_is_never_committed(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    marked = "<<<<<<< a\none\n=======\ntwo\n>>>>>>> b\n"
    rig.advance_origin({"gen/a.txt": marked})
    _commit(rig.work, {"gen/a.txt": "me\n"}, "docs: local")
    before = _snapshot(rig.work)

    assert cmd_catch_up(_args("--apply", "--json")) == 1

    payload = json.loads(capsys.readouterr().out)
    assert payload["refused"] == ["gen/a.txt"]
    assert "conflict markers" in payload["error"]
    assert _snapshot(rig.work) == before


def test_conflicts_left_unstaged_abort_the_merge(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.advance_origin({"gen/a.txt": "up\n"})
    _commit(rig.work, {"gen/a.txt": "me\n"}, "docs: local")
    before = _snapshot(rig.work)
    monkeypatch.setattr(git_catch_up, "_stage", lambda root, paths: None)

    assert cmd_catch_up(_args("--apply", "--json")) == 1

    payload = json.loads(capsys.readouterr().out)
    assert payload["refused"] == ["gen/a.txt"]
    assert payload["error"] == "Some conflicts are still unresolved."
    assert _snapshot(rig.work) == before


def test_a_failing_git_add_aborts_the_merge(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.advance_origin({"gen/a.txt": "up\n"})
    _commit(rig.work, {"gen/a.txt": "me\n"}, "docs: local")
    before = _snapshot(rig.work)
    real = git_catch_up._git

    def failing_add(root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
        if args[0] == "add":
            return subprocess.CompletedProcess(args, 1, b"", b"fatal: boom\n")
        return real(root, *args)

    monkeypatch.setattr(git_catch_up, "_git", failing_add)
    assert cmd_catch_up(_args("--apply", "--json")) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "git add failed: fatal: boom"
    assert _snapshot(rig.work) == before


def test_a_failing_abort_is_reported_as_a_warning(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _readme_conflict(rig)
    real = git_catch_up._git

    def failing_abort(root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
        if args[:2] == ("merge", "--abort"):
            return subprocess.CompletedProcess(args, 1, b"", b"")
        return real(root, *args)

    monkeypatch.setattr(git_catch_up, "_git", failing_abort)
    assert cmd_catch_up(_args("--apply", "--json")) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["warnings"] == ["git merge --abort did not finish; check git status"]


def test_a_cleanup_that_cannot_list_untracked_files_still_reports_the_original_error(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _readme_conflict(rig)
    real_git = git_catch_up._git
    real_untracked = git_catch_up.git.untracked_paths
    aborted: list[bool] = []

    def spy(root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
        if args[:2] == ("merge", "--abort"):
            aborted.append(True)
        return real_git(root, *args)

    def failing_after_the_abort(root: Path) -> list[str]:
        if aborted:
            raise RuntimeError("git status failed: boom")
        return real_untracked(root)

    monkeypatch.setattr(git_catch_up, "_git", spy)
    monkeypatch.setattr(git_catch_up.git, "untracked_paths", failing_after_the_abort)

    assert cmd_catch_up(_args("--apply", "--json")) == 1

    payload = json.loads(capsys.readouterr().out)
    assert payload["refused"] == ["README.md"]
    assert payload["error"] == "Conflicts rrt cannot resolve; nothing was merged."
    assert payload["merged"] is False
    assert payload["warnings"] == [
        "could not list the new untracked files, so none were removed: git status failed: boom"
    ]


def _failed_writer_rig(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Rig, CatchUpPlan, Callable[[Sequence[str], Path], int]]:
    """Return a rig, its plan and a writer that fails after leaving two new untracked files."""
    rig = _lock_rig(tmp_path, monkeypatch)
    rig.advance_origin({"other.txt": "o\n"})
    _commit(rig.work, {"mine.txt": "m\n"}, "feat: mine")
    plan = plan_catch_up(rig.work, CatchUpOptions(base=None, apply=True))

    def writer(argv: Sequence[str], root: Path) -> int:
        (root / ".rrt").mkdir(exist_ok=True)
        (root / ".rrt" / "docs.lock.toml").write_text("owned\n", encoding="utf-8")
        (root / "stray.txt").write_text("another process\n", encoding="utf-8")
        return 1

    return rig, plan, writer


@pytest.mark.parametrize("failure", ["missing", "nonzero"])
def test_a_failed_git_clean_names_the_step_and_keeps_the_left_in_place_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    rig, plan, writer = _failed_writer_rig(tmp_path, monkeypatch)
    real = git_catch_up._git

    def broken_clean(root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
        if args[0] != "clean":
            return real(root, *args)
        if failure == "missing":
            raise FileNotFoundError("git")
        return subprocess.CompletedProcess(args, 1, b"", b"")

    monkeypatch.setattr(git_catch_up, "_git", broken_clean)

    outcome = git_catch_up.apply_catch_up(plan, runner=writer)

    assert outcome.merged is False
    assert outcome.error == "rrt tree --snapshot failed (exit 1)"
    assert not _merge_head(rig.work).exists()
    assert not any("git merge --abort did not finish" in item for item in outcome.warnings)
    assert len([item for item in outcome.warnings if "git clean" in item]) == 1
    (left,) = [item for item in outcome.warnings if "left in place" in item]
    assert "stray.txt" in left and "docs.lock.toml" not in left


def test_git_failing_while_listing_conflicts_aborts_the_merge(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.advance_origin({"other.txt": "o\n"})
    before = _snapshot(rig.work)

    def boom(cwd: Path) -> list[str]:
        raise RuntimeError("git diff failed: boom")

    monkeypatch.setattr(git_catch_up.git, "unmerged_paths", boom)
    assert cmd_catch_up(_args("--apply", "--json")) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "git diff failed: boom"
    assert _snapshot(rig.work) == before


def test_the_default_runners_report_a_missing_program(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    assert git_catch_up._run_command(["no-such-program-for-rrt"], rig.work) == 127
    assert "no-such-program-for-rrt" in capsys.readouterr().err
    assert git_catch_up._run_command([sys.executable, "-c", "print('hi')"], rig.work) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "hi" in captured.err


# ---------------------------------------------------------------------------
# preview output
# ---------------------------------------------------------------------------


def test_a_refused_preview_ends_with_the_dry_run_completion_line(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    _readme_conflict(rig)
    assert cmd_catch_up(_args()) == 1
    lines = capsys.readouterr().out.rstrip().splitlines()
    assert "The merge would be refused." in lines[-2]
    assert lines[-1].endswith("no changes made")


def test_shown_spells_out_control_characters_and_undecodable_bytes() -> None:
    assert git_catch_up._shown("a\nb\tc\x1b") == "a\\nb\\tc\\x1b"
    assert git_catch_up._shown("x\udcffy") == "x\\udcffy"
    assert git_catch_up._shown("plain dir/ü.md") == "plain dir/ü.md"


def test_a_conflict_path_with_a_newline_is_shown_on_one_line(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.advance_origin({"a\nb.txt": "up\n"})
    _commit(rig.work, {"a\nb.txt": "me\n"}, "docs: local")
    assert cmd_catch_up(_args()) == 1
    out = capsys.readouterr().out
    assert "a\\nb.txt" in out
    assert "a\nb.txt" not in out


# ---------------------------------------------------------------------------
# classifiers
# ---------------------------------------------------------------------------

_ANCHORED = (
    "Intro\n<!-- rrt:auto:start:rrt-docs-map -->\n"
    "<<<<<<< HEAD\nours\n=======\ntheirs\n>>>>>>> origin/main\n"
    "<!-- rrt:auto:end:rrt-docs-map -->\nOutro\n"
)


def test_has_conflict_markers() -> None:
    assert git_catch_up.has_conflict_markers(_ANCHORED)
    assert not git_catch_up.has_conflict_markers("Title\n=======\n")
    assert not git_catch_up.has_conflict_markers("<<<<<<< only\n")
    assert not git_catch_up.has_conflict_markers("=======\n>>>>>>> x\n<<<<<<< y\n")
    assert not git_catch_up.has_conflict_markers("")


def test_resolve_anchor_conflicts_keeps_ours_inside_the_anchor() -> None:
    resolved = git_catch_up.resolve_anchor_conflicts(_ANCHORED, anchor_id="rrt-docs-map")
    assert resolved == (
        "Intro\n<!-- rrt:auto:start:rrt-docs-map -->\nours\n"
        "<!-- rrt:auto:end:rrt-docs-map -->\nOutro\n"
    )


def test_resolve_anchor_conflicts_handles_diff3_and_crlf_hunks() -> None:
    text = _ANCHORED.replace("=======\n", "||||||| base\nancestor\n=======\n")
    assert "ancestor" not in (
        git_catch_up.resolve_anchor_conflicts(text, anchor_id="rrt-docs-map") or "ancestor"
    )
    crlf = _ANCHORED.replace("\n", "\r\n")
    assert git_catch_up.resolve_anchor_conflicts(crlf, anchor_id="rrt-docs-map") is not None


@pytest.mark.parametrize(
    "text",
    [
        "<<<<<<< a\nx\n=======\ny\n>>>>>>> b\n",
        "<!-- rrt:auto:start:rrt-docs-map -->\n<!-- rrt:auto:end:rrt-docs-map -->\n"
        "<<<<<<< a\nx\n=======\ny\n>>>>>>> b\n",
        "plain\n",
        "<!-- rrt:auto:start:rrt-docs-map -->\n<<<<<<< a\nx\n=======\ny\n",
        "<!-- rrt:auto:start:rrt-docs-map -->\n<<<<<<< a\nx\ny\n>>>>>>> b\n",
        "<!-- rrt:auto:start:rrt-docs-map -->\nx\n>>>>>>> b\n",
        "<!-- rrt:auto:start:rrt-docs-map -->\n<<<<<<< a\n"
        "<!-- rrt:auto:end:rrt-docs-map -->\n=======\ny\n>>>>>>> b\n",
        "<!-- rrt:auto:start:rrt-docs-map -->\n<<<<<<< a\nx\n=======\ny\n>>>>>>> b\n",
    ],
    ids=[
        "outside",
        "after-the-anchor",
        "no-hunk",
        "unclosed-hunk",
        "no-separator",
        "stray-close",
        "marker-inside-hunk",
        "unclosed-anchor",
    ],
)
def test_resolve_anchor_conflicts_refuses_what_is_not_inside_the_anchor(text: str) -> None:
    assert git_catch_up.resolve_anchor_conflicts(text, anchor_id="rrt-docs-map") is None


def test_union_gates_merges_by_key_and_refuses_what_it_cannot() -> None:
    base = render_gates({"a/": "one"}).encode()
    ours = render_gates({"a/": "one", "b/": "two"}).encode()
    theirs = render_gates({"a/": "one", "c/": "three"}).encode()
    merged = git_catch_up.union_gates({1: base, 2: ours, 3: theirs})
    assert merged == render_gates({"a/": "one", "b/": "two", "c/": "three"})
    assert git_catch_up.union_gates({2: ours, 3: theirs}) == merged
    mine = render_gates({"a/": "mine"}).encode()
    clash = render_gates({"a/": "other"}).encode()
    assert git_catch_up.union_gates({1: base, 2: mine, 3: clash}) is None
    assert git_catch_up.union_gates({1: base, 2: ours}) is None
    assert git_catch_up.union_gates({1: base, 3: theirs}) is None
    assert git_catch_up.union_gates({1: base, 2: ours, 3: b"not = [valid"}) is None
    assert git_catch_up.union_gates({1: base, 2: ours, 3: b"\xff"}) is None


def test_docs_map_and_gates_resolution_reject_unreadable_input(rig: Rig) -> None:
    assert git_catch_up._docs_map_resolution(None) is None
    assert git_catch_up._docs_map_resolution(b"\xff\xfe") is None
    assert git_catch_up._gates_resolution(rig.work, {2: "0" * 40, 3: "1" * 40}) is None


def test_a_blob_the_prediction_cannot_read_is_refused(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _gates_purpose_conflict(rig)
    monkeypatch.setattr(git_catch_up.git, "blob_bytes", lambda cwd, spec: None)
    plan = plan_catch_up(rig.work, CatchUpOptions(base=None, apply=False))
    assert plan.refused == [".rrt/gates.toml"]


# ---------------------------------------------------------------------------
# workflow/git.py: the helpers the apply step uses
# ---------------------------------------------------------------------------


def test_predict_merge_returns_the_tree_and_the_stages(rig: Rig) -> None:
    rig.advance_origin({"other.txt": "o\n"})
    _git(rig.work, "fetch", "-q", "origin")
    clean = git.predict_merge(rig.work, "HEAD", "origin/main")
    assert clean is not None
    assert (clean.conflicts, clean.stages) == ([], {})
    assert len(clean.tree) == 40

    _readme_conflict(rig)
    _git(rig.work, "fetch", "-q", "origin")
    found = git.predict_merge(rig.work, "HEAD", "origin/main")
    assert found is not None
    assert found.conflicts == ["README.md"]
    assert sorted(found.stages["README.md"]) == [1, 2, 3]
    assert git.blob_bytes(rig.work, found.stages["README.md"][3]) == b"upstream\n"
    marked = git.blob_bytes(rig.work, f"{found.tree}:README.md")
    assert marked is not None
    assert marked.startswith(b"<<<<<<< ")


def test_blob_bytes_is_none_for_a_missing_object_or_an_option(rig: Rig) -> None:
    assert git.blob_bytes(rig.work, "HEAD:README.md") == b"one\n"
    assert git.blob_bytes(rig.work, "HEAD:no-such-file") is None
    assert git.blob_bytes(rig.work, "--batch") is None


def test_untracked_paths_lists_unignored_untracked_files(rig: Rig) -> None:
    assert git.untracked_paths(rig.work) == []
    (rig.work / "new.txt").write_text("x\n", encoding="utf-8")
    (rig.work / ".gitignore").write_text("*.log\n", encoding="utf-8")
    (rig.work / "skip.log").write_text("x\n", encoding="utf-8")
    assert sorted(git.untracked_paths(rig.work)) == [".gitignore", "new.txt"]


def test_unmerged_stages_lists_every_stage_of_each_path(rig: Rig) -> None:
    assert git.unmerged_stages(rig.work) == {}
    _readme_conflict(rig)
    _git(rig.work, "fetch", "-q", "origin")
    _git(rig.work, "merge", "--no-commit", "--no-ff", "origin/main", check=False)
    stages = git.unmerged_stages(rig.work)
    assert list(stages) == ["README.md"]
    assert sorted(stages["README.md"]) == [1, 2, 3]
    with pytest.raises(RuntimeError, match="ls-files"):
        git.unmerged_stages(rig.work / "missing-directory")

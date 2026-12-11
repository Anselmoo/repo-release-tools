"""Tests for the base-ref resolver behind `rrt tree board`."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from repo_fixtures import init_git_repo

from repo_release_tools.commands._tree_board import BaseResolution, resolve_base

HINT = "fetch more history (actions/checkout fetch-depth: 0, or git fetch origin main)"


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def _commit(root: Path, name: str, message: str) -> str:
    (root / name).write_text(message, encoding="utf-8")
    _git(root, "add", name)
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD")


@pytest.fixture(autouse=True)
def _isolated_git(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "commit.gpgsign")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "false")


class Scenario:
    """A bare remote, a seed clone that pushes to it, and a work clone on a feature branch."""

    def __init__(self, tmp_path: Path) -> None:
        self.bare = tmp_path / "remote.git"
        _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(self.bare))
        self.seed = tmp_path / "seed"
        self.seed.mkdir()
        init_git_repo(self.seed, branch="main")
        self.fork_point = _commit(self.seed, "a.txt", "one")
        _git(self.seed, "remote", "add", "origin", str(self.bare))
        _git(self.seed, "push", "-q", "origin", "main")
        self.work = tmp_path / "work"
        _git(tmp_path, "clone", "-q", str(self.bare), str(self.work))
        _git(self.work, "config", "user.email", "t@example.com")
        _git(self.work, "config", "user.name", "Tester")
        _git(self.work, "switch", "-q", "-c", "feat/sample")
        self.head = _commit(self.work, "b.txt", "feature")

    def advance_default(self) -> str:
        """Push one more commit to the remote default branch and fetch it into the work clone."""
        tip = _commit(self.seed, "c.txt", "mainline")
        _git(self.seed, "push", "-q", "origin", "main")
        _git(self.work, "fetch", "-q", "origin")
        return tip


@pytest.fixture
def scenario(tmp_path: Path) -> Scenario:
    return Scenario(tmp_path)


def test_flag_wins_over_env(scenario: Scenario) -> None:
    env = {"CI_MERGE_REQUEST_DIFF_BASE_SHA": scenario.head}

    result = resolve_base(scenario.work, flag=scenario.fork_point, env=env)

    assert result.source == "flag"
    assert result.sha == scenario.fork_point
    assert result.reachable is True
    assert result.error is None


def test_gitlab_env_used_when_set(scenario: Scenario) -> None:
    env = {"CI_MERGE_REQUEST_DIFF_BASE_SHA": scenario.fork_point}

    result = resolve_base(scenario.work, flag=None, env=env)

    assert result.source == "gitlab-mr"
    assert result.sha == scenario.fork_point


def _merged_results_head(scenario: Scenario) -> str:
    """Advance the target branch, then make HEAD a merge commit on top of its tip."""
    tip = scenario.advance_default()
    _git(scenario.work, "merge", "-q", "--no-ff", "-m", "merged results", "origin/main")
    return tip


def test_gitlab_target_branch_sha_wins_over_diff_base_in_merged_results(
    scenario: Scenario,
) -> None:
    tip = _merged_results_head(scenario)
    env = {
        "CI_MERGE_REQUEST_TARGET_BRANCH_SHA": tip,
        "CI_MERGE_REQUEST_DIFF_BASE_SHA": scenario.fork_point,
    }

    result = resolve_base(scenario.work, flag=None, env=env)

    assert result.source == "gitlab-mr"
    assert result.sha == tip
    assert result.error is None


def test_gitlab_diff_base_is_used_when_only_it_is_set(scenario: Scenario) -> None:
    _merged_results_head(scenario)
    env = {"CI_MERGE_REQUEST_DIFF_BASE_SHA": scenario.fork_point}

    result = resolve_base(scenario.work, flag=None, env=env)

    assert (result.source, result.sha) == ("gitlab-mr", scenario.fork_point)


def test_gitlab_empty_target_branch_sha_falls_to_diff_base(scenario: Scenario) -> None:
    env = {
        "CI_MERGE_REQUEST_TARGET_BRANCH_SHA": "  ",
        "CI_MERGE_REQUEST_DIFF_BASE_SHA": scenario.fork_point,
    }

    assert resolve_base(scenario.work, flag=None, env=env).sha == scenario.fork_point


def test_gitlab_unresolvable_target_branch_sha_never_falls_through(
    scenario: Scenario,
) -> None:
    env = {
        "CI_MERGE_REQUEST_TARGET_BRANCH_SHA": "0" * 40,
        "CI_MERGE_REQUEST_DIFF_BASE_SHA": scenario.fork_point,
    }

    result = resolve_base(scenario.work, flag=None, env=env)

    assert result.reachable is False
    assert result.source == "gitlab-mr"
    assert result.error is not None
    assert "CI_MERGE_REQUEST_TARGET_BRANCH_SHA" in result.error
    assert "CI_MERGE_REQUEST_DIFF_BASE_SHA" not in result.error


def test_gitlab_wins_over_github(scenario: Scenario) -> None:
    env = {
        "CI_MERGE_REQUEST_DIFF_BASE_SHA": scenario.fork_point,
        "GITHUB_BASE_SHA": scenario.head,
    }

    assert resolve_base(scenario.work, flag=None, env=env).source == "gitlab-mr"


def test_empty_env_values_count_as_unset(scenario: Scenario) -> None:
    env = {"CI_MERGE_REQUEST_DIFF_BASE_SHA": "", "GITHUB_BASE_SHA": ""}

    assert resolve_base(scenario.work, flag="", env=env).source == "merge-base"


def test_github_base_sha_then_event_payload(scenario: Scenario, tmp_path: Path) -> None:
    from_env = resolve_base(scenario.work, flag=None, env={"GITHUB_BASE_SHA": scenario.fork_point})
    assert from_env.source == "github-pr"
    assert from_env.sha == scenario.fork_point

    event = tmp_path / "event.json"
    event.write_text(
        json.dumps({"pull_request": {"base": {"sha": scenario.fork_point}}}), encoding="utf-8"
    )
    from_event = resolve_base(scenario.work, flag=None, env={"GITHUB_EVENT_PATH": str(event)})
    assert from_event.source == "github-pr"
    assert from_event.sha == scenario.fork_point


def test_event_payload_merge_group_fallback(scenario: Scenario, tmp_path: Path) -> None:
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"merge_group": {"base_sha": scenario.fork_point}}), "utf-8")

    result = resolve_base(scenario.work, flag=None, env={"GITHUB_EVENT_PATH": str(event)})

    assert result.source == "github-pr"
    assert result.sha == scenario.fork_point


@pytest.mark.parametrize(
    "payload",
    ["not json", "[]", '{"pull_request": 3}', '{"pull_request": {"base": {"sha": 7}}}', "{}"],
)
def test_event_payload_without_base_is_not_a_source(
    scenario: Scenario, tmp_path: Path, payload: str
) -> None:
    event = tmp_path / "event.json"
    event.write_text(payload, encoding="utf-8")

    result = resolve_base(scenario.work, flag=None, env={"GITHUB_EVENT_PATH": str(event)})

    assert result.source == "merge-base"


def test_missing_event_file_is_not_a_source(scenario: Scenario, tmp_path: Path) -> None:
    env = {"GITHUB_EVENT_PATH": str(tmp_path / "absent.json")}

    assert resolve_base(scenario.work, flag=None, env=env).source == "merge-base"


def test_github_base_tip_reduced_to_merge_base(scenario: Scenario) -> None:
    tip = scenario.advance_default()
    assert tip != scenario.fork_point

    result = resolve_base(scenario.work, flag=None, env={"GITHUB_BASE_SHA": tip})

    assert result.sha == scenario.fork_point
    assert result.source == "github-pr"


def test_merge_base_with_origin_default(scenario: Scenario) -> None:
    result = resolve_base(scenario.work, flag=None, env={})

    assert result.source == "merge-base"
    assert result.sha == scenario.fork_point
    assert result.default_ref == "origin/main"
    assert result.reachable is True


def test_default_branch_moved_note(scenario: Scenario) -> None:
    assert resolve_base(scenario.work, flag=None, env={}).default_moved is False

    scenario.advance_default()

    moved = resolve_base(scenario.work, flag=None, env={})
    assert moved.default_moved is True
    assert moved.sha == scenario.fork_point


def test_flag_at_default_tip_is_not_moved(scenario: Scenario) -> None:
    tip = scenario.advance_default()
    _git(scenario.work, "merge", "-q", "--no-edit", "origin/main")

    result = resolve_base(scenario.work, flag=tip, env={})

    assert result.sha == tip
    assert result.default_moved is False


def test_shallow_clone_unfetched_base_is_unreachable_without_fallthrough(
    scenario: Scenario, tmp_path: Path
) -> None:
    scenario.advance_default()
    shallow = tmp_path / "shallow"
    _git(tmp_path, "clone", "-q", "--depth", "1", f"file://{scenario.bare}", str(shallow))
    env = {"CI_MERGE_REQUEST_DIFF_BASE_SHA": scenario.fork_point, "GITHUB_BASE_SHA": "HEAD"}

    result = resolve_base(shallow, flag=None, env=env)

    assert result.reachable is False
    assert result.sha is None
    assert result.source == "gitlab-mr"
    assert result.error is not None
    assert "fetch-depth: 0" in result.error
    assert "CI_MERGE_REQUEST_DIFF_BASE_SHA" in result.error
    assert result.error.endswith(HINT)


def test_unknown_flag_is_unreachable_and_never_falls_through(scenario: Scenario) -> None:
    result = resolve_base(scenario.work, flag="no-such-ref", env={})

    assert result.reachable is False
    assert result.source == "flag"
    assert result.error is not None
    assert "no-such-ref" in result.error
    assert result.error.endswith(HINT)


def test_option_like_flag_is_unreachable(scenario: Scenario) -> None:
    result = resolve_base(scenario.work, flag="--output=x", env={})

    assert result.reachable is False
    assert result.source == "flag"


def test_unrelated_histories_are_unreachable(scenario: Scenario) -> None:
    _git(scenario.work, "switch", "-q", "--orphan", "island")
    _commit(scenario.work, "z.txt", "island")

    result = resolve_base(scenario.work, flag=None, env={})

    assert result.reachable is False
    assert result.source == "merge-base"
    assert result.default_ref == "origin/main"
    assert result.error is not None
    assert result.error.endswith(HINT)


def test_no_remote_and_no_flag_is_unreachable(tmp_path: Path) -> None:
    init_git_repo(tmp_path, branch="main")
    _commit(tmp_path, "a.txt", "one")

    result = resolve_base(tmp_path, flag=None, env={})

    assert result.reachable is False
    assert result.source is None
    assert result.default_ref is None
    assert result.default_moved is False
    assert result.error is not None
    assert result.error.endswith(
        "fetch more history (actions/checkout fetch-depth: 0, or git fetch origin <default-branch>)"
    )


def test_custom_remote_name_and_candidates(scenario: Scenario) -> None:
    _git(scenario.work, "remote", "rename", "origin", "upstream")
    _git(scenario.work, "remote", "set-head", "upstream", "-d")

    result = resolve_base(
        scenario.work, flag=None, env={}, remote="upstream", branch_candidates=("trunk", "main")
    )

    assert result.default_ref == "upstream/main"
    assert result.sha == scenario.fork_point


def test_base_resolution_reachable_property() -> None:
    assert BaseResolution("a" * 40, "flag", None, False, None).reachable is True
    assert BaseResolution(None, "flag", None, False, "boom").reachable is False


def test_option_like_remote_is_unreachable_without_running_git(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _no_git(*args: object, **kwargs: object) -> object:
        raise AssertionError(f"git must not run for an option-like remote: {args}")

    monkeypatch.setattr(subprocess, "run", _no_git)

    result = resolve_base(scenario.work, flag=None, env={}, remote="--output=x")

    assert result.reachable is False
    assert result.source is None
    assert result.default_ref is None
    assert result.default_moved is False
    assert result.error is not None
    assert "--output=x" in result.error


@pytest.mark.parametrize(
    "name",
    ["CI_MERGE_REQUEST_TARGET_BRANCH_SHA", "CI_MERGE_REQUEST_DIFF_BASE_SHA", "GITHUB_BASE_SHA"],
)
def test_ci_variable_with_trailing_newline_is_stripped(scenario: Scenario, name: str) -> None:
    result = resolve_base(scenario.work, flag=None, env={name: f"{scenario.fork_point}\n"})

    assert result.sha == scenario.fork_point
    assert result.source in {"gitlab-mr", "github-pr"}
    assert result.error is None


def test_whitespace_only_ci_variable_counts_as_unset(scenario: Scenario) -> None:
    result = resolve_base(scenario.work, flag=None, env={"CI_MERGE_REQUEST_DIFF_BASE_SHA": " \n"})

    assert result.source == "merge-base"

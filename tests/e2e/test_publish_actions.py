"""The shell steps of the publish Actions, run as bash would run them on a runner."""

from __future__ import annotations

import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from harness import rrt_env
from publish_fixtures import PublishRepo, isolate

pytestmark = pytest.mark.e2e

_ACTIONS = Path(__file__).resolve().parents[2] / "actions"
_GATE = 'require_approval = true\napproval_sources = ["gitlab"]'


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    isolate(tmp_path, monkeypatch)


def _action(name: str) -> str:
    return (_ACTIONS / name / "action.yml").read_text(encoding="utf-8")


def _scripts(name: str) -> list[str]:
    """Return the ``run: |`` blocks of an Action, read as data only."""
    blocks = re.findall(r"^      run: \|\n((?:        .*\n|\n)+)", _action(name), re.MULTILINE)
    return [textwrap.dedent(block) for block in blocks]


def _run_step(
    tmp_path: Path, repo: PublishRepo, action: str, **env: str
) -> tuple[int, dict[str, str], str]:
    """Run the last script of *action*. Return exit code, step outputs and the log."""
    shim = tmp_path / "bin" / "rrt"
    shim.parent.mkdir(exist_ok=True)
    shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m repo_release_tools "$@"\n')
    shim.chmod(0o755)
    output = tmp_path / "output"
    output.write_text("")
    environment = rrt_env(
        RUNNER_TEMP=str(tmp_path), GITHUB_OUTPUT=str(output), GITHUB_TOKEN="", **env
    )
    environment["PATH"] = f"{shim.parent}:{Path(sys.executable).parent}:{environment['PATH']}"
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", _scripts(action)[-1]],
        cwd=repo.root,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    pairs = [line.partition("=") for line in output.read_text().splitlines()]
    return result.returncode, {k: v for k, _, v in pairs}, result.stdout + result.stderr


@pytest.mark.parametrize("name", ["publish-review", "publish-snapshot"])
def test_no_input_is_pasted_into_a_script(name: str) -> None:
    """An expression inside ``run`` would let an input run as shell code."""
    runs = _scripts(name)
    assert runs
    text = _action(name)
    assert "${{" not in "".join(runs)
    assert not re.search(r"^ +run: (?!\|).*\$\{\{", text, re.MULTILINE)


def test_the_review_action_pins_its_dependencies_and_keeps_the_page_for_days() -> None:
    text = _action("publish-review")
    uses = re.findall(r"uses: (\S+)", text)
    assert len(uses) == 2
    assert all(re.fullmatch(r"[\w/-]+@[0-9a-f]{40}", use) for use in uses)
    match = re.search(r"retention-days: (\d+)", text)
    assert match is not None and 1 <= int(match[1]) <= 7


def test_review_then_publish(tmp_path: Path) -> None:
    repo = PublishRepo(tmp_path, gate=_GATE)
    code, outputs, log = _run_step(tmp_path, repo, "publish-review", TARGET="mirror")
    assert code == 0, log
    assert outputs["needs-approval"] == "true"
    assert re.fullmatch("[0-9a-f]{64}", outputs["digest"])
    assert "sub/open.txt" in Path(outputs["page"]).read_text(encoding="utf-8")

    approved = {
        "GITLAB_CI": "true",
        "CI_COMMIT_SHA": repo.git("rev-parse", "HEAD"),
        "CI_JOB_MANUAL": "true",
        "CI_COMMIT_REF_PROTECTED": "true",
        "GITLAB_USER_LOGIN": "ann",
    }
    publish = {"TARGET": "mirror", "CONFIRM": "true", **approved}
    for digest, confirm, published in (
        ("", "true", False),
        ("0" * 64, "true", False),
        (outputs["digest"], "false", False),
        (outputs["digest"], "true", True),
    ):
        env = {**publish, "EXPECT_DIGEST": digest, "CONFIRM": confirm}
        code, _, log = _run_step(tmp_path, repo, "publish-snapshot", **env)
        assert (code == 0) is (published or confirm == "false"), log
        assert bool(repo.published()) is published, log

    repo.commit({"sub/open.txt": "changed\n"})
    code, outputs, log = _run_step(tmp_path, repo, "publish-review", TARGET="mirror")
    assert (code, outputs["needs-approval"]) == (0, "false"), log


def test_both_actions_take_a_finished_tree(tmp_path: Path) -> None:
    repo = PublishRepo(tmp_path, gate=_GATE)
    tree = repo.git("rev-parse", "HEAD:internal")
    code, outputs, log = _run_step(tmp_path, repo, "publish-review", TARGET="mirror", TREE=tree)
    assert code == 0, log
    env = {
        "TARGET": "mirror",
        "CONFIRM": "true",
        "EXPECT_DIGEST": outputs["digest"],
        "GITLAB_CI": "true",
        "CI_COMMIT_SHA": repo.git("rev-parse", "HEAD"),
        "CI_JOB_MANUAL": "true",
        "CI_COMMIT_REF_PROTECTED": "true",
        "GITLAB_USER_LOGIN": "ann",
    }
    code, _, log = _run_step(tmp_path, repo, "publish-snapshot", **env)
    assert (code, repo.published()) == (1, []), log
    code, _, log = _run_step(tmp_path, repo, "publish-snapshot", TREE=tree, **env)
    assert code == 0, log
    assert repo.published() == ["geheim-ä.txt", "plain.txt"]


@pytest.mark.parametrize("target", ["nope", "--help", "x$(touch ran)"])
def test_a_failed_review_fails_the_job(tmp_path: Path, target: str) -> None:
    repo = PublishRepo(tmp_path, gate=_GATE)
    code, outputs, log = _run_step(tmp_path, repo, "publish-review", TARGET=target)
    assert code == 1, log
    assert outputs == {}
    assert not (repo.root / "ran").exists()


def test_an_unreadable_mirror_fails_the_job(tmp_path: Path) -> None:
    repo = PublishRepo(tmp_path, gate=_GATE)
    repo.mirror.rename(tmp_path / "gone")
    code, outputs, _ = _run_step(tmp_path, repo, "publish-review", TARGET="mirror")
    assert (code, outputs) == (3, {})

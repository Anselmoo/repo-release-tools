"""Which jobs of ``cicd.yml`` run for which event (issue #271 Tier 4b).

GitHub skips a job when any job before it, direct or not, failed or was skipped. An
``if`` with a status function turns that rule off. The tests simulate both rules with
the real ``needs`` and ``if`` of the workflow and with the outputs of the real plan.
"""

from __future__ import annotations

import re
import shlex
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import yaml

from repo_release_tools.cli import build_parser
from repo_release_tools.commands import release_plan
from repo_release_tools.config import load_config

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/cicd.yml"
JOBS: dict[str, Any] = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]

STATUS_FUNCTION = re.compile(r"\b(?:success|always|failure|cancelled)\(\)")
CHECKS = {"lint", "verify", "test"}
BUILDS = {"build", "build-mcpb", "sbom", "attest"}
RELEASE = {
    "plan",
    "docker-image-check",
    "docker-publish",
    "publish-testpypi",
    "verify-testpypi",
    "publish-pypi",
    "verify-pypi",
    "github-release",
}
PUBLISHERS = {
    "docker-publish",
    "publish-testpypi",
    "publish-pypi",
    "publish-mcp-registry",
    "github-release",
}


@dataclass(frozen=True)
class Event:
    """A workflow trigger, with the jobs that fail in the run."""

    name: str
    ref: str
    source_version: str = "2.0.0"
    failing: frozenset[str] = field(default_factory=frozenset)


def _needs(job: str) -> list[str]:
    needs = JOBS[job].get("needs", [])
    return [needs] if isinstance(needs, str) else needs


def _ancestors(job: str) -> set[str]:
    direct = set(_needs(job))
    return direct.union(*(_ancestors(need) for need in direct))


def _steps(job: str) -> list[dict[str, Any]]:
    return JOBS[job]["steps"]


def _evaluate(expression: str, context: dict[str, str]) -> bool:
    """Evaluate a GitHub expression made of the operators and functions used here."""

    def translate(match: re.Match[str]) -> str:
        text, name = match["text"], match["name"]
        if text is not None:
            return repr(text)
        if name is not None:
            return repr(context.get(name, "")) if "." in name else name
        return {"&&": " and ", "||": " or ", "!": " not "}[match["op"]]

    python = re.sub(
        r"'(?P<text>[^']*)'|(?P<name>[A-Za-z_][\w.-]*)|(?P<op>&&|\|\||!(?!=))",
        translate,
        " ".join(expression.split()),
    )
    functions = {"startsWith": str.startswith, "cancelled": lambda: False}
    return bool(eval(python, {"__builtins__": {}}, functions))


def _plan_outputs(monkeypatch: pytest.MonkeyPatch, event: Event) -> tuple[bool, dict[str, str]]:
    """Return the outcome and the job outputs of the real plan for *event*'s tag."""
    monkeypatch.setattr(release_plan, "read_release_version", lambda _: event.source_version)
    plan = release_plan.build_release_plan(
        load_config(ROOT), tag=event.ref.removeprefix("refs/tags/"), strict=True
    )
    steps = release_plan.github_outputs(plan)
    outputs = {}
    for name, value in JOBS["plan"]["outputs"].items():
        match = re.fullmatch(r"\$\{\{ steps\.plan\.outputs\.([\w-]+) \}\}", value)
        assert match is not None
        outputs[name] = steps[match[1]]
    return plan.ok, outputs


def _simulate(monkeypatch: pytest.MonkeyPatch, event: Event) -> dict[str, str]:
    """Return the result of every job for *event*."""
    results: dict[str, str] = {}
    context = {"github.event_name": event.name, "github.ref": event.ref}

    def visit(job: str) -> None:
        if job in results:
            return
        for need in _needs(job):
            visit(need)
        condition = str(JOBS[job].get("if", "true"))
        # Only direct needs are in the `needs` context.
        visible = {
            key: value
            for key, value in context.items()
            if not key.startswith("needs.") or key.split(".")[1] in _needs(job)
        }
        runs = condition == "true" or _evaluate(condition, visible)
        if not STATUS_FUNCTION.search(condition):
            runs = runs and all(results[name] == "success" for name in _ancestors(job))
        failed = job in event.failing
        if runs and job == "plan":
            ok, outputs = _plan_outputs(monkeypatch, event)
            failed = failed or not ok
            context.update({f"needs.plan.outputs.{k}": v for k, v in outputs.items()})
        results[job] = "skipped" if not runs else "failure" if failed else "success"
        context[f"needs.{job}.result"] = results[job]

    for job in JOBS:
        visit(job)
    return results


def _ran(results: dict[str, str]) -> set[str]:
    return {job for job, result in results.items() if result != "skipped"}


def _tag(tag: str, source: str, *failing: str) -> Event:
    return Event("push", f"refs/tags/{tag}", source, frozenset(failing))


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        pytest.param(
            Event("pull_request", "refs/pull/1/merge"),
            CHECKS | {"docker-image-check"},
            id="pull-request",
        ),
        pytest.param(
            Event("push", "refs/heads/main"),
            CHECKS | BUILDS | {"docker-image-check", "publish-testpypi"},
            id="main",
        ),
        pytest.param(Event("push", "refs/heads/feat/x"), CHECKS | BUILDS, id="feature"),
        pytest.param(
            Event("workflow_dispatch", "refs/heads/main"),
            CHECKS | BUILDS | {"docker-image-check"},
            id="dispatch",
        ),
        pytest.param(
            _tag("v2.1.0", "2.1.0"),
            CHECKS | BUILDS | RELEASE | {"publish-mcp-registry"},
            id="final",
        ),
        pytest.param(
            _tag("v2.1.0.post1", "2.1.0.post1"),
            CHECKS | BUILDS | RELEASE | {"publish-mcp-registry"},
            id="post",
        ),
        pytest.param(
            _tag("v2.1.0-rc.1", "2.1.0-rc.1"), CHECKS | BUILDS | RELEASE, id="release-candidate"
        ),
        pytest.param(
            _tag("v2.1.0.dev3", "2.1.0.dev3"),
            CHECKS | BUILDS | {"plan", "docker-image-check"},
            id="dev",
        ),
    ],
)
def test_jobs_that_run(monkeypatch: pytest.MonkeyPatch, event: Event, expected: set[str]) -> None:
    assert _ran(_simulate(monkeypatch, event)) == expected


@pytest.mark.parametrize(
    "event",
    [
        pytest.param(_tag("v2.1.0", "2.0.0"), id="tag-differs-from-the-files"),
        pytest.param(_tag("v2.1.0-foo", "2.1.0-foo"), id="unknown-channel"),
        pytest.param(_tag("v2.1.0", "2.1.0", "plan"), id="plan-job-failed"),
    ],
)
def test_a_failed_plan_publishes_nothing(monkeypatch: pytest.MonkeyPatch, event: Event) -> None:
    results = _simulate(monkeypatch, event)
    assert results["plan"] == "failure"
    assert not _ran(results) & PUBLISHERS
    assert results["build"] == results["test"] == "success"


@pytest.mark.parametrize(
    "failing", ["lint", "test", "build", "build-mcpb", "docker-image-check", "sbom", "attest"]
)
@pytest.mark.parametrize("ref", ["refs/heads/main", "refs/tags/v2.1.0"])
def test_a_failed_check_or_build_publishes_nothing_to_an_index(
    monkeypatch: pytest.MonkeyPatch, failing: str, ref: str
) -> None:
    results = _simulate(monkeypatch, Event("push", ref, "2.1.0", frozenset({failing})))
    assert not _ran(results) & {"publish-testpypi", "publish-pypi", "github-release"}


@pytest.mark.parametrize("failing", ["docker-image-check", "build", "build-mcpb"])
def test_no_image_is_pushed_after_a_wrong_artifact(
    monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """The jobs that compare the artifacts with the tag come before the image push."""
    results = _simulate(monkeypatch, _tag("v2.1.0", "2.1.0", failing))
    assert not _ran(results) & {"docker-publish", "publish-mcp-registry", "github-release"}


def test_no_check_or_build_job_depends_on_the_plan() -> None:
    """The plan is skipped on main, and a skip passes on to every job after it."""
    for job in CHECKS | BUILDS | {"docker-image-check"}:
        assert "plan" not in _ancestors(job), job


def test_every_publish_job_reads_the_plan() -> None:
    for job in PUBLISHERS:
        assert "plan" in _needs(job), job
        assert "needs.plan.outputs." in JOBS[job]["if"], job


def test_a_status_function_comes_with_a_check_of_every_needed_job() -> None:
    conditions = {job: str(spec.get("if", "")) for job, spec in JOBS.items()}
    with_status = {job for job, text in conditions.items() if STATUS_FUNCTION.search(text)}
    assert with_status == {"publish-testpypi"}
    for job in with_status:
        for need in _needs(job):
            assert f"needs.{need}.result == 'success'" in conditions[job], (job, need)


def _rrt_commands() -> list[tuple[str, list[str]]]:
    """Return the job and arguments of each ``rrt release plan`` or ``verify-dist`` call."""
    pattern = re.compile(r"-m repo_release_tools (release (?:plan|verify-dist|notes) [^;\n]*)")
    return [
        (job, shlex.split(command))
        for job in JOBS
        for step in _steps(job)
        for command in pattern.findall(step.get("run", ""))
    ]


def test_the_rrt_calls_of_the_workflow_parse() -> None:
    commands = _rrt_commands()
    assert {(job, args[1]) for job, args in commands} == {
        ("plan", "plan"),
        ("docker-image-check", "plan"),
        ("docker-image-check", "verify-dist"),
        ("build", "verify-dist"),
        ("build-mcpb", "verify-dist"),
        ("github-release", "notes"),
    }
    for _, args in commands:
        parsed = build_parser().parse_args(args)
        assert args[1] != "plan" or (parsed.strict and parsed.github_output)


def test_the_steps_that_call_rrt_take_the_tag_through_the_environment() -> None:
    for job in JOBS:
        for step in _steps(job):
            run = step.get("run", "")
            if "-m repo_release_tools release" in run:
                assert "${{" not in run, (job, step["name"])
                assert step["env"]["PYTHONPATH"] == "src"


def test_the_image_check_comes_before_the_push() -> None:
    names = [step.get("name") for step in _steps("docker-image-check")]
    assert names.index("Build Docker image") < names.index("Compare the image with the tag")
    [build] = [s for s in _steps("docker-publish") if s.get("with", {}).get("push") is True]
    assert build["with"]["tags"] == "${{ needs.plan.outputs.oci-tags }}"


def test_a_prerelease_is_a_draft_until_its_files_are_uploaded() -> None:
    """The release action publishes a pre-release first, and then nothing can be added."""
    [create, publish] = _steps("github-release")[-2:]
    flag = "${{ needs.plan.outputs.is-prerelease }}"
    assert create["with"]["prerelease"] == create["with"]["draft"] == flag
    assert "needs.plan.outputs.is-prerelease == 'true'" in publish["if"]
    assert "--draft=false" in publish["run"]


@pytest.mark.parametrize(
    ("answer", "exists"),
    [("echo false", "true"), ("echo true", "false"), ("exit 1", "false")],
    ids=["published", "draft", "absent"],
)
def test_a_rerun_stops_only_at_a_published_release(
    tmp_path: Path, answer: str, exists: str
) -> None:
    [step] = [s for s in _steps("github-release") if s.get("id") == "existing"]
    shim = tmp_path / "gh"
    shim.write_text(f"#!/bin/sh\n{answer}\n", encoding="utf-8")
    shim.chmod(0o755)
    output = tmp_path / "output"
    env = {
        "PATH": f"{tmp_path}:/usr/bin:/bin",
        "TAG": "v2.1.0",
        "GITHUB_REPOSITORY": "o/r",
        "GITHUB_OUTPUT": str(output),
    }
    subprocess.run(["bash", "-eo", "pipefail", "-c", step["run"]], env=env, check=True)
    assert output.read_text(encoding="utf-8") == f"exists={exists}\n"


@pytest.mark.parametrize(
    ("version", "expected"),
    [("1.20.0", ["path=release-notes.md", "generate=false"]), ("99.0.0", ["generate=true"])],
)
def test_the_release_notes_come_from_the_changelog_or_from_github(
    tmp_path: Path, version: str, expected: list[str]
) -> None:
    [step] = [s for s in _steps("github-release") if s.get("id") == "notes"]
    for name in ("pyproject.toml", "CHANGELOG.md"):
        (tmp_path / name).write_bytes((ROOT / name).read_bytes())
    output = tmp_path / "output"
    env = {
        "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin",
        "PYTHONPATH": str(ROOT / "src"),
        "VERSION": version,
        "GITHUB_OUTPUT": str(output),
    }
    subprocess.run(
        ["bash", "-eo", "pipefail", "-c", step["run"]],
        cwd=tmp_path,
        env=env,
        check=True,
        capture_output=True,
    )
    assert output.read_text(encoding="utf-8").splitlines() == expected
    assert (tmp_path / "release-notes.md").exists() is (version == "1.20.0")


@pytest.mark.parametrize(("installed", "code"), [("2.1.0rc1", 0), ("2.0.0", 1)])
def test_the_image_check_compares_the_installed_package(
    tmp_path: Path, installed: str, code: int
) -> None:
    """The label comes from the tag, so only the package inside the image is evidence."""
    [step] = [
        s for s in _steps("docker-image-check") if s.get("name") == "Compare the image with the tag"
    ]
    shim = tmp_path / "docker"
    shim.write_text(f"#!/bin/sh\necho {installed}\n", encoding="utf-8")
    shim.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}:{Path(sys.executable).parent}:/usr/bin:/bin",
        "PYTHONPATH": str(ROOT / "src"),
        "VERSION": "2.1.0-rc.1",
    }
    script = step["run"].split("docker inspect")[0]
    assert script != step["run"]
    result = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", script], env=env, check=False, capture_output=True
    )
    assert result.returncode == code

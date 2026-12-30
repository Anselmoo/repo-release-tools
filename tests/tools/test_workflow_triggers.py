"""Tests for the jobs that a release starts.

The expected results follow the GitHub documentation, "Events that trigger workflows"
and "Workflow syntax for GitHub Actions" with its filter pattern cheat sheet.
"""

from __future__ import annotations

import doctest
from pathlib import Path

import pytest

from repo_release_tools.tools import workflow_triggers
from repo_release_tools.tools.workflow_triggers import (
    ReleaseJob,
    job_effect,
    matches_filter,
    release_jobs,
)
from repo_release_tools.tools.workflow_yaml import WorkflowSyntaxError

_ROOT = Path(__file__).resolve().parents[2]
_JOBS = "jobs:\n  a:\n    runs-on: x\n    steps: []\n"


def _jobs(
    files: dict[str, str | None] | str, *, tag: str = "v1.4.0", prerelease: bool | None = False
) -> list[ReleaseJob]:
    if isinstance(files, str):
        files = {"w.yml": files}
    paths = {f".github/workflows/{name}": text for name, text in files.items()}
    return list(release_jobs(paths, tag, prerelease=prerelease))


def _status(on: str, **kwargs: object) -> str | None:
    """Return the status of a one-job workflow with this ``on`` text, or ``None``."""
    found = _jobs(f"{on}\n{_JOBS}", **kwargs)  # ty: ignore[invalid-argument-type]
    assert len(found) <= 1
    return found[0].status if found else None


def test_doctests() -> None:
    assert doctest.testmod(workflow_triggers).failed == 0


# -- filter patterns ----------------------------------------------------------


@pytest.mark.parametrize(
    ("patterns", "ref", "matches"),
    [
        (["v1.4.0"], "v1.4.0", True),
        (["v1.4.0"], "v1x4.0", False),
        (["v1.4"], "v1.4.0", False),
        (["*"], "v1.4.0", True),
        (["*"], "pkg/v1.4.0", False),
        (["**"], "pkg/v1.4.0", True),
        (["pkg/*"], "pkg/v1.4.0", True),
        (["pkg/*"], "pkg/a/v1", False),
        (["pkg/**"], "pkg/a/v1", True),
        (["v2*"], "v2", True),
        (["*feature"], "ver-10-feature", True),
        (["v*.*.*"], "v1.4.0-rc.1", True),
        (["v[12].[0-9]+.[0-9]+"], "v1.10.1", True),
        (["v[12].[0-9]+.[0-9]+"], "v3.0.0", False),
        (["v[0-9]+.[0-9]+.[0-9]+"], "v1.4.0-rc.1", False),
        (["v[0-9].[0-9].[0-9]"], "v1.10.0", False),
        (["[CB]at"], "Cat", True),
        (["[CB]at"], "cat", False),
        (["*.jsx?"], "page.js", True),
        (["*.jsx?"], "page.jsx", True),
        (["*.jsx?"], "page.jsxx", False),
        (["v1\\+x"], "v1+x", True),
        (["v1+x"], "v111x", True),
        (["v1+x"], "v1+x", False),
        (["v*", "!v*-rc*"], "v1.0.0-rc.1", False),
        (["v*", "!v*-rc*"], "v1.0.0", True),
        (["!v*-rc*", "v*"], "v1.0.0-rc.1", True),
        (["v*", "!v1*", "v1.4*"], "v1.4.0", True),
        (["!v2*"], "v1.4.0", False),
        (["a!b"], "a!b", True),
        ([], "v1", False),
    ],
)
def test_filter_patterns(patterns: list[str], ref: str, matches: bool) -> None:
    assert matches_filter(patterns, ref) is matches


@pytest.mark.parametrize(
    "pattern",
    ["?x", "+x", "**+", "*?", "a?+", "[", "]", "[]", "[^a]", "[a.]", "[9-0]", "a\\", "${{ x }}"],
)
def test_undocumented_patterns_are_not_guessed(pattern: str) -> None:
    with pytest.raises(WorkflowSyntaxError):
        matches_filter([pattern], "x")


# -- on: push and the forms of `on` -------------------------------------------


@pytest.mark.parametrize(
    ("on", "status"),
    [
        ("on: push", "starts"),
        ("on: [push, pull_request]", "starts"),
        ("on: {push: {tags: ['v*']}}", "starts"),
        ("on:\n- pull_request\n- push", "starts"),
        ("on:\n  push:", "starts"),
        ("'on':\n  push:\n    tags: v*", "starts"),
        ('"on": push', "starts"),
        ("on:\n  push:\n    # which\n    tags:\n    - 'x*'\n    # and\n    - v*", "starts"),
        ("on:\n  push:\n    tags: [x*]", None),
        ("on:\n  push:\n    tags: ['v*', '!v1.4.*']", None),
        ("on:\n  push:\n    tags-ignore: [v1*]", None),
        ("on:\n  push:\n    tags-ignore: [v2*]", "starts"),
        ("on:\n  push:\n    branches: [main]", None),
        ("on:\n  push:\n    branches-ignore: [main]", None),
        ("on:\n  push:\n    branches: [main]\n    tags: [v*]", "starts"),
        ("on:\n  push:\n    branches: [main]\n    tags-ignore: [x]", "starts"),
        ("on:\n  push:\n    paths: [src/**]", "starts"),
        ("on:\n  push:\n    paths-ignore: ['**']", "starts"),
        ("on:\n  push:\n    paths: *shared\n    tags: [v*]", "starts"),
        ("on: create", "starts"),
        ("on: [workflow_dispatch, workflow_call, schedule]", None),
        ("on:\n  schedule:\n    - cron: '0 0 * * *'\n  pull_request:", None),
        ("on: registry_package", "conditional"),
        ("on: [deployment, push]", "starts"),
        # What cannot be read is unknown, never left out.
        ("on:", "unknown"),
        ("name: x", "unknown"),
        ("on: relase", "unknown"),
        ("on: &events push", "unknown"),
        ("on: *events", "unknown"),
        ("on: [\n  push\n]", "unknown"),
        ("on: {{ x }}", "unknown"),
        ("on:\n  push: *filter", "unknown"),
        ("on:\n  push: main", "unknown"),
        ("on:\n  push:\n    tag: [v*]", "unknown"),
        ("on:\n  push:\n    tags:", "unknown"),
        ("on:\n  push:\n    tags: [\n      v*\n    ]", "unknown"),
        ("on:\n  push:\n    tags: ['${{ vars.TAGS }}']", "unknown"),
        ("on:\n  push:\n    tags: ['v(1|2)[!x]']", "unknown"),
        ("on:\n  push:\n    tags: [*tags]", "unknown"),
        ("on:\n  push:\n    tags: [v*]\n    tags-ignore: [x]", "unknown"),
        ("on:\n  push:\n  push:", "unknown"),
        ("on:\n\tpush:", "unknown"),
        ("on:\n  push:\n    <<: *filter", "unknown"),
        # One event that starts the workflow outweighs one that cannot be read.
        ("on:\n  push: *filter\n  create:", "starts"),
        ("on:\n  push: *filter\n  deployment:", "unknown"),
    ],
)
def test_push_and_forms_of_on(on: str, status: str | None) -> None:
    assert _status(on) == status


def test_the_whole_tag_is_compared() -> None:
    on = "on: {push: {tags: ['core-v*']}}"
    assert _status(on, tag="core-v1.4.0") == "starts"
    assert _status(on, tag="v1.4.0") is None


# -- on: release --------------------------------------------------------------


@pytest.mark.parametrize(
    ("types", "final", "pre", "unclear"),
    [
        ("", "starts", "starts", "starts"),
        ("types:", "starts", "starts", "starts"),
        ("types: [published]", "starts", "starts", "starts"),
        ("types: published", "starts", "starts", "starts"),
        ("types: [released]", "starts", "conditional", "conditional"),
        ("types: [prereleased]", "conditional", "conditional", "conditional"),
        ("types: [created]", "conditional", "conditional", "conditional"),
        ("types: [created, published]", "starts", "starts", "starts"),
        ("types: [edited, deleted, unpublished]", None, None, None),
        ("types: [publish]", "unknown", "unknown", "unknown"),
        ("types: *types", "unknown", "unknown", "unknown"),
        ("branches: [main]", "unknown", "unknown", "unknown"),
    ],
)
def test_release_types(types: str, final: str | None, pre: str | None, unclear: str | None) -> None:
    on = f"on:\n  release:\n    {types}"
    found = [_status(on, prerelease=value) for value in (False, True, None)]
    assert found == [final, pre, unclear]


def test_alternative_conditions_are_joined() -> None:
    (job,) = _jobs(f"on:\n  release:\n    types: [created, prereleased, created]\n{_JOBS}")
    assert job.condition == (
        "only if the release was not a draft before or "
        "only for a pre-release that was not a draft before"
    )


# -- on: workflow_run ---------------------------------------------------------


def _follow(names: str, extra: str = "", *, name: str = "") -> str:
    head = f"name: {name}\n" if name else ""
    return f"{head}on:\n  workflow_run:\n    workflows: {names}\n{extra}{_JOBS}"


def _reached(files: dict[str, str | None]) -> dict[str, str]:
    return {job.workflow: job.status for job in _jobs(files)}


def test_workflow_run_chains_three_levels() -> None:
    files: dict[str, str | None] = {"a.yml": f"name: A\non: push\n{_JOBS}"}
    for source, target in ("AB", "BC", "CD", "DE"):
        files[f"{target.lower()}.yml"] = _follow(f"[{source}]", name=target)
    assert _reached(files) == dict.fromkeys(["a.yml", "b.yml", "c.yml", "d.yml"], "starts")


def test_workflow_run_cycle_ends() -> None:
    files: dict[str, str | None] = {
        "a.yml": _follow("[B]", name="A"),
        "b.yml": _follow("[A]", name="B").replace("on:\n", "on:\n  push:\n"),
    }
    assert _reached(files) == {"a.yml": "starts", "b.yml": "starts"}


@pytest.mark.parametrize(
    ("first", "names", "extra", "status"),
    [
        ("name: CI\non: push", "[CI]", "", "starts"),
        ("name: CI\non: push", "[Other, CI]", "    types: [completed]\n", "starts"),
        ("name: CI\non: push", "['C*']", "", "starts"),
        ("name: CI\non: push", "['*', '!CI']", "", None),
        ("name: CI\non: push", "[Other]", "", None),
        ("name: CI\non: pull_request", "[CI]", "", None),
        ("name: CI\non: push", "[CI]", "    branches: [main]\n", "conditional"),
        ("name: Build (C++) [x]\non: push", "['Build (C++) [x]']", "", "starts"),
        ("on: push", "[.github/workflows/a.yml]", "", "starts"),
        ("name: CI\non: deployment", "[CI]", "", "conditional"),
        ("name: CI\non: *x", "[CI]", "", "unknown"),
        ("name: &n CI\non: push", "[CI]", "", "unknown"),
        ("name: &n CI\non: pull_request", "[CI]", "", None),
        ("name: CI\non: push", "*names", "", "unknown"),
        ("name: CI\non: push", "", "", "unknown"),
        ("name: CI\non: push", "['C++']", "", "unknown"),
        ("name: CI\non: push", "[CI]", "    filter: x\n", "unknown"),
    ],
)
def test_workflow_run(first: str, names: str, extra: str, status: str | None) -> None:
    files: dict[str, str | None] = {"a.yml": f"{first}\n{_JOBS}", "b.yml": _follow(names, extra)}
    assert _reached(files).get("b.yml") == status


def test_follower_of_an_unreadable_file() -> None:
    files: dict[str, str | None] = {
        "a.yml": f"name: A\non: pull_request\n{_JOBS}",
        "broken.yml": None,
        "known.yml": _follow("[A]"),
        "maybe.yml": _follow("[B]"),
    }
    assert _reached(files) == {"broken.yml": "unknown", "maybe.yml": "unknown"}


def test_conditions_of_a_follower_name_the_first_workflow() -> None:
    first = f"name: A\non:\n  release:\n    types: [created]\n{_JOBS}"
    jobs = _jobs({"a.yml": first, "b.yml": _follow("[A]", "    branches: [main]\n")})
    assert jobs[1].condition == (
        "only after 'A' (only if the release was not a draft before); "
        "only if its branch filter fits"
    )


# -- jobs ---------------------------------------------------------------------


def test_job_fields() -> None:
    text = """\
on: push
jobs:
  plain:
    runs-on: x
  named:
    name: "Upload it"  # why
    if: >-
      github.ref_type == 'tag' &&
      github.repository == 'o/r'
    steps:
    - run: twine upload dist/*
"""
    assert _jobs(text) == [
        ReleaseJob("w.yml", "plain", None, "other", False, None, "starts"),
        ReleaseJob(
            "w.yml",
            "named",
            "Upload it",
            "package upload",
            True,
            "github.ref_type == 'tag' && github.repository == 'o/r'",
            "conditional",
        ),
    ]


@pytest.mark.parametrize(
    ("condition", "shown"),
    [
        ("${{ always() }}", "${{ always() }}"),
        ("false", "false"),
        ("*shared", "*shared"),
        ("", "an empty `if`"),
        ("|\n      a ||\n      b", "a || b"),
        ("a: b\n      c", "a: b c"),
    ],
)
def test_a_condition_is_shown_and_not_evaluated(condition: str, shown: str) -> None:
    (job,) = _jobs(f"on: push\njobs:\n  a:\n    if: {condition}\n    runs-on: x\n")
    assert (job.status, job.condition) == ("conditional", shown)


def test_needs_pass_a_possible_skip_on() -> None:
    text = """\
on: push
jobs:
  last: {needs: [middle, free]}
  middle: {needs: guarded}
  guarded: {if: x}
  free: {needs: missing}
  own: {needs: guarded, if: always()}
  hidden: {needs: *all}
  broken: *job
  after: {needs: [broken, guarded]}
"""
    assert {job.job: (job.status, job.condition) for job in _jobs(text)} == {
        "last": ("conditional", "only if middle runs"),
        "middle": ("conditional", "only if guarded runs"),
        "guarded": ("conditional", "x"),
        "free": ("starts", None),
        "own": ("conditional", "always()"),
        "hidden": ("conditional", "only if the jobs in its `needs` run"),
        "broken": ("unknown", "expected a mapping, not '*job'"),
        "after": ("conditional", "only if broken and guarded runs"),
    }


@pytest.mark.parametrize(
    "text",
    [
        None,
        "",
        "on: push",
        "on: push\njobs:",
        "on: push\njobs: *all",
        "on: push\njobs:\n  a: 1\n  a: 2",
        "on: push\n\tjobs:",
        "- on: push",
    ],
)
def test_an_unreadable_workflow_has_one_unknown_entry(text: str | None) -> None:
    (job,) = _jobs({"w.yml": text})
    assert (job.workflow, job.job, job.status) == ("w.yml", None, "unknown")
    assert (job.effect, job.irreversible) == ("unknown", None)
    assert job.condition


def test_unreadable_jobs_do_not_matter_when_the_release_does_not_start_them() -> None:
    assert _jobs("on: pull_request\njobs: *all") == []


def test_unknown_trigger_still_shows_the_jobs() -> None:
    text = "on: *x\njobs:\n  a:\n    if: y\n    steps:\n      - run: npm publish\n  b:\n"
    first, second = _jobs(text)
    assert (first.status, first.effect, first.irreversible) == ("unknown", "package upload", True)
    assert first.condition == "cannot read the value '*x'; y"
    assert (second.job, second.status) == ("b", "unknown")
    assert second.condition == "cannot read the value '*x'; it is empty"


# -- reusable workflows -------------------------------------------------------


def test_local_reusable_workflows_are_followed() -> None:
    files: dict[str, str | None] = {
        "main.yml": """\
on: push
jobs:
  ship:
    if: x
    uses: ./.github/workflows/ship.yml
    secrets: inherit
  remote:
    name: Remote
    uses: o/r/.github/workflows/x.yml@v1
  gone:
    uses: ./.github/workflows/gone.yml
  broken:
    uses: ./.github/workflows/broken.yml
  alias:
    uses: *w
""",
        "ship.yml": """\
on: workflow_call
jobs:
  up:
    steps:
      - run: cargo publish
  loop:
    if: y
    uses: ./.github/workflows/main.yml
""",
        "broken.yml": "on: workflow_call\njobs: *x",
    }
    jobs = _jobs(files)
    assert {job.workflow for job in jobs} == {"main.yml"}
    found = {job.job: (job.status, job.effect, job.condition) for job in jobs}
    assert found == {
        "ship / up": ("conditional", "package upload", "x"),
        "ship / loop": (
            "unknown",
            "unknown",
            "x; y; cannot follow the call of ./.github/workflows/main.yml",
        ),
        "remote": ("starts", "unknown", None),
        "gone": ("unknown", "unknown", "cannot follow the call of ./.github/workflows/gone.yml"),
        "broken": ("unknown", "unknown", "expected a mapping, not '*x'"),
        "alias": ("unknown", "unknown", "cannot read the value '*w'"),
    }
    assert next(job for job in jobs if job.job == "remote").irreversible is None


# -- effects ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("step", "effect"),
    [
        ("uses: pypa/gh-action-pypi-publish@release/v1", "package upload"),
        ("run: uv publish", "package upload"),
        ("run: python -m twine upload dist/*", "package upload"),
        ("run: npm --access public publish", "package upload"),
        ("run: pnpm -r publish --no-git-checks", "package upload"),
        ("run: yarn npm publish", "package upload"),
        ("run: npm ci && npm publish", "package upload"),
        ("run: ./mcp-publisher publish", "package upload"),
        ("run: dotnet nuget push x.nupkg", "package upload"),
        ("run: gem push x.gem", "package upload"),
        ("run: ./mvnw -B deploy", "package upload"),
        ("run: ./gradlew :lib:publish", "package upload"),
        ("run: ./gradlew publishToMavenLocal", "other"),
        ("run: cargo publish --dry-run", "other"),
        ("run: npm run build", "other"),
        ("run: npm install publish-tool", "other"),
        ("run: make release", "other"),
        ("run: docker push ghcr.io/o/r", "image push"),
        ("run: docker buildx build --push .", "image push"),
        ("run: |\n    docker buildx build \\\n      --tag x \\\n      --push .", "image push"),
        ("run: docker build .", "other"),
        ("uses: docker/build-push-action@v6\n  with:\n    push: true", "image push"),
        ("uses: docker/build-push-action@v6\n  with:\n    push: ${{ x }}", "image push"),
        ("uses: docker/build-push-action@v6\n  with:\n    push: false", "other"),
        ("uses: docker/build-push-action@v6\n  with:\n    push: 'false'", "other"),
        ("uses: docker/build-push-action@v6", "other"),
        ("uses: softprops/action-gh-release@v2", "github release"),
        ("run: gh release create v1", "github release"),
        ("run: gh release view v1", "other"),
        ("uses: actions/deploy-pages@v4", "docs deploy"),
        ("run: mkdocs gh-deploy --force", "docs deploy"),
        ("run: npx semantic-release", "package upload, github release"),
        ("run: |\n    # npm publish\n    true", "other"),
        ("name: npm publish\n  run: true", "other"),
        ("*shared", "unknown"),
        ("*shared # x\n- run: npm publish", "package upload"),
        ("run: ls *", "other"),
    ],
)
def test_effects(step: str, effect: str) -> None:
    assert job_effect(f"\nsteps:\n- {step}\n") == effect


def test_aliased_steps_are_an_unknown_effect() -> None:
    (job,) = _jobs("on: push\njobs:\n  a:\n    steps: *steps\n")
    assert (job.status, job.effect, job.irreversible) == ("starts", "unknown", None)


# -- shapes from public repositories ------------------------------------------


def test_pypi_starter_workflow() -> None:
    text = """\
# This workflow will upload a Python Package to PyPI when a release is created
name: Upload Python Package

on:
  release:
    types: [published]

permissions:
  contents: read

jobs:
  release-build:
    runs-on: ubuntu-latest

    steps:
      - uses: actions/checkout@v4

      - name: Build release distributions
        run: |
          # NOTE: put your own distribution build steps here.
          python -m pip install build
          python -m build

  pypi-publish:
    runs-on: ubuntu-latest
    needs:
      - release-build
    permissions:
      id-token: write

    environment:
      name: pypi
      # url: https://pypi.org/project/YOURPROJECT/${{ github.event.release.name }}

    steps:
      - name: Publish release distributions to PyPI
        uses: pypa/gh-action-pypi-publish@release/v1
        with:
          packages-dir: dist/
"""
    found = [(job.job, job.status, job.effect, job.irreversible) for job in _jobs(text)]
    assert found == [
        ("release-build", "starts", "other", False),
        ("pypi-publish", "starts", "package upload", True),
    ]


def test_docker_workflow_with_heredoc_and_matrix() -> None:
    text = """\
name: ci
on:
  workflow_dispatch:
    inputs:
      note:
        description: >
          on: push
        options: [
          a, b
        ]
  push:
    branches:
      - 'main'
    tags:
      - 'v[0-9]+.[0-9]+.[0-9]+'
      - '!v0.*'
env:
  X: &x 1
jobs:
  docker:
    needs: [
      lint,
    ]
    strategy:
      matrix:
        include:
        - {os: linux, flags: "a, b"}
    steps:
    - run: |
        cat > f <<'E'
        jobs:
        \ttab: indented
        E
    -
      name: Build and push
      uses: docker/build-push-action@v6
      with:
        push: ${{ github.event_name != 'pull_request' }}
  lint: {runs-on: x}
"""
    first, second = _jobs(text)
    assert (first.job, first.status, first.effect) == ("docker", "conditional", "image push")
    assert (second.job, second.status) == ("lint", "starts")
    assert _jobs(text, tag="v0.1.0") == []
    assert _jobs(text, tag="v1.4.0-rc.1") == []


def test_docs_after_release_workflow() -> None:
    files: dict[str, str | None] = {
        "release.yml": f"name: 🚀 Release\non:\n  push:\n    tags: ['v*']\n{_JOBS}",
        "docs.yml": """\
name: Docs
on:
  workflow_run:
    workflows: ["🚀 Release"]
    types:
      - completed
jobs:
  deploy:
    if: ${{ github.event.workflow_run.conclusion == 'success' }}
    steps:
      - uses: actions/deploy-pages@v4
""",
    }
    docs = _jobs(files)[0]
    assert (docs.workflow, docs.status, docs.effect) == ("docs.yml", "conditional", "docs deploy")


def test_the_workflows_of_this_repository_can_be_read() -> None:
    folder = _ROOT / ".github" / "workflows"
    files: dict[str, str | None] = {
        path.name: path.read_text(encoding="utf-8") for path in folder.glob("*.yml")
    }
    jobs = _jobs(files, tag="v9.9.9")
    assert {job.workflow for job in jobs} == {"cicd.yml"}
    assert not [job for job in jobs if job.status == "unknown"]
    effects = {job.job: job.effect for job in jobs}
    assert effects["publish-pypi"] == "package upload"
    assert effects["docker-publish"] == "image push"
    assert effects["github-release"] == "github release"
    assert effects["docker-image-check"] == "other"

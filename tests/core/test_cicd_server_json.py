"""The release workflow syncs ``server.json`` through rrt's own renderer (issue #271 F26)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from repo_release_tools.commands.release_plan import build_release_plan
from repo_release_tools.config import load_config

ROOT = Path(__file__).resolve().parents[2]
STEP_NAME = "Sync server.json version with release tag"


def _step() -> str:
    """Return the body of the sync step, up to the step that follows it."""
    workflow = (ROOT / ".github/workflows/cicd.yml").read_text(encoding="utf-8")
    [body] = re.findall(rf"- name: {re.escape(STEP_NAME)}\n(.*?)\n\n      - ", workflow, re.DOTALL)
    return body


def _sync(directory: Path, tag: str) -> subprocess.CompletedProcess[str]:
    """Run the step's inline Python in *directory* as the runner would for *tag*."""
    match = re.search(r"python - <<'PY'\n(.*?)\n *PY$", _step(), re.DOTALL | re.MULTILINE)
    assert match is not None
    script = textwrap.dedent(match.group(1))
    env = {**os.environ, "TAG": tag, "PYTHONPATH": str(ROOT / "src")}
    return subprocess.run(
        [sys.executable, "-c", script], cwd=directory, env=env, capture_output=True, text=True
    )


def _fields(directory: Path) -> tuple[str, str, str]:
    """Return the server, pypi and oci versions that ``server.json`` names."""
    data = json.loads((directory / "server.json").read_text(encoding="utf-8"))
    pypi, oci = data["packages"]
    return data["version"], pypi["version"], oci["identifier"].rpartition(":")[2]


@pytest.fixture
def server_json(tmp_path: Path) -> Path:
    """Copy this repository's server.json, set to version 1.0.0, into a directory."""
    text = (ROOT / "server.json").read_text(encoding="utf-8")
    data = json.loads(text)
    # On a pre-release the pypi package names the PEP 440 form of the version.
    for current in {data["version"], *(p["version"] for p in data["packages"] if "version" in p)}:
        text = text.replace(current, "1.0.0")
    (tmp_path / "server.json").write_text(text, encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize(
    ("tag", "expected"),
    [
        ("v1.1.0", ("1.1.0", "1.1.0", "1.1.0")),
        ("v1.1.0-rc.1", ("1.1.0-rc.1", "1.1.0rc1", "1.1.0-rc.1")),
        ("v1.0.0", ("1.0.0", "1.0.0", "1.0.0")),
    ],
)
def test_sync_step_renders_each_field_and_can_run_again(
    server_json: Path, tag: str, expected: tuple[str, str, str]
) -> None:
    """The step also succeeds when the bump has already written the tag's version."""
    for _ in range(2):
        result = _sync(server_json, tag)
        assert result.returncode == 0, result.stderr
        assert _fields(server_json) == expected


def test_sync_step_changes_nothing_when_the_bump_was_complete(server_json: Path) -> None:
    before = (server_json / "server.json").read_bytes()
    assert _sync(server_json, "v1.0.0").returncode == 0
    assert (server_json / "server.json").read_bytes() == before


def test_sync_step_fails_on_an_image_tag_it_cannot_move(server_json: Path) -> None:
    path = server_json / "server.json"
    path.write_text(path.read_text("utf-8").replace(":1.0.0", ":latest"), encoding="utf-8")
    result = _sync(server_json, "v1.1.0")
    assert result.returncode != 0
    assert "OCI identifier" in result.stderr


def test_sync_step_takes_the_tag_through_the_environment() -> None:
    """No expression is interpolated into the script, and nothing else rewrites the file."""
    env, _, script = _step().partition("run: |")
    assert "TAG: ${{ github.ref_name }}" in env
    assert "PYTHONPATH: src" in env
    assert "${{" not in script
    assert "jq" not in script


def test_every_workflow_job_is_defined_once() -> None:
    """A repeated job key silently replaces the first job, or makes the file invalid."""
    workflow = (ROOT / ".github/workflows/cicd.yml").read_text(encoding="utf-8")
    jobs = re.findall(r"^  ([\w-]+):$", workflow.partition("\njobs:\n")[2], re.MULTILINE)
    assert "publish-mcp-registry" in jobs
    assert len(jobs) == len(set(jobs))


@pytest.mark.parametrize(
    ("tag", "latest"),
    [
        ("v1.1.0", True),
        ("v1.1.0-rc.1", False),
        ("v1.1.0rc1", False),
        ("v1.1.0.post1", True),
    ],
)
def test_docker_job_pushes_the_image_that_server_json_names(
    server_json: Path, tag: str, latest: bool
) -> None:
    """Both jobs render the tag alike, so the registry never points at a missing image."""
    workflow = (ROOT / ".github/workflows/cicd.yml").read_text(encoding="utf-8")
    assert "tags: ${{ needs.plan.outputs.oci-tags }}" in workflow
    plan = build_release_plan(load_config(ROOT), tag=tag)
    assert _sync(server_json, tag).returncode == 0
    image = json.loads((server_json / "server.json").read_text("utf-8"))["packages"][1]
    assert image["identifier"] == plan.oci_tags[0]
    assert plan.move_latest is latest
    assert (f"{image['identifier'].rpartition(':')[0]}:latest" in plan.oci_tags) is latest


def test_docker_job_pushes_no_image_for_a_dev_tag() -> None:
    plan = build_release_plan(load_config(ROOT), tag="v1.1.0.dev3")
    assert plan.ok
    assert not plan.publish
    assert plan.oci_tags == ()

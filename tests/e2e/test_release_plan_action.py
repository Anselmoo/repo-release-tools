"""The ``release-plan`` step of the main Action, run as bash would run it on a runner."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from harness import PYPROJECT_TEMPLATE, ROOT, rrt, rrt_env

pytestmark = pytest.mark.e2e

ACTION = yaml.safe_load((ROOT / "action.yml").read_text(encoding="utf-8"))
[STEP] = [step for step in ACTION["runs"]["steps"] if step.get("id") == "release-plan"]
OUTPUTS = (
    "release-plan",
    "oci-tags",
    "move-latest",
    "mcp-registry-publish",
    "mcpb-version",
    "is-prerelease",
)
SERVER_JSON = {
    "name": "io.github.o/r",
    "version": "0.1.0",
    "packages": [
        {"registryType": "pypi", "identifier": "e2e-fixture", "version": "0.1.0"},
        {"registryType": "oci", "identifier": "ghcr.io/o/r:0.1.0"},
    ],
}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    target = '[[tool.rrt.version_targets]]\npath = "server.json"\nkind = "mcp_server_json"\n\n'
    text = PYPROJECT_TEMPLATE.replace("[project]", f"{target}[project]")
    (root / "pyproject.toml").write_text(text, encoding="utf-8")
    (root / "server.json").write_text(json.dumps(SERVER_JSON, indent=2), encoding="utf-8")
    return root


def _outputs(text: str) -> dict[str, str]:
    """Read a ``GITHUB_OUTPUT`` file as the runner does."""
    outputs: dict[str, str] = {}
    lines = iter(text.splitlines())
    for line in lines:
        name, sep, value = line.partition("=")
        if sep and "<<" not in name:
            outputs[name] = value
            continue
        name, _, delimiter = line.partition("<<")
        outputs[name] = "\n".join(iter(lambda: next(lines), delimiter))
    return outputs


def _run(
    tmp_path: Path,
    repo: Path,
    *,
    ref_type: str,
    ref_name: str,
    release_tag: str = "",
    group: str = "",
) -> tuple[int, dict[str, str], str]:
    shim = tmp_path / "bin" / "rrt"
    shim.parent.mkdir(exist_ok=True)
    shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m repo_release_tools "$@"\n')
    shim.chmod(0o755)
    output = tmp_path / "output"
    output.write_text("")
    env = rrt_env(
        GITHUB_OUTPUT=str(output),
        GITHUB_REF_TYPE=ref_type,
        GITHUB_REF_NAME=ref_name,
        INPUT_RELEASE_TAG=release_tag,
        INPUT_RELEASE_GROUP=group,
    )
    env["PATH"] = f"{shim.parent}:{env['PATH']}"
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", STEP["run"]],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode, _outputs(output.read_text()), result.stdout + result.stderr


def test_the_outputs_equal_the_json_of_the_cli(tmp_path: Path, repo: Path) -> None:
    code, outputs, log = _run(tmp_path, repo, ref_type="tag", ref_name="v0.1.0")
    assert code == 0, log
    cli = rrt("release", "plan", "--tag=v0.1.0", "--strict", "--json", cwd=repo)
    plan = json.loads(cli.stdout)
    assert json.loads(outputs["release-plan"]) == plan
    assert outputs["oci-tags"].splitlines() == plan["oci_tags"]
    assert plan["oci_tags"][0] == "ghcr.io/o/r:0.1.0"
    assert outputs["move-latest"] == outputs["mcp-registry-publish"] == "true"
    assert outputs["is-prerelease"] == "false"
    assert outputs["mcpb-version"] == "0.1.0"


def test_a_pushed_tag_that_differs_from_the_files_fails(tmp_path: Path, repo: Path) -> None:
    code, outputs, log = _run(tmp_path, repo, ref_type="tag", ref_name="v0.2.0")
    assert code == 1
    assert "::error::" in log
    assert outputs["oci-tags"] == ""
    assert outputs["mcp-registry-publish"] == "false"


@pytest.mark.parametrize(
    ("release_tag", "expected"), [("", "v0.1.0"), ("v0.2.0-rc.1", "v0.2.0-rc.1")]
)
def test_a_branch_gives_a_preview(
    tmp_path: Path, repo: Path, release_tag: str, expected: str
) -> None:
    code, outputs, log = _run(
        tmp_path, repo, ref_type="branch", ref_name="main", release_tag=release_tag
    )
    assert code == 0, log
    assert json.loads(outputs["release-plan"])["tag"] == expected
    assert outputs["is-prerelease"] == ("true" if release_tag else "false")


@pytest.mark.parametrize("tag", ["--help", "v1.0.0; touch pwned", "$(touch pwned)"])
def test_a_hostile_tag_is_only_a_wrong_tag(tmp_path: Path, repo: Path, tag: str) -> None:
    code, _, log = _run(tmp_path, repo, ref_type="branch", ref_name="main", release_tag=tag)
    assert code == 1, log
    assert not (repo / "pwned").exists()


def test_the_action_declares_the_inputs_and_outputs() -> None:
    assert ACTION["inputs"]["release-plan"]["default"] == "false"
    assert STEP["if"] == "inputs.release-plan == 'true'"
    assert "${{" not in STEP["run"]
    for name in OUTPUTS:
        value = ACTION["outputs"][name]["value"]
        assert value == f"${{{{ steps.release-plan.outputs.{name} }}}}"


def test_a_group_of_a_monorepo_is_passed_on(tmp_path: Path, repo: Path) -> None:
    code, _, log = _run(tmp_path, repo, ref_type="tag", ref_name="v0.1.0", group="sdk")
    assert code == 1
    assert "sdk" in log

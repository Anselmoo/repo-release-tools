"""Tests for the MCP tools that share their result with an ``rrt release`` command."""

from __future__ import annotations

import asyncio
import json
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

pytest.importorskip("fastmcp", reason="[mcp] extra not installed")

from fastmcp import FastMCP

from repo_release_tools import cli
from repo_release_tools.commands import release_preflight
from repo_release_tools.config import load_or_autodetect_config
from repo_release_tools.mcp.models import (
    ReleasePlanResponse,
    ReleasePreflightResponse,
    ReleaseVerifyResponse,
    VerifyDistResponse,
)
from repo_release_tools.mcp.tools.release_tools import register
from repo_release_tools.sync.providers import RegistryLookup

pytestmark = pytest.mark.mcp

_NAMES = ("rrt_release_verify", "rrt_release_preflight")


def _tools() -> dict[str, Any]:
    captured: dict[str, Any] = {}

    class Capture:
        def tool(self, **kwargs: Any) -> Any:
            return lambda fn: captured.setdefault(fn.__name__, fn)

    register(Capture())  # ty: ignore[invalid-argument-type]
    return captured


def _ctx(root: Path, **context: Any) -> MagicMock:
    ctx = MagicMock()
    ctx.lifespan_context = {"root": root, "config": None, **context}
    return ctx


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "1.0.0"\n', encoding="utf-8"
    )
    monkeypatch.setattr(
        "repo_release_tools.commands.release_verify.lookup_versions",
        lambda package, provider, *, index: RegistryLookup("ok", ("1.0.0",)),
    )
    monkeypatch.setattr(release_preflight.git, "remote_url", lambda root, name: None)
    monkeypatch.setattr(
        release_preflight.git, "remote_branch_exists", lambda root, remote, branch: False
    )
    folder = tmp_path / ".github" / "workflows"
    folder.mkdir(parents=True)
    (folder / "publish.yml").write_text(
        "on: push\njobs:\n  up:\n    steps:\n      - run: uv publish\n  b: *x\n", encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.mark.parametrize("name", _NAMES)
def test_same_object_as_the_cli(repo: Path, capsys: pytest.CaptureFixture[str], name: str) -> None:
    ctx = _ctx(repo, config=load_or_autodetect_config(repo))
    result = _tools()[name](ctx)
    args = cli.build_parser().parse_args(["release", name.rsplit("_", 1)[1], "--json"])
    args.handler(args)
    assert result.model_dump(mode="json") == json.loads(capsys.readouterr().out)


def test_parameters_reach_the_shared_functions(repo: Path) -> None:
    ctx = _ctx(repo, config=load_or_autodetect_config(repo))
    verified = _tools()["rrt_release_verify"](
        ctx, version="2.0.0", group="default", registry="pypi", package="x", index_url="testpypi"
    )
    assert isinstance(verified, ReleaseVerifyResponse)
    assert (verified.status, verified.message) == ("not-found", "x 2.0.0 is not on TestPyPI")
    checked = _tools()["rrt_release_preflight"](ctx, version="2.0.0", group="default")
    assert isinstance(checked, ReleasePreflightResponse)
    assert checked.version == "2.0.0"
    assert checked.checks[0].status == "fail"
    assert [(job.job, job.status, job.irreversible) for job in checked.jobs] == [
        ("up", "starts", True),
        ("b", "unknown", None),
    ]


@pytest.mark.parametrize(
    ("context", "message"),
    [
        ({}, "No rrt configuration found."),
        ({"config_error": "bad"}, "Invalid rrt configuration: bad"),
    ],
)
def test_config_problems_are_errors(tmp_path: Path, context: dict[str, Any], message: str) -> None:
    tools = _tools()
    verified = tools["rrt_release_verify"](_ctx(tmp_path, **context))
    assert (verified.status, verified.message) == ("error", message)
    checked = tools["rrt_release_preflight"](_ctx(tmp_path, **context))
    assert (checked.ok, checked.error, checked.checks) == (False, message, [])


def test_tools_are_registered_read_only() -> None:
    server: FastMCP[Any] = FastMCP("test")
    register(server)
    tools = {tool.name: tool for tool in asyncio.run(server.list_tools())}
    for name in _NAMES:
        annotations = tools[name].annotations
        assert annotations is not None
        assert annotations.read_only_hint is True
        assert annotations.idempotent_hint is False
    assert "wait" not in tools["rrt_release_verify"].parameters["properties"]


# -- release plan and built files ---------------------------------------------


def _cli_json(capsys: pytest.CaptureFixture[str], *argv: str) -> Any:
    args = cli.build_parser().parse_args(["release", *argv, "--json"])
    args.handler(args)
    return json.loads(capsys.readouterr().out)


_SERVER = {
    "name": "io.github.acme/demo",
    "version": "1.0.0",
    "packages": [{"registryType": "oci", "identifier": "ghcr.io/acme/demo:1.0.0"}],
}


@pytest.fixture
def server_repo(repo: Path) -> Path:
    """Add an MCP server and one built wheel to *repo*."""
    (repo / "server.json").write_text(json.dumps(_SERVER), encoding="utf-8")
    (repo / ".rrt.toml").write_text(
        '[[tool.rrt.version_targets]]\npath = "pyproject.toml"\nkind = "pep621"\n'
        '[[tool.rrt.version_targets]]\npath = "server.json"\nkind = "mcp_server_json"\n',
        encoding="utf-8",
    )
    (repo / "dist").mkdir()
    with zipfile.ZipFile(repo / "dist" / "demo.whl", "w") as archive:
        archive.writestr("demo-1.0.0.dist-info/METADATA", "Version: 1.0.0\n")
    return repo


@pytest.mark.parametrize("tag", [None, "v1.1.0", "v1.1.0-rc.1", "v1.1.0.dev1", "vnext"])
def test_the_plan_is_the_same_object_as_the_cli(
    server_repo: Path, capsys: pytest.CaptureFixture[str], tag: str | None
) -> None:
    ctx = _ctx(server_repo, config=load_or_autodetect_config(server_repo))
    plan = _tools()["rrt_release_plan"](ctx, tag=tag)
    assert isinstance(plan, ReleasePlanResponse)
    argv = ["plan", *([] if tag is None else [f"--tag={tag}"])]
    assert plan.model_dump(mode="json") == _cli_json(capsys, *argv)


def test_plan_parameters_reach_the_shared_function(server_repo: Path) -> None:
    ctx = _ctx(server_repo, config=load_or_autodetect_config(server_repo))
    tool = _tools()["rrt_release_plan"]
    assert not tool(ctx, tag="v1.1.0-rc.1").mcp_registry_publish
    assert tool(ctx, tag="v1.1.0-rc.1", mcp_prereleases=True).mcp_registry_publish
    assert "version files" in tool(ctx, tag="v1.1.0", strict=True).error
    assert "Unknown version group" in tool(ctx, group="nope").error


def test_verify_dist_is_the_same_object_as_the_cli(
    server_repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    image = [{"Config": {"Labels": {"org.opencontainers.image.version": "1.0.0"}}}]
    (server_repo / "image.json").write_text(json.dumps(image), encoding="utf-8")
    ctx = _ctx(server_repo, config=load_or_autodetect_config(server_repo))
    tool = _tools()["rrt_verify_dist"]
    checked = tool(ctx)
    assert isinstance(checked, VerifyDistResponse)
    assert checked.ok
    assert checked.model_dump(mode="json") == _cli_json(capsys, "verify-dist")
    both = tool(ctx, directory="dist", tag="v1.1.0", group="default", image_config="image.json")
    assert [item.status for item in both.artifacts] == ["mismatch", "mismatch"]
    argv = ("verify-dist", "dist", "--tag=v1.1.0", "--image-config=image.json")
    assert both.model_dump(mode="json") == _cli_json(capsys, *argv)


@pytest.mark.parametrize("name", ["directory", "image_config"])
@pytest.mark.parametrize("path", ["..", "/etc", "dist/../../x"])
def test_verify_dist_stays_inside_the_repository(server_repo: Path, name: str, path: str) -> None:
    ctx = _ctx(server_repo, config=load_or_autodetect_config(server_repo))
    result = _tools()["rrt_verify_dist"](ctx, **{name: path})
    assert not result.ok
    assert "outside the repository" in result.error


@pytest.mark.parametrize("name", ["rrt_release_plan", "rrt_verify_dist"])
def test_plan_tools_report_config_problems(tmp_path: Path, name: str) -> None:
    result = _tools()[name](_ctx(tmp_path, config_error="bad"), tag="v1.0.0")
    assert (result.ok, result.tag) == (False, "v1.0.0")
    assert result.error == "Invalid rrt configuration: bad"


def test_plan_tools_are_registered_read_only() -> None:
    server: FastMCP[Any] = FastMCP("test")
    register(server)
    tools = {tool.name: tool for tool in asyncio.run(server.list_tools())}
    for name, idempotent in (("rrt_release_plan", True), ("rrt_verify_dist", False)):
        annotations = tools[name].annotations
        assert annotations is not None
        assert annotations.read_only_hint is True
        assert annotations.idempotent_hint is idempotent


def test_verify_compares_files_inside_the_repository(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = _ctx(repo, config=load_or_autodetect_config(repo))
    (repo / "dist").mkdir()
    (repo / "dist" / "demo.whl").write_text("x")
    monkeypatch.setattr(
        "repo_release_tools.commands.release_verify.lookup_versions",
        lambda package, provider, *, index: RegistryLookup(
            "ok", ("1.0.0",), hashes={"1.0.0": {"demo.whl": "ab"}}
        ),
    )
    result = _tools()["rrt_release_verify"](ctx, dist="dist")
    assert (result.status, result.files[0].status) == ("mismatch", "differs")
    outside = _tools()["rrt_release_verify"](ctx, dist="../dist")
    assert (outside.status, outside.message) == ("error", "../dist is outside the repository")

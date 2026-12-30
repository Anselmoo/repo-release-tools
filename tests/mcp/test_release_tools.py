"""Tests for the ``rrt_release_verify`` and ``rrt_release_preflight`` MCP tools."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

pytest.importorskip("fastmcp", reason="[mcp] extra not installed")

from fastmcp import FastMCP

from repo_release_tools import cli
from repo_release_tools.commands import release_preflight
from repo_release_tools.config import load_or_autodetect_config
from repo_release_tools.mcp.models import ReleasePreflightResponse, ReleaseVerifyResponse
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

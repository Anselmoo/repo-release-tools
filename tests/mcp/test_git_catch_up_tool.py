"""The `rrt_git_catch_up` MCP tool: a preview by default, a merge on request.

The tool shares `plan_catch_up`, `preview_outcome` and `apply_catch_up` with the
CLI, so these tests drive real repositories with a bare ``origin`` and check the
typed result the client relies on.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from repo_fixtures import init_git_repo

pytest.importorskip("fastmcp", reason="[mcp] extra not installed")

from repo_release_tools.mcp.models import MergeCatchUpResult  # noqa: E402
from repo_release_tools.mcp.server import create_server  # noqa: E402
from repo_release_tools.mcp.tools import git_tools  # noqa: E402
from repo_release_tools.mcp.tools.git_tools import register  # noqa: E402

pytestmark = pytest.mark.mcp

_PYPROJECT = (
    '[project]\nname = "x"\nversion = "0.1.0"\n\n[tool.rrt]\n\n'
    '[[tool.rrt.version_targets]]\npath = "pyproject.toml"\nkind = "pep621"\n'
)


@pytest.fixture(autouse=True)
def _isolated_git(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_EDITOR", "true")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "commit.gpgsign")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "false")


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def _commit(root: Path, rel: str, text: str, message: str) -> None:
    (root / rel).write_text(text, encoding="utf-8")
    _git(root, "add", "--", rel)
    _git(root, "commit", "-q", "-m", message)


@pytest.fixture
def work(tmp_path: Path) -> Path:
    """A clone on ``feat/x`` that is one commit behind ``origin/main``."""
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "-q", "--bare", "-b", "main")
    work = tmp_path / "work"
    work.mkdir()
    init_git_repo(work, branch="main")
    _commit(work, "pyproject.toml", _PYPROJECT, "chore: init")
    _git(work, "remote", "add", "origin", str(origin))
    _git(work, "push", "-q", "-u", "origin", "main")
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", str(origin), str(other))
    _git(other, "config", "user.email", "t@example.com")
    _git(other, "config", "user.name", "Tester")
    _commit(other, "upstream.txt", "u\n", "chore: upstream")
    _git(other, "push", "-q", "origin", "main")
    _git(work, "switch", "-q", "-c", "feat/x")
    _commit(work, "mine.txt", "m\n", "feat: mine")
    return work


@pytest.fixture
def tools(capture_mcp: Any) -> dict[str, Any]:
    register(capture_mcp)
    return capture_mcp._tools


def _ctx(root: Path) -> MagicMock:
    ctx = MagicMock()
    ctx.lifespan_context = {"root": root, "config": None}
    ctx.info = AsyncMock()
    ctx.warning = AsyncMock()
    return ctx


def _call(tools: dict[str, Any], root: Path, ctx: MagicMock | None = None, **kwargs: Any) -> Any:
    return asyncio.run(tools["rrt_git_catch_up"](ctx or _ctx(root), **kwargs))


def test_mcp_catch_up_defaults_to_dry_run(tools: dict[str, Any], work: Path) -> None:
    head = _git(work, "rev-parse", "HEAD")
    status = _git(work, "status", "--porcelain")

    result = _call(tools, work)

    assert isinstance(result, MergeCatchUpResult)
    assert result.dry_run is True
    assert result.merged is False
    assert result.commit is None
    assert result.base == "origin/main"
    assert result.error is None
    assert result.notes == ["1 commit behind origin/main"]
    assert _git(work, "rev-parse", "HEAD") == head
    assert _git(work, "status", "--porcelain") == status
    assert not (work / ".git" / "MERGE_HEAD").exists()


def test_mcp_catch_up_apply_merges(tools: dict[str, Any], work: Path) -> None:
    ctx = _ctx(work)

    result = _call(tools, work, ctx, dry_run=False)

    assert result.dry_run is False
    assert result.merged is True
    assert result.commit == _git(work, "rev-parse", "HEAD")
    assert len(_git(work, "rev-list", "--parents", "-n", "1", "HEAD").split()) == 3
    assert (work / "upstream.txt").exists()
    ctx.warning.assert_awaited_once()


def test_mcp_catch_up_reports_a_refusal_in_the_result(
    tools: dict[str, Any], work: Path, tmp_path: Path
) -> None:
    other = tmp_path / "other"
    _git(other, "pull", "-q", "origin", "main")
    _commit(other, "mine.txt", "theirs\n", "chore: clash")
    _git(other, "push", "-q", "origin", "main")

    preview = _call(tools, work)
    applied = _call(tools, work, dry_run=False)

    assert preview.refused == applied.refused == ["mine.txt"]
    assert applied.merged is False
    assert not (work / ".git" / "MERGE_HEAD").exists()
    assert (work / "mine.txt").read_text(encoding="utf-8") == "m\n"


def test_mcp_catch_up_preview_of_a_blocked_merge_carries_the_reason(
    tools: dict[str, Any], work: Path
) -> None:
    _git(work, "switch", "-q", "--orphan", "island")
    _commit(work, "island.txt", "i\n", "chore: island")
    _git(work, "switch", "-q", "feat/x")

    result = _call(tools, work, base="island", fetch=False)

    assert result.dry_run is True
    assert result.error is not None
    assert result.error.startswith("The merge cannot run: ")
    assert "unrelated histories" in result.error


def test_mcp_catch_up_precondition_error_carries_details(tools: dict[str, Any], work: Path) -> None:
    (work / "stray.txt").write_text("x\n", encoding="utf-8")
    result = _call(tools, work, base="origin/main")
    assert result.error is not None
    assert "uncommitted changes" in result.error
    assert result.base == "origin/main"
    assert any("stray.txt" in note for note in result.notes)


def test_mcp_catch_up_git_error_during_planning(
    tools: dict[str, Any], work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from repo_release_tools.commands import git_catch_up

    def boom(root: Path, opts: Any) -> Any:
        raise RuntimeError("git exploded")

    monkeypatch.setattr(git_catch_up, "plan_catch_up", boom)
    result = _call(tools, work)
    assert result.error == "git exploded"
    assert result.dry_run is True


def test_mcp_catch_up_is_registered_as_destructive_with_a_timeout() -> None:
    async def _get() -> Any:
        return await create_server().get_tool("rrt_git_catch_up")

    tool = asyncio.run(_get())
    hints = tool.annotations.model_dump(by_alias=True, exclude_none=True)
    assert hints["destructiveHint"] is True
    assert tool.timeout == 120.0
    assert "rrt_git_catch_up" in (create_server().instructions or "")
    assert git_tools.register is register

"""Tests for the read-only `rrt_tree_board` MCP tool."""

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

from repo_release_tools.mcp.models import TreeBoardResult  # noqa: E402
from repo_release_tools.mcp.server import create_server  # noqa: E402
from repo_release_tools.mcp.tools.tree_tools import register  # noqa: E402
from repo_release_tools.state import gates_path, write_gates  # noqa: E402

pytestmark = pytest.mark.mcp

_CONFIG = (
    '[project]\nname = "example"\nversion = "0.1.0"\n\n[tool.rrt]\n\n'
    '[[tool.rrt.version_targets]]\npath = "pyproject.toml"\nkind = "pep621"\n'
)
_BASE_ENV = (
    "CI_MERGE_REQUEST_TARGET_BRANCH_SHA",
    "CI_MERGE_REQUEST_DIFF_BASE_SHA",
    "GITHUB_BASE_SHA",
    "GITHUB_EVENT_PATH",
)


class _CaptureMCP:
    def __init__(self) -> None:
        self.tools: dict[str, Any] = {}

    def tool(self, *_args: Any, **_kwargs: Any) -> Any:
        def decorator(fn: Any) -> Any:
            self.tools[fn.__name__] = fn
            return fn

        return decorator


@pytest.fixture(autouse=True)
def _isolated_git(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Hide the user's git config and any CI base variable of the host."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in _BASE_ENV:
        monkeypatch.delenv(name, raising=False)


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def _write(root: Path, rel: str, text: str = "x\n") -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _commit_all(root: Path, message: str) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, str]:
    """Return a repository on a feature branch and the commit it forked from."""
    root = tmp_path.resolve() / "repo"
    root.mkdir()
    init_git_repo(root, branch="main")
    _write(root, "pyproject.toml", _CONFIG)
    base = _commit_all(root, "init")
    _git(root, "switch", "-q", "-c", "feat/sample")
    return root, base


def _ctx(root: Path) -> MagicMock:
    ctx = MagicMock()
    ctx.lifespan_context = {"root": root, "config": None}
    ctx.info = AsyncMock()
    return ctx


def _board(root: Path, **kwargs: Any) -> TreeBoardResult:
    mcp: Any = _CaptureMCP()
    register(mcp)
    result = mcp.tools["rrt_tree_board"](_ctx(root), **kwargs)
    assert isinstance(result, TreeBoardResult)
    return result


def test_mcp_tree_board_returns_model(repo: tuple[Path, str]) -> None:
    root, base = repo
    _write(root, "NOTES.md")
    _commit_all(root, "notes")

    result = _board(root, base=base, strict=True)

    assert result.status == "undeclared"
    assert result.ok is False
    assert result.strict is True
    assert result.exit_code == 1
    assert result.head == _git(root, "rev-parse", "HEAD")
    assert result.base.sha == base
    assert result.base.source == "flag"
    assert result.counts["arrivals"] == 1
    assert result.counts["undeclared"] == 1
    (row,) = result.rows
    assert (row.path, row.group, row.change, row.reason) == (
        "NOTES.md",
        "arrivals",
        "added",
        "undeclared-root-file",
    )
    assert row.from_path is None
    assert row.allowed is False
    assert row.fix is not None
    assert row.fix.command == 'rrt tree declare NOTES.md "<purpose>"'
    assert row.fix.touches == [".rrt/gates.toml"]
    assert row.alt_fix is not None
    assert row.alt_fix.command == "git rm -- NOTES.md"
    assert result.head is not None
    assert result.markdown_first_line == (
        f"rrt board: 1 arrivals, 0 departures, 1 undeclared at {result.head[:12]}"
    )
    assert result.error is None
    assert result.untracked == []


def test_mcp_tree_board_names_the_rename_source_from_path(repo: tuple[Path, str]) -> None:
    root, base = repo
    _write(root, "tests/test_a.py", "a = 1\n" * 40)
    base = _commit_all(root, "a")
    _git(root, "mv", "tests/test_a.py", "tests/test_b.py")
    _commit_all(root, "rename")

    (row,) = _board(root, base=base).rows

    assert row.change == "renamed"
    assert row.from_path == "tests/test_a.py"
    assert row.path == "tests/test_b.py"


def test_mcp_tree_board_strict_follows_the_config_when_omitted(repo: tuple[Path, str]) -> None:
    root, base = repo
    _write(root, "pyproject.toml", _CONFIG + "\n[tool.rrt.tree]\nboard_strict = true\n")
    _commit_all(root, "strict")
    _write(root, "NOTES.md")
    _commit_all(root, "notes")

    assert _board(root, base=base).exit_code == 1
    advisory = _board(root, base=base, strict=False)
    assert (advisory.status, advisory.strict, advisory.exit_code) == ("undeclared", False, 0)


def test_mcp_tree_board_staged_diffs_the_index(repo: tuple[Path, str]) -> None:
    root, base = repo
    _write(root, "NOTES.md")
    _git(root, "add", "NOTES.md")

    assert _board(root, base=base).rows == []
    assert [row.path for row in _board(root, base=base, staged=True).rows] == ["NOTES.md"]


def test_mcp_tree_board_lists_untracked_files_and_the_unconfigured_hint(
    repo: tuple[Path, str],
) -> None:
    root, base = repo
    _write(root, "scratch.md")

    result = _board(root, base=base)

    assert result.untracked == ["scratch.md"]
    assert result.ok is True
    assert result.hint is not None and result.hint.startswith("No gates configured")


def test_mcp_tree_board_reads_the_ci_base_from_the_environment(
    repo: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, base = repo
    _write(root, "NOTES.md")
    _commit_all(root, "notes")
    monkeypatch.setenv("CI_MERGE_REQUEST_DIFF_BASE_SHA", base)

    result = _board(root)

    assert (result.base.sha, result.base.source) == (base, "gitlab-mr")


def test_mcp_tree_board_reports_an_unreachable_base_as_error_text(
    repo: tuple[Path, str],
) -> None:
    root, _base = repo

    result = _board(root)

    assert result.status == "base-unreachable"
    assert result.exit_code == 1
    assert result.rows == []
    assert result.base.sha is None
    assert result.error is not None and result.error


def test_mcp_tree_board_error_shape(tmp_path: Path) -> None:
    result = _board(tmp_path.resolve())

    assert result.status == "error"
    assert result.ok is False
    assert result.exit_code == 1
    assert result.error == "not inside a git repository"
    assert result.head is None
    assert result.base.sha is None
    assert result.rows == []


def test_mcp_tree_board_reports_an_unreadable_exceptions_file_as_error(
    repo: tuple[Path, str],
) -> None:
    root, base = repo
    _write(root, ".rrt/gates.toml", "[[broken\n")

    result = _board(root, base=base)

    assert result.status == "error"
    assert result.error is not None and "exceptions file" in result.error


def test_mcp_tree_board_is_read_only(repo: tuple[Path, str]) -> None:
    root, base = repo
    write_gates(gates_path(root), {"NOTES.md": "Notes"})
    _commit_all(root, "gates")
    target = gates_path(root)
    before = (target.stat().st_mtime_ns, target.read_bytes())
    _write(root, "OTHER.md")
    status_before = _git(root, "status", "--porcelain")

    _board(root, base=base)

    assert (target.stat().st_mtime_ns, target.read_bytes()) == before
    assert _git(root, "status", "--porcelain") == status_before


def test_mcp_tree_board_is_registered_with_read_only_annotations() -> None:
    async def _get() -> Any:
        return await create_server().get_tool("rrt_tree_board")

    tool = asyncio.run(_get())

    hints = tool.annotations.model_dump(by_alias=True, exclude_none=True)
    assert hints["readOnlyHint"] is True
    assert hints["idempotentHint"] is True
    assert "destructiveHint" not in hints or hints["destructiveHint"] is False
    assert "rrt_tree_board" in (create_server().instructions or "")

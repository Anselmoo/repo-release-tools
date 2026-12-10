"""Tree board tool for the rrt MCP server."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations

from repo_release_tools import __version__ as _PKG_VERSION
from repo_release_tools.mcp.models import (
    CheckFixModel,
    TreeBoardBaseModel,
    TreeBoardResult,
    TreeBoardRowModel,
)


def _fix_model(fix: dict[str, Any] | None) -> CheckFixModel | None:
    """Return the model of a JSON ``{command, touches}`` object, or ``None``."""
    return None if fix is None else CheckFixModel(command=fix["command"], touches=fix["touches"])


def _row_model(row: dict[str, Any]) -> TreeBoardRowModel:
    """Return the model of one JSON board row, renaming ``from`` to ``from_path``."""
    fields = {key: value for key, value in row.items() if key not in ("from", "fix", "alt_fix")}
    return TreeBoardRowModel(
        **fields,
        from_path=row["from"],
        fix=_fix_model(row["fix"]),
        alt_fix=_fix_model(row["alt_fix"]),
    )


def register(mcp: FastMCP) -> None:
    """Register the tree board tool on *mcp*."""

    @mcp.tool(
        title="Which files does this branch add, remove or rename, and which need a fix?",
        tags={"tree", "inspection"},
        version=_PKG_VERSION,
        annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True),
        meta={"domain": "rrt", "surface": "mcp", "audience": "agent"},
    )
    def rrt_tree_board(
        ctx: Context,
        base: str | None = None,
        strict: bool | None = None,
        staged: bool = False,
    ) -> TreeBoardResult:
        """Show the files this branch adds, removes or renames, with the fix for each bad one.

        Use before adding a root file or a new folder, and before a PR: the board
        says whether the path is declared, outside the gates or forbidden, and each
        failing row carries the command that cures it (`fix`, sometimes `alt_fix`).
        `base` is a commit; omitted, the base comes from the CI variables, else the
        merge-base with the default branch. A base that cannot be resolved gives
        `status="base-unreachable"` and an `error` naming the fetch. `strict=None`
        reads `[tool.rrt.tree].board_strict`. `staged=True` diffs the index.
        `exit_code` matches `rrt tree board`. Read-only: never writes
        `.rrt/gates.toml`; `rrt tree declare` stays CLI-only.
        """
        from repo_release_tools.commands._tree_board_render import (
            board_to_json,
            markdown_first_line,
        )
        from repo_release_tools.commands.tree_board import (
            _error_board,
            failure_text,
            run_board,
        )
        from repo_release_tools.workflow import git

        root: Path = ctx.lifespan_context.get("root", Path.cwd())
        repo_root = git.repository_root(root)
        if repo_root is None:
            board = _error_board("not inside a git repository", strict=bool(strict))
        else:
            board = run_board(
                repo_root, base_flag=base, env=os.environ, staged=staged, strict=strict
            )
        payload = board_to_json(board)
        return TreeBoardResult(
            status=payload["status"],
            ok=payload["ok"],
            strict=payload["strict"],
            exit_code=payload["exit_code"],
            head=payload["head"],
            base=TreeBoardBaseModel(**payload["base"]),
            counts=payload["counts"],
            rows=[_row_model(row) for row in payload["rows"]],
            untracked=payload["untracked"],
            markdown_first_line=markdown_first_line(board),
            hint=payload["hint"],
            error=failure_text(board),
        )

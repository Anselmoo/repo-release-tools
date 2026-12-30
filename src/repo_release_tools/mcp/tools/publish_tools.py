"""Publish-snapshot tools for the rrt MCP server."""

from __future__ import annotations

from pathlib import Path

from fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations

from repo_release_tools import __version__ as _PKG_VERSION
from repo_release_tools.commands.git_sync import (
    snapshot_dirty_reason,
    snapshot_excluded_paths,
)
from repo_release_tools.mcp.models import PublishSnapshotResult
from repo_release_tools.workflow import git


def register(mcp: FastMCP) -> None:
    """Register publish-snapshot tools on *mcp*."""

    @mcp.tool(
        title="Force-push a squashed snapshot to a mirror remote (destructive)",
        tags={"git", "publishing"},
        version=_PKG_VERSION,
        annotations=ToolAnnotations(destructiveHint=True),
        timeout=15.0,
        meta={"domain": "rrt", "surface": "mcp", "audience": "agent"},
    )
    async def rrt_publish_snapshot(
        ctx: Context,
        remote: str,
        branch: str = "main",
        message: str = "Initial commit",
        exclude: list[str] | None = None,
        dry_run: bool = True,
        confirm: bool = False,
    ) -> PublishSnapshotResult:
        """Force-push a single-commit snapshot of tracked content to a secondary remote.

        dry_run=True by default. The force-push requires BOTH ``dry_run=False`` AND
        ``confirm=True`` -- mirroring the CLI's ``rrt git publish-snapshot``, which
        requires an explicit ``--yes-i-know-this-overwrites-remote-history`` flag in
        addition to not passing ``--dry-run`` (two independent signals for one
        destructive, history-rewriting operation). If ``confirm`` is omitted or False,
        the call is always treated as a dry-run preview, regardless of ``dry_run``.
        """
        root: Path = ctx.lifespan_context.get("root", Path.cwd())
        dry_run = dry_run or not confirm

        if not git.is_git_repository(root):
            return PublishSnapshotResult(
                remote=remote,
                branch=branch,
                published=False,
                dry_run=dry_run,
                error=f"{root} is not inside a Git work tree.",
            )

        root = git.repository_root(root) or root

        from repo_release_tools.config import load_primary_remote

        primary_remote = load_primary_remote(root)
        conflict = git.primary_remote_conflict(root, remote, primary_remote)
        if conflict is not None:
            return PublishSnapshotResult(
                remote=remote,
                branch=branch,
                published=False,
                dry_run=dry_run,
                error=conflict,
            )

        operation = git.in_progress_operation(root)
        if operation is not None:
            return PublishSnapshotResult(
                remote=remote,
                branch=branch,
                published=False,
                dry_run=dry_run,
                error=f"Cannot publish while a {operation} is in progress.",
            )

        try:
            dirty = snapshot_dirty_reason(root)
            if dirty is not None and not dry_run:
                raise RuntimeError(dirty)
            excluded_paths = snapshot_excluded_paths(root, tuple(exclude or ()))
        except RuntimeError as exc:
            return PublishSnapshotResult(
                remote=remote,
                branch=branch,
                published=False,
                dry_run=dry_run,
                error=f"Refusing to publish: {exc}",
            )

        await ctx.info(f"Publish target: {remote}:{branch}")
        if dirty is not None:
            await ctx.warning(f"A real run would refuse: {dirty}")
        if dry_run:
            return PublishSnapshotResult(
                remote=remote,
                branch=branch,
                published=False,
                dry_run=True,
                excluded_paths=excluded_paths,
            )

        await ctx.warning(
            f"Force-pushing a snapshot to {remote}:{branch} — this overwrites remote history"
        )
        original_branch = git.current_branch(root) or "main"
        tmp_branch = git.unique_snapshot_branch_name(root)
        try:
            git.run(
                ["git", "checkout", "--orphan", tmp_branch],
                root,
                dry_run=False,
                label="git checkout --orphan",
            )
            if excluded_paths:
                git.run(
                    ["git", "--literal-pathspecs", "rm", "-f", "-r", "--", *excluded_paths],
                    root,
                    dry_run=False,
                    label="git rm",
                )
            git.run(["git", "add", "-u"], root, dry_run=False, label="git add -u")
            git.run(["git", "commit", "-m", message], root, dry_run=False, label="git commit")
            git.run(
                ["git", "push", "--force", "--", remote, f"{tmp_branch}:{branch}"],
                root,
                dry_run=False,
                label="git push --force",
            )
        except RuntimeError as exc:
            return PublishSnapshotResult(
                remote=remote,
                branch=branch,
                published=False,
                dry_run=False,
                error=str(exc),
                excluded_paths=excluded_paths,
            )
        finally:
            try:
                git.run(
                    ["git", "checkout", original_branch], root, dry_run=False, label="git checkout"
                )
            except RuntimeError as exc:
                await ctx.warning(f"Cleanup: failed to restore branch {original_branch!r}: {exc}")
            try:
                git.run(
                    ["git", "branch", "-D", tmp_branch], root, dry_run=False, label="git branch -D"
                )
            except RuntimeError as exc:
                await ctx.warning(f"Cleanup: failed to delete temp branch {tmp_branch!r}: {exc}")

        return PublishSnapshotResult(
            remote=remote,
            branch=branch,
            published=True,
            dry_run=False,
            excluded_paths=excluded_paths,
        )

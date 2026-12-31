"""Publish tools for the rrt MCP server.

Both tools share :mod:`repo_release_tools.publish.service` with the CLI. Neither can approve
anything: an approval is given in a terminal or on the forge.
"""

from __future__ import annotations

import os
from pathlib import Path

from fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations

from repo_release_tools import __version__ as _PKG_VERSION
from repo_release_tools.commands._publish_render import FAILURES, failure_text, review_data
from repo_release_tools.mcp.models import PublishReviewResult, PublishSnapshotResult
from repo_release_tools.publish import service
from repo_release_tools.publish.snapshot import strip_credentials
from repo_release_tools.publish.text import visible

_TIMEOUT = 300.0
"""Seconds for a tool call. Both tools fetch the mirror and one pushes."""


def _review_result(
    request: service.PublishRequest, decision: service.Decision
) -> PublishReviewResult:
    """Return the review with every name safe to show.

    A name that is not valid UTF-8 could not be sent as JSON, so names pass
    :func:`~repo_release_tools.publish.text.visible` here.
    """
    data = review_data(request, decision)
    for key in ("new", "changed", "removed", "unchecked", "approved_files", "open_files"):
        data[key] = [visible(path) for path in data[key]]
    for key in ("findings", "excepted"):
        data[key] = [{**finding, "path": visible(finding["path"])} for finding in data[key]]
    return PublishReviewResult(target=request.target, reasons=list(decision.reasons), **data)


def register(mcp: FastMCP) -> None:
    """Register the publish tools on *mcp*."""

    @mcp.tool(
        title="What would a publish make public?",
        tags={"git", "publishing", "inspection"},
        version=_PKG_VERSION,
        # Not idempotent: the mirror can move between two calls.
        annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=False),
        timeout=_TIMEOUT,
        meta={"domain": "rrt", "surface": "mcp", "audience": "agent"},
    )
    def rrt_publish_review(
        ctx: Context,
        target: str,
        branch: str | None = None,
        message: str | None = None,
        exclude: list[str] | None = None,
        tree: str | None = None,
        commit: str | None = None,
    ) -> PublishReviewResult:
        """Compare the snapshot of a publish target with its mirror before publishing.

        Lists files that become public for the first time, matches of the target's content
        rules (without the matched text) and files no rule could read. It cannot approve:
        when needs_approval is true and approved is false, ask the user to run
        `rrt git publish-review <target> --approve HEAD` in their own terminal, where
        `--file PATH` approves single files. open_files lists what is still undecided.

        ``tree`` reviews a finished tree or commit as it is, without the includes and
        excludes of the target. ``commit`` reviews what one commit adds to its first
        parent, without reading the mirror. Read-only. Otherwise requires access to the
        mirror.
        """
        root: Path = ctx.lifespan_context.get("root", Path.cwd())
        try:
            root = service.repository_top(root)
            request = service.resolve_request(
                root,
                target=target,
                branch=branch,
                message=message,
                exclude=exclude or (),
                tree=tree,
                commit=commit,
            )
            service.check_repository(root, request)
            review = service.review_request(root, request)
            decision = service.authorize(root, request, review, environ=os.environ)
        except FAILURES as exc:
            return PublishReviewResult(target=target, error=failure_text(exc, root))
        return _review_result(request, decision)

    @mcp.tool(
        title="Force-push a squashed snapshot to a mirror remote (destructive)",
        tags={"git", "publishing"},
        version=_PKG_VERSION,
        annotations=ToolAnnotations(destructiveHint=True),
        timeout=_TIMEOUT,
        meta={"domain": "rrt", "surface": "mcp", "audience": "agent"},
    )
    async def rrt_publish_snapshot(
        ctx: Context,
        remote: str | None = None,
        branch: str | None = None,
        message: str | None = None,
        exclude: list[str] | None = None,
        dry_run: bool = True,
        confirm: bool = False,
        target: str | None = None,
        expect_digest: str | None = None,
        tree: str | None = None,
    ) -> PublishSnapshotResult:
        """Force-push a single-commit snapshot of tracked content to a secondary remote.

        dry_run=True by default. The force-push requires BOTH ``dry_run=False`` AND
        ``confirm=True`` -- mirroring the CLI's ``rrt git publish-snapshot``, which
        requires an explicit ``--yes-i-know-this-overwrites-remote-history`` flag in
        addition to not passing ``--dry-run`` (two independent signals for one
        destructive, history-rewriting operation). If ``confirm`` is omitted or False,
        the call is always treated as a dry-run preview, regardless of ``dry_run``.

        ``target`` names a [tool.rrt.publish_targets.<name>] entry; the other arguments
        replace its values and ``exclude`` adds to its list. Without a target, ``remote``
        is needed, branch defaults to "main" and message to "Initial commit". When a
        target requires an approval, only that target name is accepted, never a remote,
        and the push is refused until a person has approved the review. This tool cannot
        approve; see rrt_publish_review.

        A target with ``history = "keep"`` gets one commit on top of its own history
        instead of a force-push. ``mirror_only_commits`` then lists commits made on the
        mirror that this publish undoes, and ``up_to_date`` says that nothing was pushed
        because the mirror holds the content already.

        ``tree`` publishes a finished tree or commit as it is, without the includes and
        excludes of the target. It needs a target with an approval, reviewed with the same
        ``tree`` in rrt_publish_review.
        """
        cwd: Path = ctx.lifespan_context.get("root", Path.cwd())
        dry_run = dry_run or not confirm
        result = PublishSnapshotResult(
            remote=strip_credentials(remote or ""),
            branch=branch or "main",
            published=False,
            dry_run=dry_run,
        )
        try:
            root = service.repository_top(cwd)
            request = service.resolve_request(
                root,
                target=target,
                remote=remote,
                branch=branch,
                message=message,
                exclude=exclude or (),
                tree=tree,
            )
            result.remote, result.branch = request.shown_remote, request.branch
            dirty = service.check_repository(root, request)
            result.excluded_paths = service.excluded_paths(root, request)
            decision = service.decide(
                root, request, environ=os.environ, expected_digest=expect_digest
            )
            if decision is not None:
                result.review = _review_result(request, decision)
            result.mirror_only_commits = [
                visible(entry) for entry in service.mirror_only_commits(root, request, decision)
            ]
            await ctx.info(f"Publish target: {result.remote}:{result.branch}")
            if dry_run:
                if dirty is not None:
                    await ctx.warning(f"A real run would refuse: {dirty}")
                return result
            if not request.keeps_history:
                await ctx.warning(
                    f"Force-pushing a snapshot to {result.remote}:{result.branch} — "
                    "this overwrites remote history"
                )
            result.published = service.publish(root, request, decision) is not None
            result.up_to_date = not result.published
        except FAILURES as exc:
            result.error = failure_text(exc, cwd)
        return result

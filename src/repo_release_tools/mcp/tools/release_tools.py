"""Release-target validation tools for the rrt MCP server."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations

from repo_release_tools import __version__ as _PKG_VERSION
from repo_release_tools.mcp.models import (
    ReleaseCheckEntry,
    ReleaseCheckResponse,
    ReleaseGroupCheck,
    ReleasePlanResponse,
    ReleasePreflightResponse,
    ReleaseVerifyResponse,
    VerifyDistResponse,
)

if TYPE_CHECKING:
    from repo_release_tools.config import RrtConfig


def _config_or_problem(ctx: Context) -> RrtConfig | str:
    """Return the server's loaded config, or the sentence that says why there is none."""
    config_error = ctx.lifespan_context.get("config_error")
    if config_error is not None:
        return f"Invalid rrt configuration: {config_error}"
    config: RrtConfig | None = ctx.lifespan_context.get("config")
    return config if config is not None else "No rrt configuration found."


def register(mcp: FastMCP) -> None:
    """Register release-check tools on *mcp*."""

    @mcp.tool(
        title="Are version, pin, and changelog targets consistent for release?",
        tags={"release", "inspection"},
        version=_PKG_VERSION,
        annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True),
        meta={"domain": "rrt", "surface": "mcp", "audience": "agent"},
    )
    def rrt_release_check(ctx: Context) -> ReleaseCheckResponse:
        """Verify every version target, pin target, and changelog file resolves and agrees, per version group.

        Also compares the fields of an MCP Registry server.json and the server name label
        in the Dockerfile next to it. Returns the entries of `rrt release check`.

        Use as the pre-release gate and after any edit that touches a version string in
        docs or config — pin drift is silent otherwise. Read-only — never modifies files.
        """
        from repo_release_tools.commands.release_cmd import check_release_group

        config_error = ctx.lifespan_context.get("config_error")
        if config_error is not None:
            return ReleaseCheckResponse(
                all_ok=False, error=f"Invalid rrt configuration: {config_error}"
            )
        config = ctx.lifespan_context.get("config")
        if config is None:
            return ReleaseCheckResponse(all_ok=False, error="No rrt configuration found.")

        root: Path = ctx.lifespan_context.get("root", Path.cwd())
        groups: list[ReleaseGroupCheck] = []
        for group in config.version_groups:
            entries = [
                ReleaseCheckEntry(message=message, ok=ok, severity=severity)
                for message, ok, severity in check_release_group(group, config, root)
            ]
            groups.append(
                ReleaseGroupCheck(
                    group=group.name, ok=all(entry.ok for entry in entries), entries=entries
                )
            )

        return ReleaseCheckResponse(all_ok=all(group.ok for group in groups), groups=groups)

    @mcp.tool(
        title="Is this version really on its package registry?",
        tags={"release", "inspection"},
        version=_PKG_VERSION,
        # Not idempotent: an upload can finish between two calls.
        annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=False),
        timeout=15.0,
        meta={"domain": "rrt", "surface": "mcp", "audience": "agent"},
    )
    def rrt_release_verify(
        ctx: Context,
        version: str | None = None,
        group: str | None = None,
        registry: str | None = None,
        package: str | None = None,
        index_url: str | None = None,
        dist: str | None = None,
    ) -> ReleaseVerifyResponse:
        """Ask the package registry once whether a version is published.

        Use after publishing, because a green upload job is no evidence. The version
        defaults to the group's current one; registry and package come from
        [tool.rrt.release] or the primary version target. index_url is "pypi" or
        "testpypi". dist names a directory in the repository whose wheels and sdists are
        compared with PyPI by SHA-256; status "mismatch" means that one has other content.
        Status "unreachable" means no answer, not a missing version.
        Read-only. Requires network access; it does not wait, so call it again later.
        """
        from repo_release_tools.commands.release_verify import verify_release

        config = _config_or_problem(ctx)
        if isinstance(config, str):
            return ReleaseVerifyResponse(status="error", message=config)
        folder = None if dist is None else (config.root / dist).resolve()
        if folder is not None and not folder.is_relative_to(config.root.resolve()):
            message = f"{dist} is outside the repository"
            return ReleaseVerifyResponse(status="error", message=message)
        result = verify_release(
            config,
            version=version,
            group=group,
            registry=registry,
            package=package,
            index_url=index_url,
            dist=folder,
        )
        return ReleaseVerifyResponse(**asdict(result))

    @mcp.tool(
        title="What stands in the way of publishing this release?",
        tags={"release", "inspection"},
        version=_PKG_VERSION,
        # Not idempotent: drafts, branches and workflow runs change between calls.
        annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=False),
        timeout=90.0,
        meta={"domain": "rrt", "surface": "mcp", "audience": "agent"},
    )
    def rrt_release_preflight(
        ctx: Context, version: str | None = None, group: str | None = None
    ) -> ReleasePreflightResponse:
        """Check draft release, release branch, watched workflows and registry before publishing.

        Use before a step that cannot be undone. The version defaults to the group's
        current one. The GitHub checks need GITHUB_TOKEN or GH_TOKEN in the server's
        environment. A "skipped" check got no answer; never report it as passed.

        "jobs" lists the workflow jobs that the release tag and the published release
        start. It is a best effort. Show every "conditional" and "unknown" job too:
        conditions are not evaluated, and an "unknown" one could not be read.
        "irreversible" marks a package upload. Read-only. Requires network access.
        """
        from repo_release_tools.commands.release_preflight import run_preflight

        config = _config_or_problem(ctx)
        if isinstance(config, str):
            return ReleasePreflightResponse(ok=False, error=config)
        return ReleasePreflightResponse(
            **asdict(run_preflight(config, version=version, group=group))
        )

    @mcp.tool(
        title="What will this release tag publish, and where?",
        tags={"release", "inspection"},
        version=_PKG_VERSION,
        annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True),
        meta={"domain": "rrt", "surface": "mcp", "audience": "agent"},
    )
    def rrt_release_plan(
        ctx: Context,
        tag: str | None = None,
        group: str | None = None,
        mcp_prereleases: bool | None = None,
        strict: bool = False,
    ) -> ReleasePlanResponse:
        """List every destination of a release tag, each with its version and whether it is published.

        Use before a tag is pushed. The tag defaults to the one of the current version.
        It covers package, image tags, MCP Registry, .mcpb bundle and GitHub release.
        mcp_prereleases overrides [tool.rrt.mcp].publish_prereleases for this call.
        strict refuses a tag that differs from the version files. Offline and read-only.
        """
        from repo_release_tools.commands.release_plan import build_release_plan

        config = _config_or_problem(ctx)
        if isinstance(config, str):
            return ReleasePlanResponse(ok=False, group=group, tag=tag, error=config)
        plan = build_release_plan(
            config, tag=tag, group=group, mcp_prereleases=mcp_prereleases, strict=strict
        )
        return ReleasePlanResponse(**asdict(plan))

    @mcp.tool(
        title="Do the built files hold the version of this release?",
        tags={"release", "inspection"},
        version=_PKG_VERSION,
        # Not idempotent: a build can replace the files between two calls.
        annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=False),
        meta={"domain": "rrt", "surface": "mcp", "audience": "agent"},
    )
    def rrt_verify_dist(
        ctx: Context,
        directory: str | None = None,
        tag: str | None = None,
        group: str | None = None,
        image_config: str | None = None,
        require: list[Literal["wheel", "sdist", "mcpb"]] | None = None,
    ) -> VerifyDistResponse:
        """Read the version inside wheels, sdists and .mcpb bundles and compare it with the release.

        Use after a build and before an upload. directory defaults to dist. image_config
        is a JSON file with the output of `docker inspect`. require lists kinds of files
        that must be there. Paths are relative to the
        repository root and must stay inside it. A "not-checked" file was not compared;
        never report it as correct. Offline and read-only.
        """
        from repo_release_tools.commands.release_verify_dist import verify_dist

        config = _config_or_problem(ctx)
        if isinstance(config, str):
            return VerifyDistResponse(ok=False, group=group, tag=tag, error=config)
        result = verify_dist(
            config,
            base=config.root,
            directory=directory,
            image_config=image_config,
            tag=tag,
            group=group,
            require=require or (),
            confine=True,
        )
        return VerifyDistResponse(**asdict(result))

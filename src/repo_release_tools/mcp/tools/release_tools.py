"""Release-target validation tools for the rrt MCP server."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING

from fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations

from repo_release_tools import __version__ as _PKG_VERSION
from repo_release_tools.mcp.models import (
    ReleaseCheckEntry,
    ReleaseCheckResponse,
    ReleaseGroupCheck,
    ReleasePreflightResponse,
    ReleaseVerifyResponse,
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

        Use as the pre-release gate and after any edit that touches a version string in
        docs or config — pin drift is silent otherwise. Read-only — never modifies files.
        """
        from repo_release_tools.commands.release_cmd import (
            _check_pin_target,
            _check_version_target,
            _resolve_expected_version,
        )

        config_error = ctx.lifespan_context.get("config_error")
        if config_error is not None:
            return ReleaseCheckResponse(
                all_ok=False, error=f"Invalid rrt configuration: {config_error}"
            )
        config = ctx.lifespan_context.get("config")
        if config is None:
            return ReleaseCheckResponse(all_ok=False, error="No rrt configuration found.")

        root: Path = ctx.lifespan_context.get("root", Path.cwd())
        all_ok = True
        groups: list[ReleaseGroupCheck] = []

        for group in config.version_groups:
            group_ok = True
            entries: list[ReleaseCheckEntry] = []

            for target in group.version_targets:
                message, ok, severity = _check_version_target(target, root)
                entries.append(ReleaseCheckEntry(message=message, ok=ok, severity=severity))
                if not ok:
                    group_ok = False

            all_pins = group.pin_targets + config.global_pin_targets
            if all_pins:
                expected_version, warning = _resolve_expected_version(group)
                if warning is not None:
                    entries.append(ReleaseCheckEntry(message=warning, ok=True, severity="warning"))

                seen: set[tuple[object, str]] = set()
                for pin in all_pins:
                    key = (pin.path, pin.pattern)
                    if key in seen:
                        continue
                    seen.add(key)
                    message, ok, severity = _check_pin_target(
                        config.resolve_pin(pin), root, expected_version
                    )
                    entries.append(ReleaseCheckEntry(message=message, ok=ok, severity=severity))
                    if not ok:
                        group_ok = False

            changelog = group.changelog_file
            if changelog.exists():
                entries.append(
                    ReleaseCheckEntry(
                        message=f"{changelog.relative_to(root)} exists", ok=True, severity="ok"
                    )
                )
            else:
                entries.append(
                    ReleaseCheckEntry(
                        message=f"{changelog.relative_to(root)} not found",
                        ok=False,
                        severity="error",
                    )
                )
                group_ok = False

            groups.append(ReleaseGroupCheck(group=group.name, ok=group_ok, entries=entries))
            if not group_ok:
                all_ok = False

        return ReleaseCheckResponse(all_ok=all_ok, groups=groups)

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
    ) -> ReleaseVerifyResponse:
        """Ask the package registry once whether a version is published.

        Use after publishing, because a green upload job is no evidence. The version
        defaults to the group's current one; registry and package come from
        [tool.rrt.release] or the primary version target. index_url is "pypi" or
        "testpypi". Status "unreachable" means no answer, not a missing version.
        Read-only. Requires network access; it does not wait, so call it again later.
        """
        from repo_release_tools.commands.release_verify import verify_release

        config = _config_or_problem(ctx)
        if isinstance(config, str):
            return ReleaseVerifyResponse(status="error", message=config)
        result = verify_release(
            config,
            version=version,
            group=group,
            registry=registry,
            package=package,
            index_url=index_url,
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
        Read-only. Requires network access.
        """
        from repo_release_tools.commands.release_preflight import run_preflight

        config = _config_or_problem(ctx)
        if isinstance(config, str):
            return ReleasePreflightResponse(ok=False, error=config)
        return ReleasePreflightResponse(
            **asdict(run_preflight(config, version=version, group=group))
        )

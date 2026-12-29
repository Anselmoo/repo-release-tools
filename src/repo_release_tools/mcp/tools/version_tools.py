"""Version tools for the rrt MCP server."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

from fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations

from repo_release_tools import __version__ as _PKG_VERSION
from repo_release_tools.config import VersionGroup
from repo_release_tools.mcp.models import BumpGroupResult, ConfigError, VersionGroupResult
from repo_release_tools.version.scheme import VERSION_SCHEMES
from repo_release_tools.version.semver import PRERELEASE_BASES


def register(mcp: FastMCP) -> None:
    """Register version read/bump tools on *mcp*."""

    @mcp.tool(
        title="What version is this repo at right now?",
        tags={"versioning"},
        version=_PKG_VERSION,
        annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True),
        meta={"domain": "rrt", "surface": "mcp", "audience": "agent"},
    )
    def rrt_version(ctx: Context) -> list[VersionGroupResult] | ConfigError:
        """Read the current version of every configured version group from its primary target.

        Use whenever a version number is about to appear in a commit message, changelog
        heading, docs string, or release note — this is the authoritative value, not
        whatever a file happened to say. Read-only.
        """
        from repo_release_tools.version.targets import read_version_string

        config_error = ctx.lifespan_context.get("config_error")
        if config_error is not None:
            return ConfigError(error=f"Invalid rrt configuration: {config_error}")
        config = ctx.lifespan_context.get("config")
        if config is None:
            return ConfigError(error="No rrt configuration found.")
        results: list[VersionGroupResult] = []
        for group in config.version_groups:
            try:
                ver = read_version_string(group.primary_target())
                results.append(VersionGroupResult(group=group.name, version=ver))
            except (RuntimeError, OSError) as exc:
                results.append(VersionGroupResult(group=group.name, version="", error=str(exc)))
        return results

    @mcp.tool(
        title="Preview or apply a release version bump",
        tags={"versioning"},
        version=_PKG_VERSION,
        annotations=ToolAnnotations(destructiveHint=True),
        timeout=30.0,
        meta={"domain": "rrt", "surface": "mcp", "audience": "agent"},
    )
    async def rrt_bump(
        ctx: Context,
        level: str,
        dry_run: bool = True,
        group: str | None = None,
        base: str | None = None,
        scheme: str | None = None,
        pin_sync: bool | None = None,
    ) -> list[BumpGroupResult] | dict[str, Any]:
        """Preview or apply a version bump — use instead of editing version strings by hand.

        This is the same pipeline as `rrt bump` (version targets, pins, changelog
        promotion, lockfile and generated-asset refresh, release branch + commit), so a
        partial hand-edit will diverge. dry_run=True previews everything and writes
        nothing. Each result's `changed_paths` lists every file the bump touched (or
        would touch under dry_run), relative to the repo root.

        level: major | minor | patch | alpha | beta | rc. dry_run=True by default.
        group: restrict the bump to one ``[tool.rrt]`` version group; omit to bump every
        configured group (one :class:`BumpGroupResult` per group either way). Every
        group's files are checked before the first write: when one cannot be updated,
        no group is bumped and each result says why in `error`.
        base: patch | minor | major | auto — the core an alpha/beta/rc bump targets
        when the current version is FINAL. Same as the CLI's ``rrt bump rc --base``.
        Omit it to use the group's ``prerelease_base`` config, which defaults to the
        next patch (1.0.0 -> 1.0.1-rc.1; minor -> 1.1.0-rc.1; major -> 2.0.0-rc.1).
        ``auto`` reads Conventional Commits since the last final tag: breaking ->
        major, feat -> minor, else patch. Ignored once the version is already a
        pre-release, so rc.1 -> rc.2 never moves the core.
        scheme: semver | pep440 | calver — the grammar the version is read, bumped
        and written in. Same as the CLI's ``rrt bump --scheme``. Omit it to use the
        group's ``version_scheme`` config; unset there, it is inferred from the
        primary target (calendar-shaped -> calver, pep621/python_version -> pep440,
        else semver).
        pin_sync: true updates every pin target, false updates none. Same as the CLI's
        ``rrt bump --pin-sync`` / ``--no-pin-sync``. Omit it to follow the ``pin_policy``
        config: by default pins move on final releases only, so an alpha/beta/rc bump
        leaves them untouched and out of `changed_paths`.

        Runs the SAME pipeline as the ``rrt bump`` CLI command (preflight, version
        targets, pin targets, changelog promotion/generation, lockfile and generated-asset
        refresh, then release-branch checkout + commit) via
        :mod:`repo_release_tools.commands.bump`'s shared stage functions, so an MCP bump
        and a CLI bump of the same repo produce identical results (fixes defect D9: the
        previous MCP bump only rewrote version-target files and skipped pins, changelog,
        lockfiles, generated assets, and git branch/commit entirely).
        """
        valid_levels = ("major", "minor", "patch", "alpha", "beta", "rc")
        if level not in valid_levels:
            return {"error": f"level must be one of: {', '.join(valid_levels)}"}
        if base is not None and base not in PRERELEASE_BASES:
            return {"error": f"base must be one of: {', '.join(PRERELEASE_BASES)}"}
        if scheme is not None and scheme not in VERSION_SCHEMES:
            return {"error": f"scheme must be one of: {', '.join(VERSION_SCHEMES)}"}

        config_error = ctx.lifespan_context.get("config_error")
        if config_error is not None:
            return {"error": f"Invalid rrt configuration: {config_error}"}
        config = ctx.lifespan_context.get("config")
        if config is None:
            return {"error": "No rrt configuration found."}

        from repo_release_tools.commands import bump as bump_cmd
        from repo_release_tools.preflight import PreflightError, run_preflight
        from repo_release_tools.workflow import git

        root: Path = ctx.lifespan_context.get("root", Path.cwd())

        try:
            groups = [config.resolve_group(group)] if group is not None else config.version_groups
        except ValueError as exc:
            return {"error": str(exc)}

        run_opts = bump_cmd.Options(
            bump=level,
            group=None,
            dry_run=dry_run,
            force=False,
            no_commit=False,
            no_verify=False,
            no_changelog=False,
            no_pin_sync=pin_sync is False,
            pin_sync=pin_sync is True,
            no_update=False,
            include_maintenance=False,
            changelog_mode=None,
            base_branch=None,
            calver_scheme="YYYY.MM.DD",
            verbose=0,
            prerelease_base=base,
            version_scheme=scheme,
        )
        plans: list[tuple[VersionGroup, bump_cmd.Options, bump_cmd.BumpTarget | str]] = []
        for target_group in groups:
            group_opts = dataclasses.replace(run_opts, group=target_group.name)
            resolution = bump_cmd.try_resolve_bump(config, group_opts)
            plans.append((target_group, group_opts, resolution))
        unwritable = bump_cmd.find_unwritable_groups(
            (resolved for _, _, resolved in plans if not isinstance(resolved, str)),
            config,
            run_opts,
        )
        total = float(len(groups))
        results: list[BumpGroupResult] = []
        for i, (target_group, group_opts, resolved) in enumerate(plans):
            if isinstance(resolved, str):
                results.append(BumpGroupResult(group=target_group.name, error=resolved))
                if total > 0:
                    await ctx.report_progress(float(i + 1), total)
                continue

            if unwritable:
                blockers = ", ".join(repr(name) for name in unwritable)
                error = unwritable.get(
                    target_group.name,
                    f"Not bumped: the files of {blockers} cannot be updated, and nothing is "
                    "written before every group passes. Pass group= to bump this one alone.",
                )
                results.append(BumpGroupResult(group=target_group.name, error=error))
                await ctx.report_progress(float(i + 1), total)
                continue

            current, new = resolved.current, resolved.new
            new_ver = str(new)
            await ctx.info(
                f"{'Would bump' if dry_run else 'Bumping'} {target_group.name}: "
                f"{current} → {new_ver}"
            )
            try:
                run_preflight(config, dry_run=dry_run, group=target_group)

                branch_name = target_group.release_branch.format(version=new)
                base_ref = "<current>" if dry_run else git.current_branch(root)

                if not dry_run and git.branch_exists(root, branch_name):
                    raise RuntimeError(
                        f"Branch '{branch_name}' already exists. Delete it first or "
                        "choose a different version."
                    )

                pin_group, pin_config = bump_cmd.apply_pin_override(
                    target_group, config, group_opts
                )
                locks = bump_cmd.BumpLocks.measure(config, root)
                changed_paths = bump_cmd.apply_bump_files(
                    pin_group, new, pin_config, dry_run=dry_run
                )

                effective_changelog_mode = bump_cmd.resolve_changelog_mode(target_group, None)
                bump_cmd.update_changelog(
                    bump_cmd.RrtConfig(
                        root=config.root,
                        config_file=config.config_file,
                        version_groups=[target_group],
                        default_group_name=target_group.name,
                    ),
                    new_ver,
                    include_maintenance=False,
                    dry_run=dry_run,
                    changelog_mode=effective_changelog_mode,
                )

                if target_group.lock_command:
                    bump_cmd.refresh_bump_lockfile(target_group, root, dry_run=dry_run)

                if target_group.generated_assets and not bump_cmd.refresh_bump_generated_assets(
                    target_group, root, dry_run=dry_run
                ):
                    raise RuntimeError(
                        f"Generated asset refresh failed for group {target_group.name!r}."
                    )

                changed_paths += locks.refresh(
                    target_group, changed_paths, changelog=True, dry_run=dry_run
                )

                bump_cmd.finalize_bump_git(
                    target_group,
                    new,
                    changed_paths,
                    root,
                    branch_name=branch_name,
                    base=base_ref,
                    force=False,
                    opts=group_opts,
                )
            except (bump_cmd.BumpResolutionError, PreflightError, RuntimeError, OSError) as exc:
                results.append(BumpGroupResult(group=target_group.name, error=str(exc)))
                if total > 0:
                    await ctx.report_progress(float(i + 1), total)
                continue

            results.append(
                BumpGroupResult(
                    group=target_group.name,
                    current=str(current),
                    new=new_ver,
                    dry_run=dry_run,
                    applied=not dry_run,
                    changed_paths=[str(p.relative_to(root)) for p in changed_paths],
                )
            )
            if total > 0:
                await ctx.report_progress(float(i + 1), total)
        if total > 0:
            await ctx.report_progress(total, total)
        return results

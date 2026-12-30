"""Compute and apply CI release versions from ``[tool.rrt]`` config.

# file: ci_version.py

## Overview

The ``rrt ci-version`` command family computes deterministic CI versions and
applies them safely. It reads the repository's ``[tool.rrt]`` configuration to
discover version targets and group defaults. It combines the current CI
environment, or explicit CLI overrides, with configured rules to produce
machine-friendly version identifiers. Use it in CI pipelines and release
workflows that need a computed pre-release version.

Subcommands:

- ``compute`` — print a single version line for scripting and capture.
- ``apply`` — write an explicit version string to every target that declares
    a ``ci_format``, converting the value when the target format requires it.
- ``sync`` — compute then apply the version in one step. Both ``apply`` and
    ``sync`` support ``--dry-run`` for safe previews.

## Examples

```bash
rrt ci-version compute
rrt ci-version compute --base 1.2.3 --ref refs/heads/main --run-id 42 --run-attempt 3
rrt ci-version apply 1.2.3.dev42 --group backend --dry-run
rrt ci-version sync --dry-run
rrt ci-version compute --dev-number commit-time
```

## Caveats

Version rules are fixed and not user-configurable. Tag builds
(``refs/tags/v*``) yield the tag name with the leading ``v`` removed. Builds
on ``refs/heads/main`` produce a PEP 440 dev release using
``{base}.dev{GITHUB_RUN_ID}{GITHUB_RUN_ATTEMPT:02d}``. Any other ref returns
the configured base version unchanged.

``--dev-number commit-time`` counts by the commit time instead, as in
``1.2.0.dev20261230165940`` (UTC). A new run for the same commit then gives the
same version, on every CI system. Commits of the same second share a number, and
a rebased or cherry-picked commit gets a new one. Choose one way and keep it,
because the two kinds of number do not sort by age among each other.

Only ``pep440`` and ``semver_pre`` target formats are supported. Converting to
``semver_pre`` only works for versions ending in ``.dev<digits>``; other
suffixes fail fast instead of writing an invalid Cargo SemVer string. ``apply``
needs at least one version target with ``ci_format`` configured in the
selected group, or it exits with an error and writes nothing.

## Related docs

- `/repo-release-tools/commands/version-release/`
- `/repo-release-tools/commands/ci-automation/`
- `/repo-release-tools/action/`
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from repo_release_tools.commands._cli_shared import add_dry_run_flag
from repo_release_tools.commands._common import describe_config_load_error
from repo_release_tools.commands._registry import CommandCategory, CommandGroup, register_command
from repo_release_tools.commands._version_render import render_version_write_events
from repo_release_tools.config import (
    VALID_CI_FORMATS,
    VersionTarget,
    find_repo_root,
    format_autodetected_config_notice,
    load_or_autodetect_config,
)
from repo_release_tools.ui import (
    GLYPHS,
    DryRunPrinter,
    ProgressLine,
    VerbosePrinter,
    rule,
    subtle,
    terminal_width,
)
from repo_release_tools.version.pep440 import pep440_dev_to_semver
from repo_release_tools.version.targets import (
    check_autodetected_version_consistency,
    read_group_current_version,
    render_version_updates,
    replace_version_in_file,
)
from repo_release_tools.workflow import git

# ---------------------------------------------------------------------------
# GitHub Actions context
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GitHubContext:
    """GitHub Actions environment variables needed for version computation."""

    ref: str
    ref_name: str
    run_id: str
    run_attempt: str

    @classmethod
    def from_env(cls) -> GitHubContext:
        """Build a context object from the current process environment."""
        return cls(
            ref=os.environ.get("GITHUB_REF", ""),
            ref_name=os.environ.get("GITHUB_REF_NAME", ""),
            run_id=os.environ.get("GITHUB_RUN_ID", "0"),
            run_attempt=os.environ.get("GITHUB_RUN_ATTEMPT", "1"),
        )


def read_commit_time(root: Path) -> str:
    """Return the committer time of ``HEAD`` as ``YYYYMMDDHHMMSS`` in UTC.

    Raises:
        ValueError: When git cannot tell.
    """
    shown = git.capture(["git", "show", "-s", "--no-show-signature", "--format=%ct", "HEAD"], root)
    if not shown.isdigit():
        raise ValueError("Cannot read the time of the current commit.")
    return dt.datetime.fromtimestamp(int(shown), dt.UTC).strftime("%Y%m%d%H%M%S")


def compute_published_version(
    base_version: str, context: GitHubContext, *, commit_time: str | None = None
) -> str:
    """Compute the published version for the current GitHub Actions run.

    * Tag builds (``refs/tags/v*``): tag name without ``v`` prefix.
    * ``refs/heads/main``: ``{base}.dev{run_id}{attempt:02d}`` (PEP 440).
      With *commit_time* it is ``{base}.dev{commit_time}``.
    * All other refs: *base_version* unchanged.
    """
    if context.ref.startswith("refs/tags/v"):
        # Prefer ref_name when available, but fall back to the last path
        # component of ref (e.g. "refs/tags/v1.2.3" → "v1.2.3") so that
        # --ref can be used independently of --ref-name.
        tag_source = context.ref_name or context.ref.rsplit("/", 1)[-1]
        tag_version = tag_source.removeprefix("v")
        return tag_version or base_version

    if context.ref == "refs/heads/main" and commit_time is not None:
        return f"{base_version}.dev{commit_time}"
    if context.ref == "refs/heads/main":
        try:
            attempt = int(context.run_attempt)
        except ValueError as exc:
            raise ValueError(
                f"Invalid GitHub run attempt value {context.run_attempt!r}; "
                "GITHUB_RUN_ATTEMPT/--run-attempt must be an integer.",
            ) from exc
        return f"{base_version}.dev{context.run_id}{attempt:02d}"

    return base_version


# ---------------------------------------------------------------------------
# Typed options
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ComputeOptions:
    """Typed view of ``argparse.Namespace`` for ``rrt ci-version compute``.

    Built once via :meth:`from_args` at the top of :func:`cmd_ci_version_compute`
    (and reused by :func:`cmd_ci_version_sync`, which shares the same flag
    surface) so every flag has a single, typed read site instead of scattered
    ``getattr(args, ..., default)`` calls throughout the function bodies.
    """

    verbose: int
    base: str | None
    group: str | None
    ref: str | None
    ref_name: str | None
    run_id: str | None
    run_attempt: str | None
    dev_number: str
    dry_run: bool

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> ComputeOptions:
        """Build a :class:`ComputeOptions` from a parsed ``argparse.Namespace``.

        Every flag below is given a real default by ``_add_compute_args``
        (or, for ``--verbose``, by cli.py's global parser), so a Namespace
        produced by argparse always carries every attribute. The getattr
        fallbacks here exist only because some unit tests in
        tests/commands/test_ci_version.py construct sparse
        ``argparse.Namespace`` objects by hand instead of going through
        ``register()``; this is the single translation point that absorbs
        that, so the rest of the command can read ``opts.x`` unconditionally.
        ``dry_run`` is absent on ``compute`` (no ``--dry-run`` flag there) so
        it defaults to ``False``; ``sync`` always sets it via argparse.
        """
        return cls(
            verbose=getattr(args, "verbose", 0) or 0,
            base=getattr(args, "base", None),
            group=getattr(args, "group", None),
            ref=getattr(args, "ref", None),
            ref_name=getattr(args, "ref_name", None),
            run_id=getattr(args, "run_id", None),
            run_attempt=getattr(args, "run_attempt", None),
            dev_number=getattr(args, "dev_number", "run"),
            dry_run=getattr(args, "dry_run", False),
        )


@dataclass(frozen=True)
class ApplyOptions:
    """Typed view of ``argparse.Namespace`` for ``rrt ci-version apply``.

    Built once via :meth:`from_args` at the top of :func:`cmd_ci_version_apply`
    so every flag has a single, typed read site instead of scattered
    ``getattr(args, ..., default)`` / ``args.x`` calls throughout the
    function body.
    """

    verbose: int
    version: str
    dry_run: bool
    group: str | None

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> ApplyOptions:
        """Build an :class:`ApplyOptions` from a parsed ``argparse.Namespace``.

        ``version`` and ``dry_run`` are given real defaults by ``register()``
        (``version`` is a required positional, ``dry_run`` defaults to
        ``False`` via ``store_true``), so a Namespace produced by argparse
        always carries both. The getattr fallbacks here exist only because
        some unit tests construct sparse ``argparse.Namespace`` objects by
        hand (e.g. without ``group`` or ``verbose``); this is the single
        translation point that absorbs that.
        """
        return cls(
            verbose=getattr(args, "verbose", 0) or 0,
            version=getattr(args, "version", ""),
            dry_run=getattr(args, "dry_run", False),
            group=getattr(args, "group", None),
        )


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _context_from_opts(opts: ComputeOptions) -> GitHubContext:
    """Build a :class:`GitHubContext` merging CLI flags over env variables."""
    env = GitHubContext.from_env()
    return GitHubContext(
        ref=opts.ref or env.ref,
        ref_name=opts.ref_name or env.ref_name,
        run_id=opts.run_id or env.run_id,
        run_attempt=opts.run_attempt or env.run_attempt,
    )


def _compute(opts: ComputeOptions, base: str, root: Path) -> str:
    """Return the version for *base*, numbered as *opts* asks.

    Raises:
        ValueError: For an unusable run attempt or an unknown commit time.
    """
    by_time = opts.dev_number == "commit-time"
    commit_time = read_commit_time(root) if by_time else None
    return compute_published_version(base, _context_from_opts(opts), commit_time=commit_time)


def _resolve_base(opts: ComputeOptions, root: Path) -> str | None:
    """Return the base version string from ``--base`` or the first version target."""
    if opts.base:
        return opts.base
    try:
        config = load_or_autodetect_config(root)
        if config.autodetected:
            p = VerbosePrinter()
            p.line(format_autodetected_config_notice(config), ok=False, stream=sys.stderr)
            if mismatch := check_autodetected_version_consistency(config):
                p.line(mismatch, ok=False, stream=sys.stderr)
                return None
        group = config.resolve_group(opts.group)
        return str(read_group_current_version(group))
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        err = describe_config_load_error(exc, root)
        p = VerbosePrinter()
        if err.kind == "no_config_file":
            p.line("No supported rrt config file found.", ok=False, stream=sys.stderr)
            p.action(err.text, stream=sys.stderr)
        elif err.kind == "missing_tool_rrt":
            p.line("No [tool.rrt] configuration found.", ok=False, stream=sys.stderr)
            p.action(err.text, stream=sys.stderr)
        else:
            p.line(err.text, ok=False, stream=sys.stderr)
        return None


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------


def cmd_ci_version_compute(args: argparse.Namespace) -> int:
    """Compute and print the published version for the current GitHub Actions run.

    Outputs a single version string on stdout so the result can be captured
    in shell scripts, e.g.::

        VERSION=$(rrt ci-version compute)
    """
    opts = ComputeOptions.from_args(args)

    root = find_repo_root(Path.cwd())
    base = _resolve_base(opts, root)
    if base is None:
        return 1

    try:
        version = _compute(opts, base, root)
    except ValueError as exc:
        p = VerbosePrinter(verbose=opts.verbose)
        p.line(str(exc), ok=False, stream=sys.stderr)
        return 1
    # Machine-readable output: keep raw version on stdout
    sys.stdout.write(version + "\n")
    return 0


def _version_for_target(target: VersionTarget, version: str) -> str:
    """Return the CI *version* in the format that *target*'s ``ci_format`` names.

    Raises:
        RuntimeError: When a dev version has no Cargo-compatible SemVer spelling,
            because :func:`pep440_dev_to_semver` only converts a trailing ``.devN``.
    """
    if target.ci_format != "semver_pre":
        return version
    converted = pep440_dev_to_semver(version)
    if converted == version and ".dev" in version:
        raise RuntimeError(
            f"Cannot convert {version!r} to a Cargo-compatible SemVer prerelease. "
            "Only versions ending in '.dev<digits>' are supported (e.g. 0.2.0.dev42)."
        )
    return converted


def cmd_ci_version_apply(args: argparse.Namespace) -> int:
    """Apply an explicit version string to all ``ci_format``-configured targets.

    Python targets (``ci_format = "pep440"``) receive the version as-is.
    Cargo / TOML targets (``ci_format = "semver_pre"``) receive the version
    after conversion via :func:`~repo_release_tools.version.pep440.pep440_dev_to_semver`.
    Every target is checked before the first one is written.
    """
    opts = ApplyOptions.from_args(args)
    root = find_repo_root(Path.cwd())

    try:
        config = load_or_autodetect_config(root)
        if config.autodetected:
            p = VerbosePrinter(verbose=opts.verbose)
            p.line(format_autodetected_config_notice(config), ok=False, stream=sys.stderr)
        group = config.resolve_group(opts.group)
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        err = describe_config_load_error(exc, root)
        p = VerbosePrinter(verbose=opts.verbose)
        if err.kind == "no_config_file":
            p.line("No supported rrt config file found.", ok=False, stream=sys.stderr)
            p.action(err.text, stream=sys.stderr)
        elif err.kind == "missing_tool_rrt":
            p.line("No [tool.rrt] configuration found.", ok=False, stream=sys.stderr)
            p.action(err.text, stream=sys.stderr)
        else:
            p.line(err.text, ok=False, stream=sys.stderr)
        return 1

    ci_targets = [t for t in group.version_targets if t.ci_format in VALID_CI_FORMATS]
    if not ci_targets:
        p = VerbosePrinter(verbose=opts.verbose)
        p.line(
            "No version targets with ci_format configured. "
            'Add ci_format = "pep440" or ci_format = "semver_pre" to the selected version group.',
            ok=False,
            stream=sys.stderr,
        )
        return 1

    version: str = opts.version

    progress = ProgressLine(file=sys.stdout)
    p = DryRunPrinter(opts.dry_run, verbose=opts.verbose)
    p.line(rule("Applying CI versions", width=terminal_width()))
    total = len(ci_targets)
    try:
        writes: list[tuple[VersionTarget, str]] = []
        for target in ci_targets:
            version_str = _version_for_target(target, version)
            render_version_updates([target], version_str)
            writes.append((target, version_str))
    except (FileNotFoundError, RuntimeError) as exc:
        progress.clear()
        p = VerbosePrinter(verbose=opts.verbose)
        p.line(str(exc), ok=False, stream=sys.stderr)
        return 1

    for i, (target, version_str) in enumerate(writes, 1):
        if total > 1 and i > 1:
            progress.clear()
        event = replace_version_in_file(target, version_str, dry_run=opts.dry_run)
        render_version_write_events([event])
        if total > 1:
            progress.update_bar(i / total)

    progress.clear()
    p.blank_line()
    if opts.dry_run:
        p.line(
            subtle(
                f"{GLYPHS.bullet.skip} [dry-run] complete {GLYPHS.typography.mdash} no files were modified",
            ),
        )
    else:
        p.ok("Done.")
    return 0


def cmd_ci_version_sync(args: argparse.Namespace) -> int:
    """Compute the published version from GitHub Actions env and apply it.

    Equivalent to running ``compute`` followed by ``apply`` with the result.
    """
    opts = ComputeOptions.from_args(args)

    root = find_repo_root(Path.cwd())
    base = _resolve_base(opts, root)
    if base is None:
        return 1

    try:
        version = _compute(opts, base, root)
    except ValueError as exc:
        p = VerbosePrinter(verbose=opts.verbose)
        p.line(str(exc), ok=False, stream=sys.stderr)
        return 1
    p = VerbosePrinter(verbose=opts.verbose)
    p.action(f"Applying published version: {version}")

    apply_args = argparse.Namespace(
        version=version,
        dry_run=opts.dry_run,
        group=opts.group,
    )
    return cmd_ci_version_apply(apply_args)


CI_VERSION_EXAMPLES = (
    "  $ rrt ci-version compute\n  $ rrt ci-version apply 1.2.3.dev4\n  $ rrt ci-version sync"
)

CI_VERSION_COMPUTE_EXAMPLES = (
    "  $ rrt ci-version compute\n"
    "  $ rrt ci-version compute --base 1.2.3 --ref refs/heads/main --run-id 42 --run-attempt 3"
)

CI_VERSION_APPLY_EXAMPLES = (
    "  $ rrt ci-version apply 1.2.3.dev4201\n"
    "  $ rrt ci-version apply 1.2.3.dev4201 --group backend --dry-run"
)

CI_VERSION_SYNC_EXAMPLES = (
    "  $ rrt ci-version sync --dry-run\n"
    "  $ rrt ci-version sync --group backend --ref refs/heads/main --run-id 42 --run-attempt 1"
)


# ---------------------------------------------------------------------------
# CLI registration
# ---------------------------------------------------------------------------


def _add_compute_args(parser: argparse.ArgumentParser) -> None:
    """Add version-computation flags shared by ``compute`` and ``sync``."""
    parser.add_argument(
        "--group",
        default=None,
        metavar="GROUP",
        help="Version group to read/apply when multiple release groups are configured.",
    )
    parser.add_argument(
        "--base",
        default=None,
        metavar="VERSION",
        help="Base version to compute from (default: read from first configured version target).",
    )
    parser.add_argument(
        "--ref",
        default=None,
        metavar="REF",
        dest="ref",
        help="Git ref override (default: $GITHUB_REF).",
    )
    parser.add_argument(
        "--ref-name",
        default=None,
        metavar="NAME",
        dest="ref_name",
        help="Git ref-name override (default: $GITHUB_REF_NAME).",
    )
    parser.add_argument(
        "--run-id",
        default=None,
        metavar="ID",
        dest="run_id",
        help="GitHub Actions run ID override (default: $GITHUB_RUN_ID).",
    )
    parser.add_argument(
        "--run-attempt",
        default=None,
        metavar="N",
        dest="run_attempt",
        help="GitHub Actions run-attempt override (default: $GITHUB_RUN_ATTEMPT).",
    )
    parser.add_argument(
        "--dev-number",
        default="run",
        choices=("run", "commit-time"),
        dest="dev_number",
        help="What numbers a dev version: the CI run (default) or the time of the commit.",
    )


@register_command(
    name="ci-version", category=CommandCategory.WRITE, group=CommandGroup.VERSION_RELEASE
)
def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register the ``ci-version`` command and its subcommands."""
    parser = subparsers.add_parser(
        "ci-version",
        help="Compute and apply CI pre-release versions (PEP 440 / SemVer).",
        description="Compute and apply CI pre-release versions (PEP 440 / SemVer).",
        epilog=CI_VERSION_EXAMPLES,
    )
    sub = parser.add_subparsers(
        dest="ci_version_cmd",
        metavar="<ci_version_cmd>",
        parser_class=type(parser),
        required=True,
    )

    # compute ----------------------------------------------------------------
    compute_parser = sub.add_parser(
        "compute",
        help="Print the published version for the current GitHub Actions run.",
        description="Print the CI/published version for the current GitHub Actions context, using --base and --group overrides when provided.",
        epilog=CI_VERSION_COMPUTE_EXAMPLES,
    )
    _add_compute_args(compute_parser)
    compute_parser.set_defaults(handler=cmd_ci_version_compute)

    # apply ------------------------------------------------------------------
    apply_parser = sub.add_parser(
        "apply",
        help="Apply a concrete version string to all ci_format-configured targets.",
        description="Apply one explicit CI version string to every configured ci_format target in the selected version group.",
        epilog=CI_VERSION_APPLY_EXAMPLES,
    )
    apply_parser.add_argument(
        "version",
        help="Version string to apply (e.g. 0.2.0.dev12345601).",
    )
    add_dry_run_flag(apply_parser, verb="writing changes")
    apply_parser.add_argument(
        "--group",
        default=None,
        metavar="GROUP",
        help="Version group to update when multiple release groups are configured.",
    )
    apply_parser.set_defaults(handler=cmd_ci_version_apply)

    # sync -------------------------------------------------------------------
    sync_parser = sub.add_parser(
        "sync",
        help="Compute the published version from GitHub Actions env and apply it.",
        description="Compute the current GitHub Actions CI version and apply it to every configured ci_format target.",
        epilog=CI_VERSION_SYNC_EXAMPLES,
    )
    _add_compute_args(sync_parser)
    add_dry_run_flag(sync_parser, verb="writing changes")
    sync_parser.set_defaults(handler=cmd_ci_version_sync)

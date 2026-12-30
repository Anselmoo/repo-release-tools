"""`rrt sync` — discover newer upstream releases for the tracked package.

## Overview

Reads the current project version from the configured version group.
Fetches all released versions from the configured upstream registry
(PyPI, npm, NuGet, crates.io, or Packagist). It prints versions that are
strictly newer than the current one. Output is one version per line by
default, or a JSON array with `--json`.

With `--bump`, the command shifts to mirror-orchestration mode. For each
newer version, in ascending order, it applies version targets and
optionally commits and tags the result.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path

from repo_release_tools.commands._cli_shared import add_dry_run_flag
from repo_release_tools.commands._common import describe_config_load_error
from repo_release_tools.commands._registry import CommandCategory, CommandGroup, register_command
from repo_release_tools.commands.bump import apply_version, spell_for_group
from repo_release_tools.commands.tag import cmd_tag_create
from repo_release_tools.config import load_or_autodetect_config
from repo_release_tools.config.model import RrtConfig, VersionGroup
from repo_release_tools.sync.providers import fetch_versions
from repo_release_tools.ui import DryRunPrinter, VerbosePrinter
from repo_release_tools.version.render import render_tag_version
from repo_release_tools.version.semver import Version, newer_versions
from repo_release_tools.version.targets import read_group_current_version
from repo_release_tools.workflow import git

# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _render_commit_message(template: str, version: str) -> str:
    """Render the mirror commit message template; raise ValueError on a bad template.

    Only ``{version}`` is a supported placeholder.  Unknown keys, positional
    placeholders, or unbalanced braces all raise ``ValueError`` with an
    actionable message so the CLI's top-level handler can display it cleanly.
    """
    try:
        return template.format(version=version)
    except (KeyError, IndexError, ValueError) as exc:
        raise ValueError(
            f"Invalid upstream commit_message template {template!r}: "
            f"only the {{version}} placeholder is supported ({exc})."
        ) from exc


def _stage_and_commit(
    root: Path,
    changed: list[Path],
    message: str,
    *,
    dry_run: bool,
) -> None:
    """Stage *changed* files relative to *root* and create a git commit.

    Reuses the same ``workflow.git.run`` path as ``cmd_bump`` (the
    ``if not args.no_commit:`` block in bump.py around line 520-526).
    """
    rel_files = [str(p.relative_to(root)) for p in dict.fromkeys(changed)]
    git.run(
        ["git", "add", *rel_files],
        root,
        dry_run=dry_run,
        label="git add",
    )
    git.run(
        ["git", "commit", "-m", message],
        root,
        dry_run=dry_run,
        label="git commit",
    )


def _render_sync_bump_plan(
    printer: DryRunPrinter,
    group: VersionGroup,
    current: Version,
    fresh: list[Version],
    cfg: RrtConfig,
    tmpl: str,
    *,
    do_commit: bool,
    do_tag: bool,
) -> None:
    """Print the ``--bump --dry-run`` plan: header, current version, per-version preview.

    Writes nothing to disk and runs no git commands -- ``apply_version(...,
    dry_run=True)`` only computes which paths *would* change so the plan can
    list file names.
    """
    printer.header(
        f"Mirror upstream {group.upstream_package} ({group.upstream_provider})",
        Current=str(current),
    )
    printer.section("Plan")

    if not fresh:
        printer.would("No newer versions — nothing to do.")
    else:
        for v in fresh:
            # Compute changed paths without writing (dry_run=True)
            version = spell_for_group(group, v)
            changed = apply_version(group, version, cfg, dry_run=True)
            file_names = ", ".join(p.name for p in dict.fromkeys(changed))
            printer.would(f"Would bump → {version} (files: {file_names})")
            if do_commit:
                msg = _render_commit_message(tmpl, version)
                printer.would(f'Would commit: "{msg}"')
            if do_tag:
                spelled = render_tag_version(version, group.effective_tag_spelling)
                printer.would(f"Would tag: v{spelled}")

    printer.footer("Done.")


def _apply_sync_bump_live(
    fresh: list[Version],
    group: VersionGroup,
    cfg: RrtConfig,
    root: Path,
    tmpl: str,
    opts: Options,
    *,
    do_commit: bool,
    do_tag: bool,
) -> int:
    """Apply each newer version in ascending order; optionally commit and tag.

    Returns 0 on success, or the first non-zero exit code from
    :func:`cmd_tag_create` if tagging fails (ordering is contract: commit
    lands before tag so the tag references the right SHA).
    """
    for v in fresh:
        # 1. Apply version targets + pin targets.
        version = spell_for_group(group, v)
        changed = apply_version(group, version, cfg, dry_run=False)

        # 2. Optional commit.
        if do_commit:
            msg = _render_commit_message(tmpl, version)
            _stage_and_commit(root, changed, msg, dry_run=False)

        # 3. Optional tag (after commit so it lands on the right SHA).
        if do_tag:
            tag_ns = argparse.Namespace(
                dry_run=False,
                push=False,
                prefix="v",
                message=None,
                force=False,
                group=opts.group,
                verbose=opts.verbose,
            )
            rc = cmd_tag_create(tag_ns)
            if rc != 0:
                return rc

    return 0


# ---------------------------------------------------------------------------
# Command handler
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Options:
    """Typed view of ``argparse.Namespace`` for ``rrt sync``.

    Built once via :meth:`from_args` at the top of :func:`cmd_sync` so every
    flag has a single, typed read site instead of scattered
    ``getattr(args, ..., default)`` calls throughout the function body.
    """

    dry_run: bool
    verbose: int
    group: str | None
    json: bool
    bump: bool
    commit: bool
    tag: bool
    commit_message: str | None

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> Options:
        """Build an :class:`Options` from a parsed ``argparse.Namespace``.

        ``dry_run``, ``group``, and ``json`` are given real defaults by both
        sync_cmd.py's own register() and workflow/hooks.py's "sync" dispatch
        case's subparser, so a Namespace produced by either always carries
        them. ``bump``, ``commit``, ``tag``, and ``commit_message`` are only
        registered by sync_cmd.py's own register() -- hooks.py's "sync"
        subparser (workflow/hooks.py:1160-1178) only exposes --group, --json,
        and --dry-run for the read-only listing use case -- so a Namespace
        built by hooks.py's dispatch lacks all four and needs the getattr
        fallback. ``verbose`` is set globally by cli.py's parser (and
        explicitly by hooks.py before calling cmd_sync), but several tests in
        tests/commands/test_sync_cmd.py construct sparse
        ``argparse.Namespace`` objects that omit it, so the fallback here
        absorbs that gap too.
        """
        return cls(
            dry_run=getattr(args, "dry_run", False),
            verbose=getattr(args, "verbose", 0),
            group=getattr(args, "group", None),
            json=getattr(args, "json", False),
            bump=getattr(args, "bump", False),
            commit=getattr(args, "commit", False),
            tag=getattr(args, "tag", False),
            commit_message=getattr(args, "commit_message", None),
        )


def cmd_sync(args: argparse.Namespace) -> int:
    """Print upstream versions newer than the current project version.

    With ``--bump``: apply each newer version to the configured targets in
    ascending order, then optionally commit and tag.
    """
    opts = Options.from_args(args)
    dry_run: bool = opts.dry_run
    p = DryRunPrinter(dry_run, verbose=opts.verbose)
    root = Path.cwd()
    try:
        cfg = load_or_autodetect_config(root)
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        err = describe_config_load_error(exc, root)
        p = VerbosePrinter(verbose=opts.verbose)
        p.line(err.text, ok=False, stream=sys.stderr)
        return 1
    try:
        group = cfg.resolve_group(opts.group)
    except ValueError as exc:
        p = VerbosePrinter(verbose=opts.verbose)
        p.line(str(exc), ok=False, stream=sys.stderr)
        return 1

    if not group.upstream_package:
        p.line("No [tool.rrt.upstream] package configured.", ok=False)
        return 1

    current: Version = read_group_current_version(group)
    raw: list[str] = fetch_versions(group.upstream_package, group.upstream_provider)

    parsed: list[Version] = []
    for v in raw:
        try:
            parsed.append(Version.parse(v))
        except ValueError:
            continue  # skip versions that are neither SemVer nor PEP 440

    fresh = newer_versions(current, parsed)

    do_bump: bool = opts.bump
    do_commit: bool = opts.commit
    do_tag: bool = opts.tag
    commit_message_tmpl: str | None = opts.commit_message

    # ── List-only mode (no --bump) ──────────────────────────────────────────
    if not do_bump:
        if opts.json:
            sys.stdout.write(json.dumps([str(v) for v in fresh]) + "\n")
        else:
            for v in fresh:
                sys.stdout.write(str(v) + "\n")
        return 0

    # ── Mirror-orchestration mode (--bump) ──────────────────────────────────
    root = cfg.root
    tmpl = commit_message_tmpl or group.upstream_commit_message

    if dry_run:
        # ── Dry-run: print plan, write/commit/tag nothing ──────────────────
        _render_sync_bump_plan(
            p, group, current, fresh, cfg, tmpl, do_commit=do_commit, do_tag=do_tag
        )
        return 0

    # ── Live mode: apply each version in ascending order ───────────────────
    if not fresh:
        return 0  # no-op — exit 0 as specified

    return _apply_sync_bump_live(
        fresh, group, cfg, root, tmpl, opts, do_commit=do_commit, do_tag=do_tag
    )


# ---------------------------------------------------------------------------
# CLI registration
# ---------------------------------------------------------------------------

_SYNC_EXAMPLES = (
    "  $ rrt sync\n"
    "  $ rrt sync --json\n"
    "  $ rrt sync --group backend\n"
    "  $ rrt sync --bump\n"
    "  $ rrt sync --bump --commit --tag\n"
    "  $ rrt sync --bump --commit --commit-message 'chore: mirror {version}' --dry-run"
)


@register_command(name="sync", category=CommandCategory.WRITE, group=CommandGroup.VERSION_RELEASE)
def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register the ``rrt sync`` command."""
    parser = subparsers.add_parser(
        "sync",
        help="List upstream releases newer than the current version.",
        description=(
            "Fetch all released versions of the configured upstream package and print "
            "those that are strictly newer than the current project version.  "
            "With --bump, apply each newer version in ascending order, "
            "optionally committing and tagging each one."
        ),
        epilog=_SYNC_EXAMPLES,
    )
    parser.add_argument(
        "--group",
        default=None,
        metavar="GROUP",
        help="Version group name (default: first/default group).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit a JSON array of newer version strings instead of one-per-line output.",
    )
    add_dry_run_flag(parser, verb="side effects")

    # ── Mirror-orchestration flags ──────────────────────────────────────────
    mirror_grp = parser.add_argument_group("Mirror orchestration")
    mirror_grp.add_argument(
        "--bump",
        action="store_true",
        help=(
            "Apply each newer version to version_targets + pin_targets in ascending order.  "
            "Without this flag the command lists newer versions only."
        ),
    )
    mirror_grp.add_argument(
        "--commit",
        action="store_true",
        help="After each version's apply, stage changed files and create a git commit.",
    )
    mirror_grp.add_argument(
        "--tag",
        action="store_true",
        help="After each version's apply (and optional commit), create an annotated git tag.",
    )
    mirror_grp.add_argument(
        "--commit-message",
        default=None,
        metavar="TMPL",
        help=(
            "Override the commit message template.  "
            "Use {version} as a placeholder (e.g. 'chore: mirror {version}').  "
            "Defaults to group.upstream_commit_message ('Mirror: {version}')."
        ),
    )
    parser.set_defaults(handler=cmd_sync)


# ---------------------------------------------------------------------------
# Source-owned topic docs
# ---------------------------------------------------------------------------

_SYNC_REFERENCE_DOC = """
## Configuration

`rrt sync` reads upstream version information using the `[tool.rrt.upstream]`
block in your project config:

```toml
[tool.rrt.upstream]
package = "my-package"
provider = "pypi"
commit_message = "Mirror: {version}"
```

`package` is the registry name of the upstream package. `provider` selects the
registry to query.  `commit_message` is a Python format string; `{version}` is
replaced with the new version string and used as the git commit message when
``--commit`` is given.

## Supported providers

| Provider | `provider` value | Notes |
|---|---|---|
| PyPI | `pypi` | Python package index; queries `/pypi/<package>/json` |
| npm | `npm` | Node package registry; queries `/package/<package>` |
| NuGet | `nuget` | .NET package registry; queries the NuGet API |
| crates.io | `crates` | Rust crate registry; requires a `User-Agent` header — handled internally |
| Packagist | `packagist` | PHP package registry; `package` must be in `vendor/name` form |

## Examples

```bash
# List newer versions one per line (default)
rrt sync

# Emit a JSON array of newer version strings
rrt sync --json

# Target a specific version group
rrt sync --group backend
```

## Mirror-orchestration mode

```bash
# Apply every newer version to version targets (no git side-effects)
rrt sync --bump

# Apply + commit each version with the default message "Mirror: <version>"
rrt sync --bump --commit

# Apply + commit + annotated tag per version
rrt sync --bump --commit --tag

# Preview the plan without touching anything
rrt sync --bump --commit --tag --dry-run

# Custom commit message template
rrt sync --bump --commit --commit-message "chore: mirror {version}"
```

## CI mirror loop

Use `rrt sync` output to drive a CI bump loop that tracks upstream releases:

```bash
for v in $(rrt sync); do
    rrt bump "$v" --no-changelog --force
done
```

Or let `rrt sync --bump --commit --tag` handle the full loop in a single call.

## Hook

`rrt-sync` is published as a manual-stage pre-commit hook. Add it to your
`.pre-commit-config.yaml` to run it on demand before a release:

```yaml
repos:
  - repo: https://github.com/Anselmoo/repo-release-tools
    rev: v1.10.0
    hooks:
      - id: rrt-sync
```

```bash
pre-commit run rrt-sync --hook-stage manual
```

## Caveats

`rrt sync` skips upstream versions it cannot parse as semver or PEP 440.
These are silently ignored rather than reported. "Newer" and "ascending"
follow SemVer 2.0 precedence, so `1.0.0-rc.10` comes after `1.0.0-rc.2`.
A PEP 440 spelling orders like its SemVer twin, so `1.0.0rc1` equals `1.0.0-rc.1`.
A post release such as `1.0.0.post1` sorts after `1.0.0`.
`--bump` applies newer versions strictly in ascending order. It stops at
the first failed tag creation. The command requires `[tool.rrt.upstream].package` to be
configured. Without it, `rrt sync` exits with an error.

## Related docs

- [rrt bump](/repo-release-tools/commands/version-release/)
- [pre-commit / lefthook hooks](/repo-release-tools/commands/hooks/)
"""

# The module docstring is the canonical doc; the reference block above
# extends it rather than replacing it, so editing __doc__ changes the page.
_SYNC_DOC = (__doc__ or "") + _SYNC_REFERENCE_DOC

SOURCE_OWNED_TOPIC_DOCS: tuple[tuple[str, str], ...] = (("sync", _SYNC_DOC),)

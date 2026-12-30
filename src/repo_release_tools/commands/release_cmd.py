"""Validate release-oriented rrt configuration targets for the current repository.

## Overview

`rrt release check` is the feature-specific health gate for release automation.
It focuses on the config targets that drive version bumps and changelog updates,
without mixing in broader repository automation checks.

## What it checks

For each resolved version group, the command checks:

- version target files exist
- version target values can be read
- all version targets of the group hold the same version
- every version field of an MCP Registry `server.json` has its expected spelling
- the server name label in the Dockerfile matches the `name` in `server.json`
- pin target patterns compile as regular expressions
- pin targets match, both as a whole and in each file
- every pinned version, suffix included, matches the group's canonical version
- the group changelog file exists

It also checks any global pin targets, deduplicating repeated path/pattern
pairs so the same target is not reported twice.

## Agreement of the shipped files

The primary version target holds the canonical version. Every other target of the
group must name the same version. Different spellings of one version agree, such as
`1.2.0rc1` and `1.2.0-rc.1`. Version groups are never compared with each other.

A target with `ci_format` may also hold a CI build, such as `1.2.0.dev42`. If the
primary target holds one, the targets without `ci_format` set the canonical version.
The check therefore still passes after `rrt ci-version apply`.

In `server.json`, each field needs the exact spelling that `rrt bump` writes. An image
tag that a release cannot move, such as `latest`, is an error. The Dockerfile label
`io.modelcontextprotocol.server.name` is read from the same directory as `server.json`.

## Output and severity

The command prints one grouped report per version group and an overall status at
the end.

- missing targets and missing changelog files are errors
- version targets that disagree, and wrong `server.json` fields, are errors
- a Dockerfile label with another server name is an error
- a missing label is a warning, if `server.json` lists an image package
- unreadable version content is reported as a warning
- a pin target that matches nothing in any of its files is one warning, such as
  `docs/*.md: pin target matched 0 pins across 11 files`
- a single file of a glob without a match is a warning that names the file
- pins that hold a stale or corrupted version (drift from the group's
  canonical version) are reported as a warning
- valid matches and readable targets are reported as OK

While the canonical version is a pre-release, pins with the default policy
`final-only` may stay at an older final release. A pin at another pre-release, or
at a newer final, is still drift.

## Config discovery behavior

If no config file can be found in the current directory or any ancestor, the
command prints repository guidance and exits with an error. The supported
config roots are `pyproject.toml`, `package.json`, `Cargo.toml`, `.rrt.toml`,
and `.config/rrt.toml`.

If a config is auto-detected, the command emits a notice on stderr before the
main report so you can tell that rrt did not use an explicitly selected file.

## Examples

```bash
rrt release check
```

The command can be run from a nested subdirectory inside the repository; rrt
walks upward until it finds the repo root and then checks the resolved config
from there.

Version targets may also point at Go, Rust, or .NET-style version files when
you need to keep multiple language surfaces aligned.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from repo_release_tools.commands._common import describe_config_load_error
from repo_release_tools.commands._registry import CommandCategory, CommandGroup, register_command
from repo_release_tools.commands.release_notes import register_subcommand as _register_notes
from repo_release_tools.commands.release_plan import register_subcommand as _register_plan
from repo_release_tools.commands.release_preflight import (
    register_subcommand as _register_preflight,
)
from repo_release_tools.commands.release_repair import register_subcommand as _register_repair
from repo_release_tools.commands.release_verify import register_subcommand as _register_verify
from repo_release_tools.commands.release_verify_dist import (
    register_subcommand as _register_verify_dist,
)
from repo_release_tools.config import (
    PinTarget,
    RrtConfig,
    VersionGroup,
    VersionTarget,
    _describe_version_target,
    find_repo_root,
    format_autodetected_config_notice,
    iter_config_files,
    load_or_autodetect_config,
)
from repo_release_tools.config.model import DEFAULT_PIN_POLICY
from repo_release_tools.ui import VerbosePrinter
from repo_release_tools.version.distribution import (
    canonical_reading,
    check_distribution,
    read_targets,
)
from repo_release_tools.version.targets import (
    expected_pin,
    find_pins,
    find_stale_pin,
    read_version_string,
    split_dead_pins,
)

RELEASE_CHECK_EPILOG = "  $ rrt release check"

_RELEASE_CHECK_EXTENDED_DOC = (
    (__doc__ or "")
    + """
## `rrt doctor` vs `rrt release check`

| Check | `rrt doctor` | `rrt release check` |
|---|---|---|
| Hook manager integration | Yes | No |
| CI workflow surfaces | Yes | No |
| Version target reachability | No | Yes |
| Agreement of version targets, `server.json` and Dockerfile label | Yes | Yes |
| Pin target regex matches | No | Yes |
| Changelog file existence | No | Yes |

**Rule of thumb:** run `rrt doctor` to confirm automation wiring is in
place; run `rrt release check` before cutting a release to confirm that
the files `rrt bump` will touch are reachable.

## Common failures

```
Error: version target 'src/myapp/__init__.py' not found
```
→ The file was moved or renamed. Update `path` in `pyproject.toml`.

```
Warning: docs/*.md: pin target matched 0 pins across 11 files
```
→ The pattern compiles but matches nothing in any file. Fix the regex, or remove
the entry when the pin is gone. `rrt bump` stops on it unless
`pin_target_missing = "warn"` is set.

```
Warning: docs/README.md drift: pin has '0.15.17', expected '0.15.18'
```
→ The pin pattern matched, but the pinned version is stale — the file
was not updated on the last release. Run `rrt bump` to refresh pin targets,
or check for a release step that skipped this file.

```
Error: docs/package.json holds '1.1.0', expected '1.2.0' as in pyproject.toml
```
→ The file missed a release, or it does not belong to this version group. Correct
the version by hand, or remove the target.

```
Error: changelog file 'CHANGELOG.md' not found
```
→ First-release setup: the changelog file doesn't exist yet. Create it
with `[Unreleased]` as a placeholder section.

## Hook usage

```bash
rrt release check

# Or via pre-commit (manual stage):
pre-commit run rrt-release-check --hook-stage manual
```

## Caveats

The check only covers targets reachable from `[tool.rrt]`. A version string
maintained outside any configured target or pin is invisible to it.

Pin target drift and missing matches are always reported as warnings, not
errors, regardless of the `pin_target_missing` setting that governs
`rrt bump`. A clean `rrt release check` run can still hide a stale or
missing pin.

## Related docs

- [rrt doctor](/repo-release-tools/commands/doctor/)
- [rrt eol (CLI)](/repo-release-tools/commands/rrt-cli/)
- [pre-commit / lefthook](/repo-release-tools/commands/hooks/)
- [GitHub Action](/repo-release-tools/action/)
"""
)

SOURCE_OWNED_TOPIC_DOCS: tuple[tuple[str, str], ...] = (("release", _RELEASE_CHECK_EXTENDED_DOC),)


def _check_version_target(target: VersionTarget, root: Path) -> tuple[str, bool, str]:
    """Return the status message, whether it is okay, and its severity."""
    relative = str(target.path.relative_to(root))
    kind_hint = _describe_version_target(target, root=root).split("(", 1)
    suffix = f" ({kind_hint[1]}" if len(kind_hint) > 1 else ""

    if not target.path.exists():
        return f"{relative}{suffix} not found", False, "error"

    try:
        version = read_version_string(target)
        return f"{relative}{suffix} {version}", True, "ok"
    except (RuntimeError, ValueError):
        return f"{relative}{suffix} version unreadable", True, "warning"


def _check_pin_target(
    pin: PinTarget,
    root: Path,
    expected_version: str | None,
) -> tuple[str, bool, str]:
    """Return the status message, whether it is okay, and its severity.

    *expected_version* is the group's canonical current version (``None``
    when it could not be read). *pin* carries its effective policy (see
    :meth:`~repo_release_tools.config.RrtConfig.resolve_pin`). The first pinned
    version that is stale under both (see
    :func:`~repo_release_tools.version.targets.find_stale_pin`) is reported as a
    non-blocking "drift" warning.
    """
    relative = str(pin.path.relative_to(root))

    if not pin.path.exists():
        return f"{relative} not found", False, "error"

    try:
        re.compile(pin.pattern)
    except re.error as exc:
        return f"{relative} bad pattern: {exc}", False, "error"

    text = pin.path.read_text(encoding="utf-8")
    if not find_pins(text, pin.pattern):
        return f"{relative} no match", True, "warning"

    if expected_version is not None:
        policy = pin.policy or DEFAULT_PIN_POLICY
        stale = find_stale_pin(text, pin.pattern, expected_version, policy)
        if stale is not None:
            expected = expected_pin(expected_version, policy)
            return (
                f"{relative} drift: pin has {stale!r}, expected {expected!r}",
                True,
                "warning",
            )

    return f"{relative} match", True, "ok"


def _resolve_expected_version(group: VersionGroup) -> tuple[str | None, str | None]:
    """Return ``(expected_version, warning)`` for a group's pin-drift check.

    *expected_version* is the group's canonical current version (see
    :func:`~repo_release_tools.version.distribution.canonical_reading`), or ``None``
    when the primary target could not be read. *warning* is set only when
    ``group.primary_target()`` itself raised ``ValueError`` (a
    ``version_source`` misconfiguration) -- a real config bug that would
    otherwise be silently swallowed, unlike an unreadable/missing version
    file, which is already surfaced separately via the per-target checks in
    :func:`_check_release_group`.
    """
    try:
        primary = group.primary_target()
    except ValueError as exc:
        return None, f"pin drift check skipped: {exc}"

    readings = read_targets(group)
    readable = any(reading.target == primary for reading in readings)
    canonical = canonical_reading(group, readings) if readable else None
    return (canonical.version if canonical else None), None


def _check_pins(group: VersionGroup, config: RrtConfig, root: Path) -> list[tuple[str, bool, str]]:
    """Return ``(message, ok, severity)`` for every pin that applies to *group*.

    A configured target without a match in any of its files gives one warning of its
    own; every other pin goes through :func:`_check_pin_target`, once per path and
    pattern.
    """
    all_pins = group.pin_targets + config.global_pin_targets
    if not all_pins:
        return []
    expected_version, warning = _resolve_expected_version(group)
    results = [(warning, True, "warning")] if warning is not None else []

    live, dead = split_dead_pins(all_pins)
    unique: dict[tuple[Path, str], PinTarget] = {}
    for pin in live:
        unique.setdefault((pin.path, pin.pattern), pin)
    for pin in unique.values():
        results.append(_check_pin_target(config.resolve_pin(pin), root, expected_version))
    results += [(target.message, True, "warning") for target in dead]
    return results


@dataclass(frozen=True)
class ReleaseCheckOptions:
    """Typed view of ``argparse.Namespace`` for ``rrt release check``.

    Built once via :meth:`from_args` at the top of :func:`cmd_release_check`
    so the single flag it reads has a typed read site instead of a bare
    ``getattr(args, ..., default)`` call.
    """

    verbose: int

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> ReleaseCheckOptions:
        """Build a :class:`ReleaseCheckOptions` from a parsed ``argparse.Namespace``.

        ``verbose`` is set globally by cli.py's parser, so a Namespace produced
        by argparse always carries it. The getattr fallback exists only because
        several tests in tests/commands/test_release_cmd.py call
        cmd_release_check with a bare ``argparse.Namespace()`` that never sets
        ``verbose``.
        """
        return cls(verbose=getattr(args, "verbose", 0) or 0)


def check_release_group(
    group: VersionGroup, config: RrtConfig, root: Path
) -> list[tuple[str, bool, str]]:
    """Return ``(message, ok, severity)`` for every release check of one version group.

    ``rrt release check`` and MCP ``rrt_release_check`` both report this list: version
    targets, their agreement, pins and the changelog file, in this order.
    """
    results = [_check_version_target(target, root) for target in group.version_targets]
    results += check_distribution(group, root)
    results += _check_pins(group, config, root)
    changelog = group.changelog_file
    if changelog.exists():
        results.append((f"{changelog.relative_to(root)} exists", True, "ok"))
    else:
        results.append((f"{changelog.relative_to(root)} not found", False, "error"))
    return results


def _check_release_group(
    group: VersionGroup,
    config: RrtConfig,
    root: Path,
    p: VerbosePrinter,
) -> bool:
    """Render the report of one version group and return whether every check passed."""
    results = check_release_group(group, config, root)
    group_ok = all(ok for _, ok, _ in results)

    if group_ok:
        p.ok(f"[{group.name}]")
    else:
        p.line(f"[{group.name}]", ok=False)
    for msg, _ok, severity in results:
        match severity:
            case "ok":
                p.line(f"  {msg}", ok=True)
            case "obsolete":
                p.obsolete(f"  {msg}")
            case "warning":
                p.warn(f"  {msg}")
            case _:
                p.line(f"  {msg}", ok=False)
    p.blank_line()

    return group_ok


def cmd_release_check(args: argparse.Namespace) -> int:
    """Check release-oriented version, pin, and changelog targets."""
    opts = ReleaseCheckOptions.from_args(args)
    verbose = opts.verbose
    root = find_repo_root(Path.cwd())

    try:
        config = load_or_autodetect_config(root)
    except FileNotFoundError as exc:
        err = describe_config_load_error(exc, root, no_config_file_checked=iter_config_files(root))
        VerbosePrinter(verbose=verbose).line(err.text, ok=False, stream=sys.stderr)
        return 1
    except (ValueError, RuntimeError) as exc:
        err = describe_config_load_error(exc, root)
        p = VerbosePrinter(verbose=verbose)
        if err.kind == "missing_tool_rrt":
            p.warn("No [tool.rrt] configuration found.", stream=sys.stderr)
            p.action(err.text, stream=sys.stderr)
        else:
            p.line(err.text, ok=False, stream=sys.stderr)
        return 1

    p = VerbosePrinter(verbose=verbose)
    if config.autodetected:
        p.warn(format_autodetected_config_notice(config), stream=sys.stderr)

    source = "(auto-detected)" if config.autodetected else str(config.config_file.relative_to(root))
    group_count = len(config.version_groups)
    plural = "group" if group_count == 1 else "groups"
    p.ok("rrt release check")
    p.action(f"Config file: {source}")
    p.action(f"Version groups: {group_count} {plural}")
    p.blank_line()

    all_ok = True
    p.section("Release checks")

    for group in config.version_groups:
        if not _check_release_group(group, config, root, p):
            all_ok = False

    if all_ok:
        p.ok("All release checks passed.")
        return 0

    p.line("One or more release checks failed.", ok=False)
    return 1


@register_command(name="release", category=CommandCategory.READ, group=CommandGroup.VERSION_RELEASE)
def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register release-oriented commands."""
    parser = subparsers.add_parser(
        "release",
        help="Release-oriented checks and workflows.",
        description=(
            "Release-specific workflows and checks.\n\n"
            "Use `rrt release check` to validate version targets, pin targets, and "
            "changelog files without mixing in broader repository automation checks."
        ),
    )
    release_subparsers = parser.add_subparsers(
        dest="release_command",
        metavar="<release_command>",
        required=True,
    )

    check_parser = release_subparsers.add_parser(
        "check",
        help="Validate version targets, pin targets, and changelog files.",
        description=(
            "Validate the release-oriented parts of the resolved rrt configuration for the "
            "current repository, starting from the nearest repo root above the current "
            "working directory."
        ),
        epilog=RELEASE_CHECK_EPILOG,
    )
    check_parser.set_defaults(handler=cmd_release_check)

    _register_notes(release_subparsers)
    _register_repair(release_subparsers)
    _register_verify(release_subparsers)
    _register_preflight(release_subparsers)
    _register_plan(release_subparsers)
    _register_verify_dist(release_subparsers)

"""Lock and check agent-surface drift for repo-release-tools.

## Overview

`rrt drift` provides a mechanism for tracking the integrity of "agent-facing"
surfaces—files that define the behavior, skills, and instructions for LLM-based
agents within the repository. It creates a cryptographic lockfile that records
the state of these surfaces, allowing developers and CI to detect when
sensitive agent configurations have drifted from their approved state.

This is critical for ensuring that automated hooks, agent prompts, and shared
skill documentation remain consistent and haven't been modified without a
corresponding lockfile update.

## Responsibilities

- scan for agent-facing surface files across multiple tool directories
- compute stable cryptographic hashes for each tracked file
- generate and maintain a `drift.lock.toml` file in the `.rrt/` directory
- validate current repository state against the lock to detect drift
- provide actionable guidance for resolving detected inconsistencies

## Tracked Surfaces

The command tracks a variety of sensitive agentic surfaces, including:

- **Claude**: `.claude/settings.json`, `.claude/hooks/*.py`
- **Copilot**: `.github/copilot-instructions.md`, `.github/instructions/*.md`
- **Skills**: `.github/skills/*/SKILL.md`
- **Agent Definitions**: `.github/agents/*.agent.md`

## Behavior

- **generate**: Scans the repository for all recognized agent surfaces,
  computes their hashes, and writes the `drift.lock.toml` file. Supports
  `--dry-run` to preview the lock content.
- **check**: Compares the current hashes of the tracked surfaces against the
  values stored in the lockfile. Exits with a non-zero status if any drift is
  detected (missing files, extra files, or modified content).
- Filtering: Automatically ignores files matched by the project's `.gitignore`
  rules.

## Examples

- `rrt drift generate`
- `rrt drift generate --dry-run`
- `rrt drift check`
- `rrt drift check --root ./some-other-repo`
- `rrt drift check --json`

## Caveats

- The lockfile itself should be committed to the repository to serve as the
  ground truth for CI checks.
- Changes to agent surfaces must be accompanied by a `rrt drift generate`
  call to update the lock.
- Only files matching the predefined surface patterns are tracked.
- On drift, `check` prints a `Fix:` line naming the repair command and the
  files it rewrites. With `--json`, stdout carries one JSON object instead.
- A surface file that cannot be read or decoded fails `check` and `generate`
  with exit 1. With `check --json` the object carries `ok: false` and `fix: null`.

## Related docs

- [Generated CLI reference](/repo-release-tools/commands/rrt-cli/) — full command surface
- [Repo health commands](/repo-release-tools/commands/repo-health/) — doctor, config, env, drift, and related checks
- [rrt artifacts](/repo-release-tools/commands/artifacts/) — the same lock-and-check pattern for arbitrary files
"""

from __future__ import annotations

import argparse
import shlex
import sys
from pathlib import Path
from typing import Any

from repo_release_tools.commands._check_fix import (
    LOCK_UNREADABLE_ERRORS,
    CheckFix,
    add_json_flag,
    emit_check_error,
    emit_check_failure,
    emit_check_ok,
    json_stdout_guard,
    repo_relative,
    report_unreadable_lock,
)
from repo_release_tools.commands._cli_shared import add_dry_run_flag
from repo_release_tools.commands._registry import CommandCategory, CommandGroup, register_command
from repo_release_tools.state import (
    DRIFT_LOCK_NAME,
    build_lock,
    docs_lock_path,
    hash_content,
    lock_is_current,
    write_lock,
)
from repo_release_tools.ui import DryRunPrinter, VerbosePrinter

DRIFT_LOCK_EXAMPLES = "  $ rrt drift generate --dry-run\n  $ rrt drift check"
DRIFT_LOCK_FILE = DRIFT_LOCK_NAME
DRIFT_SURFACE_PATTERNS = (
    ".claude/settings.json",
    ".claude/hooks/*.py",
    ".github/agents/*.agent.md",
    ".github/copilot-instructions.md",
    ".github/instructions/*.md",
    ".github/skills/*/SKILL.md",
)


class DriftSourceError(Exception):
    """A scanned surface file could not be read or decoded."""


def _surface_hash(path: Path, rel: str) -> str:
    """Return the content hash of one surface file.

    Raises:
        DriftSourceError: When the file cannot be read or is not valid UTF-8.
    """
    try:
        return hash_content(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise DriftSourceError(f"Cannot read drift surface {rel}: {exc}") from exc


def _collect_drift_sources(root: Path) -> list[dict[str, Any]]:
    """Return one source record per agent-facing surface file under ``root``.

    Raises:
        DriftSourceError: When a surface file cannot be read or is not valid UTF-8.
    """
    seen: set[str] = set()
    surface_paths: list[Path] = []

    for pattern in DRIFT_SURFACE_PATTERNS:
        for path in root.glob(pattern):
            if not path.is_file():
                continue
            rel = str(path.relative_to(root))
            if rel in seen:
                continue
            seen.add(rel)
            surface_paths.append(path)

    surface_paths.sort(key=lambda path: str(path.relative_to(root)))
    return [
        {
            "source_file": str(path.relative_to(root)),
            "hash": _surface_hash(path, str(path.relative_to(root))),
            "symbols": [],
            "lang": "text",
        }
        for path in surface_paths
    ]


def _lock_path(root: Path, lock_file: str) -> Path:
    return docs_lock_path(root, lock_file)


def _add_drift_lock_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--root",
        default=".",
        metavar="PATH",
        help="Repository root to scan. Defaults to the current directory.",
    )
    parser.add_argument(
        "--lock-file",
        default=DRIFT_LOCK_FILE,
        metavar="PATH",
        help="Lock file path relative to .rrt/ (default: drift.lock.toml).",
    )


def cmd_generate(args: argparse.Namespace) -> int:
    """Write the drift lockfile for agent-facing surfaces."""
    root = Path(args.root)
    verbose: int = getattr(args, "verbose", 0) or 0
    p = DryRunPrinter(args.dry_run, verbose=verbose)
    try:
        sources = _collect_drift_sources(root)
    except DriftSourceError as exc:
        p.line(str(exc), ok=False, stream=sys.stderr)
        return 1
    lock_data = build_lock(sources)
    lock_path = _lock_path(root, args.lock_file)
    p.blank_line()
    p.header("Drift lock", Lock=str(lock_path), Surfaces=str(len(sources)))
    p.verbose_line(f"drift generate: {root}", level=1)
    p.verbose_line(f"  surfaces: {len(sources)}", level=2)

    if args.dry_run:
        p.would_write(str(lock_path), "drift lockfile (dry-run, not written)")
        p.footer("no files were modified")
        return 0

    write_lock(lock_path, lock_data)
    p.ok(f"Wrote {lock_path}")
    return 0


def _drift_fix(args: argparse.Namespace, lock_path: Path) -> CheckFix:
    """Build the repair for a stale drift lock, repeating non-default ``--root``/``--lock-file``."""
    parts = ["rrt drift generate"]
    if args.root != ".":
        parts.append(f"--root {shlex.quote(args.root)}")
    if args.lock_file != DRIFT_LOCK_FILE:
        parts.append(f"--lock-file {shlex.quote(args.lock_file)}")
    return CheckFix(command=" ".join(parts), touches=(repo_relative(lock_path, Path(args.root)),))


def cmd_check(args: argparse.Namespace) -> int:
    """Verify the drift lockfile is current.

    With ``--json`` stdout carries exactly one JSON object and every human line
    goes to stderr.
    """
    as_json = bool(getattr(args, "json", False))
    with json_stdout_guard(as_json) as json_out:
        root = Path(args.root)
        verbose: int = getattr(args, "verbose", 0) or 0
        p = VerbosePrinter(verbose=verbose)
        try:
            sources = _collect_drift_sources(root)
        except DriftSourceError as exc:
            p.line(str(exc), ok=False, stream=sys.stderr)
            emit_check_error(p, check="drift", message=str(exc), as_json=as_json, json_out=json_out)
            return 1
        lock_path = _lock_path(root, args.lock_file)
        p.verbose_line(f"drift check: {root}", level=1)
        try:
            is_current, messages = lock_is_current(lock_path, sources)
        except LOCK_UNREADABLE_ERRORS as exc:
            return report_unreadable_lock(
                p,
                check="drift",
                fix=_drift_fix(args, lock_path),
                strict=True,
                as_json=as_json,
                error=exc,
                json_out=json_out,
            )
        if is_current:
            p.ok("drift lockfile is current")
            emit_check_ok(p, check="drift", as_json=as_json, json_out=json_out)
            return 0

        p.line("drift lockfile is stale:", ok=False, stream=sys.stderr)
        for message in messages:
            p.warn(message, stream=sys.stderr)
        emit_check_failure(
            p,
            check="drift",
            problems=messages,
            fix=_drift_fix(args, lock_path),
            as_json=as_json,
            json_out=json_out,
        )
        return 1


@register_command(name="drift", category=CommandCategory.WRITE, group=CommandGroup.REPO_HEALTH)
def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register the drift command group."""
    parser = subparsers.add_parser(
        "drift",
        help="Lock and check agent-surface drift.",
        description="Lock and check the repo's agent-facing surfaces, such as Claude hooks, agent prompts, and shared skill docs.",
        epilog=DRIFT_LOCK_EXAMPLES,
    )
    drift_sub = parser.add_subparsers(
        dest="drift_command",
        metavar="<drift_command>",
        parser_class=type(parser),
        required=True,
    )

    generate_parser = drift_sub.add_parser(
        "generate",
        help="Write the drift lockfile for agent surfaces.",
        description="Write a TOML lockfile that records hashes for the configured agent-facing surfaces.",
        epilog=DRIFT_LOCK_EXAMPLES,
    )
    _add_drift_lock_arguments(generate_parser)
    add_dry_run_flag(generate_parser)
    generate_parser.set_defaults(handler=cmd_generate)

    check_parser = drift_sub.add_parser(
        "check",
        help="Check whether the drift lockfile is current.",
        description="Compare the current agent-facing surfaces against the stored drift lockfile.",
        epilog=DRIFT_LOCK_EXAMPLES,
    )
    _add_drift_lock_arguments(check_parser)
    add_json_flag(check_parser)
    check_parser.set_defaults(handler=cmd_check)

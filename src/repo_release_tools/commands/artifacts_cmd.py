"""Content-addressed integrity tracking for generated repository artifacts.

## Overview

`rrt artifacts` provides a general-purpose fingerprinting mechanism for any
set of generated files in the repository. It hashes every file matched by
configured glob patterns, writes the hashes to `.rrt/artifacts.lock.toml`,
and can verify that freshly-generated artifacts still match the committed
fingerprints.

This closes the trust loop for generated assets: the code that produces them
is version-controlled, the expected hashes are committed, and CI re-generates
and re-verifies before any artifact reaches users.

## Configuration

Add `[[tool.rrt.artifact_targets]]` entries to `pyproject.toml` (or `.rrt.toml`):

```toml
[[tool.rrt.artifact_targets]]
path = "src/repo_release_tools/assets/badges/*.svg"
description = "Platform badge SVG files"

[[tool.rrt.artifact_targets]]
path = "docs/assets/banner-*.png"
description = "Banner PNG renders"
```

## Subcommands

- `--snapshot` — hash all configured targets, write `.rrt/artifacts.lock.toml`
- `--check` — verify hashes match (advisory, exits 0 on mismatch by default)
- `--check --strict` — exits 1 on any hash mismatch (for CI gates)
- `--list` — display all tracked artifacts and their current hash status

## Examples

```bash
rrt artifacts --snapshot
rrt artifacts --check
rrt artifacts --check --strict
rrt artifacts --check --json
rrt artifacts --list
```

## Caveats

Nothing is tracked without `[[tool.rrt.artifact_targets]]` entries. With none
configured, every mode reports zero targets and exits 0.

`--check` is advisory by default: a hash mismatch prints a warning but still
exits 0. Pass `--strict` to fail the build on drift. The `rrt-hooks
artifacts-check` CI gate flips this default and requires `--no-strict` to
downgrade it.

`--regenerate` only runs targets that declare a `command`. Targets without
one are silently skipped, and a failing command aborts the whole run before
the snapshot is rewritten. `--dry-run` only affects `--regenerate`; it is
rejected alongside `--check`, `--snapshot`, or `--list`.

`--snapshot`, `--check`, `--list`, and `--regenerate` are mutually exclusive.

On drift, `--check` prints a `Fix:` line naming the repair command and the
files it rewrites. With `--json`, stdout carries one JSON object instead.
An artifact file that cannot be read is an error, not drift. The object then
carries `ok: false` and `fix: null`.

## Related docs

- [Repo health](/repo-release-tools/commands/repo-health/)
- [Artifacts](/repo-release-tools/commands/artifacts/)
- [Hooks](/repo-release-tools/commands/hooks/)
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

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
from repo_release_tools.commands._common import describe_config_load_error
from repo_release_tools.commands._registry import CommandCategory, CommandGroup, register_command
from repo_release_tools.config import (
    RrtConfig,
    find_repo_root,
    load_or_autodetect_config,
)
from repo_release_tools.state import (
    artifacts_lock_is_current,
    artifacts_lock_path,
    build_artifacts_lock,
    hash_file,
    write_lock,
)
from repo_release_tools.ui import (
    DryRunPrinter,
    VerbosePrinter,
    rule,
    terminal_width,
)
from repo_release_tools.workflow import git

SOURCE_OWNED_TOPIC_DOCS: tuple[tuple[str, str], ...] = (("artifacts", __doc__ or ""),)
ARTIFACT_INPUTS_CHANGED_PREFIX = "Input files changed since last snapshot"
ARTIFACTS_EPILOG = (
    "  $ rrt artifacts --snapshot\n  $ rrt artifacts --check --strict\n  $ rrt artifacts --list"
)


def _target_dicts(config: RrtConfig) -> list[dict[str, Any]]:
    """Convert ArtifactTarget objects to the dict format expected by state functions."""
    return [
        {
            "path": t.path,
            "description": t.description,
            "command": t.command,
            "inputs": t.inputs,
        }
        for t in config.artifact_targets
    ]


@dataclass(frozen=True)
class Options:
    """Typed view of ``argparse.Namespace`` for ``rrt artifacts``.

    Built once via :meth:`from_args` at the top of :func:`cmd_artifacts` so
    every flag has a single, typed read site instead of scattered
    ``getattr(args, ..., default)`` calls throughout the function body.
    """

    verbose: int
    snapshot: bool
    check: bool
    list: bool
    regenerate: bool
    dry_run: bool
    strict: bool
    json: bool

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> Options:
        """Build an :class:`Options` from a parsed ``argparse.Namespace``.

        Every flag is given a real default by artifacts_cmd.py's own
        register(), so a Namespace produced by artifacts_cmd.py's own
        argparse subparser always carries all of them. But
        workflow/hooks.py's three "artifacts-*" dispatch cases
        (workflow/hooks.py:1467-1487) each build a partial Namespace by
        hand: "artifacts-check" never sets ``regenerate`` or ``dry_run``,
        and "artifacts-snapshot" never sets ``dry_run``, so the getattr
        fallback here absorbs those gaps as well as the sparse
        ``argparse.Namespace`` objects several unit tests in
        tests/commands/test_artifacts_cmd.py construct by hand.
        """
        return cls(
            verbose=getattr(args, "verbose", 0) or 0,
            snapshot=getattr(args, "snapshot", False),
            check=getattr(args, "check", False),
            list=getattr(args, "list", False),
            regenerate=getattr(args, "regenerate", False),
            dry_run=getattr(args, "dry_run", False),
            strict=getattr(args, "strict", False),
            json=getattr(args, "json", False),
        )


def _artifacts_check_fix(
    drift_msgs: list[str], targets: list[dict[str, Any]], root: Path, lock_path: Path
) -> CheckFix:
    """Choose the repair for artifact drift.

    ``--regenerate`` only helps when an input file changed and some target has
    a ``command`` to rebuild its outputs; otherwise it would do nothing, so
    ``--snapshot`` is suggested. A regenerate also rewrites every
    command-backed target, so those target patterns are listed as touched.

    Returns:
        The repair. For ``--regenerate`` its ``touches`` holds the lock path
        followed by glob patterns (for example ``badges/*.svg``), not resolved
        file names; for ``--snapshot`` it holds only the lock path.
    """
    lock = repo_relative(lock_path, root)
    commanded = [str(t["path"]) for t in targets if t.get("command")]
    inputs_changed = any(msg.startswith(ARTIFACT_INPUTS_CHANGED_PREFIX) for msg in drift_msgs)
    if inputs_changed and commanded:
        return CheckFix(command="rrt artifacts --regenerate", touches=(lock, *commanded))
    return CheckFix(command="rrt artifacts --snapshot", touches=(lock,))


def _run_artifacts_check(
    p: VerbosePrinter,
    lock_path: Path,
    targets: list[dict[str, Any]],
    root: Path,
    *,
    strict: bool,
    as_json: bool,
    json_out: IO[str],
) -> int:
    """Verify artifact hashes against the lockfile and report drift.

    Advisory by default (exits 0 on mismatch, warns); ``--strict`` makes any
    drift an error (exit 1), for CI gates. Drift in either mode ends with the
    shared fix hint, or with one JSON object when ``as_json`` is set.
    """
    try:
        is_current, drift_msgs = artifacts_lock_is_current(lock_path, targets, root)
    except LOCK_UNREADABLE_ERRORS as exc:
        return report_unreadable_lock(
            p,
            check="artifacts",
            fix=_artifacts_check_fix([], targets, root, lock_path),
            strict=strict,
            as_json=as_json,
            error=exc,
            json_out=json_out,
        )
    except OSError as exc:
        message = f"Cannot read artifact {exc.filename or '?'}: {exc.strerror or exc}"
        p.line(message, ok=False, stream=sys.stderr)
        emit_check_error(p, check="artifacts", message=message, as_json=as_json, json_out=json_out)
        return 1 if strict else 0
    if is_current:
        p.line("All artifact hashes verified — no drift detected.", ok=True)
        emit_check_ok(p, check="artifacts", as_json=as_json, json_out=json_out)
        return 0
    for msg in drift_msgs:
        if strict:
            p.line(msg, ok=False, stream=sys.stderr)
        else:
            p.warn(msg)
    if strict:
        p.line(
            f"{len(drift_msgs)} artifact integrity issue(s) found.",
            ok=False,
            stream=sys.stderr,
        )
    else:
        p.blank_line()
        p.warn("⊙ [advisory] Artifact drift detected.")
    emit_check_failure(
        p,
        check="artifacts",
        problems=drift_msgs,
        fix=_artifacts_check_fix(drift_msgs, targets, root, lock_path),
        as_json=as_json,
        json_out=json_out,
    )
    return 1 if strict else 0


def _run_artifacts_regenerate(
    p: VerbosePrinter,
    config: RrtConfig,
    targets: list[dict[str, Any]],
    root: Path,
    lock_path: Path,
    *,
    dry_run: bool,
) -> int:
    """Run every artifact target's regeneration command, then refresh the snapshot.

    Targets without a configured ``command`` are skipped. A failing command
    aborts immediately (its ``RuntimeError`` message is reported); the
    snapshot is only rewritten on a real (non-dry-run) run.
    """
    rp = DryRunPrinter(dry_run=dry_run)
    rp.header("Regenerate artifact targets")
    regenerated = 0
    for target in config.artifact_targets:
        if not target.command:
            continue
        label = f"regenerate {target.path}"
        try:
            git.run(
                target.command,
                root,
                dry_run=dry_run,
                label=label,
                suppress_announce=False,
            )
        except RuntimeError as exc:
            p.line(str(exc), ok=False, stream=sys.stderr)
            return 1
        regenerated += 1

    if regenerated == 0:
        rp.line("No artifact targets have a command configured — nothing to regenerate.", ok=True)
        return 0

    if not dry_run:
        data = build_artifacts_lock(targets, root)
        write_lock(lock_path, data)
        file_count = len(data.get("files", {}))
        rp.footer(
            f"Regenerated {regenerated} target(s); snapshot updated"
            f" ({file_count} file(s) → {lock_path.relative_to(root)})"
        )
    else:
        rp.footer(f"Would regenerate {regenerated} target(s) and update snapshot.")
    return 0


def cmd_artifacts(args: argparse.Namespace) -> int:
    """Run artifact integrity check, snapshot, or list.

    With ``--check --json`` every human line goes to stderr and stdout carries
    exactly one JSON object; ``--json`` has no effect in any other mode.
    """
    as_json = bool(getattr(args, "json", False) and getattr(args, "check", False))
    with json_stdout_guard(as_json) as json_out:
        return _cmd_artifacts(args, json_out)


def _cmd_artifacts(args: argparse.Namespace, json_out: IO[str]) -> int:
    """Run :func:`cmd_artifacts`; ``json_out`` receives the ``--check --json`` object."""
    opts = Options.from_args(args)
    verbose: int = opts.verbose
    do_snapshot: bool = opts.snapshot
    do_check: bool = opts.check
    do_list: bool = opts.list
    do_regenerate: bool = opts.regenerate
    dry_run: bool = opts.dry_run
    strict: bool = opts.strict
    as_json = opts.json and do_check

    p = VerbosePrinter(verbose=verbose)

    if dry_run and not do_regenerate:
        message = (
            "--dry-run requires --regenerate; it has no effect with --check, --snapshot, or --list"
        )
        p.line(message, ok=False, stream=sys.stderr)
        emit_check_error(p, check="artifacts", message=message, as_json=as_json, json_out=json_out)
        return 1

    root = find_repo_root(Path.cwd())

    try:
        config = load_or_autodetect_config(root)
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        err = describe_config_load_error(exc, root)
        p.line(err.text, ok=False, stream=sys.stderr)
        emit_check_error(p, check="artifacts", message=err.text, as_json=as_json, json_out=json_out)
        return 1

    targets = _target_dicts(config)
    lock_path = artifacts_lock_path(root)

    if not targets:
        p.warn("No artifact_targets configured in [tool.rrt]. Nothing to track.")
        emit_check_ok(p, check="artifacts", as_json=as_json, json_out=json_out)
        return 0

    if do_snapshot:
        data = build_artifacts_lock(targets, root)
        write_lock(lock_path, data)
        file_count = len(data.get("files", {}))
        p.line(
            f"Artifact snapshot written: {file_count} file(s) → {lock_path.relative_to(root)}",
            ok=True,
        )
        emit_check_ok(p, check="artifacts", as_json=as_json, json_out=json_out)
        return 0

    if do_check:
        return _run_artifacts_check(
            p, lock_path, targets, root, strict=strict, as_json=as_json, json_out=json_out
        )

    if do_list:
        _print_artifact_list(targets, root, lock_path)
        return 0

    if do_regenerate:
        return _run_artifacts_regenerate(p, config, targets, root, lock_path, dry_run=dry_run)

    # Default: show a brief status summary
    is_current, drift_msgs = artifacts_lock_is_current(lock_path, targets, root)
    if is_current:
        p.line("All artifact hashes verified — no drift detected.", ok=True)
    else:
        for msg in drift_msgs:
            p.warn(msg)
    return 0


def _print_artifact_list(
    targets: list[dict[str, str]],
    root: Path,
    lock_path: Path,
) -> None:
    """Print a status table of all tracked artifacts."""
    from repo_release_tools.state import read_lock

    locked = read_lock(lock_path).get("files", {})
    width = terminal_width()

    p = VerbosePrinter()
    p.line(f"[ARTIFACTS] Lock: {lock_path.relative_to(root)}", ok=True)
    p.blank_line()

    for target in targets:
        pattern = target["path"]
        description = target.get("description", "")
        matched = sorted(root.glob(pattern))
        if description:
            p.line(rule(description, width=width))
        else:
            p.line(rule(pattern, width=width))

        if not matched:
            p.warn(f"no files matched: {pattern}")
            continue

        for path in matched:
            if not path.is_file():
                continue
            rel = str(path.relative_to(root))
            current_hash = hash_file(path)
            locked_entry = locked.get(rel)
            if locked_entry is None:
                p.line(f"{rel:<60}  NOT IN LOCK", ok=False)
            elif current_hash == locked_entry.get("hash", ""):
                p.line(f"{rel:<60}  ✓", ok=True)
            else:
                p.line(f"{rel:<60}  MISMATCH", ok=False)


def _add_artifacts_strict_argument(parser: argparse.ArgumentParser, *, default: bool) -> None:
    """Register the ``strict`` flag on ``parser`` with the caller's chosen default/polarity.

    Single source of truth for the ``strict`` dest consumed by :func:`cmd_artifacts`
    (via ``Options.strict``). The two callers want opposite defaults and therefore
    opposite flag polarity:

    - ``rrt artifacts``'s own :func:`register` wants ``--strict`` opt-in
      (``default=False``, ``store_true``) -- a human running the CLI expects
      ``--check`` to be advisory unless they ask for a hard gate.
    - ``workflow/hooks.py``'s ``artifacts-check`` subcommand wants strict
      opt-*out* (``default=True``, ``store_false`` as ``--no-strict``) -- a CI
      policy gate should fail closed by default.

    Both flags write the same ``dest="strict"``, so :func:`cmd_artifacts` reads
    a single typed field regardless of which surface parsed the arguments.
    """
    if default:
        parser.add_argument(
            "--no-strict",
            dest="strict",
            action="store_false",
            default=True,
            help="Downgrade failures to warnings instead of exiting 1.",
        )
    else:
        parser.add_argument(
            "--strict",
            dest="strict",
            action="store_true",
            default=False,
            help="With --check: exit 1 on any hash mismatch (for CI gates).",
        )


@register_command(name="artifacts", category=CommandCategory.READ, group=CommandGroup.REPO_HEALTH)
def register(subparsers: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    """Register the artifacts subcommand."""
    parser = subparsers.add_parser(
        "artifacts",
        help="Content-addressed integrity tracking for generated artifacts.",
        description=(
            "Hash and verify generated files against a committed fingerprint lock.\n"
            "Run --snapshot to record current hashes; --check to verify them in CI."
        ),
        epilog=ARTIFACTS_EPILOG,
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--snapshot",
        action="store_true",
        default=False,
        help="Hash all configured artifact_targets and write .rrt/artifacts.lock.toml.",
    )
    mode.add_argument(
        "--check",
        action="store_true",
        default=False,
        help="Verify artifact hashes match the committed lock. Advisory by default.",
    )
    mode.add_argument(
        "--list",
        action="store_true",
        default=False,
        help="Display all tracked artifacts and their current hash status.",
    )
    mode.add_argument(
        "--regenerate",
        action="store_true",
        default=False,
        help="Run each target's command to regenerate outputs, then re-snapshot.",
    )
    add_dry_run_flag(
        parser,
        help_text="Show what --regenerate would do without running commands or writing the lock.",
    )
    _add_artifacts_strict_argument(parser, default=False)
    add_json_flag(parser)
    parser.set_defaults(handler=cmd_artifacts)

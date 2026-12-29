"""Rendering for :class:`~repo_release_tools.version.targets.VersionWriteEvent`.

`version/targets.py`'s write primitives are headless: they return
``VersionWriteEvent`` records instead of printing. This module holds the one
rendering routine shared by every surface that consumes those events
(`bump.py`, `workspace.py`, `ci_version.py`, `release_repair.py`, and the MCP
bump tool), so the exact `--dry-run` / applied output produced before the
seam was introduced stays byte-identical no matter which command triggered
the write. It also holds the lines that report pins a bump left alone and pin
targets that match nothing.
"""

from __future__ import annotations

from collections.abc import Iterable

from repo_release_tools.ui import GLYPHS, DryRunPrinter, VerbosePrinter
from repo_release_tools.version.targets import DeadPinTarget, VersionWriteEvent


def render_kept_pins(count: int, version: str, *, dry_run: bool) -> None:
    """Print one line saying that *count* pins stay as they are for *version*, and why."""
    noun = "pin" if count == 1 else "pins"
    DryRunPrinter(dry_run=dry_run).line(
        f'{count} {noun} kept: {version} is not a final release and the pin policy is "final-only"',
        ok=None,
    )


def render_dead_pins(dead: Iterable[DeadPinTarget], *, dry_run: bool) -> None:
    """Print one warning per configured pin target that matches nothing at all."""
    for target in dead:
        DryRunPrinter(dry_run=dry_run).warn(target.message)


def render_version_write_events(events: Iterable[VersionWriteEvent]) -> None:
    """Print one line per event, matching the pre-seam ``targets.py`` output.

    Dry-run events render as ``Would update <path>: version = "<new>"``;
    applied events render as ``<path>  →  version = "<new>"``.
    """
    for event in events:
        if event.dry_run:
            p = DryRunPrinter(dry_run=True)
            p.would_write(str(event.path), detail=f'version = "{event.new_version}"')
        else:
            msg = f'{event.path}  {GLYPHS.arrow.right}  version = "{event.new_version}"'
            p = VerbosePrinter()
            p.ok(msg)

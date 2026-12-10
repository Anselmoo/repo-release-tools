"""Drift detection for `rrt docs map`, computed from the target files themselves.

`rrt docs map --check` compares each freshly generated block with the anchored
block that is actually stored in the target file. No lock file is read or
written. The check therefore cannot disagree with the files. Nothing is left
behind that could conflict on merge.

## Overview

`detect_drift` regenerates the block for every target directory. It compares
that text with the body between the `rrt-docs-map` anchors in the directory's
purpose file. It returns one `DriftItem` per difference, sorted by kind and
directory. A clean result means `rrt docs map` would change nothing.

| Kind | Meaning |
|---|---|
| `stale` | The anchored block differs from the generated block. |
| `missing-file` | The target directory has no purpose file. |
| `missing-anchor` | The purpose file exists but has no anchor pair. |
| `orphan-block` | A purpose file outside every target directory still carries the anchor. `rrt docs map` strips the block and keeps the prose around it. |
| `malformed-anchor` | A purpose file has a start marker but no end marker. `rrt docs map` skips it, so restore the end marker by hand. |

## Examples

```python
drift = detect_drift(config, repo_root)
for item in drift:
    print(item.kind, item.directory)
```

A hand edit inside a generated block shows up as `stale`. Run `rrt docs map`
to rewrite the block and clear the drift.

## Caveats

Text outside the anchors is never compared, so prose around the block is free
to change. Line endings are normalised, so a CRLF checkout does not drift.

With `on_conflict = "skip"` an existing file is never reported as `stale`,
`missing-anchor` or `orphan-block`. That mode never rewrites an existing file,
so such drift could not be fixed. Only `missing-file` can still appear.

Orphans are found among git-tracked files when git is available. Otherwise
every purpose file under the map root is inspected, skipping hidden and
tool-owned directories.

A file whose end marker is missing is reported as `malformed-anchor`, whether it
sits in a target directory or outside one. `rrt docs map` reports and skips it,
because guessing which text belongs to the block could destroy prose.

The files named by the `Fix:` line are those a real run writes. They include a
parent whose own block is current, because a new child file changes its tree.

Trees in the generated blocks list git-tracked paths. A new purpose file counts
as present before it is staged, so generating and then staging does not drift.

`MapConfig.lock_file` is still parsed but ignored. `legacy_lockfile` reports a
leftover lock file so the command can ask the user to delete it.

## Related docs

- `commands/docs_map.py` generates the blocks that this module verifies.
- `tools/inject.py` owns the anchor parsing used for the comparison.
- `workflow/git.py` lists the tracked files used for orphan detection.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from repo_release_tools.commands.docs_map import (
    TrackedListing,
    anchored_body,
    build_full_block,
    iter_target_directories,
    listing_from_index,
    orphan_purpose_files,
    read_purpose_text,
)
from repo_release_tools.config import ignore_dir_names
from repo_release_tools.state import docs_map_lock_path
from repo_release_tools.workflow.git import tracked_paths

if TYPE_CHECKING:
    from repo_release_tools.config import MapConfig

MALFORMED_ANCHOR = "malformed-anchor"
"""Drift kind for a start marker without its end marker, which only a person can repair."""


def compute_block_hash(content: str) -> str:
    """Return the content digest used to describe a block in a drift item.

    Args:
        content: Block text to hash.

    Returns:
        ``sha256:<hex>`` for the UTF-8 encoding of *content*.
    """
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


@dataclass(frozen=True)
class DriftItem:
    """One difference between the generated blocks and the target files.

    Attributes:
        kind: ``"stale"``, ``"missing-file"``, ``"missing-anchor"``,
            ``"orphan-block"`` or ``"malformed-anchor"``.
        directory: Repo-relative POSIX path of the directory concerned.
        expected_hash: Digest of the generated block; ``None`` for an orphan.
        actual_hash: Digest of the anchored block found on disk; ``None`` when
            there is none or its end marker is missing.
    """

    kind: str
    directory: str
    expected_hash: str | None
    actual_hash: str | None


def _check_target(
    directory: Path, config: MapConfig, repo_root: Path, listing: TrackedListing | None
) -> DriftItem | None:
    """Compare one target directory with its purpose file.

    Args:
        directory: Absolute target directory.
        config: Map configuration.
        repo_root: Repository root used to name the directory.
        listing: Git-tracked paths the tree is drawn from, or ``None`` outside git.

    Returns:
        The drift found, or ``None`` when the file already holds the generated block
        or ``on_conflict`` is ``"skip"`` and the file exists.
    """
    rel = directory.relative_to(repo_root).as_posix()
    expected = build_full_block(directory, config, repo_root, listing)
    expected_hash = compute_block_hash(expected)
    path = directory / config.file_name
    if not path.is_file():
        return DriftItem("missing-file", rel, expected_hash, None)
    if config.on_conflict == "skip":
        return None
    try:
        actual = anchored_body(read_purpose_text(path))
    except ValueError:
        return DriftItem(MALFORMED_ANCHOR, rel, expected_hash, None)
    if actual is None:
        return DriftItem("missing-anchor", rel, expected_hash, None)
    if actual == expected:
        return None
    return DriftItem("stale", rel, expected_hash, compute_block_hash(actual))


def _orphan_items(
    config: MapConfig, repo_root: Path, directories: list[Path], tracked: set[str] | None
) -> list[DriftItem]:
    """Return an item for each purpose file outside the targets that carries the block."""
    items: list[DriftItem] = []
    for path in orphan_purpose_files(config, repo_root, directories, tracked):
        rel = path.parent.relative_to(repo_root).as_posix()
        try:
            actual = anchored_body(read_purpose_text(path))
        except ValueError:
            items.append(DriftItem(MALFORMED_ANCHOR, rel, None, None))
            continue
        items.append(
            DriftItem(
                "orphan-block", rel, None, None if actual is None else compute_block_hash(actual)
            )
        )
    return items


def detect_drift(config: MapConfig, repo_root: Path) -> list[DriftItem]:
    """Compare every generated block with the one stored in its target file.

    Args:
        config: Map configuration.
        repo_root: Repository root.

    Returns:
        Drift items sorted by ``(kind, directory)``; empty when ``rrt docs map``
        would leave every file unchanged. A ``malformed-anchor`` item is the
        exception: ``rrt docs map`` skips that file, so it is not a repair
        target. When ``config.on_conflict`` is ``"skip"`` existing files are
        not compared, so only ``missing-file`` items can appear.
    """
    directories = iter_target_directories(config, repo_root)
    tracked = tracked_paths(repo_root)
    listing = listing_from_index(config, repo_root, directories, tracked)
    drift = [
        item
        for directory in directories
        if (item := _check_target(directory, config, repo_root, listing)) is not None
    ]
    drift.extend(_orphan_items(config, repo_root, directories, tracked))
    drift.sort(key=lambda d: (d.kind, d.directory))
    return drift


def _filesystem_paths(repo_root: Path, directories: list[Path]) -> list[str]:
    """Return every non-hidden path below the target *directories* as repo-relative POSIX text.

    Used outside git, where the README trees list the filesystem. Hidden and
    tool-owned directories are pruned, matching what the tree renderer shows.
    """
    ignored = ignore_dir_names()
    paths: list[str] = []
    for directory in directories:
        for current, dirnames, filenames in os.walk(directory):
            dirnames[:] = [d for d in dirnames if d not in ignored and not d.startswith(".")]
            base = Path(current).relative_to(repo_root)
            paths.extend((base / name).as_posix() for name in (*dirnames, *filenames))
    return paths


def _settled_listing(
    config: MapConfig,
    repo_root: Path,
    directories: list[Path],
    tracked: set[str] | None,
    created: set[str],
) -> TrackedListing:
    """Return the listing a real run sees once it has created the files of *created*.

    Args:
        config: Map configuration.
        repo_root: Repository root.
        directories: Target directories.
        tracked: Git-tracked paths, or ``None`` outside git.
        created: Repo-relative directories whose purpose file does not exist yet.
    """
    listing = listing_from_index(config, repo_root, directories, tracked)
    if listing is None:
        listing = TrackedListing.from_paths(repo_root, _filesystem_paths(repo_root, directories))
    for rel in sorted(created):
        if listing.node(rel):
            purpose = f"{rel}/{config.file_name}"
            listing.add(purpose)
            listing.pending.add(purpose)
    return listing


def repair_directories(config: MapConfig, repo_root: Path, drift: list[DriftItem]) -> list[str]:
    """Return the directories whose purpose file a real ``rrt docs map`` run would write.

    A run that creates a purpose file renders every target a second time,
    because the new file shows up in the tree of its own directory and of every
    ancestor within ``tree_max_depth``. A parent whose block is current today
    is rewritten by that pass, so it is absent from *drift* yet still changes.
    This replays the pass without writing: it adds the files a run would create
    to the listing, then compares each target's block with the file on disk.

    Args:
        config: Map configuration.
        repo_root: Repository root.
        drift: Result of :func:`detect_drift`.

    Returns:
        Sorted repo-relative directories; ``malformed-anchor`` files are never
        included because the run skips them.
    """
    repairable = [item for item in drift if item.kind != MALFORMED_ANCHOR]
    created = {item.directory for item in repairable if item.kind == "missing-file"}
    writes = {item.directory for item in repairable}
    if not created or config.on_conflict == "skip":
        return sorted(writes)
    directories = iter_target_directories(config, repo_root)
    listing = _settled_listing(config, repo_root, directories, tracked_paths(repo_root), created)
    for directory in directories:
        rel = directory.relative_to(repo_root).as_posix()
        if rel not in writes and _differs(directory, config, repo_root, listing):
            writes.add(rel)
    return sorted(writes)


def _differs(directory: Path, config: MapConfig, repo_root: Path, listing: TrackedListing) -> bool:
    """Return whether *directory*'s purpose file would change when rendered from *listing*.

    A malformed file never differs: the run skips it.
    """
    expected = build_full_block(directory, config, repo_root, listing)
    try:
        actual = anchored_body(read_purpose_text(directory / config.file_name))
    except ValueError:
        return False
    return actual != expected


def legacy_lockfile(config: MapConfig, repo_root: Path) -> Path | None:
    """Return the retired docs-map lock file when it is still on disk.

    Args:
        config: Map configuration; its ``lock_file`` names the file to look for.
        repo_root: Repository root.

    Returns:
        The lock file path if it exists, otherwise ``None``.
    """
    path = docs_map_lock_path(repo_root, config.lock_file)
    return path if path.exists() else None

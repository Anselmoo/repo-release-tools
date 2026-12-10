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
| `stale` | The anchored block differs from the generated block, or its end marker is missing. |
| `missing-file` | The target directory has no purpose file. |
| `missing-anchor` | The purpose file exists but has no anchor pair. |
| `orphan-block` | A purpose file outside every target directory still carries the anchor. |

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

With `on_conflict = "skip"` an existing file is never reported as `stale` or
`missing-anchor`. That mode never rewrites an existing file, so such drift
could not be fixed. `missing-file` and `orphan-block` can still appear.

Orphans are found among git-tracked files when git is available. Otherwise
every purpose file under the map root is inspected, skipping hidden and
tool-owned directories.

`MapConfig.lock_file` is still parsed but ignored. `legacy_lockfile` reports a
leftover lock file so the command can ask the user to delete it.

## Related docs

- `commands/docs_map.py` generates the blocks that this module verifies.
- `tools/inject.py` owns the anchor parsing used for the comparison.
- `workflow/git.py` lists the tracked files used for orphan detection.
"""

from __future__ import annotations

import hashlib
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from repo_release_tools.commands.docs_map import (
    MAP_ANCHOR_ID,
    build_full_block,
    iter_target_directories,
)
from repo_release_tools.config import ignore_dir_names
from repo_release_tools.state import docs_map_lock_path
from repo_release_tools.tools.inject import extract_anchored_block
from repo_release_tools.workflow.git import tracked_paths

if TYPE_CHECKING:
    from repo_release_tools.config import MapConfig

_ANCHOR_START = f"<!-- rrt:auto:start:{MAP_ANCHOR_ID} -->"
_ANCHOR_FORMAT = "md"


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
        kind: ``"stale"``, ``"missing-file"``, ``"missing-anchor"`` or
            ``"orphan-block"``.
        directory: Repo-relative POSIX path of the directory concerned.
        expected_hash: Digest of the generated block; ``None`` for an orphan.
        actual_hash: Digest of the anchored block found on disk; ``None`` when
            there is none or its end marker is missing.
    """

    kind: str
    directory: str
    expected_hash: str | None
    actual_hash: str | None


def _read_text(path: Path) -> str:
    """Return *path* decoded as UTF-8 with CRLF folded to LF.

    Undecodable bytes become U+FFFD so a damaged file reads as different
    content instead of aborting the whole check.
    """
    return path.read_bytes().decode("utf-8", errors="replace").replace("\r\n", "\n")


def _anchored_body(text: str) -> str | None:
    """Return the map block in *text*, or ``None`` when no start marker exists.

    Raises:
        ValueError: When the start marker has no matching end marker.
    """
    return extract_anchored_block(text, anchor_id=MAP_ANCHOR_ID, fmt=_ANCHOR_FORMAT)


def _check_target(directory: Path, config: MapConfig, repo_root: Path) -> DriftItem | None:
    """Compare one target directory with its purpose file.

    Args:
        directory: Absolute target directory.
        config: Map configuration.
        repo_root: Repository root used to name the directory.

    Returns:
        The drift found, or ``None`` when the file already holds the generated block
        or ``on_conflict`` is ``"skip"`` and the file exists.
    """
    rel = directory.relative_to(repo_root).as_posix()
    expected = build_full_block(directory, config, repo_root)
    expected_hash = compute_block_hash(expected)
    path = directory / config.file_name
    if not path.is_file():
        return DriftItem("missing-file", rel, expected_hash, None)
    if config.on_conflict == "skip":
        return None
    try:
        actual = _anchored_body(_read_text(path))
    except ValueError:
        return DriftItem("stale", rel, expected_hash, None)
    if actual is None:
        return DriftItem("missing-anchor", rel, expected_hash, None)
    if actual == expected:
        return None
    return DriftItem("stale", rel, expected_hash, compute_block_hash(actual))


def _candidate_files(config: MapConfig, repo_root: Path) -> list[Path]:
    """Return existing purpose files under the map root that may hold an orphan block.

    Uses the git index when available. Without git, walks the map root and
    skips hidden and tool-owned directories, as target discovery does.
    """
    root = (repo_root / config.root).resolve()
    tracked = tracked_paths(repo_root)
    if tracked is None:
        ignored = ignore_dir_names()
        return sorted(
            path
            for path in root.rglob(config.file_name)
            if path.is_file()
            and not any(
                part in ignored or part.startswith(".")
                for part in path.relative_to(root).parent.parts
            )
        )
    root_parts = root.relative_to(repo_root.resolve()).parts
    return sorted(
        repo_root / rel
        for rel in tracked
        if PurePosixPath(rel).name == config.file_name
        and PurePosixPath(rel).parts[: len(root_parts)] == root_parts
        and (repo_root / rel).is_file()
    )


def _orphan_blocks(config: MapConfig, repo_root: Path, targets: set[str]) -> list[DriftItem]:
    """Return an item for each purpose file outside *targets* that carries the anchor."""
    items: list[DriftItem] = []
    for path in _candidate_files(config, repo_root):
        rel = path.parent.relative_to(repo_root).as_posix()
        if rel in targets:
            continue
        text = _read_text(path)
        if _ANCHOR_START not in text:
            continue
        actual: str | None = None
        with suppress(ValueError):
            actual = _anchored_body(text)
        items.append(
            DriftItem(
                "orphan-block",
                rel,
                None,
                None if actual is None else compute_block_hash(actual),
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
        would leave every file unchanged. When ``config.on_conflict`` is ``"skip"``
        existing files are not compared, so only ``missing-file`` and
        ``orphan-block`` items can appear.
    """
    directories = iter_target_directories(config, repo_root)
    drift = [
        item
        for directory in directories
        if (item := _check_target(directory, config, repo_root)) is not None
    ]
    targets = {directory.relative_to(repo_root).as_posix() for directory in directories}
    drift.extend(_orphan_blocks(config, repo_root, targets))
    drift.sort(key=lambda d: (d.kind, d.directory))
    return drift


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

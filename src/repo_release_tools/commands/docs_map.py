"""Generate per-directory purpose docs for `rrt docs map`.

This module owns the pure-functional core of the generator:

- `iter_target_directories` walks the configured root and yields source-bearing
  subdirectories, honoring include/exclude globs and the project's standard
  ignore-name set.
- `build_purpose_section`, `build_tree_section`, and `build_prompts_section`
  assemble the three nested content blocks. The tree lists git-tracked paths
  only, so untracked and ignored local files never reach a README.
- `build_full_block` composes them into the body that will live between the
  outer `rrt-docs-map` anchors.
- `apply_to_file` reads the target file (or starts from empty), respects the
  configured `on_conflict` mode, and returns a `MapResult` describing what
  changed.
- `generate` also strips the anchored block from orphan purpose files, those
  outside every target directory, and reports them as `cleaned`.
- `generate` skips a purpose file whose start marker has no end marker and
  reports it as `malformed`. Restore the marker by hand.

CLI wiring lives in `commands/docs_cmd.py`. Drift detection against the files on
disk lives in `commands/docs_map_lock.py`.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from repo_release_tools.config import ignore_dir_names
from repo_release_tools.tools.inject import (
    extract_anchored_block,
    insert_anchor_stub_str,
    remove_anchored_block,
    replace_anchored_block,
)
from repo_release_tools.workflow.git import tracked_paths

if TYPE_CHECKING:
    from repo_release_tools.config import MapConfig

MAP_ANCHOR_ID = "rrt-docs-map"
TREE_ANCHOR_ID = "rrt-docs-map-tree"

_SOURCE_EXTENSIONS = frozenset(
    {".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".go", ".rs", ".sh"},
)
_PROMPT_TEXT = {
    "self-check": (
        "> **LLM self-check:** Before relying on this overview, verify that the "
        "Purpose section still describes what this directory does — read the "
        "module docstrings under it and report any drift."
    ),
    "auto-update": (
        "> **Auto-update:** To refresh this file, run `rrt docs map`. "
        "The block between the anchors above is regenerated; prose outside "
        "the anchors is preserved verbatim."
    ),
}


@dataclass(frozen=True)
class MapResult:
    """The outcome of generating one per-directory purpose doc."""

    directory: Path
    file_path: Path
    status: str  # "created" | "updated" | "uptodate" | "skipped" | "cleaned" | "malformed"
    desired_block: str


def iter_target_directories(config: MapConfig, repo_root: Path) -> list[Path]:
    """Return source-bearing directories under *config.root*, sorted, repo-relative."""
    root = (repo_root / config.root).resolve()
    if not root.is_dir():
        return []

    ignored = ignore_dir_names()
    include_set = tuple(config.include)
    exclude_set = tuple(config.exclude)

    results: list[Path] = []
    for path in sorted(root.rglob("*")):
        if not path.is_dir():
            continue
        if any(part in ignored or part.startswith(".") for part in path.relative_to(root).parts):
            continue
        rel = path.relative_to(repo_root).as_posix()
        if exclude_set and any(_match_glob(rel, pat) for pat in exclude_set):
            continue
        if include_set and not any(_match_glob(rel, pat) for pat in include_set):
            continue
        if not _has_source_files(path):
            continue
        results.append(path)
    return results


def _match_glob(rel_posix: str, pattern: str) -> bool:
    """Return True if *rel_posix* matches *pattern* via PurePath glob semantics."""
    from fnmatch import fnmatch

    return fnmatch(rel_posix, pattern)


def _has_source_files(directory: Path) -> bool:
    """Return True if *directory* directly contains at least one source file."""
    return any(
        child.is_file() and child.suffix in _SOURCE_EXTENSIONS for child in directory.iterdir()
    )


@dataclass(frozen=True)
class TrackedListing:
    """The git-tracked paths a README tree may show, indexed as a path trie.

    Attributes:
        root: Repository root the paths are relative to.
        tree: Nested ``{name: subtree}`` mapping; a leaf has an empty subtree.
        pending: Repository-relative paths drawn as present although they are
            not on disk yet. A repair preview uses this for files a run would create.
    """

    root: Path
    tree: dict[str, Any]
    pending: set[str] = field(default_factory=set)

    @classmethod
    def from_paths(cls, root: Path, paths: Iterable[str]) -> TrackedListing:
        """Index repository-relative POSIX *paths* below *root*."""
        listing = cls(root=root, tree={})
        for path in paths:
            listing.add(path)
        return listing

    def add(self, path: str) -> None:
        """Index one more repository-relative POSIX *path*."""
        node = self.tree
        for part in path.split("/"):
            node = node.setdefault(part, {})

    def node(self, rel: str) -> dict[str, Any]:
        """Return the subtree at repository-relative directory *rel* (empty when absent)."""
        node = self.tree
        for part in PurePosixPath(rel).parts:
            node = node.get(part, {})
        return node


def listing_from_index(
    config: MapConfig,
    repo_root: Path,
    directories: list[Path],
    tracked: set[str] | None,
) -> TrackedListing | None:
    """Return the path listing the README trees are drawn from, or ``None`` outside git.

    The listing is the git index plus the purpose file of every target
    directory that holds tracked paths and has one on disk. A freshly
    generated purpose file is still untracked, and leaving it out would make
    the block change the moment it is staged, so the tree could never settle.
    A target directory with nothing tracked is local-only, and so is its file.

    Args:
        config: Map configuration; ``file_name`` names the purpose file.
        repo_root: Repository root.
        directories: Target directories from :func:`iter_target_directories`.
        tracked: Result of :func:`~repo_release_tools.workflow.git.tracked_paths`,
            or ``None`` when git is unavailable.

    Returns:
        The listing, or ``None`` so callers fall back to walking the filesystem.
    """
    if tracked is None:
        return None
    listing = TrackedListing.from_paths(repo_root, tracked)
    for directory in directories:
        purpose = directory / config.file_name
        rel = directory.relative_to(repo_root).as_posix()
        if purpose.is_file() and listing.node(rel):
            listing.add(purpose.relative_to(repo_root).as_posix())
    return listing


def build_purpose_section(directory: Path, config: MapConfig, repo_root: Path) -> str:
    """Return the Purpose section markdown for *directory*."""
    rel = directory.relative_to(repo_root).as_posix()
    text = config.purpose.get(rel, "").strip()
    body = text if text else f"_No purpose configured for `{rel}`._"
    return f"## Purpose\n\n{body}\n"


def build_tree_section(
    directory: Path, config: MapConfig, listing: TrackedListing | None = None
) -> str:
    """Return the Tree section markdown for *directory*, with its own anchor.

    Args:
        directory: Target directory.
        config: Map configuration.
        listing: Git-tracked paths to draw the tree from. ``None`` walks the
            filesystem instead, which is the behaviour outside a git repository.

    Returns:
        The section, ordered directories first and then alphabetically.
    """
    ignored = ignore_dir_names()
    if listing is None:
        lines = _render_directory_tree(directory, max_depth=config.tree_max_depth, ignored=ignored)
    else:
        lines = _render_tracked_tree(
            directory, listing, max_depth=config.tree_max_depth, ignored=ignored
        )
    block = "\n".join(lines).rstrip()
    inner_body = (
        f"```text\n{directory.name}/\n{block}\n```\n"
        if block
        else f"```text\n{directory.name}/\n```\n"
    )
    return (
        "## Tree\n\n"
        f"<!-- rrt:auto:start:{TREE_ANCHOR_ID} -->\n"
        f"{inner_body}"
        f"<!-- rrt:auto:end:{TREE_ANCHOR_ID} -->\n"
    )


def _is_real_dir(path: Path) -> bool:
    """Return whether *path* is a directory itself, not a symlink to one.

    A symlink is a leaf whether or not its target exists, so a README tree
    never changes with untracked or ignored target state.
    """
    return not path.is_symlink() and path.is_dir()


def _render_directory_tree(
    directory: Path, *, max_depth: int, ignored: frozenset[str]
) -> list[str]:
    """Render *directory* as ASCII connectors, honoring *max_depth*."""

    def _walk(current: Path, prefix: str, depth: int) -> list[str]:
        if max_depth == 0 or depth >= max_depth:
            return []
        try:
            children = sorted(
                (
                    c
                    for c in current.iterdir()
                    if c.name not in ignored and not c.name.startswith(".")
                ),
                key=lambda c: (not _is_real_dir(c), c.name),
            )
        except OSError:
            return []
        out: list[str] = []
        for idx, child in enumerate(children):
            last = idx == len(children) - 1
            connector = "└── " if last else "├── "
            is_dir = _is_real_dir(child)
            out.append(f"{prefix}{connector}{child.name}{'/' if is_dir else ''}")
            if is_dir:
                next_prefix = prefix + ("    " if last else "│   ")
                out.extend(_walk(child, next_prefix, depth + 1))
        return out

    return _walk(directory, "", 0)


def _is_present(listing: TrackedListing, path: Path) -> bool:
    """Return whether *path* exists on disk or is a file the listing expects to be created."""
    return os.path.lexists(path) or path.relative_to(listing.root).as_posix() in listing.pending


def _render_tracked_tree(
    directory: Path, listing: TrackedListing, *, max_depth: int, ignored: frozenset[str]
) -> list[str]:
    """Render the tracked paths below *directory* as ASCII connectors, honoring *max_depth*.

    A tracked path that no longer exists on disk is left out, so a file
    deleted but not yet removed from the index does not appear. A tracked
    path that is a directory on disk, such as a submodule, is shown as one. A
    symlink is always shown as a file, whether or not its target exists.
    """

    def _walk(node: dict[str, Any], current: Path, prefix: str, depth: int) -> list[str]:
        if max_depth == 0 or depth >= max_depth:
            return []
        children = sorted(
            (
                (name, current / name, child)
                for name, child in node.items()
                if name not in ignored
                and not name.startswith(".")
                and _is_present(listing, current / name)
            ),
            key=lambda item: (not _is_real_dir(item[1]), item[0]),
        )
        out: list[str] = []
        for idx, (name, path, child) in enumerate(children):
            last = idx == len(children) - 1
            connector = "└── " if last else "├── "
            is_dir = _is_real_dir(path)
            out.append(f"{prefix}{connector}{name}{'/' if is_dir else ''}")
            if is_dir:
                next_prefix = prefix + ("    " if last else "│   ")
                out.extend(_walk(child, path, next_prefix, depth + 1))
        return out

    rel = directory.relative_to(listing.root).as_posix()
    return _walk(listing.node(rel), directory, "", 0)


def build_prompts_section(config: MapConfig) -> str:
    """Return the prompts section markdown, or an empty string if no prompts configured."""
    if not config.prompts:
        return ""
    parts = ["## LLM prompts\n"]
    for name in config.prompts:
        if name in _PROMPT_TEXT:
            parts.append(_PROMPT_TEXT[name])
            parts.append("")
    return "\n".join(parts).rstrip() + "\n"


def build_full_block(
    directory: Path,
    config: MapConfig,
    repo_root: Path,
    listing: TrackedListing | None = None,
) -> str:
    """Compose the full anchor-block body (Purpose + Tree + optional Prompts).

    ``listing`` is passed on to :func:`build_tree_section`.
    """
    sections = [
        build_purpose_section(directory, config, repo_root),
        build_tree_section(directory, config, listing),
    ]
    prompts = build_prompts_section(config)
    if prompts:
        sections.append(prompts)
    return "\n".join(s.rstrip() + "\n" for s in sections).rstrip() + "\n"


def read_purpose_text(path: Path) -> str:
    """Return *path* decoded as UTF-8 with CRLF folded to LF.

    Undecodable bytes become U+FFFD so a damaged file reads as different
    content instead of aborting a whole run.
    """
    return path.read_bytes().decode("utf-8", errors="replace").replace("\r\n", "\n")


def anchored_body(text: str) -> str | None:
    """Return the map block in *text*, or ``None`` when no start marker line exists.

    Raises:
        ValueError: When the start marker has no matching end marker.
    """
    return extract_anchored_block(text, anchor_id=MAP_ANCHOR_ID)


def _candidate_files(config: MapConfig, repo_root: Path, tracked: set[str] | None) -> list[Path]:
    """Return existing purpose files under the map root that may hold an orphan block.

    Uses the git index when *tracked* is given. Without git, walks the map
    root and skips hidden and tool-owned directories, as target discovery does.
    """
    root = (repo_root / config.root).resolve()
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


def _has_block(text: str) -> bool:
    """Return whether *text* has a map start marker line, terminated or not."""
    try:
        return anchored_body(text) is not None
    except ValueError:
        return True


def orphan_purpose_files(
    config: MapConfig, repo_root: Path, directories: list[Path], tracked: set[str] | None
) -> list[Path]:
    """Return the purpose files outside every target directory that still carry the block.

    A directory that lost its source files stops being a target, yet its
    purpose file keeps the generated block. ``rrt docs map --check`` reports
    those files and :func:`generate` cleans them. Under ``on_conflict = "skip"``
    existing files are never touched, so the result is empty.

    Args:
        config: Map configuration.
        repo_root: Repository root.
        directories: Target directories from :func:`iter_target_directories`.
        tracked: Git-tracked paths, or ``None`` to walk the filesystem.

    Returns:
        The orphan files, sorted by path.
    """
    if config.on_conflict == "skip":
        return []
    targets = {directory.relative_to(repo_root).as_posix() for directory in directories}
    return [
        path
        for path in _candidate_files(config, repo_root, tracked)
        if path.parent.relative_to(repo_root).as_posix() not in targets
        and _has_block(read_purpose_text(path))
    ]


def clean_orphan(file_path: Path, *, dry_run: bool = False) -> MapResult:
    """Strip the anchored block from an orphan purpose file.

    Text outside the anchors is kept. A file left empty stays on disk: a
    parent directory's tree lists it, so deleting it would change that tree
    after the targets were rendered and the run would not settle. A file whose
    end marker is missing, or whose bytes are not valid UTF-8, is left alone
    and reported as ``skipped``, because guessing which text belongs to the
    block could destroy prose.

    Args:
        file_path: Orphan purpose file.
        dry_run: Report what would change without touching the file.

    Returns:
        A result with status ``cleaned`` or ``skipped``.
    """
    directory = file_path.parent
    try:
        existing = file_path.read_bytes().decode("utf-8")
        stripped = remove_anchored_block(existing.replace("\r\n", "\n"), anchor_id=MAP_ANCHOR_ID)
    except (UnicodeDecodeError, ValueError):
        stripped = None
    if stripped is None:
        return MapResult(directory, file_path, "skipped", "")
    if not dry_run:
        file_path.write_text(stripped, encoding="utf-8")
    return MapResult(directory, file_path, "cleaned", "")


def apply_to_file(
    file_path: Path,
    desired_block: str,
    *,
    on_conflict: str,
    dry_run: bool = False,
) -> MapResult:
    """Apply *desired_block* to *file_path* per *on_conflict* mode.

    Returns a `MapResult` describing the outcome. A file whose start marker has no
    end marker is left untouched and reported as ``malformed``, because guessing
    which text belongs to the block could destroy prose. Raises `ValueError` when
    ``on_conflict == 'error'`` and the file exists without the outer anchor.
    """
    directory = file_path.parent
    if not file_path.exists():
        new_content = (
            f"<!-- rrt:auto:start:{MAP_ANCHOR_ID} -->\n"
            f"{desired_block}"
            f"<!-- rrt:auto:end:{MAP_ANCHOR_ID} -->\n"
        )
        if not dry_run:
            file_path.write_text(new_content, encoding="utf-8")
        return MapResult(
            directory=directory,
            file_path=file_path,
            status="created",
            desired_block=desired_block,
        )

    if on_conflict == "skip":
        return MapResult(
            directory=directory,
            file_path=file_path,
            status="skipped",
            desired_block=desired_block,
        )

    existing = file_path.read_text(encoding="utf-8")
    has_anchor = f"<!-- rrt:auto:start:{MAP_ANCHOR_ID} -->" in existing

    if on_conflict == "error" and not has_anchor:
        raise ValueError(
            f"{file_path} exists without the {MAP_ANCHOR_ID!r} anchor; "
            "set on_conflict='merge' to inject it, or remove the file."
        )

    seeded = (
        existing
        if has_anchor
        else insert_anchor_stub_str(
            existing, MAP_ANCHOR_ID, position="append", before_blank_lines=1, after_blank_lines=0
        )
    )
    try:
        replaced = replace_anchored_block(seeded, anchor_id=MAP_ANCHOR_ID, content=desired_block)
    except ValueError:
        return MapResult(directory, file_path, "malformed", desired_block)
    desired_full = replaced if replaced is not None else seeded

    if desired_full == existing:
        return MapResult(
            directory=directory,
            file_path=file_path,
            status="uptodate",
            desired_block=desired_block,
        )

    if not dry_run:
        file_path.write_text(desired_full, encoding="utf-8")
    return MapResult(
        directory=directory,
        file_path=file_path,
        status="updated",
        desired_block=desired_block,
    )


def generate(config: MapConfig, repo_root: Path, *, dry_run: bool = False) -> list[MapResult]:
    """Generate (or preview) a purpose doc for every target directory.

    A newly created file appears in the tree of its own directory and of every
    ancestor target within ``tree_max_depth``. When a real run creates any file,
    every target is therefore rendered once more, so a later run (and
    `rrt docs map --check`) finds all files up to date. Files created in the
    first pass report ``created``; an ``uptodate`` file the second pass had to
    rewrite reports ``updated``.

    A dry run writes nothing, so it cannot settle: its statuses describe the
    first pass only and may report ``uptodate`` for a parent file that a real
    run would rewrite as ``updated``.

    Trees list git-tracked paths, so an untracked or ignored local file never
    appears in a README. Outside a git repository they list the filesystem.

    Purpose files outside every target directory that still carry the block
    are cleaned by :func:`clean_orphan` after the targets and appended to the
    result. ``on_conflict = "skip"`` leaves them untouched.
    """
    tracked = tracked_paths(repo_root)
    directories = iter_target_directories(config, repo_root)
    listing = listing_from_index(config, repo_root, directories, tracked)
    results: list[MapResult] = []
    for directory in directories:
        block = build_full_block(directory, config, repo_root, listing)
        file_path = directory / config.file_name
        results.append(
            apply_to_file(file_path, block, on_conflict=config.on_conflict, dry_run=dry_run)
        )
    if not dry_run and any(r.status == "created" for r in results):
        listing = listing_from_index(config, repo_root, directories, tracked)
        results = [_settle(first, config, repo_root, listing) for first in results]
    orphans = orphan_purpose_files(config, repo_root, directories, tracked)
    return results + [clean_orphan(path, dry_run=dry_run) for path in orphans]


def _settle(
    first: MapResult, config: MapConfig, repo_root: Path, listing: TrackedListing | None
) -> MapResult:
    """Re-render *first*'s file now that every new sibling and child file exists.

    Files created in the first pass are written with ``merge`` since they now
    exist; every other file keeps ``config.on_conflict``.
    """
    block = build_full_block(first.directory, config, repo_root, listing)
    mode = "merge" if first.status == "created" else config.on_conflict
    second = apply_to_file(first.file_path, block, on_conflict=mode)
    return MapResult(
        directory=first.directory,
        file_path=first.file_path,
        status=second.status if first.status == "uptodate" else first.status,
        desired_block=block,
    )

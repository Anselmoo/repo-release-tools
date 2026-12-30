"""State management for rrt — owns the .rrt/ directory and lock files."""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import secrets
import stat
import tomllib
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from repo_release_tools import __version__
from repo_release_tools.ui import GLYPHS

_RRT_DIR = ".rrt"
_DOCS_LOCK_NAME = "docs.lock.toml"
_HEALTH_LOCK_NAME = "health.lock.toml"
_TREE_LOCK_NAME = "tree.lock.toml"
_ARTIFACTS_LOCK_NAME = "artifacts.lock.toml"
_DRIFT_LOCK_NAME = "drift.lock.toml"
_DOCS_MAP_LOCK_NAME = "docs_map.lock.toml"
_ARCH_BASELINE_NAME = "architecture.baseline.toml"
_GATES_NAME = "gates.toml"
_ARCH_TEMPLATES_NAME = "templates"
_TREE_MANIFEST_NAME = "tree.manifest.json"
_TREE_MANIFEST_GZ_NAME = "tree.manifest.json.gz"

#: Public re-export of the bare lock filenames, for call sites that need the
#: name itself (e.g. an argparse ``help=`` string or a CLI default) rather
#: than a resolved :class:`~pathlib.Path`.
DOCS_LOCK_NAME = _DOCS_LOCK_NAME
HEALTH_LOCK_NAME = _HEALTH_LOCK_NAME
TREE_LOCK_NAME = _TREE_LOCK_NAME
ARTIFACTS_LOCK_NAME = _ARTIFACTS_LOCK_NAME
DRIFT_LOCK_NAME = _DRIFT_LOCK_NAME
DOCS_MAP_LOCK_NAME = _DOCS_MAP_LOCK_NAME
ARCH_BASELINE_NAME = _ARCH_BASELINE_NAME
GATES_NAME = _GATES_NAME
TREE_MANIFEST_NAME = _TREE_MANIFEST_NAME
TREE_MANIFEST_GZ_NAME = _TREE_MANIFEST_GZ_NAME

#: Public re-export of each lock's default ``.rrt/``-relative path string, for
#: call sites that store the *default value* of a configurable lock-file
#: field (e.g. a dataclass field default) rather than resolving an absolute
#: path against a repo root.
DOCS_LOCK_DEFAULT = f"{_RRT_DIR}/{_DOCS_LOCK_NAME}"
HEALTH_LOCK_DEFAULT = f"{_RRT_DIR}/{_HEALTH_LOCK_NAME}"
TREE_LOCK_DEFAULT = f"{_RRT_DIR}/{_TREE_LOCK_NAME}"
ARTIFACTS_LOCK_DEFAULT = f"{_RRT_DIR}/{_ARTIFACTS_LOCK_NAME}"
DRIFT_LOCK_DEFAULT = f"{_RRT_DIR}/{_DRIFT_LOCK_NAME}"
DOCS_MAP_LOCK_DEFAULT = f"{_RRT_DIR}/{_DOCS_MAP_LOCK_NAME}"
ARCH_BASELINE_DEFAULT = f"{_RRT_DIR}/{_ARCH_BASELINE_NAME}"
GATES_DEFAULT = f"{_RRT_DIR}/{_GATES_NAME}"


def rrt_dir(root: Path) -> Path:
    """Return the .rrt/ state directory path (does not create it)."""
    return root / _RRT_DIR


def docs_lock_path(root: Path, lock_file: str = _DOCS_LOCK_NAME) -> Path:
    """Return the path to the docs lockfile."""
    p = Path(lock_file)
    if p.is_absolute():
        return p
    return root / p if p.parts[0] == _RRT_DIR else root / _RRT_DIR / p


def health_lock_path(root: Path) -> Path:
    """Return the path to the health snapshot lockfile."""
    return root / _RRT_DIR / _HEALTH_LOCK_NAME


def tree_lock_path(root: Path) -> Path:
    """Return the path to the tree snapshot lockfile."""
    return root / _RRT_DIR / _TREE_LOCK_NAME


def gates_path(root: Path) -> Path:
    """Return the path to the exceptions file ``.rrt/gates.toml``."""
    return root / _RRT_DIR / _GATES_NAME


def artifacts_lock_path(root: Path) -> Path:
    """Return the path to the artifact integrity lockfile."""
    return root / _RRT_DIR / _ARTIFACTS_LOCK_NAME


def drift_lock_path(root: Path) -> Path:
    """Return the path to the source-drift lockfile."""
    return root / _RRT_DIR / _DRIFT_LOCK_NAME


def docs_map_lock_path(root: Path, lock_file: str = _DOCS_MAP_LOCK_NAME) -> Path:
    """Return the path to the per-directory docs-map lockfile.

    Mirrors :func:`docs_lock_path`'s handling of a configurable, possibly
    already-``.rrt/``-relative *lock_file* value.
    """
    p = Path(lock_file)
    if p.is_absolute():
        return p
    return root / p if p.parts[0] == _RRT_DIR else root / _RRT_DIR / p


def arch_baseline_path(root: Path) -> Path:
    """Return the path to the architecture findings baseline."""
    return root / _RRT_DIR / _ARCH_BASELINE_NAME


def arch_templates_dir(root: Path) -> Path:
    """Return the ``.rrt/templates/`` directory read by ``rrt arch new``."""
    return root / _RRT_DIR / _ARCH_TEMPLATES_NAME


def tree_manifest_path(root: Path) -> Path:
    """Return the path to the uncompressed tree manifest."""
    return root / _RRT_DIR / _TREE_MANIFEST_NAME


def tree_manifest_gz_path(root: Path) -> Path:
    """Return the path to the gzip-compressed tree manifest."""
    return root / _RRT_DIR / _TREE_MANIFEST_GZ_NAME


def hash_content(content: str) -> str:
    """Return a stable sha256 hex digest prefixed with 'sha256:'."""
    return "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()


def now_utc() -> str:
    """Return the current UTC time as an ISO-8601 string."""
    return datetime.now(tz=UTC).isoformat(timespec="seconds")


def _short_hash(h: str) -> str:
    """Return an 8-character short prefix from a hash string like 'sha256:...'.

    Returns '?' on error or when the input is falsy. *h* ultimately comes
    from lockfile TOML data, so this guards against a malformed value whose
    ``__bool__``/``__eq__`` (or similar) raises rather than a plain string
    operation failing — see test_state_exceptions.py.
    """
    try:
        if not h:
            return "?"
        body = h.split(":", 1)[1] if ":" in h else h
        return body[:8]
    except Exception:
        return "?"


# ---------------------------------------------------------------------------
# Lock read / write
# ---------------------------------------------------------------------------


class LockReadError(OSError):
    """A lock file that exists could not be opened or read.

    Raised by :func:`read_lock` for a permission error, a directory in the
    lock's place or any other operating-system refusal. Callers can tell a
    lock they cannot read from an ``OSError`` raised elsewhere, such as while
    hashing a target file. The original error is the ``__cause__``.
    """


def read_lock(lock_path: Path) -> dict[str, Any]:
    """Read and parse a TOML lockfile; return an empty dict if missing.

    Raises:
        LockReadError: When the file exists but the operating system refuses to read it.
        tomllib.TOMLDecodeError: When the content is not valid TOML.
        UnicodeDecodeError: When the content is not valid UTF-8.
    """
    try:
        if not lock_path.exists():
            return {}
        raw = lock_path.read_bytes()
    except OSError as exc:
        raise LockReadError(exc.errno, exc.strerror, str(lock_path)) from exc
    return tomllib.loads(raw.decode("utf-8"))


def write_lock(lock_path: Path, data: dict[str, Any]) -> None:
    """Serialise *data* as TOML and replace *lock_path* atomically, creating dirs.

    A failed write leaves the previous lock untouched.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    _replace_atomically(lock_path, _dict_to_toml(data).encode("utf-8"))


def build_lock(sources: list[dict[str, Any]]) -> dict[str, Any]:
    """Construct a complete lock dict from a list of source entry dicts."""
    ts = now_utc()
    result: dict[str, Any] = {
        "meta": {
            "generated_at": ts,
            "rrt_version": __version__,
        },
        "sources": {},
    }
    for entry in sources:
        key = entry["source_file"]
        result["sources"][key] = {
            "hash": entry["hash"],
            "symbols": entry.get("symbols", []),
            "lang": entry["lang"],
            "updated_at": ts,
        }
    return result


def lock_is_current(lock_path: Path, sources: list[dict[str, Any]]) -> tuple[bool, list[str]]:
    """Compare current source hashes against the lockfile.

    Returns (is_current, list_of_drift_messages).
    """
    current = read_lock(lock_path)
    locked_sources: dict[str, Any] = current.get("sources", {})

    drifted: list[str] = []
    seen_keys: set[str] = set()

    for entry in sources:
        key = entry["source_file"]
        seen_keys.add(key)
        locked = locked_sources.get(key)
        if locked is None:
            drifted.append(f"New source not in lockfile: {key}")
        elif locked.get("hash") != entry["hash"]:
            drifted.append(f"Hash mismatch for {key} (lockfile is stale)")

    for key in locked_sources:
        if key not in seen_keys:
            drifted.append(f"Source removed but still in lockfile: {key}")

    return (not drifted, drifted)


def upsert_health_lock_checks(lock_path: Path, checks: list[dict[str, Any]]) -> None:
    """Merge *checks* into the existing health lock, creating it if absent.

    Existing check entries for other subsystems are preserved; only keys
    present in *checks* are updated.
    """
    existing = read_lock(lock_path)
    ts = now_utc()
    if "meta" not in existing:
        existing["meta"] = {"generated_at": ts, "rrt_version": __version__}
    else:
        existing["meta"]["generated_at"] = ts
        existing["meta"]["rrt_version"] = __version__
    if "checks" not in existing:
        existing["checks"] = {}
    for entry in checks:
        existing["checks"][entry["name"]] = {
            "status": entry["status"],
            "message": entry.get("message", ""),
            "updated_at": ts,
        }
    write_lock(lock_path, existing)


def build_health_lock(checks: list[dict[str, Any]]) -> dict[str, Any]:
    """Construct a health snapshot lock dict from a list of check result dicts.

    Each entry must have ``name`` (str) and ``status`` (``"ok"``, ``"obsolete"``,
    ``"warning"``, or ``"error"``).  An optional ``message`` field is preserved verbatim.
    """
    ts = now_utc()
    result: dict[str, Any] = {
        "meta": {
            "generated_at": ts,
            "rrt_version": __version__,
        },
        "checks": {},
    }
    for entry in checks:
        name = entry["name"]
        result["checks"][name] = {
            "status": entry["status"],
            "message": entry.get("message", ""),
            "updated_at": ts,
        }
    return result


def health_lock_is_current(
    lock_path: Path,
    checks: list[dict[str, Any]],
) -> tuple[bool, list[str]]:
    """Compare current check statuses against the health lockfile.

    Only regressions are reported (ok/obsolete→warning/error, or a new check with a
    problem). Improvements (warning→ok/obsolete) are silently accepted, and so is a new
    check without a problem: a newer rrt can add one to a lock that is still right.
    Without any locked check there is no baseline, so every check is reported.

    Returns ``(is_current, list_of_regression_messages)``.
    """
    current = read_lock(lock_path)
    locked_checks: dict[str, Any] = current.get("checks", {})

    _SEVERITY = {"ok": 0, "obsolete": 0, "warning": 1, "error": 2}

    regressions: list[str] = []
    for entry in checks:
        name = entry["name"]
        new_status = entry["status"]
        locked = locked_checks.get(name)
        if locked is None:
            if not locked_checks or _SEVERITY.get(new_status, 0) > 0:
                regressions.append(f"New check not in health snapshot: {name} ({new_status})")
        else:
            old_severity = _SEVERITY.get(locked.get("status", "ok"), 0)
            new_severity = _SEVERITY.get(new_status, 0)
            if new_severity > old_severity:
                regressions.append(
                    f"Health regression for {name}: {locked.get('status', '?')} → {new_status}"
                )

    return (not regressions, regressions)


TREE_LOCK_SCHEMA: int = 2
"""Current ``.rrt/tree.lock.toml`` schema: a hash-ordered, volatile-free path list."""

_TREE_LOCK_LISTING_LIMIT = 20


def tree_lock_sort_key(path: str) -> tuple[str, str]:
    """Return the ordering key of *path* inside the tree lock.

    Lines are ordered by the SHA-256 of the UTF-8 path, so neighbouring
    names such as ``notes/0002.md`` and ``notes/0003.md`` land far apart
    and two branches adding them do not insert at the same spot. The path
    itself is the tie-break, which keeps the order total.

    Args:
        path: Repository-relative tree entry; directories end in ``/``.

    Returns:
        ``(hexdigest, path)``.
    """
    return (hashlib.sha256(path.encode("utf-8")).hexdigest(), path)


def tree_lock_leaves(paths: Iterable[str]) -> list[str]:
    """Reduce *paths* to the leaves the tree lock stores.

    A path is a leaf when no other path lies beneath it. Ancestor directories
    are implied by their descendants, so the lock never lists them. Two
    branches that delete different children of one directory then change
    different lines, and a branch that removes a directory while another adds
    a file below it does not leave a stale directory line behind. Files,
    submodule gitlinks, ``--dirs-only`` leaf directories and directories cut
    off by ``--max-depth`` are all leaves.

    Snapshot, check, summary and the merge driver all use this one rule.

    Args:
        paths: Repository-relative tree entries; directories end in ``/``.

    Returns:
        The leaves, unique and in path order.
    """
    unique = set(paths)
    ancestors = {
        path[: index + 1]
        for path in unique
        for index, char in enumerate(path)
        if char == "/" and index + 1 < len(path)
    }
    return sorted(unique - ancestors)


def render_tree_lock(paths: Iterable[str]) -> str:
    """Render the schema-2 tree lock for *paths* as deterministic TOML.

    Paths are de-duplicated and ordered by :func:`tree_lock_sort_key`, then
    written one per line so that concurrent branches merge line by line.
    This is the single place that decides line order. The output
    deliberately carries no timestamps, version, counts or hashes: it is a
    pure function of the path set.

    Args:
        paths: Repository-relative tree entries; directories end in ``/``.
            Pass leaves (see :func:`tree_lock_leaves`); this function writes
            exactly what it is given.

    Returns:
        The lock text, ending in a single newline. An empty input renders
        ``paths = []``.
    """
    entries = sorted(set(paths), key=tree_lock_sort_key)
    lines = ["[meta]", f"schema = {TREE_LOCK_SCHEMA}", "", "[snapshot]"]
    if entries:
        lines.append("paths = [")
        lines.extend(f"    {_toml_value(item)}," for item in entries)
        lines.append("]")
    else:
        lines.append("paths = []")
    return "\n".join(lines) + "\n"


def write_tree_lock(lock_path: Path, paths: Iterable[str]) -> bool:
    """Write the schema-2 tree lock for *paths* only when its content changed.

    The existing file is compared after normalising CRLF line endings to LF,
    so a checkout with converted line endings is not rewritten. Undecodable
    bytes read as U+FFFD, so a damaged lock compares as different and is
    rewritten instead of aborting the snapshot. The file is
    always written with LF line endings. A write goes to a temporary file in
    the same directory and replaces the lock with :func:`os.replace`, so a
    crash or full disk never leaves a truncated lock behind. An existing
    file keeps its permission bits.

    Args:
        lock_path: Destination of the lock; parent directories are created.
        paths: Repository-relative tree entries.

    Returns:
        ``True`` when the file was written, ``False`` when it was already
        up to date.

    Raises:
        OSError: The temporary file could not be written or moved into
            place. The previous lock is left untouched.
    """
    return _write_if_changed(lock_path, render_tree_lock(paths))


def _write_if_changed(target: Path, content: str) -> bool:
    """Write *content* to *target* atomically, only when it differs from the file.

    The existing file is compared after normalising CRLF to LF. Undecodable
    bytes read as U+FFFD, so a damaged file compares as different and is
    rewritten. Parent directories are created.

    Args:
        target: Destination file.
        content: Complete new text; it is written with LF line endings.

    Returns:
        ``True`` when the file was written, ``False`` when it was already up to date.

    Raises:
        OSError: The temporary file could not be written or moved into place.
    """
    if target.exists():
        existing = target.read_bytes().decode("utf-8", errors="replace").replace("\r\n", "\n")
        if existing == content:
            return False
    target.parent.mkdir(parents=True, exist_ok=True)
    _replace_atomically(target, content.encode("utf-8"))
    return True


GATES_SCHEMA: int = 1
"""Current ``.rrt/gates.toml`` schema: a hash-ordered, volatile-free exceptions table."""


def render_gates(exceptions: Mapping[str, str]) -> str:
    """Render the exceptions file for *exceptions* as deterministic TOML.

    Lines are ordered by :func:`tree_lock_sort_key`, one ``"path" = "purpose"``
    per line, so two branches that declare different paths insert at
    different spots and merge without conflict. The output carries no
    timestamps or counts: it is a pure function of the mapping.

    Args:
        exceptions: Declared path (a folder ends in ``/``) mapped to its purpose.

    Returns:
        The file text, ending in one newline. An empty mapping renders the
        ``[exceptions]`` header with no lines.
    """
    lines = ["[meta]", f"schema = {GATES_SCHEMA}", "", "[exceptions]"]
    for path in sorted(exceptions, key=tree_lock_sort_key):
        lines.append(f"{_toml_string(path)} = {_toml_string(exceptions[path])}")
    return "\n".join(lines) + "\n"


def read_gates(path: Path) -> dict[str, str]:
    """Read the declared exceptions from *path*.

    Args:
        path: Location of the exceptions file.

    Returns:
        Declared path mapped to purpose. A missing file gives ``{}``.

    Raises:
        ValueError: ``[exceptions]`` is not a table or holds a non-string
            value. :class:`tomllib.TOMLDecodeError` and
            :class:`UnicodeDecodeError`, both ``ValueError`` subclasses, report
            an unreadable file such as one holding merge conflict markers.
    """
    return _exceptions_of(read_lock(path), path)


def parse_gates(raw: bytes, source: str = "gates") -> dict[str, str]:
    """Parse the declared exceptions from the bytes of an exceptions file.

    Args:
        raw: Content of the file, for example a blob read out of git.
        source: Name used in error messages.

    Returns:
        Declared path mapped to purpose. Empty content gives ``{}``.

    Raises:
        ValueError: As for :func:`read_gates`, including invalid UTF-8 and
            invalid TOML.
    """
    return _exceptions_of(tomllib.loads(raw.decode("utf-8")), source)


def _exceptions_of(data: Mapping[str, Any], source: object) -> dict[str, str]:
    """Return the ``[exceptions]`` table of *data*, or raise when it is malformed."""
    table = data.get("exceptions", {})
    if not isinstance(table, dict) or not all(isinstance(value, str) for value in table.values()):
        raise ValueError(f"{source}: [exceptions] must map each path to a purpose string")
    return dict(table)


def write_gates(path: Path, exceptions: Mapping[str, str]) -> bool:
    """Write the exceptions file for *exceptions* only when its content changed.

    The comparison ignores CRLF-only differences, and the write is atomic
    (see :func:`write_tree_lock`).

    Args:
        path: Destination of the file; parent directories are created.
        exceptions: Declared path mapped to its purpose.

    Returns:
        ``True`` when the file was written, ``False`` when already up to date.

    Raises:
        OSError: The temporary file could not be written or moved into place.
    """
    return _write_if_changed(path, render_gates(exceptions))


def merge_gates(
    base: Mapping[str, str], ours: Mapping[str, str], theirs: Mapping[str, str]
) -> tuple[dict[str, str], list[str]]:
    """Three-way merge the exceptions of two branches.

    Each key is merged on its own. When only one side changed it (added,
    edited or deleted it), that side wins. When both sides made the same
    change, it is kept. When both changed it differently, the key is a
    conflict: the merged mapping keeps the value of *ours* (or omits the key
    when *ours* deleted it) and the key is listed. A caller must refuse the
    merge and report the keys when the list is not empty.

    Args:
        base: Exceptions in the common ancestor.
        ours: Exceptions on the current branch.
        theirs: Exceptions on the merged-in branch.

    Returns:
        The merged mapping and the sorted conflicting keys.
    """
    merged: dict[str, str] = {}
    conflicts: list[str] = []
    for key in sorted(set(base) | set(ours) | set(theirs)):
        was, mine, other = base.get(key), ours.get(key), theirs.get(key)
        if mine == other or other == was:
            value = mine
        elif mine == was:
            value = other
        else:
            conflicts.append(key)
            value = mine
        if value is not None:
            merged[key] = value
    return merged, conflicts


def _replace_atomically(target: Path, data: bytes) -> None:
    """Replace *target* with *data* via a same-directory temp file and :func:`os.replace`.

    Args:
        target: File to create or replace.
        data: New file content.

    Raises:
        OSError: Writing or renaming failed; the temp file is removed and
            *target* is left as it was.
    """
    mode = stat.S_IMODE(target.stat().st_mode) if target.exists() else None
    temp = target.with_name(f".{target.name}.{secrets.token_hex(6)}.tmp")
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        if mode is not None:
            temp.chmod(mode)
        os.replace(temp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            temp.unlink()
        raise


def merge_tree_lock_paths(base: set[str], ours: set[str], theirs: set[str]) -> list[str]:
    """Three-way merge the path sets of a tree lock.

    A path survives when every side still has it, or when either side added
    it relative to the base. A path one side deleted therefore stays
    deleted, and a path both sides added appears once. An add/add merge
    passes an empty *base*. Every input and the result are reduced to leaves
    with :func:`tree_lock_leaves`, so a directory that gained a child on the
    other side is not kept as a leaf of its own.

    Args:
        base: Paths in the common ancestor lock.
        ours: Paths in the current branch's lock.
        theirs: Paths in the merged-in branch's lock.

    Returns:
        The merged leaves, sorted and unique. Pass them to
        :func:`render_tree_lock`, which applies the lock's own line order.
    """
    base, ours, theirs = (set(tree_lock_leaves(side)) for side in (base, ours, theirs))
    return tree_lock_leaves((base & ours & theirs) | (ours - base) | (theirs - base))


def tree_lock_is_legacy(data: dict[str, Any]) -> bool:
    """Return whether parsed lock *data* predates schema 2 (``meta.schema`` missing or < 2)."""
    meta = data.get("meta")
    schema = meta.get("schema") if isinstance(meta, dict) else None
    return not isinstance(schema, int) or schema < TREE_LOCK_SCHEMA


def tree_lock_summary(data: dict[str, Any]) -> dict[str, Any]:
    """Summarise parsed tree-lock *data* independent of its schema.

    Args:
        data: Result of :func:`read_lock` for the tree lock.

    Returns:
        A dict with ``schema`` (``2`` or higher as recorded, ``1`` for a
        legacy lock, ``0`` for an empty dict), ``entry_count`` (``int`` or
        ``None``), ``tree_hash`` (``str`` or ``None``) and ``paths``
        (``list[str]`` in lock (hash) order for schema 2, otherwise ``None``).
        For schema 2 the paths are reduced to leaves by
        :func:`tree_lock_leaves`, so ``entry_count`` is the number of leaves.
        The hash is derived from them in lock order and ignores file order.
    """
    if not data:
        return {"schema": 0, "entry_count": None, "tree_hash": None, "paths": None}
    snapshot = data.get("snapshot")
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    if tree_lock_is_legacy(data):
        return {
            "schema": 1,
            "entry_count": snapshot.get("entry_count"),
            "tree_hash": snapshot.get("tree_hash"),
            "paths": None,
        }
    raw_paths = snapshot.get("paths")
    if not isinstance(raw_paths, list):
        return {
            "schema": data["meta"]["schema"],
            "entry_count": None,
            "tree_hash": None,
            "paths": None,
        }
    paths = sorted(tree_lock_leaves(str(item) for item in raw_paths), key=tree_lock_sort_key)
    return {
        "schema": data["meta"]["schema"],
        "entry_count": len(paths),
        "tree_hash": hash_content("\n".join(paths)),
        "paths": paths,
    }


def _tree_lock_path_drift(locked: list[str], current: list[str]) -> list[str]:
    """Return the schema-2 drift message for two path lists, or ``[]`` when equal."""
    added = sorted(set(current) - set(locked))
    removed = sorted(set(locked) - set(current))
    if not added and not removed:
        return []
    listing = [f"  + {item}" for item in added] + [f"  - {item}" for item in removed]
    lines = ["Tree structure changed since snapshot:", *listing[:_TREE_LOCK_LISTING_LIMIT]]
    hidden = len(listing) - _TREE_LOCK_LISTING_LIMIT
    if hidden > 0:
        lines.append(f"  … and {hidden} more")
    return ["\n".join(lines)]


def tree_lock_is_current(
    lock_path: Path,
    tree_meta: dict[str, Any],
) -> tuple[bool, list[str]]:
    """Compare the current tree against the tree lockfile.

    A schema-2 lock is compared as a set of ``tree_meta["paths"]``; a legacy
    lock is compared by ``tree_meta["tree_hash"]`` and ``entry_count`` (the
    unfiltered walk). Both path lists are reduced to leaves first, so a lock
    that still lists directory lines passes while its leaves are unchanged.
    Line order and duplicate lines are not compared; the next
    ``rrt tree --snapshot`` restores the canonical form.

    Returns ``(is_current, list_of_drift_messages)``.
    """
    current = read_lock(lock_path)
    if tree_lock_is_legacy(current):
        return _legacy_tree_lock_is_current(current, tree_meta)
    locked_paths = tree_lock_summary(current)["paths"]
    if locked_paths is None:
        return (False, ["Tree snapshot not found in lockfile"])
    current_paths = tree_lock_leaves(str(p) for p in tree_meta["paths"])
    drifted = _tree_lock_path_drift(locked_paths, current_paths)
    return (not drifted, drifted)


def _legacy_tree_lock_is_current(
    current: dict[str, Any],
    tree_meta: dict[str, Any],
) -> tuple[bool, list[str]]:
    """Compare *tree_meta* against a legacy (hash and count) tree lock.

    Drifts when the ``tree_hash`` differs from the snapshot.

    Returns ``(is_current, list_of_drift_messages)``.
    """
    locked_snapshot: dict[str, Any] = current.get("snapshot", {})

    drifted: list[str] = []
    locked_hash = locked_snapshot.get("tree_hash")
    if locked_hash is None:
        drifted.append("Tree snapshot not found in lockfile")
        return (not drifted, drifted)

    # If the snapshot hash differs from the current tree hash, build a
    # multi-line bulleted diagnostic that shows counts and both hashes.
    current_hash = tree_meta.get("tree_hash", "?")
    if locked_hash != current_hash:
        # Provide a clearer diagnostic when the snapshot hash differs.
        locked_count = locked_snapshot.get("entry_count", "?")
        new_count = tree_meta.get("entry_count", "?")

        header = "Tree structure changed since snapshot:"
        # Compute numeric delta when both counts are integers; otherwise show '?'.
        delta: str
        try:
            if isinstance(new_count, int) and isinstance(locked_count, int):
                delta = str(new_count - locked_count)
            else:
                # attempt to coerce numeric strings
                delta = (
                    str(int(new_count) - int(locked_count))
                    if (
                        isinstance(new_count, str)
                        and new_count.isdigit()
                        and isinstance(locked_count, str)
                        and locked_count.isdigit()
                    )
                    else "?"
                )
        except Exception:
            delta = "?"

        # Short prefixes of hashes for quick comparison (short-first display)
        locked_short = _short_hash(locked_hash) if locked_hash else "?"
        current_short = _short_hash(current_hash) if current_hash else "?"

        # Signed delta for human readers ("+N" when the working tree grew).
        signed_delta = delta
        try:
            if isinstance(new_count, int) and isinstance(locked_count, int):
                diff = new_count - locked_count
                signed_delta = f"+{diff}" if diff > 0 else str(diff)
        except Exception:
            signed_delta = delta

        # Choose a directional glyph for the delta when applicable. The
        # GLYPHS registry handles ASCII fallbacks for legacy terminals.
        glyph = ""
        try:
            if signed_delta.startswith("+"):
                glyph = f" {GLYPHS.arrow.up}"
            elif signed_delta.startswith("-"):
                glyph = f" {GLYPHS.arrow.down}"
        except Exception:
            glyph = ""

        # Present counts as 'was -> now (Δ ±N)' which reads naturally.
        message_lines = [
            header,
            f"  - entry count: was {locked_count} → now {new_count} (Δ {signed_delta}{glyph})",
            f"  - snapshot hash: {locked_short} ({locked_hash})",
            f"  - current hash: {current_short} ({current_hash})",
        ]
        drifted.append("\n".join(message_lines))

    return (not drifted, drifted)


def hash_file(path: Path) -> str:
    """Return a stable sha256 hex digest of *path*'s content, prefixed with 'sha256:'."""
    h = hashlib.sha256(path.read_bytes())
    return f"sha256:{h.hexdigest()}"


def _compute_inputs_hash(inputs_globs: list[str], repo_root: Path) -> str | None:
    """Return a combined SHA-256 hash of all files matching *inputs_globs*.

    Files are sorted by path for determinism. Returns ``None`` when no globs
    are provided or no files match — callers should omit the key rather than
    storing ``None``.
    """
    if not inputs_globs:
        return None
    matched: list[Path] = []
    for pattern in inputs_globs:
        matched.extend(repo_root.glob(pattern))
    files = sorted(set(f for f in matched if f.is_file()))
    if not files:
        return None
    combined = hashlib.sha256()
    for f in files:
        # Include relative path as a boundary marker so that different file
        # splits with identical concatenated content produce different hashes
        # (e.g. files ["ab","c"] vs ["a","bc"] would otherwise collide).
        combined.update(str(f.relative_to(repo_root)).encode())
        combined.update(b"\x00")
        combined.update(f.read_bytes())
        combined.update(b"\x00")
    return f"sha256:{combined.hexdigest()}"


def artifact_inputs_hashes(
    artifact_targets: list[dict[str, Any]], repo_root: Path
) -> list[str | None]:
    """Return the combined ``inputs`` hash of each artifact target, in order.

    An entry is ``None`` when the target has no ``inputs`` or none match a file.
    Comparing two results shows which targets' inputs changed in between.
    """
    return [
        _compute_inputs_hash(target.get("inputs", []), repo_root) for target in artifact_targets
    ]


def build_artifacts_lock(
    artifact_targets: list[dict[str, Any]],
    repo_root: Path,
) -> dict[str, Any]:
    """Construct an artifact integrity lock from configured target globs.

    Each entry in *artifact_targets* must have a ``path`` key (glob pattern
    relative to *repo_root*) and an optional ``description`` string.  Every
    file matched by the glob is hashed with SHA-256 and recorded.

    When a target includes an ``inputs`` list of glob patterns, the combined
    hash of all matching input files is stored in a ``[targets]`` section
    keyed by the target's ``path``.  This enables ``--check`` to detect
    source-vs-output staleness.
    """
    ts = now_utc()
    result: dict[str, Any] = {
        "meta": {
            "generated_at": ts,
            "rrt_version": __version__,
        },
        "files": {},
    }
    targets_section: dict[str, Any] = {}
    for target in artifact_targets:
        pattern = str(target.get("path", ""))
        description = str(target.get("description", ""))
        inputs_globs: list[str] = target.get("inputs", [])  # type: ignore[assignment]
        inputs_hash = _compute_inputs_hash(inputs_globs, repo_root)
        if inputs_hash is not None:
            targets_section[pattern] = {"inputs_hash": inputs_hash}
        for matched in sorted(repo_root.glob(pattern)):
            if not matched.is_file():
                continue
            rel = str(matched.relative_to(repo_root))
            result["files"][rel] = {
                "hash": hash_file(matched),
                "size": matched.stat().st_size,
                "description": description,
                "updated_at": ts,
            }
    if targets_section:
        result["targets"] = targets_section
    return result


def artifacts_lock_is_current(
    lock_path: Path,
    artifact_targets: list[dict[str, Any]],
    repo_root: Path,
) -> tuple[bool, list[str]]:
    """Compare current artifact hashes against the artifacts lockfile.

    Drifts on: hash mismatch, file tracked in lock but now missing, file
    matched by a target but not yet in the lock, input files changed since the
    lock was written, or a target's glob matching zero files with no
    ``command`` configured to generate them (otherwise ``--check --strict``
    would vacuously pass over an empty integrity set).

    Returns ``(is_current, list_of_drift_messages)``.
    """
    current = read_lock(lock_path)
    locked_files: dict[str, Any] = current.get("files", {})
    locked_targets: dict[str, Any] = current.get("targets", {})

    drifted: list[str] = []
    seen_paths: set[str] = set()

    for target in artifact_targets:
        pattern = str(target.get("path", ""))
        inputs_globs: list[str] = target.get("inputs", [])  # type: ignore[assignment]
        command: list[str] = target.get("command", [])  # type: ignore[assignment]

        # Input-staleness check
        if inputs_globs:
            current_inputs_hash = _compute_inputs_hash(inputs_globs, repo_root)
            stored = locked_targets.get(pattern, {})
            stored_inputs_hash = stored.get("inputs_hash") if stored else None
            if current_inputs_hash is not None and stored_inputs_hash is None:
                drifted.append(
                    f"Input tracking configured but no input hashes in lock"
                    f" (target: {pattern}) — run rrt artifacts --snapshot to initialize"
                )
            elif current_inputs_hash != stored_inputs_hash:
                drifted.append(
                    f"Input files changed since last snapshot"
                    f" (target: {pattern}) — run rrt artifacts --regenerate or --snapshot"
                )

        matched_files = [m for m in sorted(repo_root.glob(pattern)) if m.is_file()]
        if not matched_files and not command:
            drifted.append(
                f"Target matched 0 files and has no command configured to generate"
                f" them (target: {pattern}) — nothing to verify"
            )
        for matched in matched_files:
            rel = str(matched.relative_to(repo_root))
            seen_paths.add(rel)
            locked = locked_files.get(rel)
            if locked is None:
                drifted.append(f"Artifact not in lock (run --snapshot): {rel}")
            else:
                current_hash = hash_file(matched)
                if current_hash != locked.get("hash", ""):
                    drifted.append(f"Artifact hash mismatch (content changed): {rel}")

    for rel in locked_files:
        if rel not in seen_paths and not (repo_root / rel).exists():
            drifted.append(f"Artifact in lock but file missing: {rel}")

    return (not drifted, drifted)


# ---------------------------------------------------------------------------
# Minimal TOML serialiser (stdlib only, no tomli-w dependency)
# ---------------------------------------------------------------------------


_TOML_NAMED_ESCAPES: dict[str, str] = {
    "\\": "\\\\",
    '"': '\\"',
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
}


def _toml_string(value: str) -> str:
    """Render *value* as a valid TOML basic string.

    Backslash, double quote, newline, carriage return and tab use their named
    escapes. Every other control character (below ``0x20`` or ``0x7f``) is
    written as a four-digit hex Unicode escape, so the result always
    round-trips through a TOML parser.
    """
    parts: list[str] = []
    for char in value:
        named = _TOML_NAMED_ESCAPES.get(char)
        if named is not None:
            parts.append(named)
        elif ord(char) < 0x20 or ord(char) == 0x7F:
            parts.append(f"\\u{ord(char):04X}")
        else:
            parts.append(char)
    return f'"{"".join(parts)}"'


def _toml_value(v: Any) -> str:
    match v:
        case bool():
            return "true" if v else "false"
        case int():
            return str(v)
        case float():
            return repr(v)
        case str():
            return _toml_string(v)
        case list():
            items = ", ".join(_toml_value(i) for i in v)
            return f"[{items}]"
        case _:
            raise TypeError(f"Unsupported TOML value type: {type(v)!r}")


def _dict_to_toml(d: dict[str, Any], _prefix: str = "") -> str:
    """Minimal two-level TOML serialiser sufficient for the lock schema."""
    lines: list[str] = []
    tables: list[tuple[str, dict[str, Any]]] = []

    for k, v in d.items():
        if isinstance(v, dict):
            tables.append((k, v))
        else:
            lines.append(f"{k} = {_toml_value(v)}")

    out = "\n".join(lines)

    for table_key, table_val in tables:
        full_key = f"{_prefix}{table_key}" if _prefix else table_key
        # Nested tables (e.g. sources."path/to/file.py")
        nested_tables: list[tuple[str, dict[str, Any]]] = []
        scalars: list[str] = []
        for k, v in table_val.items():
            if isinstance(v, dict):
                nested_tables.append((k, v))
            else:
                scalars.append(f"{k} = {_toml_value(v)}")
        if nested_tables:
            # sources."path" style
            for nt_key, nt_val in nested_tables:
                escaped_key = nt_key.replace("\\", "\\\\").replace('"', '\\"')
                quoted_key = (
                    f'"{escaped_key}"' if not re.fullmatch(r"[A-Za-z0-9_-]+", nt_key) else nt_key
                )
                header = f"[{full_key}.{quoted_key}]"
                if out:
                    out += "\n\n"
                out += header + "\n"
                out += "\n".join(f"{k} = {_toml_value(v)}" for k, v in nt_val.items())
        else:
            header = f"[{full_key}]"
            if out:
                out += "\n\n"
            out += header + "\n"
            out += "\n".join(scalars)

    return out.rstrip() + "\n"


# ---------------------------------------------------------------------------
# Architecture baseline (shrink-only list of accepted `rrt arch check` findings)
# ---------------------------------------------------------------------------


def read_arch_baseline(path: Path) -> list[str] | None:
    """Return the baselined finding ids, or ``None`` when no baseline exists."""
    if not path.exists():
        return None
    baseline = read_lock(path).get("baseline", {})
    findings = baseline.get("findings", []) if isinstance(baseline, dict) else []
    return sorted(str(item) for item in findings)


def arch_baseline_diff(path: Path, findings: list[str]) -> tuple[list[str], list[str]]:
    """Return ``(new, stale)``: findings absent from the baseline, and entries no longer found."""
    recorded = set(read_arch_baseline(path) or [])
    current = set(findings)
    return sorted(current - recorded), sorted(recorded - current)


def arch_baseline_compare(path: Path, findings: list[str]) -> tuple[bool, list[str]]:
    """Return ``(is_current, diffs)`` in the ``*_is_current`` shape.

    Each diff line is ``"new: <id>"`` or ``"stale: <id>"``.
    """
    new, stale = arch_baseline_diff(path, findings)
    diffs = [f"new: {item}" for item in new] + [f"stale: {item}" for item in stale]
    return not diffs, diffs


def write_arch_baseline(path: Path, findings: list[str]) -> bool:
    """Write *findings* as the baseline when the list changed; return whether it wrote.

    The file is never rewritten for an unchanged list, so ``generated_at``
    does not churn. Arrays are written one id per line for reviewable diffs.
    """
    entries = sorted(set(findings))
    if read_arch_baseline(path) == entries:
        return False
    lines = [
        "[meta]",
        f"generated_at = {_toml_value(now_utc())}",
        f"rrt_version = {_toml_value(__version__)}",
        "",
        "[baseline]",
    ]
    if entries:
        lines.append("findings = [")
        lines.extend(f"    {_toml_value(item)}," for item in entries)
        lines.append("]")
    else:
        lines.append("findings = []")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return True

"""Filesystem classification helpers shared by the tree and docs-map renderers."""

from __future__ import annotations

from pathlib import Path


def is_real_dir(path: Path) -> bool:
    """Return whether *path* is a directory itself, not a symlink to one.

    A symlink is a leaf whether or not its target exists, so a walk, a lock
    and a sort order never change with untracked or ignored target state.

    Args:
        path: Path to classify.

    Returns:
        ``True`` for a real directory, ``False`` for a file, a symlink (even to
        a directory) or a missing path.
    """
    return not path.is_symlink() and path.is_dir()

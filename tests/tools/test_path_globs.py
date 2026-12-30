"""Tests for ``tools.path_globs``."""

from __future__ import annotations

import pytest

from repo_release_tools.tools.path_globs import compile_path_glob, matches_any


@pytest.mark.parametrize(
    ("pattern", "path", "matches"),
    [
        ("*.md", "README.md", True),
        ("*.md", "private/notes.md", False),
        ("docs/*", "docs/a.md", True),
        ("docs/*", "docs/internal/a.md", False),
        ("docs/", "docs/internal/a.md", True),
        ("docs/**", "docs/a.md", True),
        ("docs/**", "docs", False),
        ("docs", "docs/a.md", False),
        ("**/*.py", "a.py", True),
        ("**/*.py", "src/deep/a.py", True),
        ("src/**/test_*.py", "src/test_a.py", True),
        ("src/a**z", "src/a/b/z", True),
        ("?.txt", "a.txt", True),
        ("a?b", "a/b", False),
        ("[ab].txt", "b.txt", True),
        ("[!ab].txt", "b.txt", False),
        ("[!ab].txt", "c.txt", True),
        ("a[!x]b", "a/b", False),
        ("[]", "[]", True),
        ("a.b", "axb", False),
        ("LICENSE", "license", False),
        ("a\nb", "a\nb", True),
    ],
)
def test_a_star_stays_inside_one_folder(pattern: str, path: str, matches: bool) -> None:
    assert matches_any(path, ["nothing", pattern]) is matches


def test_an_invalid_range_is_refused() -> None:
    with pytest.raises(ValueError, match="invalid path pattern"):
        compile_path_glob("[z-a]")

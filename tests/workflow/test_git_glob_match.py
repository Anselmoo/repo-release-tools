"""``git.glob_match`` must agree with git's own ``:(top,glob)`` pathspec matching."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from repo_fixtures import init_git_repo

from repo_release_tools.workflow import git

_FILES = (
    "README.md",
    "NOTES.md",
    "tests/test_a.py",
    "tests/unit/test_b.py",
    "tests/unit/deep/test_c.py",
    "docs/guide.md",
    "docs/sub/other.md",
    "docs/sub/README.md",
    ".github/workflows/ci.yml",
    ".github/CODEOWNERS",
    "src/abc.py",
    "src/a/c.py",
    "src/axc.py",
    "src/a/b/c.py",
    "src/a/b/x.py",
    "a/x.py",
    "b/x.py",
    "ab/x.py",
    "c/x.py",
    "a/y/x.py",
    "scripts/run.sh",
    "scripts/nested/run.sh",
    "weird name/file.txt",
    "star*/lit.txt",
    "x y/z",
    "note1.md",
    "9lives.md",
    "caf\u00e9.txt",
    "cafe.txt",
    "notex.md",
    "back\\slash.txt",
    "tab\there.txt",
    "ctl\x01name.txt",
)

_PATTERNS = (
    "tests/**",
    "docs/*.md",
    "**/README.md",
    ".github/**",
    "src/a?c.py",
    "[ab]*/x.py",
    "[!a]*/x.py",
    "[^a]*/x.py",
    "[a-b]/x.py",
    "[[:digit:]]*.md",
    "note[[:alpha:]].md",
    "note[[:bogus:]].md",
    "x[[:blank:]]y/z",
    "[[:graph:]]*.md",
    "[[:cntrl:]]*",
    "caf[[:print:]]*.txt",
    "tab[[:blank:]]here.txt",
    "ctl[[:cntrl:]]name.txt",
    "note[1",
    "note[z-a].md",
    "scripts",
    "scripts/",
    "scripts/*",
    "src/*",
    "src/**/c.py",
    "src/**/x.py",
    "**",
    "**/x.py",
    "*.md",
    "docs/s*",
    "sr?/abc.py",
    "docs/**/README.md",
    "tests/**/test_c.py",
    "weird name",
    "star\\*/lit.txt",
    "back\\\\slash.txt",
    "back[\\\\]slash.txt",
    "src/a**c.py",
    "[]a]*/x.py",
    "caf?.txt",
    "caf??.txt",
    "caf[\u00e9].txt",
    "caf[^a].txt",
    "caf\u00e9.txt",
    "NOTES.m\\",
    "tests/unit/",
    "docs/*/README.md",
)


@pytest.fixture(scope="module")
def tracked(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, list[str]]:
    """Return a git repo holding ``_FILES`` and the list of tracked paths."""
    root = tmp_path_factory.mktemp("glob")
    init_git_repo(root)
    for rel in _FILES:
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            target.write_text("x", encoding="utf-8")
        except OSError:
            continue
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)
    listed = subprocess.run(
        ["git", "ls-files", "-z"], cwd=root, check=True, capture_output=True
    ).stdout
    return root, [name for name in listed.decode().split("\0") if name]


@pytest.mark.parametrize("pattern", _PATTERNS)
def test_glob_match_parity_with_git(tracked: tuple[Path, list[str]], pattern: str) -> None:
    root, paths = tracked
    out = subprocess.run(
        ["git", "ls-files", "-z", "--", f":(top,glob){pattern}"],
        cwd=root,
        check=False,
        capture_output=True,
    )
    expected = {name for name in out.stdout.decode().split("\0") if name}
    actual = {path for path in paths if git.glob_match(path, pattern)}
    assert actual == expected, pattern


def test_glob_match_documented_semantics() -> None:
    assert git.glob_match("tests/a/b.py", "tests/**")
    assert not git.glob_match("tests", "tests/**")
    assert git.glob_match("a/b.md", "**/b.md") and git.glob_match("b.md", "**/b.md")
    assert not git.glob_match("src/a/b.py", "src/*")
    assert git.glob_match("docs/a.md", "docs") and git.glob_match("docs/a.md", "docs/")
    assert not git.glob_match("docs2/a.md", "docs")
    assert git.glob_match("new\nline/x.py", "new?line/*.py")


def test_glob_match_handles_names_that_are_not_valid_utf8() -> None:
    name = os.fsdecode(b"dir/caf\xe9.txt")
    assert git.glob_match(name, "dir/caf?.txt")
    assert git.glob_match(name, "dir/*")

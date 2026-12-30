"""A small publish review and real repositories to publish. Holds no tests itself."""

from __future__ import annotations

import os
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from repo_fixtures import init_git_repo

from repo_release_tools.publish.models import PublishedState, Review, SnapshotSpec

COMMIT = "c" * 40
DIGEST = "0123abcd" + "e" * 56


def make_review(*, commit: str = COMMIT, message: str = "Release 1.0", **fields: Any) -> Review:
    """Return a review of target ``mirror`` without changes, with *fields* replaced."""
    spec = SnapshotSpec(
        target="mirror",
        remote_url="https://example.com/o/mirror.git",
        branch="main",
        message=message,
        identity="Ann <ann@example.com>",
        commit=commit,
        tree="d" * 40,
        files={},
    )
    review = Review(spec, PublishedState(), (), (), (), (), (), (), DIGEST)
    return replace(review, **fields)


CONFIRM = "--yes-i-know-this-overwrites-remote-history"
_IDENTITY_VARIABLES = (
    "GIT_AUTHOR_NAME",
    "GIT_AUTHOR_EMAIL",
    "GIT_COMMITTER_NAME",
    "GIT_COMMITTER_EMAIL",
)


def isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the user's git configuration and the CI this suite runs in out of a test."""
    empty = tmp_path / "gitconfig"
    empty.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "0")
    for name in _IDENTITY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    for name in list(os.environ):
        if name == "CI" or name.startswith(("CI_", "GITHUB_", "GITLAB_", "GH_")):
            monkeypatch.delenv(name)


def run_git(root: Path, *args: str) -> str:
    """Run git in *root* and return its output."""
    result = subprocess.run(["git", *args], cwd=root, capture_output=True, check=True)
    return result.stdout.decode().strip()


class PublishRepo:
    """A repository with the publish target ``mirror`` and a bare mirror next to it.

    ``internal/`` is excluded from the target.

    Attributes:
        root: The source repository, on ``main`` with one commit.
        mirror: The bare mirror.
    """

    def __init__(self, tmp_path: Path, *, gate: str = "", more: str = "") -> None:
        """Create both repositories.

        Args:
            tmp_path: Directory for them.
            gate: TOML lines that are added to the table of the target.
            more: TOML that is added after it.
        """
        self.root, self.mirror = tmp_path / "source", tmp_path / "mirror.git"
        self.root.mkdir()
        self.bare(self.mirror)
        init_git_repo(self.root, branch="main")
        self.configure(gate, more)
        self.commit(
            {
                "sub/open.txt": "committed\n",
                "internal/plain.txt": "private\n",
                "internal/geheim-ä.txt": "private\n",
            }
        )

    @staticmethod
    def bare(path: Path) -> Path:
        """Create an empty bare repository."""
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(path)], check=True)
        return path

    def configure(self, gate: str = "", more: str = "") -> None:
        """Write the rrt configuration."""
        self.write(
            {
                "pyproject.toml": f"""[project]
name = "demo"
version = "1.0.0"

[[tool.rrt.version_targets]]
path = "pyproject.toml"
kind = "pep621"

[tool.rrt.publish_targets.mirror]
remote = "{self.mirror.as_posix()}"
exclude = ["internal/*"]
{gate}
{more}
"""
            }
        )

    def write(self, files: dict[str, str | bytes]) -> None:
        """Write files into the work tree."""
        for name, content in files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content.encode() if isinstance(content, str) else content)

    def commit(self, files: dict[str, str | bytes] | None = None) -> str:
        """Write *files*, commit everything and return the commit."""
        self.write(files or {})
        self.git("add", "-A")
        self.git("commit", "-q", "--no-verify", "-m", "change")
        return self.git("rev-parse", "HEAD")

    def git(self, *args: str) -> str:
        """Run git in the source repository."""
        return run_git(self.root, *args)

    def published(self, branch: str = "main") -> list[str]:
        """Return the paths on the mirror; empty when *branch* does not exist."""
        if not run_git(self.mirror, "for-each-ref", f"refs/heads/{branch}"):
            return []
        names = run_git(self.mirror, "ls-tree", "-r", "-z", "--name-only", branch)
        return [name for name in names.split("\0") if name]

    def state(self) -> tuple[str, ...]:
        """Return what a publish must not touch: refs, checkout, index and work tree."""
        return (
            self.git("for-each-ref", "refs/heads", "refs/tags", "refs/remotes"),
            self.git("rev-parse", "--abbrev-ref", "HEAD"),
            self.git("ls-files", "--stage"),
            self.git("status", "--porcelain"),
            self.git("stash", "list"),
        )

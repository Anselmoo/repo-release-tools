"""Tests for the release channel of a version."""

from __future__ import annotations

import pytest

from repo_release_tools.version.channel import classify


@pytest.mark.parametrize(
    ("version", "channel"),
    [
        # final: X.Y.Z or a calendar version, optionally with build metadata
        ("1.2.0", "final"),
        ("0.0.0", "final"),
        ("1.2.0+build.5", "final"),
        ("2026.5.15", "final"),
        ("2026.05", "final"),
        ("2026.05.15", "final"),
        ("2026.05.15.3", "final"),
        ("2026.05.15+build.5", "final"),
        # post
        ("1.2.0.post1", "post"),
        ("1.2.0-post.1", "post"),
        ("1.2.0.post0", "post"),
        ("2026.05.15.post1", "post"),
        # pre-release
        ("1.2.0-rc.1", "prerelease"),
        ("1.2.0rc1", "prerelease"),
        ("1.2.0a0", "prerelease"),
        ("1.2.0-beta", "prerelease"),
        ("1.2.0-nightly", "prerelease"),
        ("1.2.0-develop", "prerelease"),
        ("1.2.0rc1.post1", "prerelease"),
        ("2026.05.15-rc.1", "prerelease"),
        ("2026.05rc1", "prerelease"),
        # dev, which wins over every other marker
        ("1.2.0.dev3", "dev"),
        ("1.2.0-dev", "dev"),
        ("1.2.0-dev.4", "dev"),
        ("1.2.0-DEV4", "dev"),
        ("1.2.0-0.dev.3", "dev"),
        ("1.2.0rc1.dev2", "dev"),
        ("1.2.0-rc.1.dev2", "dev"),
        ("1.2.0.post1.dev2", "dev"),
        ("1.2.0a0.dev1", "dev"),
        ("2026.05.15.dev1", "dev"),
        ("2026.05.15-rc.1.dev2", "dev"),
        # everything else is unknown, so nothing is published
        ("", None),
        ("latest", None),
        ("v1.2.0", None),
        ("v2026.05.15", None),
        ("1", None),
        ("1.2", None),
        ("1.2rc1", None),
        ("1.2.3.4", None),
        ("01.2.0", None),
        ("24.04", None),
        ("1!1.2.0", None),
        ("2026.05.15-nightly", None),
        ("2026.05.15-1", None),
        # SemVer reads a pre-release here, PyPI a post release
        ("1.2.0-1", None),
        ("1.2.0-post1", None),
        ("1.2.0-r1", None),
        ("1.2.0-rev.2", None),
        ("2026.05.15.r1", None),
        ("2026.05.15.post", None),
        ("1.2.0 ", None),
        ("1.2.0\n", None),
        ("2026.05.15\n", None),
        ("1.2.0-rc.1 x", None),
        ("١.2.0", None),
    ],
)
def test_classify(version: str, channel: str | None) -> None:
    assert classify(version) == channel

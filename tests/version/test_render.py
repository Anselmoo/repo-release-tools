"""Tests for the per-format version spellings in version/render.py (issue #271 F25)."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from repo_release_tools.version.render import render_oci_tag, render_pep440, render_semver


@pytest.mark.parametrize(
    ("version", "semver", "pep440", "oci"),
    [
        ("1.19.0", "1.19.0", "1.19.0", "1.19.0"),
        ("1.19.0-rc.1", "1.19.0-rc.1", "1.19.0rc1", "1.19.0-rc.1"),
        ("1.19.0rc1", "1.19.0-rc.1", "1.19.0rc1", "1.19.0-rc.1"),
        ("1.19.0b2", "1.19.0-beta.2", "1.19.0b2", "1.19.0-beta.2"),
        ("1.19.0.dev4", "1.19.0-0.dev.4", "1.19.0.dev4", "1.19.0-0.dev.4"),
        ("1.19.0-dev.4", "1.19.0-dev.4", "1.19.0.dev4", "1.19.0-dev.4"),
        ("1.19.0.post1", "1.19.0.post1", "1.19.0.post1", "1.19.0.post1"),
        ("1.19.0+build.5", "1.19.0+build.5", "1.19.0+build.5", "1.19.0-build.5"),
        ("2026.05.15", "2026.05.15", "2026.05.15", "2026.05.15"),
        ("2026.05", "2026.05", "2026.05", "2026.05"),
        ("nightly+7", "nightly+7", "nightly+7", "nightly-7"),
    ],
)
def test_each_format_gets_its_own_spelling(
    version: str, semver: str, pep440: str, oci: str
) -> None:
    """One version, three spellings; what does not parse stays verbatim except '+' in a tag."""
    assert render_semver(version) == semver
    assert render_pep440(version) == pep440
    assert render_oci_tag(version) == oci


@pytest.mark.parametrize("render", [render_semver, render_pep440, render_oci_tag])
@pytest.mark.parametrize(
    "version", ["1.2.3", "1.2.3-rc.1", "1.2.3a4.dev5", "1.2.3.post6", "1.2.3+b.7", "2026.05.15"]
)
def test_rendering_twice_changes_nothing(render: Callable[[str], str], version: str) -> None:
    """Every renderer is idempotent, so a rerun of a release step is a no-op."""
    assert render(render(version)) == render(version)


def test_label_without_a_pep440_spelling_is_an_error() -> None:
    """A version PyPI can never carry is refused instead of being written verbatim."""
    with pytest.raises(RuntimeError, match=r"1\.2\.0-nightly.*no PEP 440 spelling"):
        render_pep440("1.2.0-nightly")


def test_render_tag_version() -> None:
    from repo_release_tools.version.render import render_tag_version

    assert render_tag_version("1.2.0-rc.1", "pep440") == "1.2.0rc1"
    assert render_tag_version("1.2.0rc1", "semver") == "1.2.0-rc.1"
    assert render_tag_version("1.2.0rc1", None) == "1.2.0rc1"

"""Tests for the pin engine in version/targets.py (issue #271 finding F24)."""

from __future__ import annotations

import itertools
from pathlib import Path

import pytest

from repo_release_tools.config import PinTarget
from repo_release_tools.version.semver import Version
from repo_release_tools.version.targets import (
    expected_pin,
    find_pins,
    find_stale_pin,
    pins_frozen,
    replace_pin_in_file,
    replace_pins,
)

# The shape every pin pattern in this repository's own config has.
PATTERN = r"(Anselmoo/repo-release-tools(?:/[\w.-]+)*@v)(\d+\.\d+\.\d+)()"
PREFIX = "uses: Anselmoo/repo-release-tools@v"
CORRUPTED = "1.19.0-rc.2-rc.1"


def _suffixes(spelling: str) -> list[str]:
    """Return every suffix rrt writes after ``1.2.3`` in one *spelling*."""
    labels = (None, "alpha.1", "beta.2", "rc.10", "alpha", "beta", "rc", "alpha.0", "dev.7")
    suffixes: set[str] = set()
    for pre, dev, post, build in itertools.product(
        labels, (None, 0, 12), (None, 1), (None, "build.5", "b2")
    ):
        try:
            version = Version(1, 2, 3, pre=pre, dev=dev, post=post, build=build)
            text = str(version) if spelling == "semver" else version.to_pep440()
        except ValueError:
            continue  # rrt cannot write this combination in this spelling
        suffixes.add(text.removeprefix("1.2.3"))
    return sorted(suffixes)


SPELLED = [(kind, suffix) for kind in ("semver", "pep440") for suffix in _suffixes(kind)]


def test_spelling_table_holds_the_shapes_the_grammar_must_cover() -> None:
    """Guards the generated table against silently shrinking."""
    spelled = {suffix for _, suffix in SPELLED}
    assert {
        "",
        "-rc.10",
        "rc10",
        "-0.dev.12",
        ".dev12",
        "-alpha.0.dev.12",
        "a1.dev12",
        ".post1",
        ".post1.dev0",
        "+build.5",
        "-beta",
    } <= spelled


@pytest.mark.parametrize("tail", ["", "\n", ".", ". Then", ")", "`", " and", '"', ", v2"])
@pytest.mark.parametrize(("kind", "suffix"), SPELLED)
def test_every_spelling_round_trips_to_a_final(kind: str, suffix: str, tail: str) -> None:
    """A pin in any spelling is found in full and becomes a final without residue."""
    text = f"{PREFIX}1.2.3{suffix}{tail}"
    assert [pin.version for pin in find_pins(text, PATTERN)] == [f"1.2.3{suffix}"]
    assert replace_pins(text, PATTERN, "1.3.0") == f"{PREFIX}1.3.0{tail}"


@pytest.mark.parametrize("kind", ["semver", "pep440"])
def test_residue_of_any_two_spellings_is_healed(kind: str) -> None:
    """Old bumps wrote the new suffix in front of the old one; both disappear."""
    for new, old in itertools.product(_suffixes(kind), repeat=2):
        text = f"{PREFIX}1.2.3{new}{old}."
        assert replace_pins(text, PATTERN, "1.3.0") == f"{PREFIX}1.3.0.", (new, old)


@pytest.mark.parametrize("tail", ["_amd64.deb", "-py3-none-any.whl", ".tar.gz", "_x"])
def test_suffix_inside_a_file_name_is_part_of_the_pin(tail: str) -> None:
    """``app-1.2.3-rc.1_amd64.deb`` pins 1.2.3-rc.1, not 1.2.3."""
    pattern = r"(app-)(\d+\.\d+\.\d+)()"
    text = f"app-1.2.3-rc.1{tail}"
    assert find_stale_pin(text, pattern, "1.2.3", "final-only") == "1.2.3-rc.1"
    assert replace_pins(text, pattern, "1.3.0") == f"app-1.3.0{tail}"


@pytest.mark.parametrize(
    "tail",
    [
        ".",
        "-and",
        "-a1b2c3",
        "-rc-notes",
        "-rc1x",
        "-0.dev.1x",
        "-beta-users",
        "-beta.md",
        "-0",
        "-linux",
        "_1",
        "x",
        "+",
        "+ later",
        "/README.md",
        ".md",
        "-post",
    ],
)
def test_text_that_is_no_version_suffix_stays(tail: str) -> None:
    """Prose, words and suffixes running on into more alphanumerics are kept."""
    text = f"{PREFIX}1.2.3{tail}"
    assert replace_pins(text, PATTERN, "1.3.0") == f"{PREFIX}1.3.0{tail}"


@pytest.mark.parametrize("tail", [".", "-and", " later"])
def test_word_after_a_numbered_suffix_stays(tail: str) -> None:
    assert replace_pins(f"{PREFIX}1.2.3-rc.1{tail}", PATTERN, "1.3.0") == f"{PREFIX}1.3.0{tail}"


@pytest.mark.parametrize(
    ("pinned", "pattern"),
    [
        ("2026.05.15.1", PATTERN),
        ("2026.05.15.2.1", PATTERN),
        ("2026.5.15.3", PATTERN),
        ("2026.05.15", PATTERN),
        ("2026.05.2", r"(@v)(\d{4}\.\d{2})()"),
    ],
)
def test_calver_micro_counter_belongs_to_the_pin(pinned: str, pattern: str) -> None:
    """A same-day micro counter must not survive the next CalVer bump."""
    text = f"{PREFIX}{pinned}."
    assert [pin.version for pin in find_pins(text, pattern)] == [pinned]
    assert replace_pins(text, pattern, "2026.05.16") == f"{PREFIX}2026.05.16."


def test_fourth_number_after_a_semver_core_is_not_a_micro_counter() -> None:
    assert find_pins(f"{PREFIX}1.2.3.4", PATTERN)[0].version == "1.2.3"


def test_non_empty_or_detached_suffix_group_ends_the_version() -> None:
    """Only an empty group 3 right after group 2 leaves the suffix to rrt."""
    assert replace_pins('v="1.2.3-rc.1"', r'(v=")([^"]+)(")', "1.3.0") == 'v="1.3.0"'
    text = "v1.2.3-rc.1 end"
    assert find_pins(text, r"(v)(\d+\.\d+\.\d+)(-rc)")[0].version == "1.2.3"
    assert find_pins(text, r"(v)(\d+\.\d+\.\d+).*()")[0].version == "1.2.3"


def test_match_inside_a_previous_pins_suffix_is_part_of_that_pin() -> None:
    text = "1.2.3+4.5.6 and 7.8.9"
    pattern = r"()(\d+\.\d+\.\d+)()"
    assert [pin.version for pin in find_pins(text, pattern)] == ["1.2.3+4.5.6", "7.8.9"]
    assert replace_pins(text, pattern, "9.0.0") == "9.0.0 and 9.0.0"


def test_optional_version_group_that_did_not_match_is_no_pin() -> None:
    assert find_pins("app", r"(app)(\d+)?()") == []


def test_legacy_double_escaped_pattern_still_matches() -> None:
    assert replace_pins("v1.2.3-rc.1", r"(v)(\\d+\\.\\d+\\.\\d+)()", "1.2.3") == "v1.2.3"


def test_replace_pin_in_file_heals_a_corrupted_pin_at_the_final(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``@v1.19.0-rc.2-rc.1`` is not "already at 1.19.0"."""
    path = tmp_path / "README.md"
    path.write_text(f"{PREFIX}{CORRUPTED}\n", encoding="utf-8")
    replace_pin_in_file(PinTarget(path, PATTERN), "1.19.0", dry_run=False)
    assert path.read_text(encoding="utf-8") == f"{PREFIX}1.19.0\n"
    assert "already at" not in capsys.readouterr().out


def test_replace_pin_in_file_looks_past_a_current_first_pin(tmp_path: Path) -> None:
    path = tmp_path / "README.md"
    path.write_text(f"{PREFIX}1.19.0\n{PREFIX}1.18.0\n", encoding="utf-8")
    replace_pin_in_file(PinTarget(path, PATTERN), "1.19.0", dry_run=False)
    assert path.read_text(encoding="utf-8") == f"{PREFIX}1.19.0\n{PREFIX}1.19.0\n"


@pytest.mark.parametrize(
    ("version", "frozen"),
    [
        ("1.19.0", False),
        ("1.19.0-rc.1", True),
        ("1.19.0rc1", True),
        ("1.19.0-0.dev.1", True),
        ("1.19.0.dev1", True),
        ("1.19.0-nightly", True),
        ("1.19.0+build.5", False),
        ("1.19.0.post1", False),
        ("1.19.0.post1.dev1", True),
        ("2026.05.15", False),
        ("2026.5.15", False),
        ("2026.05", False),
        ("2026.05.15.1", False),
        ("not-a-version", False),
        ("", False),
    ],
)
def test_pins_frozen_only_for_pre_releases_under_final_only(version: str, frozen: bool) -> None:
    """Post, CalVer and unparsable versions count as final; none of them raises."""
    assert pins_frozen(version, "final-only") is frozen
    assert pins_frozen(version, "all") is False


@pytest.mark.parametrize(
    ("canonical", "pinned", "policy", "stale"),
    [
        # final canonical: only the exact version is current, under either policy
        ("1.19.0", "1.19.0", "final-only", False),
        ("1.19.0", "1.18.0", "final-only", True),
        ("1.19.0", CORRUPTED, "final-only", True),
        ("1.19.0", "1.19.0-rc.1", "final-only", True),
        ("1.19.0", "1.18.0", "all", True),
        # pre-release canonical, pins follow every bump
        ("1.19.0-rc.2", "1.19.0-rc.2", "all", False),
        ("1.19.0-rc.2", "1.18.0", "all", True),
        ("1.19.0-rc.2", "1.19.0-rc.1", "all", True),
        # pre-release canonical, pins follow finals
        ("1.19.0-rc.2", "1.19.0-rc.2", "final-only", False),
        ("1.19.0-rc.2", "1.18.0", "final-only", False),
        ("1.19.0-rc.2", "1.18.0.post1", "final-only", False),
        ("1.19.0-rc.2", "1.19.0-rc.1", "final-only", True),
        ("1.19.0-rc.2", "1.18.0-rc.1", "final-only", True),
        ("1.19.0-rc.2", "1.19.0", "final-only", True),
        ("1.19.0-rc.2", "1.20.0", "final-only", True),
        ("1.19.0-rc.2", CORRUPTED, "final-only", True),
        # CalVer
        ("2026.05.15", "2026.05.15", "final-only", False),
        ("2026.05.15", "2026.05.14", "final-only", True),
        ("2026.05.15.1", "2026.05.15", "final-only", True),
    ],
)
def test_find_stale_pin_decision_table(
    canonical: str, pinned: str, policy: str, stale: bool
) -> None:
    expected = pinned if stale else None
    assert find_stale_pin(f"{PREFIX}{pinned}", PATTERN, canonical, policy) == expected


def test_find_stale_pin_reports_the_first_stale_pin_of_all_matches() -> None:
    text = f"{PREFIX}1.19.0\n{PREFIX}1.17.0\n{PREFIX}1.16.0\n"
    assert find_stale_pin(text, PATTERN, "1.19.0", "all") == "1.17.0"


def test_expected_pin_names_what_the_policy_wants() -> None:
    assert expected_pin("1.19.0", "final-only") == "1.19.0"
    assert expected_pin("1.19.0-rc.1", "all") == "1.19.0-rc.1"
    assert expected_pin("1.19.0-rc.1", "final-only") == "a final release before 1.19.0-rc.1"

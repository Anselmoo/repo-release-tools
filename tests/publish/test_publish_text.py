"""Tests for the escaping shared by the terminal and the review page."""

from __future__ import annotations

import sys
import unicodedata

import pytest

from repo_release_tools.publish.text import visible


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("", ""),
        ("docs/Prüfung 1.md", "docs/Prüfung 1.md"),
        ("a\nb\rc\td", r"a\nb\rc\td"),
        ("\x1b[2Jx\x7f\x9b", r"\x1b[2Jx\x7f\x9b"),
        ("evil\u202egnp.exe", r"evil\u202egnp.exe"),
        ("\u2066a\u2069\u200b\ufeff", r"\u2066a\u2069\u200b\ufeff"),
        ("a\u00a0b\u3164c\ufe0f\U000e0100", r"a\xa0b\u3164c\ufe0f\U000e0100"),
        ("bad\udcff", r"bad\udcff"),
    ],
)
def test_visible(text: str, shown: str) -> None:
    assert visible(text) == shown


def test_visible_can_keep_layout_characters() -> None:
    assert visible("\ta\n\x1b", keep="\n\t") == "\ta\n\\x1b"


def test_no_character_that_moves_or_hides_text_survives() -> None:
    everything = "".join(map(chr, range(sys.maxunicode + 1)))
    left = {unicodedata.category(char) for char in visible(everything)}
    assert not left & {"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"}

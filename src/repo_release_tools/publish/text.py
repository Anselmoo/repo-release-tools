"""Make text from a repository safe to look at. No I/O."""

from __future__ import annotations

import re

_INVISIBLE_RE = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\ufe00-\ufe0f\uffa0\U000e0100-\U000e01ef]"
)


def visible(text: str, *, keep: str = "") -> str:
    r"""Return *text* with every character spelled out that hides or moves other text.

    That covers control characters, bidirectional overrides, zero-width characters,
    unusual spaces and undecodable bytes. Letters such as umlauts stay as they are.

    Args:
        text: Any text, such as a file name or a matched line.
        keep: Characters to leave alone, such as a newline inside a ``<pre>``.

    >>> visible("evil\u202egnp.exe")
    'evil\\u202egnp.exe'
    """
    return "".join(
        char
        if char in keep or (char.isprintable() and not _INVISIBLE_RE.match(char))
        else char.encode("unicode_escape").decode("ascii")
        for char in text
    )

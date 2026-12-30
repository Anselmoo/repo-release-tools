"""Path globs in which ``*`` stays inside one folder.

``fnmatch`` lets ``*`` cross ``/``, so ``*.md`` also matches ``private/notes.md``. That is
harmless in a list of things to leave out and dangerous in a list of things to publish.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from functools import lru_cache

_TOKEN_RE = re.compile(
    r"/\*\*$|\*\*/|\*\*|\*|\?|\[(?P<negate>!?)(?P<set>\]?[^\]/]*)\]|.", re.DOTALL
)


def _token(match: re.Match[str]) -> str:
    """Return the regular expression for one token of a glob."""
    text = match[0]
    if match["set"]:
        body = re.sub(r"([\\^\[\]&~|])", r"\\\1", match["set"])
        return f"(?!/)[{'^' if match['negate'] else ''}{body}]"
    fixed = {"/**": "/.+", "**/": "(?:[^/]+/)*", "**": ".*", "*": "[^/]*", "?": "[^/]"}
    return fixed.get(text) or re.escape(text)


@lru_cache(maxsize=512)
def compile_path_glob(pattern: str) -> re.Pattern[str]:
    """Return the regular expression of a repo-relative, case-sensitive glob.

    ``*``, ``?`` and ``[...]`` match inside one folder and ``**`` any number of folders. A
    pattern that ends in ``/`` means everything below that folder.

    >>> bool(compile_path_glob("*.md").fullmatch("docs/a.md"))
    False
    >>> bool(compile_path_glob("docs/").fullmatch("docs/deep/a.md"))
    True

    Raises:
        ValueError: When the pattern holds an invalid range such as ``[z-a]``.
    """
    text = pattern + "**" if pattern.endswith("/") else pattern
    try:
        return re.compile(_TOKEN_RE.sub(_token, text), re.DOTALL)
    except re.error as exc:
        raise ValueError(f"invalid path pattern {pattern!r}: {exc}") from exc


def matches_any(path: str, patterns: Iterable[str]) -> bool:
    """Return whether one of *patterns* matches the whole of *path*."""
    return any(compile_path_glob(pattern).fullmatch(path) for pattern in patterns)

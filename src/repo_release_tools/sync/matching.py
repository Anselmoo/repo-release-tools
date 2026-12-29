"""Compare a version with the spelling a registry stores it in.

A registry may rewrite the version it receives. PyPI normalises to PEP 440, NuGet
lowercases, and Packagist keeps the ``v`` of the git tag. :func:`same_version`
applies those rules to both sides and then compares parsed
:class:`~repo_release_tools.version.semver.Version` values. Build metadata counts.
A version that does not parse, such as a calendar version, is compared as text.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from repo_release_tools.version.semver import Version

_RELEASE_RE = re.compile(r"^((?:\d+!)?)(\d+(?:\.\d+)*)")


def _normalise_release(match: re.Match[str]) -> str:
    """Return a release segment as PEP 440 compares it, with at least three parts.

    Leading zeros of a part and trailing zero parts do not count, so ``24.1``,
    ``24.01.0`` and ``24.1.0.0`` all become ``24.1.0``.
    """
    parts = [part.lstrip("0") or "0" for part in match[2].split(".")]
    parts += ["0"] * (3 - len(parts))
    while len(parts) > 3 and parts[-1] == "0":
        parts.pop()
    return match[1] + ".".join(parts)


def _version_key(raw: str, provider: str) -> Version | str:
    """Return the comparison key of *raw* under the spelling rules of *provider*."""
    text = raw.strip()
    spellings: tuple[str, ...] = ("any",)
    match provider:
        case "pypi":
            text = _RELEASE_RE.sub(_normalise_release, text)
            spellings = ("pep440", "any")
        case "nuget":
            text = text.lower()
        case "packagist":
            text = text.removeprefix("v")
    for spelling in spellings:
        try:
            return Version.parse(text, spelling=spelling)
        except ValueError:
            continue
    return text


def same_version(left: str, right: str, provider: str) -> bool:
    """Return whether *left* and *right* name one version on *provider*."""
    return _version_key(left, provider) == _version_key(right, provider)


def find_version(wanted: str, published: Iterable[str], provider: str) -> str | None:
    """Return the entry of *published* that is *wanted*, in the registry's spelling."""
    return next((item for item in published if same_version(wanted, item, provider)), None)

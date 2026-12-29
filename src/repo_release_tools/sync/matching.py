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

_RELEASE_RE = re.compile(r"^\d+(?:\.\d+)*")


def _strip_leading_zeros(match: re.Match[str]) -> str:
    """Return a dotted release segment without leading zeros, as PEP 440 spells it."""
    return ".".join(part.lstrip("0") or "0" for part in match.group().split("."))


def _version_key(raw: str, provider: str) -> Version | str:
    """Return the comparison key of *raw* under the spelling rules of *provider*."""
    text = raw.strip()
    spellings: tuple[str, ...] = ("any",)
    match provider:
        case "pypi":
            text = _RELEASE_RE.sub(_strip_leading_zeros, text)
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

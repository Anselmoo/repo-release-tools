"""Compare a version with the spelling a registry stores it in.

A registry may rewrite the version it receives. PyPI normalises to PEP 440, NuGet
lowercases, and Packagist keeps the ``v`` of the git tag. :func:`same_version`
applies those rules to both sides and then compares parsed
:class:`~repo_release_tools.version.semver.Version` values. Build metadata counts.
A version that does not parse, such as a calendar version, is compared as text.

Files of one repository have no registry in common. The functions from
:func:`same_in_any_spelling` on therefore accept every spelling that rrt writes.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import replace

from repo_release_tools.version.semver import Version

_RELEASE_RE = re.compile(r"^((?:\d+!)?)(\d+(?:\.\d+)*)")
_DEV_SUFFIX_RE = re.compile(r"\.dev\d+$")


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


def _readings(version: str) -> frozenset[Version | str]:
    """Return the values *version* can stand for: its PEP 440 and its SemVer reading.

    The two differ for a dev release of a pre-release. ``1.2.0-rc.1.dev.0`` is
    ``rc1.dev0`` in PEP 440, but rrt also writes it for ``1.2.0rc2.dev0``.
    """
    return frozenset({_version_key(version, "pypi"), _version_key(version, "")})


def same_in_any_spelling(left: str, right: str) -> bool:
    """Return whether *left* and *right* name one version in some spelling.

    ``1.2.0rc1`` equals ``1.2.0-rc.1``, and ``2026.05.15`` equals ``2026.5.15``.
    """
    return not _readings(left).isdisjoint(_readings(right))


def _dev_bases(version: str) -> frozenset[Version | str]:
    """Return what *version* is a dev build of, per reading; empty when it is none."""
    bases: set[Version | str] = set()
    for reading in _readings(version):
        if isinstance(reading, str):
            stripped = _DEV_SUFFIX_RE.sub("", reading)
            if stripped != reading:
                bases.add(stripped)
        elif reading.dev is not None:
            bases.add(replace(reading, dev=None))
    return frozenset(bases)


def is_dev_build(version: str) -> bool:
    """Return whether *version* carries a dev suffix in any spelling."""
    return bool(_dev_bases(version))


def is_dev_build_of(version: str, base: str) -> bool:
    """Return whether *version* is *base* with a dev suffix, such as ``1.2.0.dev42``.

    That is what ``rrt ci-version`` makes of a base version.
    """
    return not _dev_bases(version).isdisjoint(_readings(base))


def same_dev_base(left: str, right: str) -> bool:
    """Return whether both are dev builds that differ in their dev number at most."""
    return not _dev_bases(left).isdisjoint(_dev_bases(right))

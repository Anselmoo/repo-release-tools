"""Decide which release channel a version belongs to.

The channel says what a tag may publish: a final or post release goes everywhere, a
pre-release never moves ``latest``, and a dev build is not published at all.
:func:`classify` fails closed. A version that it does not know has no channel, so a
caller publishes nothing instead of treating the version as final.
"""

from __future__ import annotations

import re
from typing import Literal

from repo_release_tools.version.calver import CalVersion
from repo_release_tools.version.pep440 import _PEP440_RE
from repo_release_tools.version.semver import Version

Channel = Literal["final", "post", "prerelease", "dev"]

_ALLOWED_RE = re.compile(r"[0-9A-Za-z.+_-]+")
_DEV_IDENTIFIER_RE = re.compile(r"dev\d*", re.IGNORECASE)


def classify(version: str) -> Channel | None:
    """Return the channel of *version*, or ``None`` when it is not a known form.

    * ``final``: ``X.Y.Z`` or a calendar version such as ``2026.05.15``, with or
      without build metadata
    * ``post``: a final release followed by ``.postN``
    * ``prerelease``: any pre-release label, also an unknown one (``1.2.0-nightly``)
    * ``dev``: any dev marker, even next to another one (``1.2.0rc1.dev2``)

    A tag prefix or surrounding whitespace makes the version unknown. So does a form
    that SemVer reads as a pre-release and PEP 440 as a post release (``1.2.0-1``).
    """
    if _ALLOWED_RE.fullmatch(version) is None:
        return None
    try:
        parsed = Version.parse(version)
    except ValueError:
        return _classify_markers(version)
    identifiers = (parsed.pre or "").split(".")
    if parsed.is_dev_release() or any(map(_DEV_IDENTIFIER_RE.fullmatch, identifiers)):
        return "dev"
    if parsed.is_pre_release():
        pep440 = _PEP440_RE.match(version)
        # PyPI would hand 1.2.0-1 out as the post release 1.2.0.post1.
        ambiguous = pep440 is not None and pep440["post"] and not pep440["pre"]
        return None if ambiguous else "prerelease"
    return "post" if parsed.is_post_release() else "final"


def _classify_markers(version: str) -> Channel | None:
    """Classify a string that :class:`Version` refuses by its PEP 440 markers.

    This covers zero-padded calendar versions and PEP 440 forms without a SemVer
    counterpart (``1.2.0.post0``). ``2026.05.15-1`` stays unknown, because PEP 440
    reads the ``-1`` as a post release and SemVer as a pre-release.
    """
    match = _PEP440_RE.match(version)
    if match is None or not _is_release(match["release"]) or version[:1] in "vV":
        return None
    if match["dev"]:
        return "dev"
    if match["pre"]:
        return "prerelease"
    if not match["post"]:
        return "final"
    numbered = (match["post_l"] or "").lower() == "post" and match["post_n2"]
    return "post" if numbered else None


def _is_release(release: str) -> bool:
    """Return whether *release* is ``X.Y.Z`` without leading zeros or a calendar version."""
    for parse in (Version.parse, CalVersion.parse):
        try:
            parse(release)
        except ValueError:
            continue
        return True
    return False

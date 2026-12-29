"""Fetch release versions for an upstream package from PyPI (stdlib only)."""

from __future__ import annotations

import urllib.error  # noqa: F401  re-exported: tests patch pypi.urllib
import urllib.request  # noqa: F401  re-exported: tests patch pypi.urllib
from typing import cast

from repo_release_tools.sync._http import FetchError, fetch_json, quote_path_segment

PYPI_JSON_URL = "https://pypi.org/pypi/{package}/json"
TESTPYPI_JSON_URL = "https://test.pypi.org/pypi/{package}/json"


def fetch_pypi_releases(
    package: str, *, json_url: str = PYPI_JSON_URL, timeout: int = 10
) -> dict[str, object]:
    """Return the ``releases`` table of *package*: version string to list of files.

    Args:
        package: Project name; it is percent-encoded into one path segment.
        json_url: URL template of the index, with a ``{package}`` placeholder.
        timeout: Socket timeout in seconds.

    Raises:
        FetchError: When the index gives no usable answer.
    """
    data = fetch_json(json_url.format(package=quote_path_segment(package)), timeout=timeout)
    releases = data.get("releases") if isinstance(data, dict) else None
    if not isinstance(releases, dict):
        raise FetchError("unexpected answer without a 'releases' table")
    return cast("dict[str, object]", releases)


def fetch_pypi_versions(package: str, *, timeout: int = 10) -> list[str]:
    """Return all release version strings for *package* from PyPI.

    Mirrors the stdlib-HTTP pattern in ``eol/core.py``: returns an empty list
    on any network or decode error rather than raising.
    """
    try:
        return list(fetch_pypi_releases(package, timeout=timeout))
    except FetchError:
        return []

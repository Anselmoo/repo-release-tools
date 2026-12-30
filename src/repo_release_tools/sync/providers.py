"""Multi-provider version fetcher — stdlib only (urllib + json).

Supported providers: pypi, npm, nuget, crates, packagist.
"""

from __future__ import annotations

import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Literal

from repo_release_tools.sync._http import FetchError, fetch_json, quote_path_segment
from repo_release_tools.sync.pypi import (
    PYPI_JSON_URL,
    TESTPYPI_JSON_URL,
    fetch_pypi_releases,
    fetch_pypi_versions,
)

# ---------------------------------------------------------------------------
# Public constants
# ---------------------------------------------------------------------------

USER_AGENT = "repo-release-tools (+https://github.com/Anselmoo/repo-release-tools)"

PROVIDERS: frozenset[str] = frozenset({"pypi", "npm", "nuget", "crates", "packagist"})

PYPI_INDEXES: dict[str, str] = {"pypi": PYPI_JSON_URL, "testpypi": TESTPYPI_JSON_URL}

LookupStatus = Literal["ok", "package-missing", "unreachable"]


@dataclass(frozen=True)
class RegistryLookup:
    """The answer of a registry about one package.

    Attributes:
        status: ``ok`` when the registry listed the versions, ``package-missing``
            when it answered HTTP 404, ``unreachable`` for every other outcome.
        versions: Published versions in the registry's own spelling.
        detail: Why the status is not ``ok``; empty otherwise.
        without_files: Versions that PyPI lists although they hold no file.
        hashes: For PyPI, version to file name to SHA-256; empty when the index gave none.
    """

    status: LookupStatus
    versions: tuple[str, ...] = ()
    detail: str = ""
    without_files: tuple[str, ...] = ()
    hashes: Mapping[str, Mapping[str, str]] = field(default_factory=dict, compare=False)


# ---------------------------------------------------------------------------
# Per-provider fetchers
# ---------------------------------------------------------------------------


def _quote_npm_package(package: str) -> str:
    """Percent-encode an npm package identifier, handling ``@scope/name`` form.

    The npm registry expects a scoped package's ``/`` separator to be
    percent-encoded as ``%2F`` (``@scope%2Fname``) — an unencoded ``/`` would
    otherwise be a second path segment. Quote with ``safe="@"`` so the scope
    marker stays literal, then encode the separating slash. Any *other*
    slash in the input (not the single scope separator) is left encoded by
    ``quote`` too, so it cannot introduce extra path segments (CWE-20).
    """
    quoted = urllib.parse.quote(package, safe="@")
    return quoted.replace("/", "%2F")


def _fetch_npm_versions(package: str, *, timeout: int = 10) -> list[str]:
    """Return all versions of *package* from the npm registry; FetchError without an answer."""
    url = f"https://registry.npmjs.org/{_quote_npm_package(package)}"
    data = fetch_json(urllib.request.Request(url), timeout=timeout)
    if not isinstance(data, dict):
        raise FetchError("unexpected answer")
    versions = data.get("versions")
    if not isinstance(versions, dict):
        raise FetchError("unexpected answer without 'versions'")
    return [str(k) for k in versions]


def _fetch_nuget_versions(package: str, *, timeout: int = 10) -> list[str]:
    """Return all versions of *package* from NuGet (package id is lowercased)."""
    url = (
        "https://api.nuget.org/v3-flatcontainer/"
        f"{urllib.parse.quote(package.lower(), safe='')}/index.json"
    )
    data = fetch_json(urllib.request.Request(url), timeout=timeout)
    if not isinstance(data, dict):
        raise FetchError("unexpected answer")
    versions = data.get("versions")
    if not isinstance(versions, list):
        raise FetchError("unexpected answer without 'versions'")
    return [str(v) for v in versions]


def _fetch_crates_versions(package: str, *, timeout: int = 10) -> list[str]:
    """Return all versions of *package* from crates.io (requires User-Agent)."""
    url = f"https://crates.io/api/v1/crates/{urllib.parse.quote(package, safe='')}/versions"
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    data = fetch_json(request, timeout=timeout)
    if not isinstance(data, dict):
        raise FetchError("unexpected answer")
    versions = data.get("versions")
    if not isinstance(versions, list):
        raise FetchError("unexpected answer without 'versions'")
    result: list[str] = []
    for v in versions:
        if isinstance(v, dict):
            num = v.get("num")
            if num is not None:
                result.append(str(num))
    return result


def _quote_vendor_name_package(package: str) -> str:
    """Percent-encode a Packagist ``vendor/name`` identifier, segment by segment.

    Packagist routes on a literal two-segment ``vendor/name`` path, so *only*
    the first ``/`` stays literal as the separator — the vendor and name
    parts are each fully percent-encoded (any further ``/`` becomes ``%2F``),
    so the value cannot smuggle additional path segments (CWE-20).
    """
    vendor, sep, name = package.partition("/")
    if not sep:
        return quote_path_segment(package)
    return f"{quote_path_segment(vendor)}/{quote_path_segment(name)}"


def _fetch_packagist_versions(package: str, *, timeout: int = 10) -> list[str]:
    """Return all versions of *package* from Packagist (vendor/name format)."""
    url = f"https://packagist.org/packages/{_quote_vendor_name_package(package)}.json"
    data = fetch_json(urllib.request.Request(url), timeout=timeout)
    if not isinstance(data, dict):
        raise FetchError("unexpected answer")
    pkg = data.get("package")
    if not isinstance(pkg, dict):
        raise FetchError("unexpected answer without 'package'")
    versions = pkg.get("versions")
    if not isinstance(versions, dict):
        raise FetchError("unexpected answer without 'versions'")
    return [str(k) for k in versions]


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------


_FETCHERS: dict[str, Callable[..., list[str]]] = {
    "npm": _fetch_npm_versions,
    "nuget": _fetch_nuget_versions,
    "crates": _fetch_crates_versions,
    "packagist": _fetch_packagist_versions,
}


def _file_hashes(files: object) -> dict[str, str]:
    """Return file name to SHA-256 of one PyPI release; empty for a file without one."""
    found: dict[str, str] = {}
    for entry in files if isinstance(files, list) else ():
        name = entry.get("filename") if isinstance(entry, dict) else None
        if isinstance(name, str):
            digests = entry.get("digests")
            found[name] = str(digests.get("sha256") or "") if isinstance(digests, dict) else ""
    return found


def _look_up_pypi(package: str, index: str, *, timeout: int) -> RegistryLookup:
    """Return the versions of *package* on *index*, split by whether they hold a file."""
    releases = fetch_pypi_releases(package, json_url=PYPI_INDEXES[index], timeout=timeout)
    return RegistryLookup(
        "ok",
        tuple(version for version, files in releases.items() if files),
        without_files=tuple(version for version, files in releases.items() if not files),
        hashes={version: _file_hashes(files) for version, files in releases.items()},
    )


def lookup_versions(
    package: str, provider: str = "pypi", *, index: str = "pypi", timeout: int = 10
) -> RegistryLookup:
    """Ask *provider* which versions of *package* are published.

    Unlike :func:`fetch_versions`, a failed request is not an empty result. A PyPI
    release whose file list is empty is listed apart, because nothing can be installed.

    Args:
        package: Package name in the provider's own form.
        provider: One of :data:`PROVIDERS`.
        index: Key of :data:`PYPI_INDEXES`; only read for ``pypi``.
        timeout: Socket timeout in seconds.

    Raises:
        ValueError: For an unknown *provider*.
    """
    if provider not in PROVIDERS:
        raise ValueError(f"unknown registry {provider!r}")
    try:
        if provider == "pypi":
            return _look_up_pypi(package, index, timeout=timeout)
        versions = _FETCHERS[provider](package, timeout=timeout)
    except FetchError as exc:
        return RegistryLookup("package-missing" if exc.missing else "unreachable", (), str(exc))
    return RegistryLookup("ok", tuple(versions))


def fetch_versions(package: str, provider: str = "pypi", *, timeout: int = 10) -> list[str]:
    """Return all released versions of *package* from *provider*; [] on error/unknown provider.

    Supported providers: pypi, npm, nuget, crates, packagist.
    Unknown provider values silently return an empty list (no exception raised).
    """
    if provider == "pypi":
        return fetch_pypi_versions(package, timeout=timeout)
    if provider not in PROVIDERS:
        return []
    return list(lookup_versions(package, provider, timeout=timeout).versions)

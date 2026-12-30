"""Tests for the three-state registry lookup and the registry spelling comparison."""

from __future__ import annotations

import http.client
import io
import json
import urllib.error
import urllib.request
from collections.abc import Callable
from email.message import Message

import pytest

from repo_release_tools.sync import providers, pypi
from repo_release_tools.sync._http import FetchError, fetch_json, quote_path_segment
from repo_release_tools.sync.matching import find_version, same_version

Answer = object | Exception


def _urlopen(answer: Answer, seen: list[str] | None = None) -> Callable[..., io.BytesIO]:
    """Return a fake ``urlopen`` that raises *answer* or serves it as JSON (or raw bytes)."""

    def fake(request: str | urllib.request.Request, timeout: int = 10) -> io.BytesIO:
        if seen is not None:
            seen.append(request if isinstance(request, str) else request.full_url)
        if isinstance(answer, Exception):
            raise answer
        body = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
        return io.BytesIO(body)

    return fake


def _http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://example.invalid", code, "nope", Message(), None)


_GOOD: dict[str, object] = {
    "pypi": {"releases": {"1.0.0": [{"filename": "x.whl"}]}},
    "npm": {"versions": {"1.0.0": {}}},
    "nuget": {"versions": ["1.0.0"]},
    "crates": {"versions": [{"num": "1.0.0"}]},
    "packagist": {"package": {"versions": {"1.0.0": {}}}},
}


@pytest.mark.parametrize("provider", sorted(providers.PROVIDERS))
def test_lookup_ok(monkeypatch: pytest.MonkeyPatch, provider: str) -> None:
    monkeypatch.setattr(urllib.request, "urlopen", _urlopen(_GOOD[provider]))
    found = providers.lookup_versions("v/pkg", provider)
    assert found == providers.RegistryLookup("ok", ("1.0.0",))


@pytest.mark.parametrize("provider", sorted(providers.PROVIDERS))
def test_lookup_404_is_package_missing(monkeypatch: pytest.MonkeyPatch, provider: str) -> None:
    monkeypatch.setattr(urllib.request, "urlopen", _urlopen(_http_error(404)))
    found = providers.lookup_versions("v/pkg", provider)
    assert (found.status, found.versions, found.detail) == ("package-missing", (), "HTTP 404")
    assert providers.fetch_versions("v/pkg", provider) == []


@pytest.mark.parametrize("provider", sorted(providers.PROVIDERS))
@pytest.mark.parametrize(
    ("answer", "detail"),
    [
        (_http_error(403), "HTTP 403"),
        (_http_error(405), "HTTP 405"),
        (_http_error(429), "HTTP 429"),
        (_http_error(500), "HTTP 500"),
        (_http_error(503), "HTTP 503"),
        (urllib.error.URLError("offline"), "offline"),
        (TimeoutError("timed out"), "timed out"),
        (http.client.IncompleteRead(b"x"), "IncompleteRead"),
        (b"<html>", "not valid JSON"),
        (b"\xff\xfe\xfa", "not valid JSON"),
        ([], "unexpected"),
        ({}, "unexpected"),
        ({"releases": [], "versions": "x", "package": []}, "unexpected"),
        ({"package": {"versions": []}}, "unexpected"),
    ],
)
def test_lookup_unreachable(
    monkeypatch: pytest.MonkeyPatch, provider: str, answer: Answer, detail: str
) -> None:
    """Everything but a 404 or a well-formed answer says nothing about the version."""
    monkeypatch.setattr(urllib.request, "urlopen", _urlopen(answer))
    found = providers.lookup_versions("v/pkg", provider)
    assert (found.status, found.versions) == ("unreachable", ())
    assert detail in found.detail
    assert providers.fetch_versions("v/pkg", provider) == []


def test_lookup_unknown_provider_raises() -> None:
    with pytest.raises(ValueError, match="maven"):
        providers.lookup_versions("x", "maven")


def test_pypi_release_without_files_is_not_published(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {"releases": {"1.0.0": [{}], "1.1.0": [], "1.2.0": None}}
    monkeypatch.setattr(urllib.request, "urlopen", _urlopen(payload))
    found = providers.lookup_versions("pkg")
    assert (found.versions, found.without_files) == (("1.0.0",), ("1.1.0", "1.2.0"))
    assert providers.fetch_versions("pkg") == ["1.0.0", "1.1.0", "1.2.0"]


def test_pypi_index_and_quoting(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    monkeypatch.setattr(urllib.request, "urlopen", _urlopen(_GOOD["pypi"], seen))
    providers.lookup_versions("a/../b?x", index="testpypi")
    providers.lookup_versions("..")
    pypi.fetch_pypi_versions("a b")
    assert seen == [
        "https://test.pypi.org/pypi/a%2F..%2Fb%3Fx/json",
        "https://pypi.org/pypi/%2E%2E/json",
        "https://pypi.org/pypi/a%20b/json",
    ]


def test_fetch_json_and_quote() -> None:
    assert quote_path_segment(".") == "%2E"
    assert quote_path_segment("a.b/c") == "a.b%2Fc"
    assert FetchError("x").missing is False
    assert callable(fetch_json)


@pytest.mark.parametrize(
    ("wanted", "published", "provider"),
    [
        ("1.4.0-rc.1", "1.4.0rc1", "pypi"),
        ("1.4.0-rc1", "1.4.0rc1", "pypi"),
        ("1.4.0-0.dev.1", "1.4.0.dev1", "pypi"),
        ("1.4.0rc1", "1.4.0-rc.1", "npm"),
        ("1.4.0+b.1", "1.4.0+b.1", "crates"),
        ("2026.05.15", "2026.5.15", "pypi"),
        ("2026.05", "2026.5", "pypi"),
        ("2026.05.15", "2026.05.15", "npm"),
        ("1.0", "1.0", "pypi"),
        ("0.0.0", "0.0.0", "pypi"),
        ("1.4.0", "v1.4.0", "packagist"),
        ("1.4.0-RC1", "1.4.0-rc1", "nuget"),
        ("weird", "weird", "npm"),
    ],
)
def test_same_version(wanted: str, published: str, provider: str) -> None:
    assert same_version(wanted, published, provider)
    assert find_version(wanted, ["9.9.9", published], provider) == published


@pytest.mark.parametrize(
    ("wanted", "published", "provider"),
    [
        ("1.4.0", "1.4.0rc1", "pypi"),
        ("1.4.0", "1.4.1", "pypi"),
        ("1.4.0", "1.4.0.post1", "pypi"),
        ("1.4.0+a", "1.4.0+b", "crates"),
        ("1.4.0+a", "1.4.0", "crates"),
        ("2026.05.15", "2026.5.15", "npm"),
        ("2026.05.10", "2026.5.1", "pypi"),
        ("1.4.0", "v1.4.0", "npm"),
        ("1.4.0-RC1", "1.4.0-rc1", "npm"),
        ("weird", "weirder", "npm"),
    ],
)
def test_different_version(wanted: str, published: str, provider: str) -> None:
    assert not same_version(wanted, published, provider)
    assert find_version(wanted, [published], provider) is None
    assert find_version(wanted, [], provider) is None


@pytest.mark.parametrize(
    ("wanted", "published", "provider", "same"),
    [
        ("24.1.0", "24.1", "pypi", True),
        ("24.1.0", "24.1.0.0", "pypi", True),
        ("24.0.0rc1", "24rc1", "pypi", True),
        ("24.1.0", "24.1.1", "pypi", False),
        ("24.1.0", "24.1.0.1", "pypi", False),
        ("24.1.0", "1!24.1", "pypi", False),
        ("2026.05.15", "2026.5.15", "pypi", True),
        ("24.1.0", "24.1", "npm", False),
    ],
)
def test_pypi_ignores_trailing_zeros(
    wanted: str, published: str, provider: str, same: bool
) -> None:
    """PEP 440 pads the release segment with zeros, so 24.1 and 24.1.0 are one version."""
    assert same_version(wanted, published, provider) is same


def test_lookup_pypi_reads_the_hashes(monkeypatch: pytest.MonkeyPatch) -> None:
    files: list[object] = [
        {"filename": "a.whl", "digests": {"sha256": "ab"}},
        {"filename": "b.whl", "digests": {}},
        {"filename": "c.whl"},
        {"digests": {"sha256": "cd"}},
        "broken",
    ]
    answer = {"releases": {"1.0.0": files, "2.0.0": {"odd": 1}}}
    monkeypatch.setattr(urllib.request, "urlopen", _urlopen(answer))
    assert providers.lookup_versions("pkg").hashes == {
        "1.0.0": {"a.whl": "ab", "b.whl": "", "c.whl": ""},
        "2.0.0": {},
    }

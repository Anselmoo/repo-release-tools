"""Tests for the read-only GitHub client. ``urlopen`` is always faked."""

from __future__ import annotations

import http.client
import io
import json
import urllib.error
import urllib.request
from email.message import Message

import pytest

from repo_release_tools.sync._http import FetchError
from repo_release_tools.sync.github import (
    GitHubClient,
    RunApproval,
    parse_github_repo,
    read_github_token,
)

_SECRET = "ghp_SECRET123"


class FakeApi:
    """Serve canned answers per path and record every request."""

    def __init__(self, routes: dict[str, object]) -> None:
        self.routes = routes
        self.requests: list[urllib.request.Request] = []

    def __call__(self, request: urllib.request.Request, timeout: int = 10) -> io.BytesIO:
        self.requests.append(request)
        path = request.full_url.removeprefix("https://api.github.com").partition("?")[0]
        answer = self.routes.get(path)
        if answer is None:
            raise urllib.error.HTTPError(request.full_url, 404, "Not Found", Message(), None)
        if isinstance(answer, Exception):
            raise answer
        return io.BytesIO(json.dumps(answer).encode())


def _client(
    monkeypatch: pytest.MonkeyPatch, routes: dict[str, object]
) -> tuple[GitHubClient, FakeApi]:
    api = FakeApi(routes)
    monkeypatch.setattr(urllib.request, "urlopen", api)
    return GitHubClient("o", "r", _SECRET), api


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/o/r",
        "https://github.com/o/r/",
        "https://github.com/o/r.git",
        "https://GitHub.com/o/r.git",
        "https://user:TOKEN@github.com/o/r.git",
        "https://x-access-token@github.com:443/o/r.git",
        "git@github.com:o/r.git",
        "github.com:o/r",
        "ssh://git@github.com/o/r.git",
        "ssh://git@github.com:22/o/r",
        " https://github.com/o/r\n",
    ],
)
def test_parse_github_repo(url: str) -> None:
    assert parse_github_repo(url) == ("o", "r")


@pytest.mark.parametrize(
    "url",
    [
        "",
        "https://gitlab.com/o/r.git",
        "https://github.com@evil.example/o/r",
        "https://github.com.evil.example/o/r",
        "https://user:TOKEN@evil.example/github.com/o/r",
        "http://github.com/o/r",
        "git@gitlab.com:o/r.git",
        "https://github.com/o",
        "https://github.com/o/r/x",
        "https://github.com/../r",
        "https://github.com/o/..",
        "https://github.com/o/.git",
        "https://github.com/o/r%2Fx",
        "https://[github.com/o/r",
        "/srv/git/o/r.git",
        "../o/r",
    ],
)
def test_parse_github_repo_refuses(url: str) -> None:
    assert parse_github_repo(url) is None


@pytest.mark.parametrize(
    ("env", "token"),
    [
        ({}, None),
        ({"GITHUB_TOKEN": "", "GH_TOKEN": " "}, None),
        ({"GH_TOKEN": "b"}, "b"),
        ({"GITHUB_TOKEN": " a\n", "GH_TOKEN": "b"}, "a"),
    ],
)
def test_read_github_token(env: dict[str, str], token: str | None) -> None:
    assert read_github_token(env) == token


def test_requests_are_get_and_the_token_is_not_redirected(monkeypatch: pytest.MonkeyPatch) -> None:
    client, api = _client(monkeypatch, {"/repos/o/r": {"default_branch": "trunk"}})
    assert client.default_branch() == "trunk"
    (request,) = api.requests
    assert request.get_method() == "GET"
    assert request.full_url == "https://api.github.com/repos/o/r"
    assert request.unredirected_hdrs["Authorization"] == f"Bearer {_SECRET}"
    assert _SECRET not in str(request.headers)
    follow = urllib.request.HTTPRedirectHandler().redirect_request(
        request, io.BytesIO(), 302, "Found", http.client.HTTPMessage(), "https://evil.example/x"
    )
    assert follow is not None
    assert not follow.has_header("Authorization")


def test_repr_hides_the_token() -> None:
    assert _SECRET not in repr(GitHubClient("o", "r", _SECRET))


def test_token_with_control_characters_is_refused_without_echo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = FakeApi({})
    monkeypatch.setattr(urllib.request, "urlopen", api)
    for bad in (f"{_SECRET}\nX: y", f"{_SECRET} x", f"{_SECRET}é"):
        with pytest.raises(FetchError) as caught:
            GitHubClient("o", "r", bad).default_branch()
        assert _SECRET not in str(caught.value)
    assert api.requests == []


def test_draft_tags(monkeypatch: pytest.MonkeyPatch) -> None:
    releases = [
        {"draft": True, "tag_name": "v1.4.0"},
        {"draft": False, "tag_name": "v1.3.0"},
        {"tag_name": "v1.2.0"},
        "junk",
        {"draft": True},
        {"draft": True, "tag_name": "v1.1.0"},
    ]
    client, _ = _client(monkeypatch, {"/repos/o/r/releases": releases})
    assert client.draft_tags() == ["v1.4.0", "v1.1.0"]


def test_run_conclusions(monkeypatch: pytest.MonkeyPatch) -> None:
    path = "/repos/o/r/actions/workflows/a%20b.yml/runs"
    runs = [{"conclusion": "failure"}, {"conclusion": None}, 3, {"conclusion": "success"}]
    client, api = _client(monkeypatch, {path: {"workflow_runs": runs}})
    assert client.run_conclusions(".github/workflows/a b.yml", "rel/x&y") == [
        "failure",
        "unknown",
        "unknown",
        "success",
    ]
    assert api.requests[0].full_url.endswith("runs?branch=rel%2Fx%26y&status=completed&per_page=5")


@pytest.mark.parametrize("answer", [[], {}, {"default_branch": 1, "workflow_runs": 1}, "x"])
def test_unexpected_shapes(monkeypatch: pytest.MonkeyPatch, answer: object) -> None:
    routes = {
        "/repos/o/r": answer,
        "/repos/o/r/releases": {"message": "x"},
        "/repos/o/r/actions/workflows/a.yml/runs": answer,
    }
    client, _ = _client(monkeypatch, routes)
    for call in (
        client.default_branch,
        client.draft_tags,
        lambda: client.run_conclusions("a.yml", "main"),
    ):
        with pytest.raises(FetchError, match="unexpected"):
            call()


def test_unknown_workflow_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    client, _ = _client(monkeypatch, {})
    with pytest.raises(FetchError) as caught:
        client.run_conclusions("nope.yml", "main")
    assert caught.value.missing


_APPROVALS_PATH = "/repos/o/r/actions/runs/42/approvals"


def test_run_approvals(monkeypatch: pytest.MonkeyPatch) -> None:
    answer = [
        {
            "state": "approved",
            "comment": "ok",
            "user": {"login": "ann", "type": "User"},
            "environments": [{"id": 1, "name": "publish"}, {"id": 2, "name": "staging"}],
        },
        {"state": "rejected", "user": None, "environments": []},
        {"state": "pending", "user": {"login": 1}, "environments": [{"name": "publish"}]},
    ]
    client, api = _client(monkeypatch, {_APPROVALS_PATH: answer})
    assert client.run_approvals("42") == [
        RunApproval("approved", "ann", "User", ("publish", "staging")),
        RunApproval("rejected", "", "", ()),
        RunApproval("pending", "", "", ("publish",)),
    ]
    assert api.requests[0].get_method() == "GET"


@pytest.mark.parametrize(
    "answer",
    [
        {},
        "x",
        ["x"],
        [{"environments": []}],
        [{"state": 1, "environments": []}],
        [{"state": "rejected"}],
        [{"state": "rejected", "environments": {}}],
        [{"state": "rejected", "environments": ["publish"]}],
        [{"state": "rejected", "environments": [{"name": None}]}],
    ],
)
def test_run_approvals_refuses_what_it_cannot_read(
    monkeypatch: pytest.MonkeyPatch, answer: object
) -> None:
    """A rejection must never get lost, so one odd entry spoils the whole answer."""
    client, _ = _client(monkeypatch, {_APPROVALS_PATH: answer})
    with pytest.raises(FetchError, match="unexpected"):
        client.run_approvals("42")


def test_run_approvals_quotes_the_run_id(monkeypatch: pytest.MonkeyPatch) -> None:
    client, api = _client(monkeypatch, {})
    with pytest.raises(FetchError):
        client.run_approvals("../x")
    assert api.requests[0].full_url.endswith("/actions/runs/..%2Fx/approvals")

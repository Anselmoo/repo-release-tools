"""Tests for the read-only GitLab client. ``urlopen`` is always faked."""

from __future__ import annotations

import io
import json
import urllib.request

import pytest

from repo_release_tools.sync._http import FetchError
from repo_release_tools.sync.gitlab import GitLabClient, connect_gitlab

_SECRET = "glpat-SECRET123"
_API = "https://gitlab.com/api/v4"
_CI = {
    "CI_SERVER_HOST": "git.example.org",
    "CI_API_V4_URL": "https://git.example.org/api/v4/",
    "CI_JOB_TOKEN": "job",
}


def _answer(monkeypatch: pytest.MonkeyPatch, data: object) -> list[urllib.request.Request]:
    requests: list[urllib.request.Request] = []

    def urlopen(request: urllib.request.Request, timeout: int = 10) -> io.BytesIO:
        requests.append(request)
        return io.BytesIO(json.dumps(data).encode())

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return requests


@pytest.mark.parametrize(
    ("url", "environ", "expected"),
    [
        ("https://gitlab.com/o/r.git", {}, GitLabClient(_API, "o/r")),
        ("git@gitlab.com:o/sub/r.git", {}, GitLabClient(_API, "o/sub/r")),
        (
            "https://gitlab.com/o/r",
            {"GITLAB_TOKEN": " ", "GITLAB_ACCESS_TOKEN": _SECRET},
            GitLabClient(_API, "o/r", _SECRET),
        ),
        (
            "https://git.example.org/o/r",
            {"GITLAB_HOST": "https://Git.Example.org/"},
            GitLabClient("https://git.example.org/api/v4", "o/r"),
        ),
        (
            "https://git.example.org/o/r",
            _CI,
            GitLabClient("https://git.example.org/api/v4", "o/r", "", "job"),
        ),
        # The job token belongs to the server of the job alone.
        ("https://gitlab.com/o/r", _CI, GitLabClient(_API, "o/r")),
    ],
)
def test_connect(url: str, environ: dict[str, str], expected: GitLabClient) -> None:
    assert connect_gitlab(url, environ) == expected


@pytest.mark.parametrize(
    ("url", "environ"),
    [
        ("https://git.example.org/o/r", {"GITLAB_TOKEN": _SECRET}),
        ("https://gitlab.com.evil.example/o/r", {}),
        ("https://evil.example/o/r", {"GITLAB_HOST": "u@evil.example/x"}),
        ("https://evil.example/o/r", {**_CI, "GITLAB_HOST": "http://evil.example"}),
        (
            "https://git.example.org/o/r",
            {**_CI, "CI_API_V4_URL": "http://git.example.org/api/v4"},
        ),
        ("http://gitlab.com/o/r", {}),
        ("https://gitlab.com/o", {}),
        ("https://gitlab.com/o/../r", {}),
        ("../local", {}),
    ],
)
def test_connect_refuses_unknown_servers(url: str, environ: dict[str, str]) -> None:
    assert connect_gitlab(url, environ) is None


def test_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    client = GitLabClient(_API, "o/sub/r", _SECRET)
    requests = _answer(monkeypatch, {"default_branch": "main"})
    assert client.default_branch() == "main"
    request = requests[0]
    assert request.full_url == f"{_API}/projects/o%2Fsub%2Fr"
    assert request.get_method() == "GET"
    # Unredirected, so that a redirect target never sees the token.
    assert request.unredirected_hdrs == {"Private-token": _SECRET}
    assert _SECRET not in str(request.headers) + repr(client)


def test_job_token_goes_to_the_releases_only(monkeypatch: pytest.MonkeyPatch) -> None:
    client = GitLabClient(_API, "o/r", "", "job")
    requests = _answer(monkeypatch, [])
    assert client.upcoming_tags() == client.pipeline_conclusions("main") == []
    assert requests[0].unredirected_hdrs == {"Job-token": "job"}
    assert requests[1].unredirected_hdrs == {}
    assert "job" not in repr(client)


def test_upcoming_tags(monkeypatch: pytest.MonkeyPatch) -> None:
    releases = [
        {"tag_name": "v2.0.0", "upcoming_release": True},
        {"tag_name": "v1.1.0", "upcoming_release": True},
        {"tag_name": "v1.0.0", "upcoming_release": False},
        {"tag_name": None, "upcoming_release": True},
        "odd",
    ]
    requests = _answer(monkeypatch, releases)
    # GitLab lists the latest date first; the next release is the one to compare with.
    assert GitLabClient(_API, "o/r").upcoming_tags() == ["v1.1.0", "v2.0.0"]
    assert "order_by=released_at&sort=desc" in requests[0].full_url


def test_pipeline_conclusions(monkeypatch: pytest.MonkeyPatch) -> None:
    found = [{"status": s} for s in ("failed", "canceled", "success", "manual", None)]
    requests = _answer(monkeypatch, [*found, "odd"])
    assert GitLabClient(_API, "o/r").pipeline_conclusions("a&b") == [
        "failure",
        "cancelled",
        "success",
        "manual",
        "unknown",
        "unknown",
    ]
    assert requests[0].full_url.endswith("/pipelines?ref=a%26b&scope=finished&per_page=5")


def test_unusable_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    client = GitLabClient(_API, "o/r")
    _answer(monkeypatch, "odd")
    for call in (
        client.default_branch,
        client.upcoming_tags,
        lambda: client.pipeline_conclusions("main"),
    ):
        with pytest.raises(FetchError, match="unexpected answer"):
            call()
    with pytest.raises(FetchError, match="characters") as caught:
        GitLabClient(_API, "o/r", "a\nb").default_branch()
    assert "a\nb" not in str(caught.value)

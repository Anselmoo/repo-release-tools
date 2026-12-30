"""Read-only GitLab REST client for the release preflight (stdlib only).

Only GET requests are sent, and only to gitlab.com or to the server that the environment
names. The token goes into an unredirected header, so ``urllib`` never forwards it to a
redirect target. No error text contains the token or the remote URL.
"""

from __future__ import annotations

import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field

from repo_release_tools.sync._http import TOKEN_RE, FetchError, fetch_json, split_remote_url
from repo_release_tools.sync.providers import USER_AGENT

GITLAB_HOST = "gitlab.com"
TOKEN_VARIABLES = ("GITLAB_TOKEN", "GITLAB_ACCESS_TOKEN")
JOB_TOKEN_VARIABLE = "CI_JOB_TOKEN"

_CONCLUSIONS = {"failed": "failure", "canceled": "cancelled"}


def _api_urls(environ: Mapping[str, str]) -> dict[str, str]:
    """Return the API URL of every trusted GitLab server, by host name.

    A remote URL alone does not make a server trusted, or a token could go anywhere.
    """
    urls = {GITLAB_HOST: f"https://{GITLAB_HOST}/api/v4"}
    named = environ.get("GITLAB_HOST", "").strip().removeprefix("https://").rstrip("/")
    if named and not set(named) & set("/@:"):
        urls[named.lower()] = f"https://{named.lower()}/api/v4"
    server, api = environ.get("CI_SERVER_HOST", "").lower(), environ.get("CI_API_V4_URL", "")
    if server and api.startswith("https://"):
        urls[server] = api.rstrip("/")
    return urls


@dataclass(frozen=True)
class GitLabClient:
    """GET access to one project.

    Attributes:
        api_url: Base URL of the REST API.
        project: Path of the project with all its groups.
        token: Access token; empty for a public project. Left out of ``repr()``.
        job_token: Token of the running CI job, which only the Releases API accepts.
    """

    api_url: str
    project: str
    token: str = field(default="", repr=False)
    job_token: str = field(default="", repr=False)

    def _get(self, path: str, *, job_token: bool = False, **query: str) -> object:
        """GET ``/projects/<project><path>``.

        Raises:
            FetchError: Without a usable answer, or for a token that is not plain
                printable ASCII (``http.client`` would echo it in its own error).
        """
        url = f"{self.api_url}/projects/{urllib.parse.quote(self.project, safe='')}{path}"
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT}, method="GET")
        name, token = "PRIVATE-TOKEN", self.token
        if not token and job_token:
            name, token = "JOB-TOKEN", self.job_token
        if token:
            if not TOKEN_RE.fullmatch(token):
                raise FetchError("the GitLab token contains characters a token cannot have")
            request.add_unredirected_header(name, token)
        return fetch_json(request)

    def default_branch(self) -> str:
        """Return the default branch name; :class:`FetchError` without an answer."""
        data = self._get("")
        branch = data.get("default_branch") if isinstance(data, dict) else None
        if not isinstance(branch, str):
            raise FetchError("unexpected answer without 'default_branch'")
        return branch

    def upcoming_tags(self) -> list[str]:
        """Return the tag names of releases with a date in the future, the next one first.

        Raises:
            FetchError: Without a usable answer.
        """
        order = {"order_by": "released_at", "sort": "desc"}
        data = self._get("/releases", job_token=True, per_page="100", **order)
        if not isinstance(data, list):
            raise FetchError("unexpected answer without a list of releases")
        found = [item for item in data if isinstance(item, dict)]
        tags = [item.get("tag_name") for item in found if item.get("upcoming_release") is True]
        return [tag for tag in reversed(tags) if isinstance(tag, str)]

    def pipeline_conclusions(self, branch: str, *, limit: int = 5) -> list[str]:
        """Return the conclusions of the latest finished pipelines, newest first.

        The words are those of GitHub, so that both forges are judged alike.

        Args:
            branch: Branch the pipelines belong to.
            limit: Maximum number of pipelines.

        Raises:
            FetchError: Without a usable answer.
        """
        data = self._get("/pipelines", ref=branch, scope="finished", per_page=str(limit))
        if not isinstance(data, list):
            raise FetchError("unexpected answer without a list of pipelines")
        found = [item.get("status") if isinstance(item, dict) else None for item in data]
        return [_CONCLUSIONS.get(s, s) if isinstance(s, str) else "unknown" for s in found]


def connect_gitlab(url: str, environ: Mapping[str, str]) -> GitLabClient | None:
    """Return a client for the remote *url*, or ``None`` when it is on no known GitLab server.

    Known are gitlab.com, the server in ``GITLAB_HOST`` and, in a CI job, its own server.
    """
    parts = split_remote_url(url)
    if parts is None:
        return None
    host, path = parts
    api_url = _api_urls(environ).get(host)
    names = path.split("/")
    if api_url is None or len(names) < 2 or any(name in ("", ".", "..") for name in names):
        return None
    token = next(filter(None, (environ.get(name, "").strip() for name in TOKEN_VARIABLES)), "")
    own = environ.get("CI_SERVER_HOST", "").lower() == host
    job_token = environ.get(JOB_TOKEN_VARIABLE, "").strip() if own else ""
    return GitLabClient(api_url, path, token, job_token)

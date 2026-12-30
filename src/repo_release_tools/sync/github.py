"""Read-only GitHub REST client for the release preflight and the publish approval.

It uses only the standard library. Only GET requests are sent, and only to ``https://api.github.com``. The token goes
into an unredirected header, so ``urllib`` never forwards it to a redirect target.
No error text contains the token or the remote URL.
"""

from __future__ import annotations

import re
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from repo_release_tools.sync._http import FetchError, fetch_json, quote_path_segment
from repo_release_tools.sync.providers import USER_AGENT

GITHUB_API_URL = "https://api.github.com"
GITHUB_HOST = "github.com"
TOKEN_VARIABLES = ("GITHUB_TOKEN", "GH_TOKEN")

_SCP_URL_RE = re.compile(r"^(?:[^@/:]+@)?(?P<host>[^@/:]+):(?P<path>[^:]+)$")
_NAME_RE = re.compile(r"[A-Za-z0-9_.-]+")
_TOKEN_RE = re.compile(r"[!-~]+")


def parse_github_repo(url: str) -> tuple[str, str] | None:
    """Return ``(owner, repo)`` of a github.com remote URL, or ``None``.

    Accepts the https, ssh and scp-like forms, with or without credentials, port and
    ``.git`` suffix. Any other host or scheme gives ``None``.

    >>> parse_github_repo("git@github.com:octo/hello.git")
    ('octo', 'hello')
    >>> parse_github_repo("https://gitlab.com/octo/hello") is None
    True
    """
    text = url.strip()
    if "://" in text:
        try:
            parts = urllib.parse.urlsplit(text)
        except ValueError:
            return None
        if parts.scheme not in ("https", "ssh"):
            return None
        host, path = parts.hostname or "", parts.path
    elif match := _SCP_URL_RE.match(text):
        host, path = match["host"].lower(), match["path"]
    else:
        return None
    names = path.strip("/").removesuffix(".git").split("/")
    if host != GITHUB_HOST or len(names) != 2:
        return None
    if any(name in (".", "..") or not _NAME_RE.fullmatch(name) for name in names):
        return None
    return names[0], names[1]


def read_github_token(environ: Mapping[str, str]) -> str | None:
    """Return the first non-empty token of :data:`TOKEN_VARIABLES`, stripped."""
    for name in TOKEN_VARIABLES:
        token = environ.get(name, "").strip()
        if token:
            return token
    return None


@dataclass(frozen=True)
class RunApproval:
    """One entry of the review history of a workflow run.

    Attributes:
        state: ``approved``, ``rejected`` or ``pending``.
        login: Login of the reviewer; empty when GitHub names none.
        user_type: Account type, ``User`` for a person; empty when GitHub names none.
        environments: Names of the environments the entry applies to.
    """

    state: str
    login: str
    user_type: str
    environments: tuple[str, ...]


@dataclass(frozen=True)
class GitHubClient:
    """GET access to one repository.

    Attributes:
        owner: Repository owner.
        repo: Repository name.
        token: API token; left out of ``repr()``.
    """

    owner: str
    repo: str
    token: str = field(repr=False)

    def _get(self, path: str, **query: str) -> object:
        """GET ``/repos/<owner>/<repo><path>``.

        Raises:
            FetchError: Without a usable answer, or for a token that is not plain
                printable ASCII (``http.client`` would echo it in its own error).
        """
        if not _TOKEN_RE.fullmatch(self.token):
            raise FetchError("the GitHub token contains characters a token cannot have")
        url = f"{GITHUB_API_URL}/repos/{self.owner}/{self.repo}{path}"
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"
        headers = {"Accept": "application/vnd.github+json", "User-Agent": USER_AGENT}
        request = urllib.request.Request(url, headers=headers, method="GET")
        request.add_unredirected_header("Authorization", f"Bearer {self.token}")
        return fetch_json(request)

    def default_branch(self) -> str:
        """Return the default branch name; :class:`FetchError` without an answer."""
        data = self._get("")
        branch = data.get("default_branch") if isinstance(data, dict) else None
        if not isinstance(branch, str):
            raise FetchError("unexpected answer without 'default_branch'")
        return branch

    def draft_tags(self) -> list[str]:
        """Return the tag names of the visible draft releases, newest first.

        GitHub lists drafts only for a token with push access, and it does not say
        when it leaves them out. An empty list therefore proves nothing.

        Raises:
            FetchError: Without a usable answer.
        """
        data = self._get("/releases", per_page="100")
        if not isinstance(data, list):
            raise FetchError("unexpected answer without a list of releases")
        drafts = [item for item in data if isinstance(item, dict) and item.get("draft") is True]
        return [item["tag_name"] for item in drafts if isinstance(item.get("tag_name"), str)]

    def run_conclusions(self, workflow: str, branch: str, *, limit: int = 5) -> list[str]:
        """Return the conclusions of the latest completed runs, newest first.

        Args:
            workflow: Workflow file name; a leading directory is ignored.
            branch: Branch the runs belong to.
            limit: Maximum number of runs.

        Raises:
            FetchError: Without a usable answer; ``missing`` for an unknown workflow.
        """
        name = quote_path_segment(PurePosixPath(workflow).name)
        data = self._get(
            f"/actions/workflows/{name}/runs",
            branch=branch,
            status="completed",
            per_page=str(limit),
        )
        runs = data.get("workflow_runs") if isinstance(data, dict) else None
        if not isinstance(runs, list):
            raise FetchError("unexpected answer without 'workflow_runs'")
        found = [run.get("conclusion") if isinstance(run, dict) else None for run in runs]
        return [item if isinstance(item, str) else "unknown" for item in found]

    def run_approvals(self, run_id: str) -> list[RunApproval]:
        """Return the review history of a workflow run, in the order GitHub gives.

        GitHub does not document that order and sends no times. The history also
        spans every attempt of a run that was started again.

        Args:
            run_id: Id of the workflow run.

        Raises:
            FetchError: Without a usable answer. One unreadable entry is enough,
                because it could be a rejection.
        """
        data = self._get(f"/actions/runs/{quote_path_segment(run_id)}/approvals")
        if not isinstance(data, list):
            raise FetchError("unexpected answer without a list of approvals")
        return [_run_approval(item) for item in data]


def _run_approval(item: object) -> RunApproval:
    """Read one entry of the review history; :class:`FetchError` when it is malformed."""
    entry = item if isinstance(item, dict) else {}
    state, listed = entry.get("state"), entry.get("environments")
    environments = listed if isinstance(listed, list) else [None]
    names = [env.get("name") if isinstance(env, dict) else None for env in environments]
    known = [name for name in names if isinstance(name, str)]
    if not isinstance(state, str) or len(known) != len(names):
        raise FetchError("unexpected entry in the list of approvals")
    user = entry.get("user")
    fields = user if isinstance(user, dict) else {}
    login, user_type = (
        value if isinstance(value, str) else ""
        for value in (fields.get("login"), fields.get("type"))
    )
    return RunApproval(state, login, user_type, tuple(known))

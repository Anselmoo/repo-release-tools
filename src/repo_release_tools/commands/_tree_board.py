"""Base-ref resolution for `rrt tree board`.

The board compares the working tree against a base commit. This module picks
that base from, in order, the `--base` flag, the GitLab merge-request
variable, the GitHub pull-request variable, the GitHub event payload and the
merge-base with the remote default branch. The first source that is set wins.
If it cannot be resolved the result is unreachable. A lower-priority source is
never tried, so a shallow CI clone cannot silently diff against the wrong base.

Every candidate is reduced to its merge-base with `HEAD`. A base tip that
moved after the pull request opened therefore never shows default-branch
commits as departures. The environment is passed in explicitly; only the CLI
and MCP edges read `os.environ`.

rrt:docs-exempt — published through the `rrt tree` topic doc in commands/tree.py.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from repo_release_tools.workflow import git

BaseSource = Literal["flag", "gitlab-mr", "github-pr", "merge-base"]

_GITLAB_VAR = "CI_MERGE_REQUEST_DIFF_BASE_SHA"
_GITHUB_VAR = "GITHUB_BASE_SHA"
_GITHUB_EVENT_VAR = "GITHUB_EVENT_PATH"


@dataclass(frozen=True)
class BaseResolution:
    """Outcome of resolving the board base.

    Attributes:
        sha: Full sha of the merge-base the board diffs against, or ``None``
            when the base is unreachable.
        source: Which source was selected, or ``None`` when none was available.
        default_ref: The remote default branch ref such as ``origin/main``, or
            ``None`` when the default branch is unknown.
        default_moved: ``True`` when ``default_ref`` resolves to a commit other
            than ``sha``, meaning the default branch advanced past the base.
        error: Human-readable reason the base is unreachable, else ``None``.
    """

    sha: str | None
    source: BaseSource | None
    default_ref: str | None
    default_moved: bool
    error: str | None

    @property
    def reachable(self) -> bool:
        """Return whether a base sha was resolved."""
        return self.sha is not None


def _event_base_sha(path_text: str) -> str | None:
    """Return the base sha from a GitHub event payload file, or ``None``.

    Reads ``pull_request.base.sha`` and falls back to ``merge_group.base_sha``.
    A missing file, invalid JSON or an unexpected shape means "not set".
    """
    try:
        payload = json.loads(Path(path_text).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    pull_request = payload.get("pull_request")
    base = pull_request.get("base") if isinstance(pull_request, dict) else None
    candidate = base.get("sha") if isinstance(base, dict) else None
    if not (isinstance(candidate, str) and candidate):
        group = payload.get("merge_group")
        candidate = group.get("base_sha") if isinstance(group, dict) else None
    return candidate if isinstance(candidate, str) and candidate else None


def _explicit_source(
    flag: str | None, env: Mapping[str, str]
) -> tuple[BaseSource, str, str] | None:
    """Return ``(source, candidate, label)`` for the first explicit source set, else ``None``."""
    if flag:
        return "flag", flag, "--base"
    gitlab = env.get(_GITLAB_VAR, "").strip()
    if gitlab:
        return "gitlab-mr", gitlab, _GITLAB_VAR
    github = env.get(_GITHUB_VAR, "").strip()
    if github:
        return "github-pr", github, _GITHUB_VAR
    event_path = env.get(_GITHUB_EVENT_VAR)
    event_sha = _event_base_sha(event_path) if event_path else None
    if event_sha:
        return "github-pr", event_sha, f"{_GITHUB_EVENT_VAR} payload"
    return None


def _fetch_hint(remote: str, default: str | None) -> str:
    """Return the closing advice shared by every unreachable-base error."""
    branch = default or "<default-branch>"
    return f"fetch more history (actions/checkout fetch-depth: 0, or git fetch {remote} {branch})"


def resolve_base(
    repo_root: Path,
    *,
    flag: str | None,
    env: Mapping[str, str],
    remote: str = "origin",
    branch_candidates: Sequence[str] = ("main", "master"),
) -> BaseResolution:
    """Resolve the commit the board diffs against.

    Args:
        repo_root: Repository working directory.
        flag: Value of ``--base``, or ``None``.
        env: Environment mapping to read CI variables from.
        remote: Remote whose default branch anchors the merge-base source.
        branch_candidates: Default-branch names tried when the remote has no
            ``HEAD`` symbolic ref.

    Returns:
        A ``BaseResolution``. The first set source wins; if it cannot be
        resolved to a merge-base with ``HEAD``, the result is unreachable and
        names that source in ``error``. An option-like *remote* is unreachable
        without running git. CI variable values are stripped of whitespace.
    """
    try:
        git._reject_option_like(remote)
    except ValueError:
        error = f"remote name must not start with '-': {remote!r}"
        return BaseResolution(None, None, None, False, error)
    default = git.default_branch(repo_root, remote, branch_candidates)
    default_ref = f"{remote}/{default}" if default else None
    hint = _fetch_hint(remote, default)

    explicit = _explicit_source(flag, env)
    if explicit is not None:
        source, candidate, label = explicit
        tip = git.resolve_commit(repo_root, candidate)
        sha = git.merge_base(repo_root, tip, "HEAD") if tip else None
        error = None if sha else f"base from {label} ({candidate}) is not reachable; {hint}"
    elif default_ref is not None:
        source = "merge-base"
        sha = git.merge_base(repo_root, default_ref, "HEAD")
        error = None if sha else f"no merge-base between {default_ref} and HEAD; {hint}"
    else:
        source, sha = None, None
        error = f"no base found: no --base, CI variable or {remote} default branch; {hint}"

    default_tip = git.resolve_commit(repo_root, default_ref) if default_ref else None
    moved = sha is not None and default_tip is not None and default_tip != sha
    return BaseResolution(sha, source, default_ref, moved, error)

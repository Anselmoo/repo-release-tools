"""`rrt release preflight`: look for blockers before a release is published.

## Overview

Publishing cannot be undone. `rrt release preflight` asks the outside world what
stands in the way of a version. It is read-only and never publishes, tags or
deletes anything.

| Check | Question | Problem | Needs a token |
|---|---|---|---|
| `version` | Does the version file agree with the newest draft release? | `fail` | yes |
| `branch` | Is the `release_branch` name still free on the remote? | `fail` | no |
| `workflow` | Did the watched workflows succeed on the default branch? | `warn` | yes |
| `registry` | Is the version still missing on the package registry? | `fail` | no |

A check that gets no answer is `skipped` with its reason. It is never shown as
passed. The command exits 1 when a check fails, and 0 otherwise.

The GitHub checks read a token from `GITHUB_TOKEN` or `GH_TOKEN`. Without one they
are skipped, and the other checks still run.

## Examples

```bash
# Check the current version of the default group
rrt release preflight

# Check a planned version and print one JSON object
rrt release preflight --version 1.4.0 --json
```

```toml
[tool.rrt.release]
watch_workflows = ["release-drafter.yml"]
```

## Caveats

- GitHub shows draft releases only to a token with push access. It does not say
  when it hides them, so no visible draft means `skipped`.
- With `--version`, a version file that holds another version also fails.
- The token is sent to `https://api.github.com` only, and never printed. Other
  hosts, GitHub Enterprise included, skip the GitHub checks.
- The `workflow` check reads the last five completed runs. Skipped and neutral
  runs do not count, and an old failure behind a success is fine.

## Related docs

- [rrt release](/repo-release-tools/commands/version-release/)
- [Internal contracts](/repo-release-tools/reference/internal-contracts/)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass
from itertools import takewhile
from typing import Literal

from repo_release_tools.commands.release_verify import (
    check_bare_version,
    load_release_config,
    read_release_version,
    verify_release,
)
from repo_release_tools.config import RrtConfig, VersionGroup
from repo_release_tools.sync._http import FetchError
from repo_release_tools.sync.github import GitHubClient, parse_github_repo, read_github_token
from repo_release_tools.sync.matching import same_version
from repo_release_tools.ui import VerbosePrinter
from repo_release_tools.version.render import render_pep440, render_semver
from repo_release_tools.workflow import git

PREFLIGHT_EPILOG = (
    "  $ rrt release preflight\n"
    "  $ rrt release preflight --version 1.4.0\n"
    "  $ rrt release preflight --json"
)

FAILED_CONCLUSIONS = frozenset(
    {"failure", "timed_out", "startup_failure", "action_required", "cancelled"}
)
NEUTRAL_CONCLUSIONS = frozenset({"skipped", "neutral"})

CheckStatus = Literal["ok", "warn", "fail", "skipped"]


@dataclass(frozen=True)
class PreflightCheck:
    """One answered or skipped question.

    Attributes:
        name: ``version``, ``branch``, ``workflow`` or ``registry``.
        status: ``ok``, ``warn``, ``fail`` or ``skipped``.
        message: What was found, or why the check was skipped.
    """

    name: str
    status: CheckStatus
    message: str


@dataclass(frozen=True)
class ReleasePreflightResult:
    """Outcome of a preflight; the ``--json`` object and the MCP result.

    Attributes:
        ok: ``False`` when a check failed or *error* is set.
        group: Version group, once resolved.
        version: Version the checks are about.
        checks: Every check in display order.
        error: Why no check ran at all.
    """

    ok: bool
    group: str | None = None
    version: str | None = None
    checks: tuple[PreflightCheck, ...] = ()
    error: str | None = None


def _connect(config: RrtConfig, environ: Mapping[str, str]) -> GitHubClient | str:
    """Return a client for the primary remote, or the reason why there is none.

    The reason never contains the remote URL, which can hold credentials.
    """
    remote = config.primary_remote
    url = git.remote_url(config.root, remote)
    if url is None:
        return f"there is no remote {remote!r}"
    repo = parse_github_repo(url)
    if repo is None:
        return f"remote {remote!r} is not a github.com repository"
    token = read_github_token(environ)
    if token is None:
        return "set GITHUB_TOKEN or GH_TOKEN to ask GitHub"
    return GitHubClient(*repo, token)


def _check_version(
    config: RrtConfig, group: VersionGroup, current: str, version: str, client: GitHubClient | str
) -> PreflightCheck:
    """Compare the version file with *version* and with the newest draft release (P1).

    Args:
        config: Loaded rrt configuration.
        group: Version group to check.
        current: Version the primary target holds.
        version: Planned version.
        client: GitHub client, or the reason why there is none.
    """

    def result(status: CheckStatus, message: str) -> PreflightCheck:
        return PreflightCheck("version", status, message)

    path = group.primary_target().path.relative_to(config.root).as_posix()
    if not same_version(current, version, ""):
        return result("fail", f"{path} has {current}, not {version}")
    if isinstance(client, str):
        return result("skipped", client)
    try:
        tags = client.draft_tags()
    except FetchError as exc:
        return result("skipped", f"GitHub gave no answer: {exc}")
    if not tags:
        return result("skipped", "no draft release is visible; drafts need push access")
    prefix = group.tag_prefix.replace("{group}", group.name)
    drafts = [tag.removeprefix(prefix) for tag in tags if tag.startswith(prefix)]
    drafted = next((draft for draft in drafts if draft[:1].isdigit()), None)
    if drafted is None:
        return result("skipped", f"no draft release tag starts with {prefix!r} and a version")
    if not same_version(current, drafted, ""):
        return result("fail", f"{path} has {current}, draft release says {drafted}")
    return result("ok", f"{path} has {current}, as draft release {prefix}{drafted}")


def _spellings(version: str) -> list[str]:
    """Return *version* first, then its SemVer and PEP 440 forms where they differ."""
    spellings = [version, render_semver(version)]
    with suppress(RuntimeError):  # a label such as -nightly has no PEP 440 form
        spellings.append(render_pep440(version))
    return list(dict.fromkeys(spellings))


def _check_branch(config: RrtConfig, group: VersionGroup, version: str) -> PreflightCheck:
    """Check that the release branch name is still free on the remote (P2).

    The branch may carry either spelling of the version, so each of them is looked up.
    """
    template = group.release_branch
    try:
        branches = [template.format(version=spelling) for spelling in _spellings(version)]
    except (AttributeError, IndexError, KeyError, ValueError):
        return PreflightCheck("branch", "fail", f"release_branch {template!r} cannot be rendered")
    remote = config.primary_remote
    for branch in dict.fromkeys(branches):
        try:
            taken = git.remote_branch_exists(config.root, remote, branch)
        except RuntimeError as exc:
            return PreflightCheck("branch", "skipped", str(exc))
        if taken:
            return PreflightCheck("branch", "fail", f"{branch} already exists on {remote}")
    return PreflightCheck("branch", "ok", f"{branches[0]} is free on {remote}")


def workflow_health(conclusions: Sequence[str]) -> tuple[CheckStatus, str]:
    """Judge the latest completed runs of one workflow, newest first.

    Skipped and neutral runs say nothing and are ignored. The newest run left decides:
    a success is ``ok`` whatever came before it, a failure is ``warn`` with the number
    of failures in a row, and an unclear conclusion such as ``stale`` is ``skipped``.
    """
    if not conclusions:
        return "skipped", "no completed run"
    decisive = [item for item in conclusions if item not in NEUTRAL_CONCLUSIONS]
    if not decisive or decisive[0] == "success":
        return "ok", "healthy"
    latest = decisive[0]
    if latest not in FAILED_CONCLUSIONS:
        return "skipped", f"unclear conclusion {latest!r}"
    count = len(list(takewhile(FAILED_CONCLUSIONS.__contains__, decisive)))
    runs = "run" if count == 1 else f"{count} runs"
    return "warn", f"the last {runs} did not succeed ({latest})"


def _check_workflow(client: GitHubClient, workflow: str, branch: str) -> PreflightCheck:
    """Check the latest runs of *workflow* on *branch*."""
    try:
        status, text = workflow_health(client.run_conclusions(workflow, branch))
    except FetchError as exc:
        reason = "knows no such workflow file" if exc.missing else f"gave no answer: {exc}"
        return PreflightCheck("workflow", "skipped", f"{workflow}: GitHub {reason}")
    where = f" on {branch}" if status in ("ok", "skipped") else ""
    return PreflightCheck("workflow", status, f"{workflow}: {text}{where}")


def _check_workflows(group: VersionGroup, client: GitHubClient | str) -> list[PreflightCheck]:
    """Check every watched workflow on the default branch (P3)."""

    def skipped(message: str) -> list[PreflightCheck]:
        return [PreflightCheck("workflow", "skipped", message)]

    if not group.release.watch_workflows:
        return skipped("[tool.rrt.release].watch_workflows is not set")
    if isinstance(client, str):
        return skipped(client)
    try:
        branch = client.default_branch()
    except FetchError as exc:
        return skipped(f"GitHub gave no answer: {exc}")
    return [_check_workflow(client, name, branch) for name in group.release.watch_workflows]


def _check_registry(config: RrtConfig, group: VersionGroup, version: str) -> PreflightCheck:
    """Check that the registry does not hold *version* yet."""
    found = verify_release(config, version=version, group=group.name)
    if found.listed_without_files:
        message = f"{found.message}; deleted file names cannot be uploaded again"
        return PreflightCheck("registry", "warn", message)
    statuses: dict[str, CheckStatus] = {"found": "fail", "not-found": "ok"}
    return PreflightCheck("registry", statuses.get(found.status, "skipped"), found.message)


def run_preflight(
    config: RrtConfig,
    *,
    version: str | None = None,
    group: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> ReleasePreflightResult:
    """Run every check; shared by the CLI and ``rrt_release_preflight``.

    Args:
        config: Loaded rrt configuration.
        version: Planned version; the group's current version when ``None``.
        group: Version group name; the default group when ``None``.
        environ: Environment to read the GitHub token from; the process's own
            when ``None``.

    Returns:
        The checks, or ``error`` without any check for wrong input.
    """
    try:
        resolved = config.resolve_group(group)
        current = read_release_version(resolved)
        planned = check_bare_version(version, resolved) if version is not None else current
    except ValueError as exc:
        return ReleasePreflightResult(ok=False, group=group, version=version, error=str(exc))
    client = _connect(config, os.environ if environ is None else environ)
    checks = (
        _check_version(config, resolved, current, planned, client),
        _check_branch(config, resolved, planned),
        *_check_workflows(resolved, client),
        _check_registry(config, resolved, planned),
    )
    return ReleasePreflightResult(
        ok=all(check.status != "fail" for check in checks),
        group=resolved.name,
        version=planned,
        checks=checks,
    )


@dataclass(frozen=True)
class ReleasePreflightOptions:
    """Typed view of ``argparse.Namespace`` for ``rrt release preflight``."""

    version: str | None
    group: str | None
    json: bool
    verbose: int

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> ReleasePreflightOptions:
        """Build the options from a parsed namespace; every flag has a default."""
        return cls(version=args.version, group=args.group, json=args.json, verbose=args.verbose)


def _render(result: ReleasePreflightResult, p: VerbosePrinter) -> None:
    """Print one line per check and a closing summary; failures are summed up on stderr."""
    p.section(f"Release {result.version}")
    for check in result.checks:
        text = f"{check.name:<10}{check.message}"
        match check.status:
            case "ok":
                p.ok(text)
            case "warn":
                p.warn(text)
            case "fail":
                p.line(text, ok=False)
            case _:
                p.obsolete(f"{check.name:<10}skipped: {check.message}")
    p.blank_line()
    counts = {
        status: sum(check.status == status for check in result.checks)
        for status in ("fail", "warn", "skipped")
    }
    if counts["fail"]:
        noun = "check" if counts["fail"] == 1 else "checks"
        p.line(f"{counts['fail']} {noun} failed.", ok=False, stream=sys.stderr)
        return
    notes = [
        f"{counts[status]} {label}"
        for status, label in (("warn", "with a warning"), ("skipped", "skipped"))
        if counts[status]
    ]
    p.line(f"No check failed{', ' if notes else ''}{', '.join(notes)}.", ok=not notes or None)


def cmd_release_preflight(args: argparse.Namespace) -> int:
    """Run the preflight checks; exit 1 when one fails or the input is wrong."""
    opts = ReleasePreflightOptions.from_args(args)
    p = VerbosePrinter(verbose=opts.verbose)
    try:
        config = load_release_config()
    except ValueError as exc:
        result = ReleasePreflightResult(ok=False, error=str(exc))
    else:
        result = run_preflight(config, version=opts.version, group=opts.group)
    if opts.json:
        sys.stdout.write(json.dumps(asdict(result), indent=2) + "\n")
    elif result.error is not None:
        p.line(result.error, ok=False, stream=sys.stderr)
    else:
        _render(result, p)
    return 0 if result.ok else 1


def register_subcommand(
    release_subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    """Register `preflight` under the existing release subparser group."""
    parser = release_subparsers.add_parser(
        "preflight",
        help="Look for blockers before a release is published.",
        description=(
            "Compare the version with the newest draft release, look for a leftover release "
            "branch, check the watched workflows and ask the package registry. Read-only. "
            "A check without an answer is reported as skipped, never as passed."
        ),
        epilog=PREFLIGHT_EPILOG,
    )
    parser.add_argument(
        "--version",
        default=None,
        metavar="VERSION",
        help="Planned version, without tag prefix (default: the group's current version).",
    )
    parser.add_argument(
        "--group",
        default=None,
        metavar="NAME",
        help="Version group name (default: the default group).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print the result as one JSON object.",
    )
    parser.set_defaults(handler=cmd_release_preflight)

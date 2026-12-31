"""Find, record and ask for a person's approval of a publish review.

An approval belongs to one digest, one commit and one target. It comes from a Git note
written after a question in the terminal, from a protected environment on GitHub, or
from a manual GitLab job. The two CI sources trust the variables of the runner.

A note can also hold approvals of single files. Such an approval belongs to the content of
one file, so it counts for every commit until that file changes.

Two results are kept apart. "Nobody approved" is ``None`` plus a reason for the caller's
``on_reason``. "The question could not be answered" is a :class:`PublishReviewError`.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import IO

from repo_release_tools.publish.models import (
    Approval,
    FileApproval,
    Finding,
    PublishReviewError,
    Review,
)
from repo_release_tools.publish.snapshot import BlobReader
from repo_release_tools.publish.text import visible
from repo_release_tools.sync._http import FetchError
from repo_release_tools.sync.github import GitHubClient, parse_github_repo, read_github_token
from repo_release_tools.ui import VerbosePrinter

NOTES_REF = "refs/notes/rrt/publish-approvals"
SOURCES = ("note", "github", "gitlab")
CI_VARIABLES = ("CI", "GITHUB_ACTIONS", "GITLAB_CI")
DIGEST_PREFIX = 8

_COMMIT_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_RUN_ID_RE = re.compile(r"[0-9]+")
_GITHUB_SERVER = "https://github.com"

type OnReason = Callable[[str], None]


def _ignore(_reason: str) -> None:
    """Drop a reason nobody asked for."""


# Git notes


def _git(root: Path, args: Sequence[str], *, stdin: bytes = b"") -> bytes:
    """Run ``git <args>`` in *root* and return its output.

    Raises:
        PublishReviewError: When git fails, or skips a notes ref it cannot read.
    """
    name = f"git {args[0]}"
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=root,
            env={**os.environ, "LC_ALL": "C"},
            input=stdin,
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise PublishReviewError(f"{name} could not run: {exc.strerror}") from None
    detail = visible(os.fsdecode(result.stderr).strip())
    if result.returncode != 0 or "ignoring broken ref" in detail:
        raise PublishReviewError(f"{name} failed (exit {result.returncode}): {detail}")
    return result.stdout


def _read_line(line: bytes, kind: type[Approval | FileApproval]) -> dict[str, str] | None:
    """Return the values of one line of a note that has exactly the fields of *kind*."""
    try:
        data = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or set(data) != {item.name for item in fields(kind)}:
        return None
    return data if all(isinstance(value, str) for value in data.values()) else None


def _parse_line(line: bytes) -> Approval | None:
    """Return the approval in one line of a note, or ``None`` for anything else."""
    data = _read_line(line, Approval)
    if data is None:
        return None
    approval = Approval(**data)
    needed = (approval.digest, approval.commit, approval.target, approval.approver)
    if approval.source != "note" or not all(value.strip() for value in needed):
        return None
    return approval


def _require_commit_id(commit: str) -> None:
    """Refuse anything but a full object id, so that no name or option reaches git."""
    if not _COMMIT_RE.fullmatch(commit):
        raise PublishReviewError(f"not a full commit id: {visible(commit)!r}")


def write_note(root: Path, approval: Approval) -> None:
    """Append *approval* as one JSON line to the note of its commit.

    Args:
        root: Directory inside the repository.
        approval: Approval with source ``note``.

    Raises:
        PublishReviewError: When git fails, or when :func:`read_notes` would skip the line.
    """
    _require_commit_id(approval.commit)
    line = json.dumps(asdict(approval)).encode("ascii")
    if _parse_line(line) is None:
        raise PublishReviewError("the approval is incomplete or does not come from the terminal")
    _git(root, ["cat-file", "-e", f"{approval.commit}^{{commit}}"])
    _git(root, ["notes", f"--ref={NOTES_REF}", "append", "-F", "-", approval.commit], stdin=line)


def write_file_approvals(root: Path, commit: str, approvals: Sequence[FileApproval]) -> None:
    """Append *approvals* to the note of *commit*, one JSON line for each.

    Args:
        root: Directory inside the repository.
        commit: Full id of the commit the files were reviewed in.
        approvals: At least one approval.

    Raises:
        PublishReviewError: When git fails.
    """
    _require_commit_id(commit)
    text = "\n".join(json.dumps(asdict(approval)) for approval in approvals).encode("ascii")
    _git(root, ["notes", f"--ref={NOTES_REF}", "append", "-F", "-", commit], stdin=text)


def file_approvals(root: Path, review: Review) -> dict[str, str]:
    """Return ``path -> approver`` for every pending path of *review* that was approved.

    The notes of all commits count, because the digest of a file names its content.

    Args:
        root: Directory inside the repository.
        review: Review with its pending paths.

    Raises:
        PublishReviewError: When git fails.
    """
    listed = _git(root, ["notes", f"--ref={NOTES_REF}", "list"]).decode("ascii").splitlines()
    found: dict[str, str] = {}
    with BlobReader(root) as read:
        for entry in listed:
            for line in read(entry.split()[0]).split(b"\n"):
                data = _read_line(line, FileApproval)
                if data is None or not data["approver"].strip():
                    continue
                path = data["path"]
                known = (review.spec.target, review.pending.get(path))
                if (data["target"], data["digest"]) == known:
                    found.setdefault(path, data["approver"])
    return {path: found[path] for path in review.pending if path in found}


def read_notes(root: Path, commit: str) -> tuple[Approval, ...]:
    """Return the approvals noted on *commit*, oldest first.

    Lines that are not a complete approval are skipped. The result is not checked
    against a review; :func:`find_approval` does that.

    Args:
        root: Directory inside the repository.
        commit: Full commit id.

    Raises:
        PublishReviewError: When git fails. A commit without a note is no failure.
    """
    _require_commit_id(commit)
    listed = _git(root, ["notes", f"--ref={NOTES_REF}", "list"]).decode("ascii").splitlines()
    notes = {annotated: blob for blob, annotated in map(str.split, listed)}
    if commit not in notes:
        return ()
    lines = _git(root, ["cat-file", "blob", notes[commit]]).split(b"\n")
    return tuple(found for found in map(_parse_line, lines) if found is not None)


def _note_approval(root: Path, review: Review, on_reason: OnReason) -> Approval | None:
    """Return the noted approval of exactly this *review*."""
    commit = review.spec.commit
    wanted = (review.digest, commit, review.spec.target)
    noted = read_notes(root, commit)
    for approval in noted:
        if (approval.digest, approval.commit, approval.target) == wanted:
            return approval
    if noted:
        on_reason(f"the approvals on {commit} are for another target, commit or review result")
    else:
        on_reason(f"no approval recorded for {commit}")
    return None


# CI


def _ci_approval(review: Review, login: str, source: str) -> Approval:
    """Return an approval of *review* by *login*."""
    return Approval(review.digest, review.spec.commit, review.spec.target, login, source)


def github_approval(
    environ: Mapping[str, str],
    review: Review,
    *,
    environment: str,
    client: GitHubClient,
    on_reason: OnReason = _ignore,
) -> Approval | None:
    """Return the approval a person gave in a protected GitHub environment.

    It proves an approval of the workflow run, not of the digest. Only
    :func:`find_approval` compares the digest that the review job handed over.

    A rejection for the environment always wins. GitHub does not document the order of
    the entries, so an approval cannot be shown to be the later one.

    Args:
        environ: Environment of the job.
        review: Review to approve.
        environment: Name of the protected environment.
        client: Client for the repository of the run.
        on_reason: Receives the reason when there is no approval.

    Raises:
        PublishReviewError: When GitHub gives no usable answer.
    """
    if environ.get("GITHUB_ACTIONS") != "true":
        on_reason("not running in GitHub Actions")
        return None
    if environ.get("GITHUB_SHA") != review.spec.commit:
        on_reason("the workflow run belongs to another commit (GITHUB_SHA)")
        return None
    run_id = environ.get("GITHUB_RUN_ID", "")
    if not _RUN_ID_RE.fullmatch(run_id):
        on_reason("GITHUB_RUN_ID is missing or not a number")
        return None
    try:
        history = client.run_approvals(run_id)
    except FetchError as exc:
        raise PublishReviewError(f"GitHub did not list the approvals of the run: {exc}") from None
    entries = [entry for entry in history if environment in entry.environments]
    if any(entry.state == "rejected" for entry in entries):
        on_reason(f"environment '{environment}' was rejected in this run; start a new run")
        return None
    for entry in entries:
        if entry.state == "approved" and entry.user_type == "User" and entry.login:
            return _ci_approval(review, entry.login, "github")
    on_reason(f"no person approved environment '{environment}' in this run")
    return None


def gitlab_approval(
    environ: Mapping[str, str], review: Review, *, on_reason: OnReason = _ignore
) -> Approval | None:
    """Return the approval a person gave by starting a manual GitLab job.

    The runner's variables are the only evidence; no request is sent. Only
    :func:`find_approval` compares the digest that the review job handed over.

    Args:
        environ: Environment of the job.
        review: Review to approve.
        on_reason: Receives the reason when there is no approval.
    """
    login = environ.get("GITLAB_USER_LOGIN", "")
    checks = (
        (environ.get("GITLAB_CI") == "true", "not running in GitLab CI"),
        (
            environ.get("CI_COMMIT_SHA") == review.spec.commit,
            "the pipeline belongs to another commit (CI_COMMIT_SHA)",
        ),
        (environ.get("CI_JOB_MANUAL") == "true", "the job was not started by hand"),
        (environ.get("CI_COMMIT_REF_PROTECTED") == "true", "the branch or tag is not protected"),
        (bool(login), "GITLAB_USER_LOGIN is missing"),
    )
    for passed, reason in checks:
        if not passed:
            on_reason(reason)
            return None
    return _ci_approval(review, login, "gitlab")


def _github_client(
    environ: Mapping[str, str],
    factory: Callable[[str, str, str], GitHubClient],
    on_reason: OnReason,
) -> GitHubClient | None:
    """Build the client for the repository of the run.

    The client only talks to github.com. On another server its token would go to the
    wrong host, and a stranger's repository of the same name could answer.
    """
    if environ.get("GITHUB_ACTIONS") != "true":
        on_reason("not running in GitHub Actions")
        return None
    if environ.get("GITHUB_SERVER_URL", _GITHUB_SERVER) != _GITHUB_SERVER:
        on_reason("only github.com is supported (GITHUB_SERVER_URL)")
        return None
    names = parse_github_repo(f"{_GITHUB_SERVER}/{environ.get('GITHUB_REPOSITORY', '')}")
    if names is None:
        on_reason("GITHUB_REPOSITORY is missing or not owner/repo")
        return None
    token = read_github_token(environ)
    if token is None:
        on_reason("no token in GITHUB_TOKEN or GH_TOKEN")
        return None
    return factory(*names, token)


def find_approval(
    root: Path,
    review: Review,
    *,
    sources: Sequence[str],
    environment: str,
    environ: Mapping[str, str],
    expected_digest: str | None,
    github_client_factory: Callable[[str, str, str], GitHubClient] = GitHubClient,
    on_reason: OnReason = _ignore,
) -> Approval | None:
    """Return the first approval of *review*, asking the *sources* in their order.

    The CI sources only count when *expected_digest* equals the digest of *review*.
    A person approved what the review job showed, and the mirror or the rules may have
    changed since then.

    Args:
        root: Directory inside the repository.
        review: Review that needs an approval.
        sources: Names from :data:`SOURCES`; no other source counts.
        environment: Name of the protected GitHub environment.
        environ: Environment variables.
        expected_digest: Digest handed over from the review job.
        github_client_factory: Called with owner, repository and token.
        on_reason: Receives ``"<source>: <reason>"`` for each source without an approval.

    Raises:
        PublishReviewError: For an unknown source, or when a source gives no answer.
    """
    for source in sources:
        if source not in SOURCES:
            raise PublishReviewError(f"unknown approval source {source!r}")

        def explain(reason: str, source: str = source) -> None:
            on_reason(f"{source}: {reason}")

        found = None
        if source == "note":
            found = _note_approval(root, review, explain)
        elif not expected_digest:
            explain("no expected digest was handed over from the review job")
        elif expected_digest != review.digest:
            explain("the result differs from the reviewed one; run the review again")
        elif source == "gitlab":
            found = gitlab_approval(environ, review, on_reason=explain)
        elif client := _github_client(environ, github_client_factory, explain):
            found = github_approval(
                environ, review, environment=environment, client=client, on_reason=explain
            )
        if found is not None:
            return found
    return None


# Terminal


def _print_findings(
    printer: VerbosePrinter, title: str, findings: Sequence[Finding], stream: IO[str]
) -> None:
    """Print every finding with its place, line, fingerprint and exception."""
    printer.action(f"{title} ({len(findings)})", stream=stream)
    for finding in findings:
        place = f"{finding.path}:{finding.line}" if finding.line else f"{finding.path} (file name)"
        printer.line(visible(f"{finding.rule}: {place}"), indent=2, stream=stream)
        printer.meta("Line", visible(finding.text), indent=4, stream=stream)
        printer.meta("Fingerprint", visible(finding.fingerprint), indent=4, stream=stream)
        if finding.reason is not None:
            printer.meta("Exception", visible(finding.reason), indent=4, stream=stream)


def _print_review(review: Review, stream: IO[str]) -> None:
    """Print what would become public and every decision the person takes."""
    printer = VerbosePrinter()
    spec = review.spec
    for key, value in (
        ("Target", spec.target),
        ("Remote", spec.remote_url),
        ("Branch", spec.branch),
        ("Commit", spec.commit),
        ("Message", spec.message),
        ("Identity", spec.identity),
    ):
        printer.meta(key, visible(value), stream=stream)
    printer.line(
        f"Already public: {len(review.changed)} changed, {len(review.removed)} removed",
        stream=stream,
    )
    paths = (
        ("New files", [change.path for change in review.new]),
        *(
            [("Changed files", [change.path for change in review.changes_to_approve])]
            if review.approve_changes
            else []
        ),
        ("Not checked", review.unchecked),
    )
    for title, names in paths:
        printer.action(f"{title} ({len(names)})", stream=stream)
        for name in names:
            printer.line(visible(name), indent=2, stream=stream)
    _print_findings(printer, "Findings", review.findings, stream)
    _print_findings(printer, "Excepted findings", review.excepted, stream)


def confirm_in_terminal(
    review: Review,
    *,
    stdin: IO[str],
    stdout: IO[str],
    environ: Mapping[str, str],
    approver: str,
    files: Sequence[str] = (),
) -> Approval | None:
    """Show every decision, then ask for the start of the digest.

    The digest itself is not printed. The person reads it on the review page.

    Args:
        review: Review to approve.
        stdin: Terminal to read the answer from.
        stdout: Terminal to print to.
        environ: Environment variables; any of :data:`CI_VARIABLES` refuses.
        approver: Name to record.
        files: Paths the approval is limited to; empty for the whole review.

    Returns:
        The approval, not yet written; ``None`` when the answer does not match.

    Raises:
        PublishReviewError: When no person can be asked here.
    """
    for name in CI_VARIABLES:
        if environ.get(name):
            raise PublishReviewError(f"an approval in the terminal is not possible in CI ({name})")
    if not (stdin.isatty() and stdout.isatty()):
        raise PublishReviewError("an approval needs a person at a terminal")
    if not approver.strip():
        raise PublishReviewError("an approval needs the name of the approver")
    _print_review(review, stdout)
    printer = VerbosePrinter()
    if files:
        printer.action(f"You approve only these files ({len(files)})", stream=stdout)
        for path in files:
            printer.line(visible(path), indent=2, stream=stdout)
    printer.line(
        f"To approve, type the first {DIGEST_PREFIX} characters of the digest on the review page: ",
        newline=False,
        stream=stdout,
    )
    stdout.flush()
    try:
        answer = stdin.readline().strip().lower()
    except KeyboardInterrupt:
        answer = ""
        printer.blank_line(stream=stdout)
    if len(answer) != DIGEST_PREFIX or answer != review.digest[:DIGEST_PREFIX]:
        printer.warn("Not approved: the answer does not match the digest.", stream=stdout)
        return None
    return Approval(
        digest=review.digest,
        commit=review.spec.commit,
        target=review.spec.target,
        approver=approver.strip(),
        source="note",
        at=datetime.now(UTC).isoformat(timespec="seconds"),
    )

"""Show a publish review on the terminal and as JSON.

Shared by `rrt git publish-review`, `rrt git publish-snapshot` and the MCP server. Names
come from the repository, so everything passes
:func:`~repo_release_tools.publish.text.visible`. The matched text of a finding is never
shown, because the log of a CI job may be public; it is on the review page. The digest is
only part of the JSON, because a person has to read it on that page before approving.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import IO, Any

from repo_release_tools.commands._common import describe_config_load_error
from repo_release_tools.publish.models import TREE_PATH, Finding, PublishReviewError, Review
from repo_release_tools.publish.service import Decision, PublishRequest
from repo_release_tools.publish.text import visible
from repo_release_tools.ui import DryRunPrinter, VerbosePrinter
from repo_release_tools.workflow import git

_BARE_KEY_RE = re.compile(r"[A-Za-z0-9_-]+")
_SURROGATE_RE = re.compile("[\ud800-\udfff]")

type Printer = DryRunPrinter | VerbosePrinter


def failure_text(exc: Exception, root: Path) -> str:
    """Return what a person should read about a failed review or publish, safe to show.

    Args:
        exc: A :class:`PublishReviewError`, or an error of the config loader or of git.
        root: Directory in the repository whose configuration was loaded.
    """
    if isinstance(exc, FileNotFoundError | ValueError | RuntimeError):
        top = git.repository_root(root) or root
        return visible(describe_config_load_error(exc, top).text, keep="\n")
    return visible(str(exc), keep="\n")


def print_failure(exc: Exception, root: Path, *, verbose: int = 0) -> None:
    """Print :func:`failure_text` to standard error."""
    printer = VerbosePrinter(verbose=verbose)
    printer.line(failure_text(exc, root), ok=False, stream=sys.stderr)


def _place(finding: Finding) -> str:
    """Return where *finding* is, for a person."""
    return f"{finding.path}:{finding.line}" if finding.line else f"{finding.path} (file name)"


def print_review(printer: Printer, review: Review, *, stream: IO[str] | None = None) -> None:
    """Print the counts, every path and finding to decide, and every exception.

    Args:
        printer: Printer of the command.
        review: Review to show.
        stream: Where to print; standard output by default.
    """
    printer.action(
        f"Already public: {len(review.changed)} changed, {len(review.removed)} removed",
        stream=stream,
    )
    groups = (
        ("New files", [change.path for change in review.new]),
        ("Changed files", [change.path for change in review.changes_to_approve]),
        ("Not checked", review.unchecked),
        ("Findings", [f"{f.rule}: {_place(f)} [{f.fingerprint}]" for f in review.findings]),
        ("Excepted findings", [f"{f.rule}: {_place(f)} ({f.reason})" for f in review.excepted]),
    )
    for title, items in groups:
        if items:
            printer.action(f"{title} ({len(items)})", stream=stream)
            for item in items:
                printer.list_item(visible(item), stream=stream)


def print_decision(
    printer: Printer, request: PublishRequest, decision: Decision, *, stream: IO[str] | None = None
) -> None:
    """Print whether the snapshot may be published, and why not."""
    if decision.approval is not None:
        who = f"{decision.approval.approver} ({decision.approval.source})"
        printer.line(f"Approved by {visible(who)}", ok=True, stream=stream)
    elif decision.allowed and decision.approved_files:
        names = ", ".join(sorted(set(decision.approved_files.values())))
        printer.line(f"Approved file by file by {visible(names)}", ok=True, stream=stream)
    elif decision.allowed and request.gated:
        printer.line("No approval needed", ok=True, stream=stream)
    elif decision.allowed:
        printer.line("This target requires no approval", stream=stream)
    else:
        printer.warn("Not approved", stream=stream)
        if TREE_PATH in decision.open_files:
            text = f"A finished tree always needs an approval, as {TREE_PATH} with --file"
            printer.list_item(text, stream=stream)
        if decision.approved_files:
            printer.action(f"Still open ({len(decision.open_files)})", stream=stream)
            for path in decision.open_files:
                printer.list_item(visible(path), stream=stream)
            printer.action("Reasons", stream=stream)
        for reason in decision.reasons:
            printer.list_item(visible(reason), stream=stream)


def _toml_string(text: str) -> str:
    """Return *text* as a TOML basic string without any hidden character."""
    shown = text.replace("\\", "\\\\").replace('"', '\\"')
    escaped = "".join(char if visible(char) == char else f"\\U{ord(char):08X}" for char in shown)
    return f'"{escaped}"'


def exception_blocks(
    target: str, findings: Sequence[Finding], *, rules_file: str | None = None
) -> str:
    """Return the TOML that would accept *findings*, one table per distinct finding.

    A path that is not valid UTF-8 cannot be written in TOML and is left out. With a
    *rules_file* the tables are written for that file, where they stand at the top level.
    """
    key = target if _BARE_KEY_RE.fullmatch(target) else _toml_string(target)
    table = "exceptions" if rules_file else f"tool.rrt.publish_targets.{key}.exceptions"
    distinct = dict.fromkeys(
        (f.rule, f.path, f.fingerprint) for f in findings if not _SURROGATE_RE.search(f.path)
    )
    return "\n\n".join(
        f"[[{table}]]\n"
        f"rule = {_toml_string(rule)}\n"
        f"path = {_toml_string(path)}\n"
        f'finding = "{mark}"\n'
        'reason = "TODO: say why this may become public"'
        for rule, path, mark in distinct
    )


def _finding_data(finding: Finding) -> dict[str, Any]:
    """Return *finding* without the matched text."""
    data: dict[str, Any] = {
        "rule": finding.rule,
        "path": finding.path,
        "line": finding.line,
        "fingerprint": finding.fingerprint,
    }
    if finding.reason is not None:
        data["reason"] = finding.reason
    return data


def review_data(request: PublishRequest, decision: Decision) -> dict[str, Any]:
    """Return the review as plain data without any file content."""
    review = decision.review
    return {
        "kind": review.spec.kind,
        "commit": review.spec.commit,
        "digest": review.digest,
        "needs_approval": request.gated and review.needs_approval,
        "approved": decision.approval is not None
        or (decision.allowed and bool(decision.approved_files)),
        "approved_files": list(decision.approved_files),
        "open_files": list(decision.open_files),
        "new": [change.path for change in review.new],
        "changed": [change.path for change in review.changed],
        "removed": list(review.removed),
        "unchecked": list(review.unchecked),
        "findings": [_finding_data(finding) for finding in review.findings],
        "excepted": [_finding_data(finding) for finding in review.excepted],
    }


FAILURES = (PublishReviewError, FileNotFoundError, ValueError, RuntimeError)
"""What a review or a publish can raise and :func:`failure_text` can explain."""

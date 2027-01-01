"""Render a publish review as one HTML page that needs no network and no script.

Every value from the repository is untrusted. It passes :func:`_text`, which spells out
hidden characters and escapes markup, before it reaches the page.
"""

from __future__ import annotations

import html
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from importlib import resources
from string import Template
from typing import NamedTuple

from repo_release_tools.publish.models import (
    TREE_PATH,
    FileChange,
    Finding,
    PublishReviewError,
    Review,
)
from repo_release_tools.publish.text import visible

DEFAULT_TEMPLATE = "publish-review.html"
PLACEHOLDERS = (
    "status",
    "summary",
    "target",
    "remote_url",
    "branch",
    "commit",
    "published",
    "message",
    "identity",
    "digest",
    "decisions",
    "changes",
)
REQUIRED_PLACEHOLDERS = ("decisions", "digest")

_CONTEXT_LINES = 3
_HUNK_RE = re.compile(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_KINDS = {"+": "add", "-": "del", "\\": "note"}


class _DiffLine(NamedTuple):
    """One line of a unified diff.

    Attributes:
        kind: ``file``, ``hunk``, ``add``, ``del``, ``note`` or ``same``.
        number: Line number in the new file; ``None`` when the line is not in it.
        text: The line with its leading sign.
    """

    kind: str
    number: int | None
    text: str


def _diff_lines(diff: str) -> Iterator[_DiffLine]:
    """Yield the lines of *diff* with their kind and new line number.

    Only what precedes the first hunk is a header. Inside a hunk ``--- x`` is a
    deleted line.
    """
    number: int | None = None
    for text in diff.removesuffix("\n").split("\n"):
        if match := _HUNK_RE.match(text):
            number = int(match[1])
            yield _DiffLine("hunk", None, text)
        elif number is None:
            yield _DiffLine("file", None, text)
        else:
            kind = _KINDS.get(text[:1], "same")
            if kind in ("add", "same"):
                yield _DiffLine(kind, number, text)
                number += 1
            else:
                yield _DiffLine(kind, None, text)


def _text(value: str, *, keep: str = "") -> str:
    """Return *value* safe for HTML text and quoted attributes."""
    return html.escape(visible(value, keep=keep), quote=True)


def _diff_html(change: FileChange) -> str:
    """Return the diff of *change*, or a note that nothing could read it."""
    if change.diff is None:
        return '<p class="unchecked">Not checked: binary, submodule or LFS pointer.</p>'
    lines = "\n".join(
        f'<span class="{line.kind}">{_text(line.text, keep="\t")}</span>'
        for line in _diff_lines(change.diff)
    )
    return f"<pre>{lines}</pre>"


def _context(finding: Finding, diff: str | None) -> tuple[list[str], list[str]]:
    """Return the lines around *finding* as far as the diff holds them.

    A finding in an unchanged part of the file has none. Neither has one whose line in
    the diff differs, because the neighbours would then be the wrong ones.
    """
    lines = {line.number: line.text[1:] for line in _diff_lines(diff or "") if line.number}
    if lines.get(finding.line) != finding.text:
        return [], []
    before = range(finding.line - _CONTEXT_LINES, finding.line)
    after = range(finding.line + 1, finding.line + _CONTEXT_LINES + 1)
    return [lines[n] for n in before if n in lines], [lines[n] for n in after if n in lines]


def _finding_html(finding: Finding, diff: str | None) -> str:
    """Return one finding with its marked line, its context and its exception."""
    place = f"{finding.path}:{finding.line}" if finding.line else f"{finding.path} (file name)"
    before, after = _context(finding, diff)
    lines = [
        *(_text(line, keep="\t") for line in before),
        f"<mark>{_text(finding.text, keep='\t')}</mark>",
        *(_text(line, keep="\t") for line in after),
    ]
    reason = ""
    if finding.reason is not None:
        reason = f"<p>Exception: {_text(finding.reason)}</p>"
    return (
        f"<li><p><strong>{_text(finding.rule)}</strong> in <code>{_text(place)}</code></p>"
        f'<pre class="context">{"\n".join(lines)}</pre>{reason}'
        f"<p>Fingerprint <code>{_text(finding.fingerprint)}</code></p></li>"
    )


def _section(title: str, items: Sequence[str]) -> str:
    """Return a section with a counted heading; empty without *items*."""
    if not items:
        return ""
    return f"<section><h3>{title} ({len(items)})</h3><ul>{''.join(items)}</ul></section>"


def _approved_note(path: str, approved: Mapping[str, str]) -> str:
    """Return who approved *path*, or nothing."""
    return f" (approved by {_text(approved[path])})" if path in approved else ""


def _path_items(paths: Iterable[str], approved: Mapping[str, str]) -> list[str]:
    """Return one list item per path."""
    return [
        f"<li><code>{_text(path)}</code>{_approved_note(path, approved)}</li>" for path in paths
    ]


def _decisions_html(review: Review, approved: Mapping[str, str]) -> str:
    """Return everything a person has to decide, and every exception to it."""
    diffs = {change.path: change.diff for change in (*review.new, *review.changed)}
    new, changed = (
        [
            f"<li><details{'' if change.path in approved else ' open'}><summary>"
            f"<code>{_text(change.path)}</code>{_approved_note(change.path, approved)}</summary>"
            f"{_diff_html(change)}</details></li>"
            for change in changes
        ]
        for changes in (review.new, review.changes_to_approve)
    )
    whole = [TREE_PATH] if TREE_PATH in review.pending else []
    sections = (
        _section("Finished tree with its message and identity", _path_items(whole, approved)),
        _section("Findings", [_finding_html(f, diffs.get(f.path)) for f in review.findings]),
        _section("New files", new),
        _section("Changed files", changed),
        _section("Not checked", _path_items(review.unchecked, approved)),
        _section(
            "Excepted findings", [_finding_html(f, diffs.get(f.path)) for f in review.excepted]
        ),
    )
    return "".join(sections) or "<p>Nothing to decide.</p>"


def _top_folder(path: str) -> str:
    """Return the first folder of *path* with a slash, or ``""`` for a top-level file."""
    folder, slash, _ = path.partition("/")
    return folder + slash if slash else ""


def _changes_html(review: Review) -> str:
    """Return changed files that need no decision and removed ones, by their top folder."""
    groups: dict[str, list[str]] = {}
    for change in () if review.approve_changes else review.changed:
        groups.setdefault(_top_folder(change.path), []).append(
            f"<li><details><summary><code>{_text(change.path)}</code></summary>"
            f"{_diff_html(change)}</details></li>"
        )
    for path in review.removed:
        groups.setdefault(_top_folder(path), []).append(
            f"<li><code>{_text(path)}</code> (removed)</li>"
        )
    sections = [
        _section(_text(folder) or "(top level)", items) for folder, items in sorted(groups.items())
    ]
    return "".join(sections) or "<p>No other changes.</p>"


def _checked_template(text: str) -> Template:
    """Return *text* as a template that shows at least the decisions and the digest.

    Raises:
        PublishReviewError: For broken syntax, an unknown or a missing placeholder.
    """
    template = Template(text)
    if not template.is_valid():
        raise PublishReviewError("the review template has a stray '$'; write '$$' for a dollar")
    used = template.get_identifiers()
    unknown = [f"${name}" for name in used if name not in PLACEHOLDERS]
    if unknown:
        raise PublishReviewError(
            f"unknown placeholder in the review template: {', '.join(unknown)}"
        )
    missing = [f"${name}" for name in REQUIRED_PLACEHOLDERS if name not in used]
    if missing:
        raise PublishReviewError(f"the review template must contain {', '.join(missing)}")
    return template


def default_template() -> str:
    """Return the text of the template that ships with rrt."""
    source = resources.files("repo_release_tools").joinpath("_data", DEFAULT_TEMPLATE)
    return source.read_text(encoding="utf-8")


def _status(review: Review, approved: Mapping[str, str]) -> str:
    """Return the headline of the page."""
    if not review.needs_approval:
        return "Nothing to decide"
    if not approved:
        return "Approval needed"
    if approved.keys() == review.pending.keys():
        return "Approved file by file"
    return f"Approval needed, {len(approved)} of {len(review.pending)} files approved"


def render_review(
    review: Review, *, template: str | None, approved: Mapping[str, str] | None = None
) -> str:
    """Return the review page as HTML.

    Args:
        review: Review to show.
        template: Text of a :class:`string.Template` with the names of
            :data:`PLACEHOLDERS`; ``None`` for the default. Values are safe in text and
            in quoted attributes, not inside ``<script>`` or ``<style>``.
        approved: Path to approver for files that were approved one by one.

    Raises:
        PublishReviewError: For an unusable *template*.
    """
    page = _checked_template(default_template() if template is None else template)
    spec = review.spec
    approved = approved or {}
    values = {
        "status": _status(review, approved),
        "summary": (
            f"{len(review.new)} new, {len(review.changed)} changed, "
            f"{len(review.removed)} removed, {len(review.unchecked)} not checked, "
            f"{len(review.findings)} findings, {len(review.excepted)} excepted"
        ),
        "target": _text(spec.target),
        "remote_url": _text(spec.remote_url),
        "branch": _text(spec.branch),
        "commit": _text(spec.commit),
        "published": _text(review.published.commit or "empty, the branch does not exist yet"),
        "message": _text(spec.message, keep="\n\t"),
        "identity": _text(spec.identity, keep="\n"),
        "digest": _text(review.digest),
        "decisions": _decisions_html(review, approved),
        "changes": _changes_html(review),
    }
    return page.substitute(values)

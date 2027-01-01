"""Decide what of a snapshot needs an approval.

The evaluation is pure: Git objects come in through an injected reader. The rules see the
commit message, the commit identity, every path and every line of every text file, whether
the file changed or not, so a new rule also finds what is public already. They also see the
text inside archives, notebooks and the metadata of images and PDF files.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import astuple, dataclass, replace

from repo_release_tools.config.model import ContentException, ContentRule, PublishTarget
from repo_release_tools.publish.extract import decode, extract
from repo_release_tools.publish.models import (
    COMMIT,
    IDENTITY_PATH,
    MESSAGE_PATH,
    TREE_PATH,
    FileChange,
    Finding,
    PublishedState,
    PublishReviewError,
    Review,
    SnapshotSpec,
    TreeEntry,
)
from repo_release_tools.workflow.git import normalize_remote_url

DIGEST_VERSION = 2
"""Format of the digest. Raise it whenever the digest of an unchanged review changes."""

SUBMODULE_MODE = "160000"

_LFS_PREFIXES = ("version https://git-lfs.github.com/spec/", "version https://hawser.github.com/")

type ReadBlob = Callable[[str], bytes]


def _hash(value: object) -> str:
    """Return the SHA-256 of the canonical JSON form of *value*.

    JSON escapes every character outside ASCII, so names that are not valid UTF-8 are
    hashed without loss.
    """
    text = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def fingerprint(rule: str, text: str) -> str:
    """Return the 16 hex digits that identify a finding of *rule* on the line *text*."""
    return _hash([rule, text])[:16]


def policy_hash(target: PublishTarget, *, extra_exclude: Iterable[str] = ()) -> str:
    """Return the hash of the settings an approval depends on.

    Covers rules, exceptions, approval sources, environment, history, includes, excludes
    and whether changes need an approval. Their order has no meaning and does not change
    the hash. The last one counts only when it is on, so older approvals stay valid.

    Args:
        target: The publish target.
        extra_exclude: Excludes of the command line, which add to those of the target.
    """
    return _hash(
        {
            "rules": sorted(astuple(rule) for rule in target.content_rules),
            "exceptions": sorted(astuple(exception) for exception in target.exceptions),
            "sources": sorted(target.approval_sources),
            "environment": target.approval_environment,
            "exclude": sorted({*target.exclude, *extra_exclude}),
            "include": None if target.include is None else sorted(set(target.include)),
            "history": target.history,
            **({"changes": True} if target.require_approval_for_changes else {}),
        }
    )


@dataclass(frozen=True)
class _Content:
    """What the rules can read of one file.

    Attributes:
        text: The text; ``None`` for a binary file, another encoding or a submodule.
        checked: Whether *text* is the real content. It is not for an LFS pointer.
        raw: The content; empty for a submodule.
    """

    text: str | None
    checked: bool
    raw: bytes = b""


def _load(read_blob: ReadBlob, entry: TreeEntry) -> _Content:
    """Read *entry*. A submodule has no content in this repository."""
    if entry.mode == SUBMODULE_MODE:
        return _Content(None, checked=False)
    raw = read_blob(entry.blob)
    text = decode(raw)
    checked = text is not None and not text.startswith(_LFS_PREFIXES)
    return _Content(text, checked, raw)


def _lines(text: str) -> list[str]:
    """Split *text* at LF, CRLF and CR, without an empty line after the last one."""
    lines = re.split(r"\r\n|\r|\n", text)
    return lines if lines[-1] else lines[:-1]


class _Scanner:
    """Apply the content rules and the exceptions to them."""

    def __init__(
        self, rules: Sequence[ContentRule], exceptions: Sequence[ContentException]
    ) -> None:
        """Compile the rules.

        Raises:
            PublishReviewError: When a pattern is invalid.
        """
        try:
            self._rules = [(rule.name, rule.compiled()) for rule in rules]
        except ValueError as exc:
            raise PublishReviewError(str(exc)) from exc
        self._reasons = {(e.rule, e.path, e.finding): e.reason for e in exceptions}

    def scan(self, path: str, numbered_lines: Iterable[tuple[int, str]]) -> Iterator[Finding]:
        """Yield one finding per rule and matching line of *path*."""
        for number, text in numbered_lines:
            for rule, pattern in self._rules:
                if pattern.search(text):
                    mark = fingerprint(rule, text)
                    reason = self._reasons.get((rule, path, mark))
                    yield Finding(rule, path, number, text, mark, reason)

    def scan_file(self, path: str, content: _Content) -> list[Finding]:
        """Return the findings in the name, the lines and the inner parts of a file.

        A notebook is read twice, as the JSON it is stored in and as the text of its cells.
        A match that both show counts once, with the line of the file.
        """
        findings = list(self.scan(path, [(0, path), *enumerate(_lines(content.text or ""), 1)]))
        if not self._rules:
            return findings
        stored = [(finding.rule, finding.text) for finding in findings if finding.line]
        for name, text in extract(path, content.raw):
            lines = enumerate(_lines(text), 1) if text else [(0, name)]
            findings += (
                replace(finding, container=path)
                for finding in self.scan(f"{path}!/{name}", lines)
                if not _stored(finding, stored)
            )
        return findings


def _stored(finding: Finding, lines: Iterable[tuple[str, str]]) -> bool:
    """Return whether one of the ``(rule, text)`` *lines* is *finding* as a JSON string."""
    forms = {json.dumps(finding.text, ensure_ascii=ascii)[1:-1] for ascii in (True, False)}
    return any(rule == finding.rule and form in text for rule, text in lines for form in forms)


def _diff_lines(text: str) -> list[str]:
    """Split *text* at LF for a diff and mark a missing line end as Git does."""
    lines = text.split("\n")
    if lines[-1]:
        lines[-1] += "\n\\ No newline at end of file"
        return lines
    return lines[:-1]


def _diff(path: str, new: tuple[TreeEntry, str], old: tuple[TreeEntry, str | None] | None) -> str:
    """Return the unified diff of one file, with a line for a new file or mode.

    Args:
        path: File path.
        new: Entry and text of the snapshot.
        old: Entry and text on the mirror; text ``None`` when it cannot be shown,
            ``None`` instead of the pair when the file is not public yet.
    """
    entry, text = new
    header: list[str] = []
    source, old_text = f"a/{path}", ""
    if old is None:
        header.append(f"new file mode {entry.mode}")
        source = "/dev/null"
    else:
        if old[0].mode != entry.mode:
            header += [f"old mode {old[0].mode}", f"new mode {entry.mode}"]
        if old[1] is None:
            header.append("the published content is not text")
        old_text = old[1] or ""
    body = difflib.unified_diff(
        _diff_lines(old_text), _diff_lines(text), source, f"b/{path}", lineterm=""
    )
    return "\n".join([*header, *body])


def _digest(
    spec: SnapshotSpec, published: PublishedState, findings: Iterable[Finding], policy: str
) -> str:
    """Return the hash that an approval is bound to.

    The mirror counts by host and path, not by protocol, because a person may approve
    over SSH what CI publishes over HTTPS.
    """

    def tree(files: dict[str, TreeEntry]) -> dict[str, tuple[str, str]]:
        return {path: (entry.mode, entry.blob) for path, entry in files.items()}

    return _hash(
        {
            "version": DIGEST_VERSION,
            "kind": spec.kind,
            "target": spec.target,
            "remote": normalize_remote_url(spec.remote_url),
            "branch": spec.branch,
            "message": spec.message,
            "identity": spec.identity,
            "commit": spec.commit,
            "files": tree(spec.files),
            "published": tree(published.files),
            "findings": sorted((f.path, f.line, f.rule, f.fingerprint) for f in findings),
            "policy": policy,
        }
    )


def _pending(
    spec: SnapshotSpec,
    published: PublishedState,
    undecided: Iterable[str],
    findings: Iterable[Finding],
    *,
    approve_changes: bool,
) -> dict[str, str]:
    """Return the digest of everything a person has to decide on, by path.

    The digest leaves out the source commit and all other files, so an approval of one file
    outlives a new commit that does not touch it.

    The review of a commit shows a changed file only as the difference to the parent. Its
    digest holds the parent's version too, so that approval never counts where the whole file
    would become public. With *approve_changes* the same holds for the version on the mirror,
    as long as it is another one. A published file keeps its approval that way.
    """
    marks: dict[str, list[tuple[str, str, str]]] = {path: [] for path in undecided}
    for finding in findings:
        mark = (finding.rule, finding.path, finding.fingerprint)
        marks.setdefault(finding.file, []).append(mark)
    entries = {
        **{path: astuple(entry) for path, entry in spec.files.items()},
        MESSAGE_PATH: ("", spec.message),
        IDENTITY_PATH: ("", spec.identity),
        TREE_PATH: (spec.tree, spec.message, spec.identity),
    }
    mirror = [spec.target, normalize_remote_url(spec.remote_url), spec.branch]
    parent = published.files if approve_changes or spec.kind == COMMIT else {}
    shown = {
        path: ["changed from", *astuple(entry)]
        for path, entry in parent.items()
        if spec.kind == COMMIT or entry != spec.files.get(path)
    }
    return {
        path: _hash(
            [DIGEST_VERSION, "file", *mirror, path, entries[path], sorted(found)]
            + shown.get(path, [])
        )
        for path, found in sorted(marks.items())
    }


def evaluate(
    read_blob: ReadBlob,
    spec: SnapshotSpec,
    published: PublishedState,
    *,
    rules: Sequence[ContentRule],
    exceptions: Sequence[ContentException],
    policy_hash: str,
    approve_changes: bool = False,
    approve_tree: bool = False,
) -> Review:
    """Compare a snapshot with the mirror and apply the content rules.

    Args:
        read_blob: Returns the content of a blob, e.g. an open ``BlobReader``.
        spec: The snapshot.
        published: What the mirror holds now.
        rules: Content rules of the target.
        exceptions: Accepted findings of the target.
        policy_hash: Result of :func:`policy_hash`; it becomes part of the digest.
        approve_changes: Whether every changed file needs a decision.
        approve_tree: Whether the tree, its message and its identity need one as a whole.

    Raises:
        PublishReviewError: When a rule is invalid, a file has the name of a special entry,
            or the reader cannot read a blob.
    """
    for name in (MESSAGE_PATH, IDENTITY_PATH, TREE_PATH):
        if name in spec.files:
            raise PublishReviewError(f"The file name {name!r} is reserved for the review.")
    scanner = _Scanner(rules, exceptions)
    findings = [
        *scanner.scan(MESSAGE_PATH, enumerate(_lines(spec.message), 1)),
        *scanner.scan(IDENTITY_PATH, enumerate(_lines(spec.identity), 1)),
    ]
    new: list[FileChange] = []
    changed: list[FileChange] = []
    unchecked: list[str] = []
    for path, entry in sorted(spec.files.items()):
        content = _load(read_blob, entry)
        findings += scanner.scan_file(path, content)
        old = published.files.get(path)
        if entry == old:
            continue
        diff = None
        if content.checked and content.text is not None:
            before = None if old is None else (old, _load(read_blob, old).text)
            diff = _diff(path, (entry, content.text), before)
        else:
            unchecked.append(path)
        (new if old is None else changed).append(FileChange(path, diff))
    open_findings = tuple(f for f in findings if f.reason is None)
    undecided = [change.path for change in (*new, *(changed if approve_changes else ()))]
    return Review(
        spec=spec,
        published=published,
        new=tuple(new),
        changed=tuple(changed),
        removed=tuple(sorted(published.files.keys() - spec.files.keys())),
        unchecked=tuple(unchecked),
        findings=open_findings,
        excepted=tuple(f for f in findings if f.reason is not None),
        digest=_digest(spec, published, open_findings, policy_hash),
        pending=_pending(
            spec,
            published,
            [*undecided, *unchecked, *([TREE_PATH] if approve_tree else [])],
            open_findings,
            approve_changes=approve_changes,
        ),
        approve_changes=approve_changes,
    )

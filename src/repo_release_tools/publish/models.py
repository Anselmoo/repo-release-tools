"""Shared value types of the publish approval gate. No I/O."""

from __future__ import annotations

from dataclasses import dataclass, field

MESSAGE_PATH = "<message>"
IDENTITY_PATH = "<identity>"
TREE_PATH = "<tree>"

SOURCE_TRAILER = "Rrt-Source-Commit"
"""Trailer of a snapshot commit that names the commit it was taken from."""


class PublishReviewError(Exception):
    """The review cannot be completed. Callers must refuse to publish."""


class MirrorUnreadableError(PublishReviewError):
    """The mirror gave no usable answer, so nothing is known to be public."""


@dataclass(frozen=True)
class TreeEntry:
    """One path of a Git tree.

    Attributes:
        mode: Git file mode, e.g. ``100644``; ``160000`` is a submodule.
        blob: Object id of the content.
    """

    mode: str
    blob: str


SNAPSHOT = "snapshot"
"""Kind of a review: the snapshot of a target that rrt would publish."""
TREE = "tree"
"""Kind of a review: a finished tree that somebody else publishes."""
COMMIT = "commit"
"""Kind of a review: one commit, compared with its first parent."""


@dataclass(frozen=True)
class SnapshotSpec:
    """Everything one publish would make public.

    Attributes:
        target: Name of the publish target.
        remote_url: Push URL without credentials.
        branch: Branch on the mirror.
        message: Message of the snapshot commit.
        identity: Author and committer lines of the snapshot commit.
        commit: Source commit the snapshot is taken from.
        tree: Object id of the snapshot tree, excludes already removed.
        files: Path to entry for every file of ``tree``.
        kind: :data:`SNAPSHOT`, :data:`TREE` or :data:`COMMIT`.
    """

    target: str
    remote_url: str
    branch: str
    message: str
    identity: str
    commit: str
    tree: str
    files: dict[str, TreeEntry]
    kind: str = SNAPSHOT


@dataclass(frozen=True)
class PublishedState:
    """What the mirror branch holds now.

    Attributes:
        commit: Commit on the mirror branch; ``None`` when the branch does not exist.
        files: Path to entry for every published file.
    """

    commit: str | None = None
    files: dict[str, TreeEntry] = field(default_factory=dict)


@dataclass(frozen=True)
class Finding:
    """One match of a content rule.

    Attributes:
        rule: Name of the rule.
        path: File path, :data:`MESSAGE_PATH` or :data:`IDENTITY_PATH`.
        line: Line number from 1; 0 when the path itself matched.
        text: The matched line.
        fingerprint: First 16 hex digits of the hash of rule and matched line.
        reason: Reason of the matching exception; ``None`` when none applies.
        container: File that holds the match when *path* names a part of it, such as
            ``dist/a.whl!/a/METADATA``; empty otherwise.
    """

    rule: str
    path: str
    line: int
    text: str
    fingerprint: str
    reason: str | None = None
    container: str = ""

    @property
    def file(self) -> str:
        """The file a person decides on."""
        return self.container or self.path


@dataclass(frozen=True)
class FileChange:
    """One path that differs from the mirror.

    Attributes:
        path: File path.
        diff: Unified diff; ``None`` when the content was not checked as text.
    """

    path: str
    diff: str | None


@dataclass(frozen=True)
class Review:
    """Result of comparing a snapshot with the mirror.

    Attributes:
        spec: The evaluated snapshot.
        published: Mirror state it was compared with.
        new: Paths that become public for the first time.
        changed: Paths that are public already and differ.
        removed: Public paths the snapshot no longer has.
        unchecked: New or changed paths no rule could read: binary, submodule, LFS pointer.
        findings: Matches without an exception.
        excepted: Matches with an exception.
        digest: Hash that an approval is bound to.
        pending: Path to digest for everything that needs a decision. Unlike *digest*, the
            digest of a path stays the same while its content, its findings and the mirror
            do. Includes :data:`MESSAGE_PATH` and :data:`IDENTITY_PATH` with a finding,
            and :data:`TREE_PATH` for a finished tree as a whole.
        approve_changes: Whether every changed file needs a decision, also without a finding.
    """

    spec: SnapshotSpec
    published: PublishedState
    new: tuple[FileChange, ...]
    changed: tuple[FileChange, ...]
    removed: tuple[str, ...]
    unchecked: tuple[str, ...]
    findings: tuple[Finding, ...]
    excepted: tuple[Finding, ...]
    digest: str
    pending: dict[str, str] = field(default_factory=dict)
    approve_changes: bool = False

    @property
    def changes_to_approve(self) -> tuple[FileChange, ...]:
        """The changed files that need a decision because they changed."""
        return self.changed if self.approve_changes else ()

    @property
    def needs_approval(self) -> bool:
        """Whether a person has to decide before this snapshot may be published."""
        return bool(
            self.new
            or self.changes_to_approve
            or self.unchecked
            or self.findings
            or TREE_PATH in self.pending
        )


@dataclass(frozen=True)
class Approval:
    """A person's approval of one review.

    Attributes:
        digest: Digest of the approved review.
        commit: Source commit.
        target: Publish target name.
        approver: Who approved.
        source: ``note``, ``github`` or ``gitlab``.
        at: ISO 8601 time; empty when the source gives none.
    """

    digest: str
    commit: str
    target: str
    approver: str
    source: str
    at: str = ""


@dataclass(frozen=True)
class FileApproval:
    """A person's approval of one file, valid until the file or a finding in it changes.

    Attributes:
        digest: Digest of the file from :attr:`Review.pending`.
        path: File path, :data:`MESSAGE_PATH`, :data:`IDENTITY_PATH` or :data:`TREE_PATH`.
        target: Publish target name.
        approver: Who approved.
        at: ISO 8601 time.
    """

    digest: str
    path: str
    target: str
    approver: str
    at: str

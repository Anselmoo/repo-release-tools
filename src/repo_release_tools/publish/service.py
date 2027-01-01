"""Review, authorize and publish a snapshot. Shared by the CLI and the MCP server.

Nothing is printed here. A refusal is a :class:`PublishReviewError` whose text is meant for
a person. A broken configuration raises what the config loader raises.

The order of the steps is :func:`repository_top`, :func:`resolve_request`,
:func:`check_repository`, :func:`decide`, then :func:`publish`. The last step refuses a
gated request without a decision that allows it, so no caller can leave a step out.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from glob import escape
from pathlib import Path, PurePosixPath

from repo_release_tools.config import (
    PublishTarget,
    load_or_autodetect_config,
    load_primary_remote,
    load_publish_rules,
    load_publish_targets,
)
from repo_release_tools.publish.approval import file_approvals, find_approval
from repo_release_tools.publish.evaluate import evaluate, policy_hash
from repo_release_tools.publish.models import (
    COMMIT,
    TREE,
    Approval,
    PublishedState,
    PublishReviewError,
    Review,
    SnapshotSpec,
)
from repo_release_tools.publish.snapshot import (
    BlobReader,
    build_snapshot,
    commit_snapshot,
    commits_after_snapshot,
    describe_commit,
    describe_tree,
    head_blobs,
    push_snapshot,
    push_urls,
    read_published,
    redact,
    resolve_excluded_paths,
    resolve_push_url,
    strip_credentials,
)
from repo_release_tools.workflow import git

_BRANCH_PREFIX = "refs/heads/"


@dataclass(frozen=True)
class PublishRequest:
    """What one publish was asked to do, with the configuration applied.

    Attributes:
        remote: Remote name or URL.
        branch: Branch on the mirror.
        message: Message of the snapshot commit.
        target: Name of the publish target; empty without one.
        settings: Configuration of the target; ``None`` without one.
        extra_exclude: Excludes that add to those of the target.
        tree: Finished tree to review and publish instead of a snapshot of ``HEAD``.
        commit: Single commit to review instead of a snapshot; it is not published.
        private_files: The ``rules_file`` of every target. None of them is ever published.
    """

    remote: str
    branch: str
    message: str
    target: str = ""
    settings: PublishTarget | None = None
    extra_exclude: tuple[str, ...] = ()
    tree: str = ""
    commit: str = ""
    private_files: tuple[str, ...] = ()

    @property
    def gated(self) -> bool:
        """Whether a person has to approve what this publish makes public."""
        return self.settings is not None and self.settings.require_approval

    @property
    def exclude(self) -> tuple[str, ...]:
        """All excludes, those of the target first."""
        private = map(escape, self.private_files)
        own = self.settings.exclude if self.settings else ()
        return tuple(dict.fromkeys((*own, *self.extra_exclude, *private)))

    @property
    def include(self) -> tuple[str, ...] | None:
        """The only paths that may become public; ``None`` allows all."""
        return self.settings.include if self.settings else None

    @property
    def keeps_history(self) -> bool:
        """Whether the snapshot is added to the commits of the mirror."""
        return self.settings is not None and self.settings.history == "keep"

    @property
    def shown_remote(self) -> str:
        """The remote without credentials, for everything a person sees."""
        return strip_credentials(self.remote)


@dataclass(frozen=True)
class Decision:
    """Whether a reviewed snapshot may be published.

    Attributes:
        review: The review.
        allowed: Whether it may be published.
        approval: The approval that counts; ``None`` when none was found or needed.
        reasons: Why no approval counts, one entry per source.
        approved_files: Path to approver for what was approved file by file.
    """

    review: Review
    allowed: bool
    approval: Approval | None = None
    reasons: tuple[str, ...] = field(default=())
    approved_files: Mapping[str, str] = field(default_factory=dict)

    @property
    def open_files(self) -> tuple[str, ...]:
        """What still waits for an approval, sorted."""
        if self.allowed:
            return ()
        return tuple(path for path in self.review.pending if path not in self.approved_files)


def repository_top(cwd: Path) -> Path:
    """Return the top of the work tree that *cwd* is in.

    Raises:
        PublishReviewError: When *cwd* is not in a work tree.
    """
    if not git.is_git_repository(cwd):
        raise PublishReviewError(f"{cwd} is not inside a Git work tree.")
    return git.repository_root(cwd) or cwd


def _short_branch(branch: str) -> str:
    """Return *branch* without ``refs/heads/`` and refuse any other full ref name."""
    short = branch.removeprefix(_BRANCH_PREFIX)
    if short.startswith("refs/"):
        raise PublishReviewError(f"{branch!r} is not a branch.")
    return short


def _destinations(root: Path, remote: str) -> set[str]:
    """Return the push URLs of *remote* in a form that can be compared.

    Forges ignore the case of owner and repository, so the comparison does too.
    """
    return {
        git.normalize_remote_url(strip_credentials(url)).casefold()
        for url in push_urls(root, remote)
    }


def _refuse_a_way_around(
    root: Path, request: PublishRequest, remote: str | None, targets: Mapping[str, PublishTarget]
) -> None:
    """Refuse an ungated *request* that could reach a mirror which needs an approval.

    Args:
        root: Top of the work tree.
        request: The resolved request.
        remote: Remote given by the caller instead of the one in the configuration.
        targets: All configured publish targets.

    Raises:
        PublishReviewError: When a gated target exists and the caller names no target or
            another remote, or when the target goes to the repository of a gated one. The
            branch does not matter: every branch of a public repository is public.
    """
    gated = {name: target for name, target in targets.items() if target.require_approval}
    if not gated:
        return
    names = ", ".join(sorted(gated))
    if not request.target:
        raise PublishReviewError(
            f"Name a publish target: publishing to {names} needs an approval, so a remote alone "
            "is not accepted in this repository."
        )
    if remote:
        raise PublishReviewError(
            f"The remote of target {request.target!r} cannot be replaced: publishing to {names} "
            "needs an approval."
        )
    here = _destinations(root, request.remote)
    for name, target in gated.items():
        if here & _destinations(root, target.remote):
            raise PublishReviewError(
                f"Target {request.target!r} goes to the same repository as {name!r}, which needs "
                f"an approval. Set require_approval = true for {request.target!r} as well."
            )


def _check_rules_file(root: Path, name: str, rules_file: str) -> None:
    """Refuse a ``rules_file`` whose content another path holds.

    Only the configured path is excluded, so that other file could become public.

    Raises:
        PublishReviewError: When git does not track the file under exactly this name, or a
            symbolic link leads to it.
    """
    path = PurePosixPath(rules_file)
    if path.as_posix() not in (git.tracked_paths(root) or ()):
        raise PublishReviewError(
            f"The rules_file {rules_file!r} of target {name!r} is not tracked by git."
        )
    if (root / path).resolve() != root.resolve() / path:
        raise PublishReviewError(
            f"The rules_file {rules_file!r} of target {name!r} is behind a symbolic link."
        )


def _refuse_public_rules(
    root: Path, request: PublishRequest, spec: SnapshotSpec, published: PublishedState
) -> None:
    """Refuse to publish a ``rules_file``, also under another path.

    A snapshot leaves it out. A finished tree must not hold it, and a single commit must
    not add or change it.

    Raises:
        PublishReviewError: When it would become public.
    """
    if not request.private_files:
        return
    blobs = head_blobs(root, request.private_files)
    for path, entry in spec.files.items():
        if spec.kind == COMMIT and entry == published.files.get(path):
            continue
        if path in request.private_files or entry.blob in blobs:
            raise PublishReviewError(f"This would publish the rules file {path!r}. Leave it out.")


def resolve_request(
    root: Path,
    *,
    target: str | None = None,
    remote: str | None = None,
    branch: str | None = None,
    message: str | None = None,
    exclude: Sequence[str] = (),
    tree: str | None = None,
    commit: str | None = None,
) -> PublishRequest:
    """Combine the arguments of a caller with the configuration.

    Args:
        root: Top of the work tree.
        target: Name of a publish target.
        remote: Remote name or URL; replaces the one of the target.
        branch: Branch; replaces the one of the target.
        message: Commit message; replaces the one of the target.
        exclude: Globs that add to those of the target.
        tree: Finished tree instead of a snapshot; a commit brings its own message.
        commit: Single commit to review; it brings its own message.

    Raises:
        PublishReviewError: When arguments exclude each other, the target is unknown, no remote is known, or the request
            would go around the approval of a target.
        FileNotFoundError: When a target is named and there is no configuration.
        ValueError: When the configuration cannot be loaded. Whether it asks for an
            approval is unknown then, so this also stops a publish without a target.
    """
    if "" in (tree, commit):
        raise PublishReviewError("The name of the tree or commit is empty.")
    if tree and commit:
        raise PublishReviewError("Review either a tree or a commit, not both.")
    if exclude and (tree or commit):
        raise PublishReviewError("A finished tree or commit is taken whole, without excludes.")
    if message and commit:
        raise PublishReviewError("A commit has a message already.")
    settings = None
    if target:
        targets = load_or_autodetect_config(root).publish_targets
        settings = targets.get(target)
        if settings is None:
            raise PublishReviewError(
                f"No publish target named {target!r} in [tool.rrt.publish_targets]."
            )
        for name, entry in targets.items():
            if entry.rules_file is not None:
                _check_rules_file(root, name, entry.rules_file)
        settings = load_publish_rules(root, target, settings)
    else:
        targets = load_publish_targets(root)
    chosen = remote or (settings.remote if settings else "")
    if not chosen:
        raise PublishReviewError("No --remote given and no config target resolved one.")
    request = PublishRequest(
        remote=chosen,
        branch=_short_branch(branch or (settings.branch if settings else "main")),
        message=message or ("" if tree else settings.message if settings else "Initial commit"),
        target=target or "",
        settings=settings,
        extra_exclude=tuple(exclude),
        tree=tree or "",
        commit=commit or "",
        private_files=tuple(
            PurePosixPath(entry.rules_file).as_posix()
            for entry in targets.values()
            if entry.rules_file is not None
        ),
    )
    if not request.gated:
        _refuse_a_way_around(root, request, remote, targets)
    elif remote:
        raise PublishReviewError(
            f"The remote of target {target!r} cannot be replaced, because it needs an approval."
        )
    return request


def check_repository(root: Path, request: PublishRequest) -> str | None:
    """Refuse a publish that the state of the repository does not allow.

    Args:
        root: Top of the work tree.
        request: The resolved request.

    Returns:
        Why uncommitted changes block a publish, or ``None``. A preview only warns about
        them; :func:`publish` refuses. That holds for a finished tree as well,
        because the rules come from the work tree.

    Raises:
        PublishReviewError: When the remote is the primary one, or a merge or rebase is in
            progress.
        ValueError: When the configuration cannot be loaded.
    """
    primary = load_primary_remote(root)
    remotes = [request.remote]
    if request.gated:
        remotes.append(resolve_push_url(root, request.remote))
    for remote in remotes:
        conflict = git.primary_remote_conflict(root, remote, primary)
        if conflict is not None:
            raise PublishReviewError(f"Refusing to publish: {redact(conflict, remote)}")
    operation = git.in_progress_operation(root)
    if operation is not None:
        raise PublishReviewError(
            f"Cannot publish while a {operation} is in progress. Resolve or abort it first."
        )
    changes = git.status_porcelain(root, untracked_files="no")
    if not changes:
        return None
    return f"{len(changes)} tracked file(s) have uncommitted changes. Commit or stash them first."


def excluded_paths(root: Path, request: PublishRequest) -> tuple[str, ...]:
    """Return the tracked paths that *request* keeps out of a snapshot, sorted.

    Nothing is kept out of a finished tree.

    Args:
        root: Top of the work tree; the patterns are relative to it.
        request: The resolved request.

    Raises:
        PublishReviewError: When git cannot list the tracked files. Without that list an
            exclude would silently match nothing.
    """
    if request.tree or (not request.exclude and request.include is None):
        return ()
    tracked = git.tracked_paths(root)
    if tracked is None:
        raise PublishReviewError(
            "Refusing to publish: Cannot list the tracked files, so the excludes cannot be applied."
        )
    return tuple(resolve_excluded_paths(sorted(tracked), request.exclude, request.include))


def _build(root: Path, request: PublishRequest, push_url: str) -> SnapshotSpec:
    """Return the snapshot of ``HEAD`` that *request* asks for."""
    return build_snapshot(
        root,
        target=request.target,
        push_url=push_url,
        branch=request.branch,
        message=request.message,
        exclude=request.exclude,
        include=request.include,
        name_source=request.keeps_history,
    )


def mirror_only_commits(
    root: Path, request: PublishRequest, decision: Decision | None
) -> tuple[str, ...]:
    """Return the commits on the mirror that the next snapshot would undo, newest first.

    Only a target that keeps its history is looked at. A snapshot holds the content of
    this repository, so a commit made on the mirror has no effect any more after it.

    Args:
        root: Top of the work tree.
        request: The resolved request.
        decision: Result of :func:`decide`; its mirror state is used when there is one.

    Raises:
        MirrorUnreadableError: When the mirror gives no answer.
        PublishReviewError: When git fails.
    """
    if not request.keeps_history:
        return ()
    if decision is not None:
        published = decision.review.published
    else:
        push_url = resolve_push_url(root, request.remote)
        published = read_published(root, push_url, request.branch, request.target)
    if published.commit is None:
        return ()
    return tuple(commits_after_snapshot(root, published.commit))


def review_request(root: Path, request: PublishRequest) -> Review:
    """Compare what a named target would publish with its mirror.

    A single commit is compared with its first parent instead, and the mirror is not asked.

    Args:
        root: Top of the work tree.
        request: A request with a target.

    Raises:
        MirrorUnreadableError: When the mirror gives no answer.
        PublishReviewError: When the snapshot cannot be built or a rule is invalid.
    """
    settings = request.settings
    if settings is None:
        raise PublishReviewError("A review needs a publish target.")
    push_url = resolve_push_url(root, request.remote)
    place = {"target": request.target, "push_url": push_url, "branch": request.branch}
    if request.commit:
        spec, published = describe_commit(root, **place, name=request.commit)
    else:
        if request.tree:
            text = {"message": request.message, "default": settings.message}
            spec = describe_tree(
                root, **place, name=request.tree, **text, name_source=request.keeps_history
            )
        else:
            spec = _build(root, request, push_url)
        published = read_published(root, push_url, request.branch, request.target)
    _refuse_public_rules(root, request, spec, published)
    # A mirror that keeps its history gets no commit when it holds the files already.
    nothing_to_push = request.keeps_history and spec.files == published.files
    with BlobReader(root) as read_blob:
        return evaluate(
            read_blob,
            spec,
            published,
            rules=settings.content_rules,
            exceptions=settings.exceptions,
            policy_hash=policy_hash(settings, extra_exclude=request.exclude),
            approve_changes=settings.require_approval_for_changes,
            approve_tree=spec.kind == TREE and not nothing_to_push,
        )


def authorize(
    root: Path,
    request: PublishRequest,
    review: Review,
    *,
    environ: Mapping[str, str],
    expected_digest: str | None = None,
) -> Decision:
    """Decide whether *review* may be published, looking for an approval if it needs one.

    Args:
        root: Top of the work tree.
        request: The request of the review.
        review: Result of :func:`review_request`.
        environ: Environment variables, for the CI sources.
        expected_digest: Digest of the review a person saw. Any other result is refused,
            even one that needs no approval.

    Raises:
        PublishReviewError: When a source gives no answer.
    """
    if expected_digest and expected_digest != review.digest:
        reason = "the result differs from the reviewed one (--expect-digest); review it again"
        return Decision(review, allowed=False, reasons=(reason,))
    if not (request.gated and request.settings and review.needs_approval):
        return Decision(review, allowed=True)
    reasons: list[str] = []
    approval = find_approval(
        root,
        review,
        sources=request.settings.approval_sources,
        environment=request.settings.approval_environment,
        environ=environ,
        expected_digest=expected_digest,
        on_reason=reasons.append,
    )
    if approval is not None:
        return Decision(review, allowed=True, approval=approval)
    approved = {}
    if "note" in request.settings.approval_sources:
        approved = file_approvals(root, review)
    allowed = approved.keys() == review.pending.keys()
    return Decision(review, allowed, None, () if allowed else tuple(reasons), approved)


def _refuse_unreviewed(request: PublishRequest) -> None:
    """Refuse to publish a single commit, or a finished tree that nobody has to review.

    Raises:
        PublishReviewError: With the reason.
    """
    if request.commit:
        raise PublishReviewError("A single commit can only be reviewed here.")
    if request.tree and not request.gated:
        raise PublishReviewError(
            "A finished tree is only published after a review. Name a publish target with "
            "require_approval = true."
        )


def decide(
    root: Path,
    request: PublishRequest,
    *,
    environ: Mapping[str, str],
    expected_digest: str | None = None,
) -> Decision | None:
    """Review a gated request and look for its approval; return ``None`` without a gate.

    Args:
        root: Top of the work tree.
        request: The resolved request.
        environ: Environment variables, for the CI sources.
        expected_digest: Digest of the review a person saw.

    Raises:
        MirrorUnreadableError: When the mirror gives no answer.
        PublishReviewError: When the review fails, a finished tree goes to a target
            without a gate, or a digest is expected although nothing is reviewed.
    """
    _refuse_unreviewed(request)
    if not request.gated:
        if expected_digest:
            raise PublishReviewError(
                "--expect-digest needs a publish target with require_approval = true."
            )
        return None
    review = review_request(root, request)
    return authorize(root, request, review, environ=environ, expected_digest=expected_digest)


def _push_reviewed(
    root: Path, request: PublishRequest, push_url: str, spec: SnapshotSpec, lease: PublishedState
) -> str | None:
    """Push *spec* while the mirror still holds *lease*; see :func:`publish`."""
    if request.keeps_history and spec.files == lease.files:
        return None
    parent = lease.commit if request.keeps_history else None
    commit = commit_snapshot(root, spec, parent=parent)
    push_snapshot(root, push_url, commit, spec.branch, lease=lease, pinned=True)
    return commit


def publish(root: Path, request: PublishRequest, decision: Decision | None = None) -> str | None:
    """Push the snapshot and return the id of its commit.

    A gated publish pushes exactly the reviewed tree to the reviewed URL, and only while
    the mirror still holds the reviewed state. A target that keeps its history gets one
    commit on top of the mirror, or none when the mirror holds the content already; the
    result is ``None`` then. The work tree, the index and the branches stay as they are.

    Args:
        root: Top of the work tree.
        request: The resolved request.
        decision: Result of :func:`decide`; needed for a gated request.

    Raises:
        PublishReviewError: When the repository has uncommitted changes, a gated request is
            not allowed, or git fails.
    """
    _refuse_unreviewed(request)
    dirty = check_repository(root, request)
    if dirty is not None:
        raise PublishReviewError(f"Refusing to publish: {dirty}")
    if not request.gated and request.keeps_history:
        push_url = resolve_push_url(root, request.remote)
        spec = _build(root, request, push_url)
        published = read_published(root, push_url, request.branch, request.target)
        return _push_reviewed(root, request, push_url, spec, published)
    if not request.gated:
        spec = _build(root, request, request.remote)
        commit = commit_snapshot(root, spec)
        push_snapshot(root, request.remote, commit, spec.branch, lease=None, pinned=False)
        return commit
    if decision is None or not decision.allowed:
        raise PublishReviewError("Refusing to publish: this result is not approved.")
    review = decision.review
    push_url = resolve_push_url(root, request.remote)
    if (
        strip_credentials(push_url) != review.spec.remote_url
        or request.target != review.spec.target
    ):
        raise PublishReviewError("Refusing to publish: the review is for another mirror.")
    return _push_reviewed(root, request, push_url, review.spec, review.published)

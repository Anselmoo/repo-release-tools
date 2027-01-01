"""Show what a publish would make public, and record a person's approval of it.

`publish-review` compares the snapshot of a publish target with the mirror. It writes a
review page that lists every new file, every match of a content rule and everything no rule
could read. The page quotes matched text, so it is internal: by default it lies in the Git
directory, readable only for its owner.

`--approve <commit>` asks for the approval in a terminal and records it as a Git note. The
note counts for this commit, this target and this result only. With `--file` it covers single
files instead, and then it counts in later commits too, until the file changes.

`--tree` reviews a finished tree, which `publish-snapshot --tree` then publishes as it is.
`--commit` reviews one commit, for a project that pushes to its mirror by other means. Exit
code 0 is then the permission to push.

The exit code is 0 when nothing is left to decide, 1 when an approval is missing or the
review failed, and 3 when the mirror gave no usable answer.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from repo_release_tools.commands._check_fix import add_json_flag
from repo_release_tools.commands._publish_render import (
    FAILURES,
    exception_blocks,
    print_decision,
    print_failure,
    print_review,
    review_data,
)
from repo_release_tools.config import load_primary_remote
from repo_release_tools.publish.approval import (
    NOTES_REF,
    confirm_in_terminal,
    write_file_approvals,
    write_note,
)
from repo_release_tools.publish.models import (
    COMMIT,
    FileApproval,
    MirrorUnreadableError,
    PublishReviewError,
    Review,
)
from repo_release_tools.publish.render import render_review
from repo_release_tools.publish.service import (
    Decision,
    PublishRequest,
    authorize,
    check_repository,
    repository_top,
    resolve_request,
    review_request,
)
from repo_release_tools.publish.snapshot import encoded_name
from repo_release_tools.publish.text import visible
from repo_release_tools.ui import VerbosePrinter
from repo_release_tools.workflow import git

EXIT_UNREADABLE = 3
"""Exit code when the mirror gave no usable answer, as for ``rrt release verify``."""

GIT_PUBLISH_REVIEW_EXAMPLES = (
    "  $ rrt git publish-review mirror\n"
    "  $ rrt git publish-review mirror --approve HEAD\n"
    "  $ rrt git publish-review mirror --approve HEAD --file docs/new.md\n"
    "  $ rrt git publish-review mirror --tree build/mirror\n"
    "  $ rrt git publish-review mirror --commit HEAD\n"
    "  $ rrt git publish-review mirror --json --output /tmp/review.html"
)


@dataclass(frozen=True)
class PublishReviewOptions:
    """Typed view of ``argparse.Namespace`` for ``rrt git publish-review``."""

    verbose: int
    target: str
    branch: str | None
    message: str | None
    exclude: tuple[str, ...]
    output: str | None
    json: bool
    approve: str | None
    files: tuple[str, ...]
    tree: str | None
    commit: str | None
    expect_digest: str | None

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> PublishReviewOptions:
        """Build the options; only ``verbose`` belongs to the top-level parser."""
        return cls(
            verbose=getattr(args, "verbose", 0) or 0,
            target=args.target,
            branch=args.branch,
            message=args.message,
            exclude=tuple(args.exclude or ()),
            output=args.output,
            json=args.json,
            approve=args.approve,
            files=tuple(dict.fromkeys(args.file or ())),
            tree=args.tree,
            commit=args.commit,
            expect_digest=args.expect_digest,
        )

    def command(self, name: str, *extra: str) -> str:
        """Return the shell command ``rrt git <name>`` for the same snapshot."""
        parts = ["rrt", "git", name, self.target]
        for flag, value in (
            ("--branch", self.branch),
            ("--message", self.message),
            ("--tree", self.tree),
            ("--commit", self.commit),
        ):
            if value:
                parts += [flag, value]
        for pattern in self.exclude:
            parts += ["--exclude", pattern]
        return visible(shlex.join([*parts, *extra]))


def _page_path(root: Path, target: str, output: str | None) -> Path:
    """Return where the review page goes.

    Raises:
        PublishReviewError: When *output* lies in the work tree and git does not ignore it.
            The page quotes findings and must not end up in a snapshot.
    """
    if output is None:
        name = f"rrt/publish-review-{encoded_name(target)}.html"
        return root / git.capture_checked(["git", "rev-parse", "--git-path", name], root)
    path = Path(output).expanduser().resolve()
    top = root.resolve()
    git_dir = git.git_dir(root) or top / ".git"
    if (
        path.is_relative_to(top)
        and not path.is_relative_to(git_dir)
        and not git.is_ignored(top, str(path.relative_to(top)))
    ):
        raise PublishReviewError(
            f"The review page is internal. {path} is in the work tree and not ignored by git."
        )
    return path


def _write_page(path: Path, page: str) -> None:
    """Write *page* so that only the owner can read it, replacing an older one.

    Raises:
        PublishReviewError: When the file cannot be written.
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=path.parent, prefix=".rrt-review-") as directory:
            draft = Path(directory) / "page.html"
            draft.touch(mode=0o600)
            draft.write_text(page, encoding="utf-8", newline="\n")
            draft.replace(path)
    except OSError as exc:
        raise PublishReviewError(f"Cannot write the review page: {exc}") from exc


def _template(root: Path, request: PublishRequest) -> str | None:
    """Return the text of the custom template, or ``None`` for the default one.

    Raises:
        PublishReviewError: When the configured file cannot be read.
    """
    name = request.settings.review_template if request.settings else None
    if name is None:
        return None
    try:
        return (root / name).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise PublishReviewError(f"Cannot read the review template {name}: {exc}") from exc


def _approver(root: Path) -> str:
    """Return ``name <email>`` from the Git configuration; empty when one is missing."""
    name, email = (
        git.capture(["git", "config", "--get", key], root) for key in ("user.name", "user.email")
    )
    return f"{name} <{email}>" if name and email else ""


def _refuse_approval(
    root: Path, commit: str, files: tuple[str, ...], request: PublishRequest, review: Review
) -> None:
    """Refuse an approval that could not count, is for another commit or for no open file.

    Raises:
        PublishReviewError: With the reason.
    """
    if request.settings is None or not request.gated:
        raise PublishReviewError(f"Target {request.target!r} does not require an approval.")
    if "note" not in request.settings.approval_sources:
        raise PublishReviewError(
            f"Target {request.target!r} accepts no approval from the terminal: "
            "'note' is not in its approval_sources."
        )
    if git.resolve_commit(root, commit) != review.spec.commit:
        raise PublishReviewError(
            f"{commit!r} is not the commit that would be published, {review.spec.commit}."
        )
    unknown = [path for path in files if path not in review.pending]
    if unknown:
        raise PublishReviewError(f"Nothing to approve in: {', '.join(unknown)}")


def _approve(
    printer: VerbosePrinter, root: Path, opts: PublishReviewOptions, decision: Decision
) -> int:
    """Ask for the approval and record it. Return the exit code."""
    approval = confirm_in_terminal(
        decision.review,
        stdin=sys.stdin,
        stdout=sys.stdout,
        environ=os.environ,
        approver=_approver(root),
        files=opts.files,
    )
    if approval is None:
        return 1
    still_open: list[str] = []
    if opts.files:
        who = {"target": approval.target, "approver": approval.approver, "at": approval.at}
        pending = decision.review.pending
        chosen = [FileApproval(digest=pending[path], path=path, **who) for path in opts.files]
        write_file_approvals(root, approval.commit, chosen)
        still_open = [path for path in decision.open_files if path not in opts.files]
    else:
        write_note(root, approval)
    printer.line(f"Approved by {visible(approval.approver)}", ok=True)
    if still_open:
        printer.warn(f"{len(still_open)} still open")
        for path in still_open:
            printer.list_item(visible(path))
        return 1
    printer.action("Share the approval, for example with CI:")
    remote = shlex.join(["git", "push", load_primary_remote(root), NOTES_REF])
    printer.list_item(visible(remote))
    if opts.commit:
        return 0
    printer.action("Publish:")
    confirm = "--yes-i-know-this-overwrites-remote-history"
    printer.list_item(opts.command("publish-snapshot", confirm))
    return 0


def _print_text(
    printer: VerbosePrinter, opts: PublishReviewOptions, request: PublishRequest, decision: Decision
) -> None:
    """Print the review and how to go on."""
    review = decision.review
    print_review(printer, review)
    print_decision(printer, request, decision)
    if decision.allowed:
        return
    printer.action("Approve it after reading the page:")
    printer.list_item(opts.command("publish-review", "--approve", review.spec.commit))
    rules_file = request.settings.rules_file if request.settings else None
    blocks = exception_blocks(request.target, review.findings, rules_file=rules_file)
    if blocks:
        place = visible(rules_file) if rules_file else "the rrt configuration"
        printer.action(f"Or accept a finding for good in {place}:")
        sys.stdout.write(f"\n{blocks}\n\n")


def _run(opts: PublishReviewOptions) -> int:
    """Review, write the page, and approve when asked to. Return the exit code."""
    printer = VerbosePrinter(verbose=opts.verbose)
    root = repository_top(Path.cwd())
    request = resolve_request(
        root,
        target=opts.target,
        branch=opts.branch,
        message=opts.message,
        exclude=opts.exclude,
        tree=opts.tree,
        commit=opts.commit,
    )
    if opts.files and opts.approve is None:
        raise PublishReviewError("--file needs --approve.")
    dirty = check_repository(root, request)
    if dirty is not None and not opts.commit:
        scope = "" if opts.tree else "The review covers the last commit only. "
        printer.warn(f"{scope}{dirty}", stream=sys.stderr)
    page = _page_path(root, request.target, opts.output)
    template = _template(root, request)
    review = review_request(root, request)
    if opts.approve is not None:
        _refuse_approval(root, opts.approve, opts.files, request, review)
    decision = authorize(
        root, request, review, environ=os.environ, expected_digest=opts.expect_digest
    )
    _write_page(page, render_review(review, template=template, approved=decision.approved_files))
    if opts.json:
        payload = {**review_data(request, decision), "page": str(page)}
        sys.stdout.write(json.dumps(payload, indent=2) + "\n")
        return 0 if decision.allowed else 1
    printer.header(
        "Publish review",
        Target=visible(request.target),
        Remote=visible(review.spec.remote_url),
        Branch=visible(request.branch),
        Commit=review.spec.commit,
        **({"Compared with": "its first parent"} if review.spec.kind == COMMIT else {}),
        Page=visible(str(page)),
    )
    if opts.approve is not None and not decision.allowed:
        return _approve(printer, root, opts, decision)
    _print_text(printer, opts, request, decision)
    return 0 if decision.allowed else 1


def cmd_publish_review(args: argparse.Namespace) -> int:
    """Review what a publish would make public, and approve it with ``--approve``."""
    opts = PublishReviewOptions.from_args(args)
    try:
        return _run(opts)
    except FAILURES as exc:
        print_failure(exc, Path.cwd(), verbose=opts.verbose)
        return EXIT_UNREADABLE if isinstance(exc, MirrorUnreadableError) else 1


def register_publish_review(git_sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register the ``publish-review`` subcommand."""
    parser = git_sub.add_parser(
        "publish-review",
        help="Show what a publish would make public, and approve it.",
        description=(
            "Compare the snapshot of a [tool.rrt.publish_targets.<name>] entry with its "
            "mirror and write a review page: new files, matches of the content rules and "
            "files no rule could read. Nothing is pushed. Exits 0 when nothing is left to "
            "decide, 1 when an approval is missing or the review failed, and 3 when the "
            "mirror cannot be read. --tree reviews a finished tree for publish-snapshot --tree, "
            "--commit what another tool pushes."
        ),
        epilog=GIT_PUBLISH_REVIEW_EXAMPLES,
    )
    parser.add_argument("target", help="Named [tool.rrt.publish_targets.<name>] entry to review.")
    parser.add_argument("--branch", default=None, help="Branch on the mirror, as for publishing.")
    parser.add_argument("--message", default=None, help="Commit message, as for publishing.")
    parser.add_argument(
        "--exclude",
        action="append",
        default=None,
        metavar="PATTERN",
        help="Glob to leave out, as for publishing. Repeatable; adds to the target's list.",
    )
    parser.add_argument(
        "--output",
        default=None,
        metavar="FILE",
        help="Where to write the review page. Defaults to a file in the Git directory. A path "
        "in the work tree must be ignored by git.",
    )
    subject = parser.add_mutually_exclusive_group()
    subject.add_argument(
        "--tree",
        default=None,
        metavar="TREE",
        help="Review this finished tree or commit as it is, instead of a snapshot of HEAD. "
        "The includes and excludes of the target do not apply.",
    )
    subject.add_argument(
        "--commit",
        default=None,
        metavar="COMMIT",
        help="Review only what COMMIT adds to its first parent. The mirror is not read.",
    )
    parser.add_argument(
        "--expect-digest",
        default=None,
        metavar="DIGEST",
        help="Digest of the review a person approved in CI. Any other result is refused.",
    )
    parser.add_argument(
        "--file",
        action="append",
        default=None,
        metavar="PATH",
        help="With --approve: approve only this file, until its content changes. Repeatable. "
        "Also takes <message>, <identity> and <tree>.",
    )
    mode = parser.add_mutually_exclusive_group()
    add_json_flag(mode)
    mode.add_argument(
        "--approve",
        default=None,
        metavar="COMMIT",
        help="Approve the result for COMMIT, which must be HEAD or the one of --commit. Asks "
        "in the terminal.",
    )
    parser.set_defaults(handler=cmd_publish_review)

"""Read-only counterpart to `rrt git publish-snapshot`: list commits pending backport.

`backport-from-target` fetches a `[tool.rrt.publish_targets.<name>]` entry's
remote/branch, lists the commits present there but not on the primary's tracked
branch, and prints the exact `git checkout -b`/`git cherry-pick` commands to run
next. It never cherry-picks, merges, or pushes on its own -- a fix made directly
on a disposable mirror skipped the primary's own CI, so folding it back in needs
a human decision, not automation.

A commit that `publish-snapshot` made is never listed: it has no parent, or a trailer that
names its source commit. A commit that is on the primary already is left out too, which
git recognises by its content or by the note that `git cherry-pick -x` writes. Merge commits
are not listed, so a change made only while resolving a merge conflict on the mirror has to be
carried over by hand.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from repo_release_tools.commands._common import describe_config_load_error
from repo_release_tools.commands._git_shared import add_dry_run_flag
from repo_release_tools.config import load_or_autodetect_config
from repo_release_tools.publish.models import SOURCE_TRAILER
from repo_release_tools.ui import DryRunPrinter, VerbosePrinter
from repo_release_tools.workflow import git


@dataclass(frozen=True)
class BackportOptions:
    """Typed view of ``argparse.Namespace`` for ``rrt git backport-from-target``.

    Built once via :meth:`from_args` at the top of
    :func:`cmd_backport_from_target` so every flag has a single, typed read
    site instead of scattered ``getattr(args, ..., default)`` calls.
    """

    verbose: int
    target: str
    remote: str | None
    branch: str | None
    base_ref: str | None
    dry_run: bool

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> BackportOptions:
        """Build a :class:`BackportOptions` from a parsed ``argparse.Namespace``."""
        return cls(
            verbose=getattr(args, "verbose", 0) or 0,
            target=args.target,
            remote=args.remote,
            branch=args.branch,
            base_ref=args.base_ref,
            dry_run=args.dry_run,
        )


_PICKED_RE = re.compile(r"^\(cherry picked from commit ([0-9a-f]{40,64})\)$", re.MULTILINE)


@dataclass(frozen=True)
class _MirrorCommits:
    """Commits on the mirror, newest first, each as ``sha subject``.

    Attributes:
        pending: Commits that the primary does not have.
        snapshots: Commits that ``publish-snapshot`` made.
    """

    pending: list[str]
    snapshots: list[str]


def _mirror_commits(root: Path, base_ref: str) -> _MirrorCommits:
    """Sort the commits on FETCH_HEAD that are not in *base_ref*.

    Merges are left out, because ``git cherry-pick`` refuses them; the commits they
    brought in are listed themselves.

    Rejects a *base_ref* starting with ``-``: the range expression
    ``<base_ref>...FETCH_HEAD`` is a single positional argument to ``git log``
    that cannot be guarded with a ``--`` separator (git would then treat the
    range as a pathspec instead of a revision range), so a leading dash is
    rejected outright to prevent option-injection (CWE-88) -- mirrors
    ``workflow/git.py``'s ``commits_ahead`` helper, which guards the same way
    for the same reason.
    """
    if base_ref.startswith("-"):
        raise ValueError(f"base_ref must not start with '-': {base_ref!r}")
    trailer = f"%(trailers:key={SOURCE_TRAILER},valueonly,separator=%x2C)"
    out = git.capture_checked(
        [
            "git",
            "log",
            f"{base_ref}...FETCH_HEAD",
            "--right-only",
            "--cherry-pick",
            "--no-merges",
            "--no-show-signature",
            f"--pretty=format:%H%x09%P%x09{trailer}%x09%h %s",
        ],
        root,
    )
    records = [line.split("\t", 3) for line in out.splitlines() if line]
    grep = ("--fixed-strings", "--grep=(cherry picked from commit ", "--no-show-signature")
    noted = git.capture_checked(["git", "log", *grep, "--pretty=format:%b", base_ref, "--"], root)
    picked = set(_PICKED_RE.findall(noted))
    result = _MirrorCommits([], [])
    for commit, parents, source, entry in records:
        if source or not parents:
            result.snapshots.append(entry)
        elif commit not in picked:
            result.pending.append(entry)
    return result


def cmd_backport_from_target(args: argparse.Namespace) -> int:
    """Fetch a publish target and list commits pending backport to the primary."""
    opts = BackportOptions.from_args(args)
    verbose = opts.verbose
    root = Path.cwd()
    if not git.is_git_repository(root):
        p = VerbosePrinter(verbose=verbose)
        p.line(f"{root} is not inside a Git work tree.", ok=False, stream=sys.stderr)
        return 1

    try:
        config = load_or_autodetect_config(root)
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        err = describe_config_load_error(exc, root)
        p = VerbosePrinter(verbose=verbose)
        p.line(err.text, ok=False, stream=sys.stderr)
        return 1

    target = config.publish_targets.get(opts.target)
    if target is None:
        p = VerbosePrinter(verbose=verbose)
        p.line(
            f"No publish target named {opts.target!r} in [tool.rrt.publish_targets].",
            ok=False,
            stream=sys.stderr,
        )
        return 1

    remote = opts.remote or target.remote
    branch = opts.branch or target.branch
    base_ref = opts.base_ref or (git.current_branch(root) or "HEAD")

    p = DryRunPrinter(opts.dry_run, verbose=verbose)
    p.blank_line()
    p.header(
        "Backport from target",
        Target=opts.target,
        Remote=remote,
        Branch=branch,
        Base=base_ref,
    )
    p.section("Git")
    git.run(["git", "fetch", remote, branch], root, dry_run=opts.dry_run, label="git fetch")

    if opts.dry_run:
        p.blank_line()
        p.footer("Done. Preview complete — fetch was not run, so no commits were listed.")
        return 0

    try:
        found = _mirror_commits(root, base_ref)
    except (RuntimeError, ValueError) as exc:
        p2 = VerbosePrinter(verbose=verbose)
        p2.line(str(exc), ok=False, stream=sys.stderr)
        return 1

    commits = found.pending
    if found.snapshots:
        p.section(f"Snapshots, not listed for backport ({len(found.snapshots)})")
        for entry in found.snapshots:
            p.action(entry)

    if not commits:
        p.blank_line()
        p.footer(
            f"Done. {branch} on {remote} has no commits that {base_ref} lacks — nothing to backport.",
        )
        return 0

    p.section(f"Pending commits ({len(commits)})")
    for entry in commits:
        p.action(entry)

    shas = [entry.split(" ", 1)[0] for entry in reversed(commits)]
    backport_branch = f"backport/{opts.target}"
    p.section("Next steps (run manually)")
    p.action(f"git checkout -b {backport_branch} {base_ref}")
    p.action(f"git cherry-pick -x {' '.join(shas)}")

    p.blank_line()
    p.footer(f"Done. {len(commits)} commit(s) pending backport from {remote}:{branch}.")
    return 0


GIT_BACKPORT_EXAMPLES = (
    "  $ rrt git backport-from-target demo\n"
    "  $ rrt git backport-from-target demo --dry-run\n"
    "  $ rrt git backport-from-target demo --base-ref origin/main"
)


def register_backport(git_sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register the ``backport-from-target`` subcommand."""
    parser = git_sub.add_parser(
        "backport-from-target",
        help="List commits pending backport from a publish-snapshot target.",
        description=(
            "Fetch a [tool.rrt.publish_targets.<name>] entry's remote/branch and list "
            "the commits present there but not on the primary's tracked branch, along "
            "with the exact git checkout -b / git cherry-pick commands to run next. "
            "Commits that publish-snapshot made are left out. "
            "Never cherry-picks, merges, or pushes on its own -- reviewing and landing "
            "a change that skipped the primary's own CI needs a human decision."
        ),
        epilog=GIT_BACKPORT_EXAMPLES,
    )
    parser.add_argument(
        "target",
        help="Named [tool.rrt.publish_targets.<name>] entry to resolve remote/branch from.",
    )
    parser.add_argument(
        "--remote",
        default=None,
        help="Remote name or URL to fetch from. Overrides the target's configured remote.",
    )
    parser.add_argument(
        "--branch",
        default=None,
        help="Remote branch to fetch. Overrides the target's configured branch.",
    )
    parser.add_argument(
        "--base-ref",
        default=None,
        metavar="REF",
        help="Primary-side ref to compare against. Defaults to the current branch.",
    )
    add_dry_run_flag(parser)
    parser.set_defaults(handler=cmd_backport_from_target)

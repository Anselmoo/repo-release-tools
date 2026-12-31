"""Run opinionated Git workflow helpers for rrt.

`rrt git` bundles the repository workflows that are used most often while
developing and releasing this project. The command group favors compact,
human-readable summaries with explicit safety checks before any destructive
operation.

Most commands are designed to run from a Git work tree and emit a short
summary first, followed by the details needed to act on the result.

## Command families

### Inspection

- `status` shows the current branch, upstream, and a compact view of worktree
  changes.
- `diff` renders a condensed diff for the working tree, staged changes, or a
  specific ref.
- `log` shows recent commits with short SHAs, subjects, and refs.
- `doctor` runs a repository health report for common rrt workflow rules.
- `sync-status` reports unresolved conflicts and ahead/behind drift against a
  sync base.
- `check-dirty-tree` exits non-zero when the worktree is dirty, which makes it
  useful for hooks and CI. `--ignore-generated` lists `[tool.rrt.git].generated`
  paths instead of failing on them.
- `commits-since` lists commits in `<ref>..HEAD`; `--exclude` leaves out commits
  that only touch the given pathspecs, so a file that records HEAD can skip itself.
- `generated` lists the paths rrt owns: tracked files matching
  `[tool.rrt.git].generated`, the `.rrt/*.toml` state files and the docs-map
  targets. `--json` prints one object with each path's source.

### Commit drafting

- `commit` creates one conventional commit and infers the type from the current
  branch when possible.
- `commit-all` stages all tracked and untracked files before creating the
  commit.
- `squash-local` squashes commits ahead of an upstream branch or `--base-ref`
  into one conventional commit.

### Branch maintenance and synchronization

- `sync` fetches, auto-stashes dirty changes when needed, and pulls from the
  upstream branch.
- `move` switches branches safely and can create the target branch first.
- `undo-safe` resets to another ref while keeping changes staged or in the
  working tree.
- `rebootstrap` backs up `.git`, reinitializes the repository, and creates a
  fresh history snapshot or empty bootstrap commit.
- `purge-cache` expires reflogs and runs `git gc` to reclaim local cache space.
- `land` fast-forwards `--onto`, removes the branch's worktree and deletes the
  branch in one process. All checks run before any change, and a re-run after a
  failure skips the steps that already finished.
- `catch-up` previews a merge of the default branch into the current branch.
  `--apply` merges it and regenerates the rrt-owned files in the merge commit.
  It never pushes and never rebases.

### Publish

- `publish-snapshot` force-pushes a single-commit, no-history snapshot of tracked
  content to a secondary remote (e.g. a public mirror). It checks nothing out, so
  the work tree, the index and the branches stay as they are.
  With `history = "keep"` the target gets one commit on top of its own history. The
  trailer `Rrt-Source-Commit` names the source commit.
  With `include` only the named paths are published, so a new file stays private.
  `--tree` publishes a finished tree that was reviewed, without a change.
- `publish-review` shows what that push would make public and writes a review page.
  `--approve COMMIT` records the approval of a person as a Git note. Targets with
  `require_approval = true` are only published with an approval.
  `--file PATH` approves single files. `--tree` reviews a finished tree, and `--commit`
  reviews one commit that another tool pushes.
- `backport-from-target` is the read-only counterpart: it fetches a publish
  target and lists commits present there but not on the primary, along with the
  exact commands to cherry-pick them back manually. It leaves out the commits that
  `publish-snapshot` made.

## Behavior details

- Commit subjects use conventional commit syntax with optional scope and
  breaking markers.
- Commands that support `--dry-run` preview the git operations without making
  changes.
- Several commands refuse to continue when the repository is in an unsafe
  state, such as unresolved conflicts, an in-progress merge or rebase, or a
  missing upstream branch.
- `rebootstrap` requires explicit confirmation before it can destroy history.
- `purge-cache` is safe for normal worktrees but can take time on large repos;
    use `--dry-run` first to preview the maintenance commands.

## Examples

```text
$ rrt git status
$ rrt git commit "refresh help examples"
$ rrt git sync --dry-run
$ rrt git squash-local --base-ref origin/main "ship parser"
$ rrt git rebootstrap --yes-i-know-this-destroys-history --dry-run
$ rrt git purge-cache --dry-run
$ rrt git publish-review mirror
$ rrt git publish-review mirror --approve HEAD
$ rrt git publish-review mirror --approve HEAD --file docs/new.md
$ rrt git publish-review mirror --tree build/mirror --json
$ rrt git publish-snapshot mirror --dry-run
$ rrt git publish-snapshot mirror --tree build/mirror --dry-run
$ rrt git backport-from-target demo
$ rrt git land feat/parser --restore-generated --dry-run
$ rrt git catch-up
$ rrt git catch-up --dry-run
$ rrt git catch-up --apply
$ rrt git commits-since v1.2.0 --exclude-generated --count
$ rrt git generated --json
```

## Safety notes

- `sync` and `move` auto-stash local changes, but a failed pull or checkout can
  leave the stash on the stack.
- `undo-safe` and `rebootstrap` can rewrite repository history; use them only
  when that is intended.
- `rebootstrap` also guards against accidental use on repositories with
  configured remotes unless explicitly allowed.
- `land` never pushes and never uses `--force`; `--restore-generated` only
  discards paths listed in `[tool.rrt.git].generated`.
- `publish-review` exits 0 when nothing is left to decide and 1 when an approval is
  missing or the review failed. It exits 3 when the mirror cannot be read.
- `catch-up` refuses a dirty worktree and any conflict rrt cannot resolve. When a
  merge it started cannot finish, it aborts and restores the repository.
"""

from __future__ import annotations

import argparse

from repo_release_tools.commands._registry import CommandCategory, CommandGroup, register_command
from repo_release_tools.commands.git_backport import register_backport
from repo_release_tools.commands.git_catch_up import register_catch_up
from repo_release_tools.commands.git_commit import register_commit
from repo_release_tools.commands.git_inspect import register_inspect
from repo_release_tools.commands.git_land import register_land
from repo_release_tools.commands.git_sync import register_sync
from repo_release_tools.commands.publish_review import register_publish_review

GIT_EPILOG = (
    "  $ rrt git status\n"
    "  $ rrt git diff --against HEAD~1\n"
    '  $ rrt git commit --type fix "make output clearer"\n'
    "  $ rrt git sync\n"
    "  $ rrt git undo-safe\n"
    "  $ rrt git land feat/parser --dry-run\n"
    "  $ rrt git commits-since v1.2.0 --exclude HANDOFF.md\n"
    "  $ rrt git publish-snapshot --remote mirror --dry-run\n"
    "  $ rrt git publish-review mirror\n"
    "  $ rrt git backport-from-target demo"
)


@register_command(name="git", category=CommandCategory.WRITE, group=CommandGroup.GIT_WORKFLOW)
def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register the git command group."""
    parser = subparsers.add_parser(
        "git",
        help="Git workflow helpers.",
        description="Git workflow helpers for repository status, commit, sync, and history operations.",
        epilog=GIT_EPILOG,
    )
    git_sub = parser.add_subparsers(
        dest="git_command",
        metavar="<git_command>",
        parser_class=type(parser),
        required=True,
    )
    register_inspect(git_sub)
    register_commit(git_sub)
    register_sync(git_sub)
    register_land(git_sub)
    register_catch_up(git_sub)
    register_publish_review(git_sub)
    register_backport(git_sub)

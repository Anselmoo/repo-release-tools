"""Git workflow helpers for repository status, commit, sync, and history operations.

## Overview

`repo-release-tools` ships a small set of opinionated Git workflows for branch
health, commit drafting, sync, and history repair. The tool group favors compact,
human-readable summaries with explicit safety checks before any destructive
operation.

Most commands are designed to run from a Git work tree and emit a short
summary first, followed by the details needed to act on the result.

## Workflow map

- **Inspect**: `rrt git status`, `diff`, `log`, `doctor`, `sync-status`,
  `check-dirty-tree` (`--ignore-generated`), `commits-since`
- **Draft commits**: `rrt git commit`, `commit-all`, `squash-local`
- **Move and sync**: `rrt git sync`, `move`, `undo-safe`, `rebootstrap`
- **Branch workflows**: `rrt branch new`, `rescue`, `rename`, and `rrt git land`
  to fast-forward, remove the worktree, and delete the branch in one process
- **Catch up**: `rrt git catch-up` previews a merge of the default branch into
  the current branch. `--apply` merges and regenerates the rrt-owned files in
  the merge commit
- **Publish**: `rrt git publish-snapshot` force-pushes a single-commit,
  no-history snapshot of tracked content to a secondary remote (e.g. a public
  mirror); `--exclude` drops specific paths (secrets, internal docs) from
  that snapshot. It refuses to run while tracked files have uncommitted changes.
  `rrt git publish-review` shows what the push would make public. A target with
  `require_approval = true` is published only after a person approved that.
  `rrt git backport-from-target` is the read-only counterpart:
  it fetches a publish target and lists commits pending backport to the
  primary, along with the exact commands to cherry-pick them manually.

## Generated paths

`[tool.rrt.git].generated` lists files that tooling or hooks regenerate. Each
entry is a git glob pathspec anchored at the repository root. A `*` stops at
`/`, while `**` crosses directories. The list is empty unless you declare it.

```toml
[tool.rrt.git]
generated = ["HANDOFF.md", ".rrt/*.lock.toml"]
```

Git does the matching on every surface, so a pattern means the same everywhere.
`check-dirty-tree --ignore-generated` lists matching paths instead of failing.
`land --restore-generated` restores tracked matches and deletes untracked ones.
`commits-since --exclude-generated` leaves matching paths out of the count.

## Responsibilities

- provide a high-level API for common Git operations used in release flows
- enforce repository policies during commit drafting and branch management
- automate repetitive tasks like auto-stashing during branch switches
- generate human-friendly summaries of repository state and history
- ensure safe operation through dry-run modes and state validation

## Notable behavior

- **Commit Drafting**: `rrt git commit` infers the commit type from the current
  branch only when the branch follows the conventional `type/slug` format.
- **State Management**: `sync` and `move` automatically stash local changes
  before execution and restore them afterward.
- **History Repair**: `undo-safe` and `rebootstrap` provide controlled ways to
  rewrite history, with `rebootstrap` requiring explicit confirmation.
- **Validation**: Refuses to continue in unsafe states, such as unresolved
  conflicts or in-progress merges.
- **Latest tag lookup**: `latest_tag` and `latest_final_tag` pick a group's
  newest release tag. Only tags starting with the group's `tag_prefix` count.
  The remainder must parse as SemVer or CalVer; anything else is skipped.
  Tags sort by version precedence, so `v1.0.0` beats `v1.0.0-rc.2`.
  `latest_final_tag` ignores pre-releases. `rrt bump`, `rrt release notes` and
  `rrt tag` all share this lookup.

## Examples

- `rrt git status`
- `rrt git commit "refresh help examples"`
- `rrt git sync --dry-run`
- `rrt git squash-local --base-ref origin/main "ship parser"`
- `rrt git rebootstrap --yes-i-know-this-destroys-history --dry-run`
- `rrt git land feat/parser --restore-generated`
- `rrt git commits-since v1.2.0 --exclude HANDOFF.md --count`
- `rrt git check-dirty-tree --ignore-generated`
- `rrt git publish-review mirror`
- `rrt git publish-review mirror --approve HEAD`
- `rrt git catch-up`
- `rrt git catch-up --dry-run`
- `rrt git catch-up --apply`
- `rrt git catch-up --base origin/develop --no-fetch --json`

## Caveats

- `undo-safe` and `rebootstrap` rewrite repository history. `rebootstrap`
  requires explicit confirmation before it destroys anything.
- `sync` and `move` stash your local changes automatically and restore them
  afterwards. The working tree is touched even on a run you expected to be
  read-only.
- `rrt git commit` only infers the commit type from the branch when that
  branch follows the conventional `type/slug` format.
- These commands refuse to continue in unsafe states, such as unresolved
  conflicts or an in-progress merge.
- The latest-tag lookup matches the prefix literally, not as a glob. With
  prefix `v`, a tag named `vnext` is ignored rather than breaking the range.
  Build metadata never decides precedence; equal versions fall back to tag name.
- `publish-snapshot` takes the content from the last commit and runs no commit
  hooks. The `pre-push` hook still runs.
- An approval counts for one commit, one target and one result. See the
  [publish-review Action](/repo-release-tools/publish-review-action/) for the
  setup in CI and for what an approval does not protect against.
- `land` is local only and never pushes. It deletes the branch with `-D` only
  after checking that `--onto` contains it, because `-d` checks against HEAD.
- `catch-up` previews by default, and only `--apply` merges. `--dry-run` spells
  out the default and cannot be combined with `--apply`. It never pushes
  and never rebases.
- `catch-up` refuses a dirty worktree. Untracked files count, whatever
  `status.showUntrackedFiles` says. It also refuses a merge or rebase in progress.
- `catch-up` resolves a conflict in an rrt-owned file. In `.rrt/gates.toml` it
  takes the union of both sides. In a docs-map file it takes the current
  branch's side of each conflict hunk inside the `rrt-docs-map` anchors.
  `rrt docs map` then regenerates those blocks.
- Any other rrt state file (the docs lock, the tree manifest and the
  architecture baseline) and any path in `[tool.rrt.git].generated` take
  the default-branch version. A writer rebuilds it only where one exists.
  The tree lock and the docs map always have one. The artifacts, drift and health
  locks have one when they conflicted. A generated path has one when a generator is
  configured. State files that no writer rebuilds, such as
  `.rrt/architecture.baseline.toml`, and generated paths without a generator
  keep the default-branch version and print a warning.
- `catch-up` refuses a conflict in a file rrt does not own. That includes
  hand-written `.rrt/` files such as `.rrt/templates/**`. It also refuses
  gates entries with different purposes and docs-map prose outside the anchors.
- `catch-up --apply` always runs the tree-lock and docs-map writers once the
  repository has them. The artifacts, drift and health writers run only when
  their lock conflicted. A configured generator runs only when its generated path
  conflicted. Files these writers create are staged into the merge commit. If
  anything would miss the merge commit, it aborts and restores the repo.
- The merge commit carries the subject git writes for merging the base by name,
  such as `Merge remote-tracking branch 'origin/main'`. It still merges the exact
  commit the plan resolved.
- A commit hook that fails during `--apply` aborts the merge. The error shows the
  full hook output. A hook that edits files must be run and its fixes committed
  first.
- An abort removes only the new untracked files that rrt owns. Another file that
  appeared during the run stays in place and is named in a warning.
- On a branch that is already up to date, the preview lists no writers and
  does not ask for `--apply`, and `regenerated` is empty.
- The `catch-up` preview predicts with the pre-merge config. `--apply` plans
  from the merged config, so a merge that changes `[tool.rrt]` can regenerate
  more than the preview listed.
- `catch-up --json` prints one object with `base`, `dry_run`, `merged`,
  `conflicts_resolved`, `refused`, `regenerated`, `warnings`, `commit` and `error`.
  The exit code is 0 or 1.
- A file that records HEAD can never be committed current. Exclude it with
  `commits-since --exclude`, and "one commit behind" becomes its resting state.
- Shell exit codes hide errors that rrt reports explicitly. After a pipeline,
  `$?` is the last element's exit, so gate lines run with `pipefail`.
- `grep -q` exits 2 on a missing file and 1 on no match. An `if` reads both
  as false.
- `git merge-base --is-ancestor` exits 128 on error. The `is_ancestor` helper
  raises on it instead of answering "no".
- `git add <dir>` refuses a gitignored directory even when files inside are
  tracked. Use `git add -u <dir>` for tracked files there.
- zsh does not word-split unquoted variables. `rrt gate run` executes string
  lines through explicit `bash`, never the caller's shell.

## Related docs

- [Conventional branches](/repo-release-tools/commands/branch/)
- [Generated CLI reference](/repo-release-tools/commands/rrt-cli/)
"""

from __future__ import annotations

import functools
import os
import posixpath
import re
import subprocess
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from repo_release_tools.ui import DryRunPrinter, VerbosePrinter
from repo_release_tools.version import CalVersion, Version
from repo_release_tools.version.semver import SortKey

# Ordered source-owned topic docs for future generic docs generation.
# The page renders under docs/.../commands/, where the publisher injects the
# H1 from TITLE_OVERRIDES, so the docstring ships verbatim.
GIT_DOC = __doc__ or ""

SOURCE_OWNED_TOPIC_DOCS: tuple[tuple[str, str], ...] = (("git", GIT_DOC),)


def _failure_detail(stdout: str, stderr: str) -> str:
    """Pick the actionable reason from a failed command's captured output.

    Pre-commit's hook summary lines end in "...Passed" or "...Failed"; naively
    taking the last output line breaks when a later hook happens to pass after
    an earlier one failed, surfacing the wrong line as the reason. Scan
    backward through stderr, then stdout, for the last line ending in
    "Failed" and return it plus any detail lines pre-commit prints
    immediately after (e.g. "- files were modified by this hook") up to the
    next blank line. Fall back to the plain last line of either stream if no
    such marker is found, so a caller still sees *something*.
    """
    for text in (stderr, stdout):
        lines = text.strip().splitlines()
        for idx in range(len(lines) - 1, -1, -1):
            if lines[idx].rstrip().endswith("Failed"):
                detail_lines = [lines[idx]]
                for follow in lines[idx + 1 :]:
                    if not follow.strip():
                        break
                    detail_lines.append(follow.strip())
                return " ".join(detail_lines)
    tail = stderr.strip().splitlines() or stdout.strip().splitlines()
    return tail[-1] if tail else ""


def run(
    cmd: list[str],
    cwd: Path,
    *,
    dry_run: bool,
    label: str,
    suppress_announce: bool = False,
) -> str:
    """Run a command in a repository."""
    pretty = " ".join(cmd)
    if dry_run:
        p = DryRunPrinter(dry_run=True)
        p.would_run(pretty)
        return ""
    if not suppress_announce:
        p = VerbosePrinter()
        p.action(f"$ {pretty}")
    result = subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        p = VerbosePrinter()
        if result.stdout.strip():
            for line in result.stdout.strip().splitlines():
                p.action(line)
        if result.stderr.strip():
            for line in result.stderr.strip().splitlines():
                p.warn(line, stream=None)
        detail_text = _failure_detail(result.stdout, result.stderr)
        detail = f": {detail_text}" if detail_text else ""
        raise RuntimeError(f"{label} failed (exit {result.returncode}){detail}")
    if result.stdout.strip():
        p = VerbosePrinter()
        for line in result.stdout.strip().splitlines():
            p.action(line)
    return result.stdout.strip()


def capture(cmd: list[str], cwd: Path) -> str:
    """Capture command output."""
    result = subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout.strip()


def capture_checked(cmd: list[str], cwd: Path) -> str:
    """Capture command output, raising RuntimeError on non-zero exit."""
    result = subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        label = " ".join(cmd)
        detail_text = _failure_detail(result.stdout, result.stderr)
        detail = f": {detail_text}" if detail_text else ""
        raise RuntimeError(f"{label} failed (exit {result.returncode}){detail}")
    return result.stdout.strip()


def _ls_files_z(repo_root: Path, pathspecs: Sequence[str] = ()) -> list[str]:
    """Run ``git ls-files -z --cached`` in *repo_root* and return the names it prints.

    Names are decoded with the filesystem encoding and ``surrogateescape``, so
    they compare equal to the names a directory walk yields, even when a name
    is not valid UTF-8. *pathspecs*, when given, limit the listing.

    Raises:
        RuntimeError: When git is unavailable or ``git ls-files`` fails.
    """
    cmd = ["git", "ls-files", "-z", "--cached"]
    if pathspecs:
        cmd += ["--", *pathspecs]
    try:
        result = subprocess.run(cmd, cwd=repo_root, capture_output=True, check=False)
    except OSError as exc:
        raise RuntimeError(f"git ls-files could not run: {exc}") from exc
    if result.returncode != 0:
        detail = os.fsdecode(result.stderr).strip()
        raise RuntimeError(f"git ls-files failed: {detail}")
    return [os.fsdecode(item) for item in result.stdout.split(b"\0") if item]


def tracked_paths(repo_root: Path) -> set[str] | None:
    """Return every path in the git index, relative to *repo_root* with ``/`` separators.

    Reads ``git ls-files -z --cached``, so staged new files count as tracked
    while untracked and ignored files do not. Submodules appear as a single
    path (the gitlink). Names are decoded with the filesystem encoding and
    ``surrogateescape``, so they compare equal to the names a directory walk
    yields, even when a name is not valid UTF-8.

    Args:
        repo_root: Repository root to run git in.

    Returns:
        The set of indexed paths, or ``None`` when git is unavailable or the
        command fails (for example outside a work tree).
    """
    try:
        return set(_ls_files_z(repo_root))
    except RuntimeError:
        return None


def tracked_paths_matching(repo_root: Path, patterns: Iterable[str]) -> list[str]:
    """Return the indexed paths matched by ``[tool.rrt.git].generated`` *patterns*.

    Runs ``git ls-files -z --cached`` with the pathspecs from
    :func:`generated_pathspecs`, so a pattern matches here exactly as it does
    for ``check-dirty-tree``. Untracked and ignored files never appear. An
    empty *patterns* list returns ``[]`` without running git, because an empty
    pathspec list would otherwise match every tracked file.

    Args:
        repo_root: Repository root to run git in.
        patterns: Git glob patterns, anchored at the repository root.

    Returns:
        Sorted repo-relative paths with ``/`` separators.

    Raises:
        RuntimeError: When git is unavailable or ``git ls-files`` fails.
    """
    specs = generated_pathspecs(patterns)
    if not specs:
        return []
    return sorted(set(_ls_files_z(repo_root, specs)))


def repository_root(cwd: Path) -> Path | None:
    """Return the work-tree root that contains *cwd*, or ``None`` outside a work tree.

    Uses ``git rev-parse --show-toplevel`` so commands run from a subdirectory
    still read the repository's own config and state. Also ``None`` when git
    cannot run.
    """
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=cwd,
            capture_output=True,
            check=False,
        )
    except OSError:
        return None
    raw = os.fsdecode(result.stdout).strip()
    if result.returncode != 0 or not raw:
        return None
    return Path(raw)


def list_tags(cwd: Path) -> list[str]:
    """Return every tag name in the repository, in git's default (name) order.

    Outside a Git work tree ``git tag`` prints nothing, so the result is empty.
    """
    out = capture(["git", "tag"], cwd)
    return [line.strip() for line in out.splitlines() if line.strip()]


def _tag_sort_key(tag: str, prefix: str) -> SortKey | None:
    """Return the version precedence key for *tag*, or ``None`` when it does not count.

    A tag counts when it starts with *prefix* (a literal ``startswith``, never a
    glob) and the remainder parses as SemVer (:meth:`Version.parse`) or, failing
    that, as CalVer (:meth:`CalVersion.parse`).  :meth:`Version.parse` reads both
    the SemVer and the PEP 440 spelling (``v1.0.0rc1`` equals ``v1.0.0-rc.1``).
    A CalVer tag maps onto the same key shape as :meth:`Version.sort_key` via
    :meth:`CalVersion.sort_key` -- ``(year, month, day or 0, 1, micro
    identifiers, (0, 1, 0))`` -- so both schemes order consistently under one
    prefix.  The fourth element is ``1`` for a final or post release and ``0``
    for a pre-release; the sixth is the post key, whose middle element is ``0``
    only for a post-dev release.
    """
    if not tag.startswith(prefix):
        return None
    remainder = tag[len(prefix) :]
    try:
        return Version.parse(remainder).sort_key()
    except ValueError:
        pass
    try:
        return CalVersion.parse(remainder).sort_key()
    except ValueError:
        return None


def _latest_matching_tag(cwd: Path, prefix: str, *, final_only: bool) -> str | None:
    """Return the highest-precedence tag carrying *prefix*, optionally finals only."""
    candidates: list[tuple[SortKey, str]] = []
    for tag in list_tags(cwd):
        key = _tag_sort_key(tag, prefix)
        # A pre-release has stable flag 0; a post-dev release has post key (N, 0, M).
        if key is None or (final_only and (key[3] == 0 or key[5][1] == 0)):
            continue
        candidates.append((key, tag))
    if not candidates:
        return None
    return max(candidates)[1]


def latest_tag(cwd: Path, prefix: str = "v") -> str | None:
    """Return the newest tag starting with *prefix*, by version precedence.

    Tags whose remainder after *prefix* is not a SemVer, PEP 440 or CalVer
    version are skipped.  A final release outranks its own pre-releases (``v1.0.0`` beats
    ``v1.0.0-rc.2``), while a newer core's pre-release outranks an older final
    (``v1.1.0-rc.1`` beats ``v1.0.0``).  Versions equal in precedence (they
    differ only in build metadata) are ordered by tag name, so the result is
    deterministic.  Returns ``None`` when no tag qualifies.
    """
    return _latest_matching_tag(cwd, prefix, final_only=False)


def latest_final_tag(cwd: Path, prefix: str = "v") -> str | None:
    """Return the newest non-pre-release tag starting with *prefix*.

    Same selection rules as :func:`latest_tag`, restricted to final and post
    releases, so ``v1.0.0`` wins over a later ``v1.1.0-rc.1``.  A dev release
    (``v1.1.0.dev1``, ``v1.0.0.post1.dev2``) counts as a pre-release.  Returns
    ``None`` when no final tag qualifies.
    """
    return _latest_matching_tag(cwd, prefix, final_only=True)


def current_branch(cwd: Path) -> str:
    """Return the current branch name."""
    return capture(["git", "branch", "--show-current"], cwd)


def branch_exists(cwd: Path, branch: str) -> bool:
    """Return whether a local branch exists."""
    return bool(capture(["git", "branch", "--list", "--", branch], cwd))


def working_tree_clean(cwd: Path) -> bool:
    """Return whether the repository has no uncommitted changes."""
    result = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0 and result.stdout.strip() == ""


def commits_ahead(cwd: Path, base_ref: str) -> list[str]:
    """Return short log lines for commits on HEAD not in the base ref.

    Raises ``ValueError`` if *base_ref* starts with ``-``: the range expression
    ``<base_ref>..HEAD`` is a single positional argument to ``git log`` that
    cannot be guarded with a ``--`` separator (git would then treat the range
    as a pathspec instead of a revision range), so a leading dash is rejected
    outright to prevent option-injection (CWE-88).
    """
    if base_ref.startswith("-"):
        raise ValueError(f"base_ref must not start with '-': {base_ref!r}")
    out = capture(["git", "log", f"{base_ref}..HEAD", "--pretty=format:%h %s"], cwd)
    return [line for line in out.splitlines() if line]


def ahead_behind(cwd: Path, base_ref: str) -> tuple[int, int]:
    """Return commits ahead/behind relative to a base ref."""
    result = subprocess.run(
        ["git", "rev-list", "--left-right", "--count", f"HEAD...{base_ref}"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return (0, 0)
    raw = result.stdout.strip().split()
    if len(raw) != 2:
        return (0, 0)
    return (int(raw[0]), int(raw[1]))


def status_porcelain(
    cwd: Path, *, include_branch: bool = False, untracked_files: str | None = None
) -> list[str]:
    """Return git status lines in porcelain format.

    ``untracked_files`` is passed as ``--untracked-files=<mode>`` and overrides
    ``status.showUntrackedFiles``; ``None`` keeps the configured behaviour.
    """
    command = ["git", "status", "--short"]
    if untracked_files is not None:
        command.append(f"--untracked-files={untracked_files}")
    if include_branch:
        command.append("--branch")
    result = subprocess.run(
        command,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git status --short failed (exit {result.returncode})")
    return [line for line in result.stdout.splitlines() if line]


def upstream_branch(cwd: Path) -> str | None:
    """Return the configured upstream ref for the current branch, if any."""
    result = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return value or None


def ref_exists(cwd: Path, ref: str) -> bool:
    """Return whether *ref* resolves to an object in this repository.

    Returns ``False`` (rather than invoking git) if *ref* starts with ``-``:
    ``git rev-parse --verify`` parses its positional argument as an option
    when it looks like one even after a ``--`` separator, so a leading dash
    is rejected outright to prevent option-injection (CWE-88) instead of
    being passed through to the subprocess.
    """
    if ref.startswith("-"):
        return False
    result = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", ref],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0


def read_file_at(cwd: Path, ref: str, path: str) -> str | None:
    """Return the content of *path*, relative to *cwd*, at *ref*, or None when it is not there.

    Like :func:`ref_exists`, a *ref* that looks like an option is never passed to git.
    """
    if ref.startswith("-"):
        return None
    result = subprocess.run(
        ["git", "show", f"{ref}:./{path}"],
        cwd=cwd,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return result.stdout if result.returncode == 0 else None


def git_dir(cwd: Path) -> Path | None:
    """Return the resolved .git directory for the current work tree, if available."""
    result = subprocess.run(
        ["git", "rev-parse", "--git-dir"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    raw = result.stdout.strip()
    if not raw:
        return None
    path = Path(raw)
    if not path.is_absolute():
        path = cwd / path
    return path.resolve()


def in_progress_operation(cwd: Path) -> str | None:
    """Return the current merge/rebase operation name, if one is in progress."""
    directory = git_dir(cwd)
    if directory is None:
        return None
    if (directory / "rebase-merge").exists() or (directory / "rebase-apply").exists():
        return "rebase"
    if (directory / "MERGE_HEAD").exists():
        return "merge"
    return None


def merge_base(cwd: Path, left: str, right: str = "HEAD") -> str | None:
    """Return the merge-base sha for two refs, if one exists."""
    result = subprocess.run(
        ["git", "merge-base", left, right],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return value or None


def resolve_commit(cwd: Path, ref: str) -> str | None:
    """Return the full commit sha *ref* peels to, or ``None`` if it does not exist.

    Runs ``git rev-parse --verify --quiet <ref>^{commit}``. A *ref* that starts
    with ``-`` returns ``None`` without spawning git, because ``rev-parse`` would
    otherwise read it as an option (CWE-88).
    """
    if ref.startswith("-"):
        return None
    result = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return value or None


def default_branch(
    cwd: Path,
    remote: str = "origin",
    candidates: Sequence[str] = ("main", "master"),
) -> str | None:
    """Return the short name of *remote*'s default branch, or ``None`` if unknown.

    Reads ``refs/remotes/<remote>/HEAD`` first. When that symbolic ref is
    missing, for example after ``git remote set-head <remote> -d``, the first
    of *candidates* for which ``<remote>/<name>`` resolves to a commit wins.
    """
    result = subprocess.run(
        ["git", "symbolic-ref", "--quiet", "--short", f"refs/remotes/{remote}/HEAD"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    prefix = f"{remote}/"
    value = result.stdout.strip()
    if result.returncode == 0 and value.startswith(prefix) and len(value) > len(prefix):
        return value[len(prefix) :]
    for name in candidates:
        if resolve_commit(cwd, f"{prefix}{name}") is not None:
            return name
    return None


def remote_names(cwd: Path) -> list[str]:
    """Return configured remote names."""
    out = capture(["git", "remote"], cwd)
    return [line.strip() for line in out.splitlines() if line.strip()]


def remote_url(cwd: Path, name: str) -> str | None:
    """Return the configured URL for a remote, or None if it doesn't exist."""
    result = subprocess.run(
        ["git", "remote", "get-url", name],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return value or None


def remote_branch_exists(cwd: Path, remote: str, branch: str, *, timeout: int = 30) -> bool:
    """Return whether *branch* exists on *remote*, asking the remote itself.

    ``git ls-remote`` matches trailing path components, so the returned ref names are
    compared with ``refs/heads/<branch>`` exactly. Git never prompts for credentials.

    Raises:
        RuntimeError: When git gives no answer. The message leaves git's own output
            out, because that can contain a remote URL with credentials.
    """
    ref = f"refs/heads/{branch}"
    try:
        result = subprocess.run(
            ["git", "ls-remote", "--heads", "--", remote, ref],
            cwd=cwd,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError("git ls-remote timed out") from None
    except OSError:
        raise RuntimeError("git could not run") from None
    if result.returncode != 0:
        raise RuntimeError(f"git ls-remote failed (exit {result.returncode})")
    return any(line.partition("\t")[2] == ref for line in result.stdout.splitlines())


_SCP_STYLE_RE = re.compile(r"^(?:[\w.-]+@)?([\w.-]+):(.+)$")


def normalize_remote_url(url: str) -> str:
    """Normalize a git remote URL to a scheme-and-case-insensitive host/path form.

    Used only to compare remotes in the publish guards and in the digest of a publish
    review, never for the actual push. Collapses
    ``..``/``.`` path segments so a same-repo URL padded with redundant path
    traversal still compares equal to its canonical form.
    """
    value = url.strip()
    for scheme in ("ssh://", "https://", "http://", "git://", "file://"):
        if value.startswith(scheme):
            value = value[len(scheme) :]
            break
    else:
        scp_match = _SCP_STYLE_RE.match(value)
        if scp_match:
            value = f"{scp_match.group(1)}/{scp_match.group(2)}"

    if "@" in value.split("/", 1)[0]:
        value = value.split("@", 1)[1]

    value = value.rstrip("/").removesuffix(".git").rstrip("/")
    host, sep, path = value.partition("/")
    if sep:
        path = posixpath.normpath(f"/{path}").lstrip("/")
    return f"{host.lower()}/{path}"


def primary_remote_conflict(cwd: Path, remote: str, primary_remote: str = "origin") -> str | None:
    """Return an error message if *remote* resolves to the same URL as *primary_remote*, else None."""
    primary_url = remote_url(cwd, primary_remote)
    remote_url_value = remote_url(cwd, remote) or remote
    if primary_url is not None and normalize_remote_url(primary_url) == normalize_remote_url(
        remote_url_value
    ):
        return f"--remote {remote!r} resolves to the same URL as {primary_remote} ({primary_url})."
    return None


def is_git_repository(cwd: Path) -> bool:
    """Return whether cwd is inside a Git work tree."""
    result = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0 and result.stdout.strip() == "true"


def classify_status_line(line: str) -> tuple[str, str]:
    """Classify a git porcelain status line into a compact diff category.

    Returns a ``(kind, path_text)`` tuple where *kind* is one of:
    ``"added"``, ``"removed"``, ``"modified"``, ``"renamed"`,
    ``"conflict"``, or ``"untracked"``.
    """
    status_code = line[:2]
    path_text = line[3:] if len(line) > 3 else line
    if status_code == "??":
        return ("untracked", path_text)
    if "U" in status_code or status_code in {"AA", "DD"}:
        return ("conflict", path_text)
    if "R" in status_code or "C" in status_code:
        return ("renamed", path_text)
    if "A" in status_code:
        return ("added", path_text)
    if "D" in status_code:
        return ("removed", path_text)
    return ("modified", path_text)


def _reject_option_like(*refs: str) -> None:
    """Raise ``ValueError`` when any ref starts with ``-`` (CWE-88 option injection)."""
    for ref in refs:
        if ref.startswith("-"):
            raise ValueError(f"ref must not start with '-': {ref!r}")


def _checked_raw_stdout(cmd: list[str], cwd: Path) -> str:
    """Return a command's *unstripped* stdout, raising RuntimeError on non-zero exit.

    ``capture_checked`` strips its output, which corrupts formats whose first
    column may be a space (``git status --porcelain`` reports `` M path``).
    """
    result = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        detail_text = _failure_detail(result.stdout, result.stderr)
        detail = f": {detail_text}" if detail_text else ""
        raise RuntimeError(f"{' '.join(cmd)} failed (exit {result.returncode}){detail}")
    return result.stdout


def is_ancestor(cwd: Path, ancestor: str, descendant: str) -> bool:
    """Return whether *ancestor* is an ancestor of (or equal to) *descendant*.

    ``git merge-base --is-ancestor`` exits 0 for yes, 1 for no, and 128 on any
    error such as an unknown ref. An ``if`` would read 128 as "no", so every
    exit other than 0 and 1 raises ``RuntimeError`` instead.
    """
    _reject_option_like(ancestor, descendant)
    cmd = ["git", "merge-base", "--is-ancestor", ancestor, descendant]
    result = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=False)
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    detail_text = _failure_detail(result.stdout, result.stderr)
    detail = f": {detail_text}" if detail_text else ""
    raise RuntimeError(f"{' '.join(cmd)} failed (exit {result.returncode}){detail}")


ChangeKind = Literal["added", "deleted", "modified", "renamed", "copied", "type-changed"]

_STATUS_KINDS: dict[str, ChangeKind] = {
    "A": "added",
    "D": "deleted",
    "M": "modified",
    "T": "type-changed",
    "R": "renamed",
    "C": "copied",
}


@dataclass(frozen=True)
class DiffEntry:
    """One path-level change between two revisions.

    Attributes:
        change: What happened to the path.
        path: The path after the change. For a rename or copy this is the new path.
        from_path: The old path for a rename or copy, else ``None``.
        score: Git's similarity percentage for a rename or copy, else ``None``.
    """

    change: ChangeKind
    path: str
    from_path: str | None = None
    score: int | None = None


def parse_name_status_z(data: bytes) -> list[DiffEntry]:
    """Parse the bytes of ``git diff --name-status -z`` into entries.

    Tokens are separated by NUL. A status token is followed by one path, or by
    two paths (old, then new) for a rename ``R<nnn>`` or a copy ``C<nnn>``. Names
    are decoded with ``os.fsdecode``, so a name that is not valid UTF-8 survives
    as surrogate escapes and round-trips through ``os.fsencode``. Only ``R`` and
    ``C`` may carry a score, and it must be ASCII digits.

    Raises:
        RuntimeError: On an unknown status letter, a malformed similarity
            score, or input that ends in the middle of an entry.
    """
    tokens = [os.fsdecode(token) for token in data.split(b"\0")]
    if tokens and tokens[-1] == "":
        tokens.pop()
    entries: list[DiffEntry] = []
    index = 0
    while index < len(tokens):
        status = tokens[index]
        letter, rest = status[:1], status[1:]
        kind = _STATUS_KINDS.get(letter)
        if kind is None:
            raise RuntimeError(f"unknown git name-status letter {letter!r} in {status!r}")
        scored = kind in ("renamed", "copied")
        if rest and not (scored and rest.isascii() and rest.isdigit()):
            raise RuntimeError(f"malformed git name-status score in {status!r}")
        width = 2 if scored else 1
        paths = tokens[index + 1 : index + 1 + width]
        if len(paths) < width:
            raise RuntimeError(f"truncated git name-status entry {status!r}")
        if width == 2:
            entries.append(
                DiffEntry(kind, paths[1], from_path=paths[0], score=int(rest) if rest else None)
            )
        else:
            entries.append(DiffEntry(kind, paths[0]))
        index += 1 + width
    return entries


def _run_bytes(cmd: list[str], cwd: Path, label: str) -> bytes:
    """Run *cmd* and return its raw stdout bytes.

    Args:
        cmd: Full git command line.
        cwd: Directory to run in.
        label: Git subcommand name used in error messages.

    Raises:
        RuntimeError: When git cannot run or exits non-zero.
    """
    try:
        result = subprocess.run(cmd, cwd=cwd, capture_output=True, check=False)
    except OSError as exc:
        raise RuntimeError(f"git {label} could not run: {exc}") from exc
    if result.returncode != 0:
        raise RuntimeError(f"git {label} failed: {os.fsdecode(result.stderr).strip()}")
    return result.stdout


def diff_name_status(cwd: Path, base: str, *, index: bool = False) -> list[DiffEntry]:
    """Return the rename-aware changes from *base* to ``HEAD``, or to the index.

    Rename detection is forced on with ``-c diff.renames=true`` and
    ``--find-renames``, so a repository-local ``diff.renames=false`` cannot turn
    a move-with-edit into a delete plus an add. ``core.quotepath=off`` and ``-z``
    keep names unquoted, and ``--no-ext-diff``, ``--no-textconv`` and
    ``--no-relative`` keep user config out of the output.

    Args:
        cwd: Repository working directory.
        base: Revision to diff from.
        index: Compare *base* with the index (``--cached``) instead of ``HEAD``,
            so staged but uncommitted changes appear.

    Raises:
        ValueError: When *base* starts with ``-``.
        RuntimeError: When git cannot run or fails, for example on an unknown *base*.
    """
    _reject_option_like(base)
    targets = ["--cached", base] if index else [base, "HEAD"]
    cmd = [
        "git",
        "-c",
        "diff.renames=true",
        "-c",
        "core.quotepath=off",
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-relative",
        "--name-status",
        "--find-renames",
        "-z",
        *targets,
        "--",
    ]
    return parse_name_status_z(_run_bytes(cmd, cwd, "diff"))


def unmerged_paths(cwd: Path) -> list[str]:
    """Return the paths the index still lists as unmerged, in git's order.

    Runs ``git diff --name-only --diff-filter=U -z``. Names are decoded with
    ``os.fsdecode``, so a name that is not valid UTF-8 survives as surrogate
    escapes. The list is empty when no merge, rebase or cherry-pick is
    waiting for a resolution.

    Raises:
        RuntimeError: When git cannot run or fails.
    """
    cmd = ["git", "diff", "--name-only", "--diff-filter=U", "-z"]
    return [os.fsdecode(item) for item in _run_bytes(cmd, cwd, "diff").split(b"\0") if item]


def unmerged_stages(cwd: Path) -> dict[str, dict[int, str]]:
    """Return, for every unmerged path, the blob id of each index stage it has.

    Stage 1 is the common ancestor, stage 2 the current branch and stage 3 the
    merged-in branch. A stage is absent when that side has no such file, as in
    an add/add or a modify/delete conflict.

    Raises:
        RuntimeError: When git cannot run or fails.
    """
    raw = _run_bytes(["git", "ls-files", "--unmerged", "-z"], cwd, "ls-files")
    return _parse_stage_entries(raw.split(b"\0"))


def _parse_stage_entries(tokens: Iterable[bytes]) -> dict[str, dict[int, str]]:
    """Group the unmerged-entry tokens of git into ``{path: {stage: oid}}``."""
    stages: dict[str, dict[int, str]] = {}
    for token in tokens:
        info, tab, name = token.partition(b"\t")
        fields = info.split(b" ")
        if not tab or len(fields) != 3 or not fields[2].isdigit():
            continue
        stages.setdefault(os.fsdecode(name), {})[int(fields[2])] = fields[1].decode("ascii")
    return stages


def untracked_paths(cwd: Path) -> list[str]:
    """Return the untracked paths that are not ignored, in git's order.

    Raises:
        RuntimeError: When git cannot run or fails.
    """
    cmd = ["git", "ls-files", "--others", "--exclude-standard", "-z"]
    return [os.fsdecode(item) for item in _run_bytes(cmd, cwd, "ls-files").split(b"\0") if item]


def is_ignored(cwd: Path, path: str) -> bool:
    """Return whether ``git add`` would refuse *path* because an ignore rule covers it.

    A tracked file is never ignored. Outside a work tree the answer is ``False``.
    """
    cmd = ["git", "check-ignore", "--quiet", "--", path]
    return subprocess.run(cmd, cwd=cwd, capture_output=True, check=False).returncode == 0


def blob_bytes(cwd: Path, spec: str) -> bytes | None:
    """Return the content of the blob *spec* names, or ``None`` when there is none.

    *spec* is an object id or a ``<rev>:<path>`` expression. A spec that starts
    with ``-`` returns ``None`` without running git.
    """
    if spec.startswith("-"):
        return None
    try:
        return _run_bytes(["git", "cat-file", "blob", spec], cwd, "cat-file")
    except RuntimeError:
        return None


_OBJECT_ID = re.compile(rb"[0-9a-f]{40}(?:[0-9a-f]{24})?")


@dataclass(frozen=True)
class MergePrediction:
    """The result of a merge that was computed without being performed.

    Attributes:
        tree: Id of the merged tree. A conflicted file holds its conflict markers.
        conflicts: Conflicted paths, in git's order and without repeats.
        stages: For each conflicted path, the blob id of every stage it has:
            1 the ancestor, 2 the current side and 3 the merged-in side.
    """

    tree: str
    conflicts: list[str]
    stages: dict[str, dict[int, str]]


def predict_merge(cwd: Path, ours: str, theirs: str) -> MergePrediction | None:
    """Predict the merge of *theirs* into *ours* without performing it.

    Runs ``git merge-tree --write-tree --no-messages -z``. It writes only
    objects to the object database; the index, the worktree and every ref stay
    as they are. Exit 0 means a clean merge. Exit 1 lists each conflicted file
    once per stage, after the id of the result tree.

    Git also exits 1, with no tree id, for a ref it cannot merge. Any exit
    other than the two above, a git older than 2.38 that does not know
    ``--write-tree``, or a git that cannot run, gives ``None``: the prediction
    is unavailable, which is not the same as "no conflicts".

    Args:
        cwd: Repository working directory.
        ours: Revision of the current side.
        theirs: Revision to merge in.

    Raises:
        ValueError: When *ours* or *theirs* starts with ``-``.
    """
    _reject_option_like(ours, theirs)
    cmd = ["git", "merge-tree", "--write-tree", "--no-messages", "-z", ours, theirs]
    try:
        result = subprocess.run(cmd, cwd=cwd, capture_output=True, check=False)
    except OSError:
        return None
    tokens = result.stdout.split(b"\0")
    if result.returncode == 0:
        return MergePrediction(tokens[0].decode("ascii", "replace"), [], {})
    if result.returncode != 1 or not _OBJECT_ID.fullmatch(tokens[0]):
        return None
    entries = []
    for token in tokens[1:]:
        if not token:
            break
        entries.append(token)
    stages = _parse_stage_entries(entries)
    return MergePrediction(tokens[0].decode("ascii"), list(stages), stages)


def predict_merge_conflicts(cwd: Path, ours: str, theirs: str) -> list[str] | None:
    """Return the paths :func:`predict_merge` expects to conflict, or ``None`` when unavailable.

    Raises:
        ValueError: When *ours* or *theirs* starts with ``-``.
    """
    prediction = predict_merge(cwd, ours, theirs)
    return None if prediction is None else prediction.conflicts


def existing_directories(cwd: Path, rev: str, dirs: Iterable[str]) -> set[str]:
    """Return the subset of *dirs* that exist as directories at *rev*.

    Runs ``git ls-tree -d -t -z --name-only`` with literal, root-anchored
    pathspecs, so glob characters and spaces in a name match only themselves.
    ``-t`` keeps a queried parent in the output when a queried child below it
    is also listed; without it git prints only the child.
    A trailing ``/`` on an input is ignored for matching; the input string is
    returned unchanged. Empty input returns an empty set without running git.

    Raises:
        ValueError: When *rev* starts with ``-``.
        RuntimeError: When git cannot run or fails, for example on an unknown *rev*.
    """
    _reject_option_like(rev)
    wanted = {name: name.rstrip("/") for name in dirs}
    if not wanted:
        return set()
    cmd = [
        "git",
        "ls-tree",
        "-d",
        "-t",
        "-z",
        "--name-only",
        "--full-name",
        rev,
        "--",
        *literal_pathspecs(sorted(set(wanted.values()))),
    ]
    found = {os.fsdecode(item) for item in _run_bytes(cmd, cwd, "ls-tree").split(b"\0") if item}
    return {name for name, bare in wanted.items() if bare in found}


@dataclass(frozen=True)
class Worktree:
    """One entry of ``git worktree list --porcelain``.

    ``branch`` is the short name (``refs/heads/`` stripped), or ``None`` for a
    detached or bare worktree.
    """

    path: Path
    head: str | None = None
    branch: str | None = None
    bare: bool = False
    detached: bool = False
    locked: bool = False
    prunable: bool = False


def worktree_list(cwd: Path) -> list[Worktree]:
    """Return every worktree of the repository, main worktree first.

    Raises ``RuntimeError`` when git fails, rather than returning an empty list
    that a caller would read as "no worktrees".
    """
    out = capture_checked(["git", "worktree", "list", "--porcelain"], cwd)
    worktrees: list[Worktree] = []
    for block in out.split("\n\n"):
        fields: dict[str, str] = {}
        for line in block.splitlines():
            key, _, value = line.partition(" ")
            fields[key] = value
        if "worktree" not in fields:
            continue
        branch = fields.get("branch")
        worktrees.append(
            Worktree(
                path=Path(fields["worktree"]),
                head=fields.get("HEAD"),
                branch=branch.removeprefix("refs/heads/") if branch else None,
                bare="bare" in fields,
                detached="detached" in fields,
                locked="locked" in fields,
                prunable="prunable" in fields,
            )
        )
    return worktrees


@dataclass(frozen=True)
class DirtyEntry:
    """One ``git status --porcelain=v1`` entry.

    *status* is the two-letter ``XY`` code. *path* is repository-root relative;
    *orig_path* is set only for renames and copies.
    """

    status: str
    path: str
    orig_path: str | None = None

    @property
    def untracked(self) -> bool:
        """Return whether git does not track this path yet."""
        return self.status == "??"

    @property
    def short_line(self) -> str:
        """Return the entry as a ``git status --short`` line (``R  old -> new``)."""
        if self.orig_path is not None:
            return f"{self.status} {self.orig_path} -> {self.path}"
        return f"{self.status} {self.path}"


_NEVER_MATCHES = "(?!)"

_POSIX_CLASSES: dict[str, str] = {
    "alnum": "a-zA-Z0-9",
    "alpha": "a-zA-Z",
    "blank": " \\t",
    "cntrl": "\\x00-\\x1f\\x7f",
    "digit": "0-9",
    "graph": "!-~",
    "lower": "a-z",
    "print": " -~",
    "punct": "!-/:-@\\[-`{-~",
    "space": " \\t\\n\\r\\f\\v",
    "upper": "A-Z",
    "xdigit": "0-9A-Fa-f",
}


def _bracket_regex(pattern: str, start: int) -> tuple[str, int]:
    """Translate the ``[...]`` class opening at ``pattern[start]`` into a regex.

    Supports ``!`` and ``^`` negation, ranges, a leading literal ``]``,
    backslash escapes and all twelve POSIX names (``alnum`` through ``xdigit``),
    which cover ASCII bytes only. A class never matches ``/``. An unterminated
    class or an unknown POSIX name can never match, as in git.

    Returns:
        The regex fragment and the index just past the class.
    """
    size = len(pattern)
    index = start + 1
    negate = index < size and pattern[index] in "!^"
    index += negate
    items: list[str] = []
    first = True
    while index < size and (pattern[index] != "]" or first):
        first = False
        end = pattern.find(":]", index + 2)
        if pattern.startswith("[:", index) and end != -1:
            members = _POSIX_CLASSES.get(pattern[index + 2 : end])
            if members is None:
                return _NEVER_MATCHES, size
            items.append(members)
            index = end + 2
            continue
        if pattern[index] == "\\" and index + 1 < size:
            index += 1
        low = pattern[index]
        if index + 2 < size and pattern[index + 1] == "-" and pattern[index + 2] != "]":
            items.append(f"{re.escape(low)}-{re.escape(pattern[index + 2])}")
            index += 3
        else:
            items.append(re.escape(low))
            index += 1
    if index >= size:
        return _NEVER_MATCHES, size
    return f"(?!/)[{'^' if negate else ''}{''.join(items)}]", index + 1


def _star_regex(pattern: str, start: int) -> tuple[str, int]:
    """Translate the run of ``*`` starting at ``pattern[start]`` into a regex.

    A run of two or more that fills a whole path segment is ``**``: ``**/``
    matches zero or more directories, a trailing ``**`` matches everything
    below. Any other run is a single ``*``, which stops at ``/``.

    Returns:
        The regex fragment and the index just past the run (and past the ``/``
        of a ``**/``).
    """
    end = start
    while end < len(pattern) and pattern[end] == "*":
        end += 1
    whole_segment = (start == 0 or pattern[start - 1] == "/") and pattern[end : end + 1] in (
        "",
        "/",
    )
    if end - start < 2 or not whole_segment:
        return "[^/]*", end
    if end == len(pattern):
        return ".*", end
    return "(?:.*/)?", end + 1


def _glob_regex(pattern: str) -> str:
    """Translate a git ``glob`` pathspec pattern into a regular expression."""
    parts: list[str] = []
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "*":
            fragment, index = _star_regex(pattern, index)
        elif char == "[":
            fragment, index = _bracket_regex(pattern, index)
        elif char == "?":
            fragment, index = "[^/]", index + 1
        elif char == "\\" and index + 1 < len(pattern):
            fragment, index = re.escape(pattern[index + 1]), index + 2
        else:
            fragment, index = re.escape(char), index + 1
        parts.append(fragment)
    return "".join(parts)


@functools.lru_cache(maxsize=512)
def _compiled_glob(pattern: str) -> re.Pattern[str]:
    """Compile *pattern* once; a pattern that is not a valid regex never matches."""
    try:
        return re.compile(_glob_regex(pattern), re.DOTALL)
    except re.error:
        return re.compile(_NEVER_MATCHES)


def _as_bytes_text(text: str) -> str:
    """Return *text* with one character per byte of its filesystem encoding.

    Git matches ``?`` and ``[...]`` against single bytes, so ``caf?`` does not
    match ``café``. Decoding the bytes as Latin-1 keeps that behaviour and also
    keeps names that are not valid UTF-8 (surrogate escapes) matchable.
    """
    return os.fsencode(text).decode("latin-1")


def glob_match(path: str, pattern: str) -> bool:
    """Return whether *path* matches *pattern* as ``git ls-files ':(top,glob)<pattern>'`` would.

    The pattern is anchored at the repository root. ``*`` and ``?`` do not
    cross ``/``; ``**/`` matches zero or more directories; a trailing ``/**``
    matches everything below; ``[...]`` classes work. As in git, a pattern
    that equals a leading directory of *path* also matches (``docs`` and
    ``docs/`` match ``docs/a.md``), but a pattern with wildcards does not
    reach below the segments it spells out (``src/*`` skips ``src/a/b.py``).
    ``?`` and ``[...]`` match one byte, as in git.

    Known gap, which fails closed (the match is narrower than git's): ``**``
    glued to a literal (``a**``, ``docs**/*``) acts as a single ``*`` and does
    not cross ``/``.

    Args:
        path: Repository-relative POSIX path.
        pattern: Git glob pattern, as in ``[tool.rrt.git].generated``.

    Returns:
        ``True`` when git would list *path* for that pathspec.
    """
    path, pattern = _as_bytes_text(path), _as_bytes_text(pattern)
    if path == pattern or path.startswith(pattern.rstrip("/") + "/"):
        return True
    return _compiled_glob(pattern).fullmatch(path) is not None


def generated_pathspecs(patterns: Iterable[str], *, exclude: bool = False) -> list[str]:
    """Turn ``[tool.rrt.git].generated`` patterns into git pathspecs.

    This is the single place a pattern becomes a pathspec, so every surface
    matches it the same way: git ``glob`` magic, anchored at the repository
    root (``*`` stops at ``/``; ``**`` crosses directories).
    """
    magic = "top,exclude,glob" if exclude else "top,glob"
    return [f":({magic}){pattern}" for pattern in patterns]


def literal_pathspecs(paths: Iterable[str]) -> list[str]:
    """Return root-anchored literal pathspecs for exact repository paths."""
    return [f":(top,literal){path}" for path in paths]


def dirty_entries(cwd: Path, pathspecs: Iterable[str] = ()) -> list[DirtyEntry]:
    """Return every uncommitted entry, optionally limited to *pathspecs*.

    Uses ``--porcelain=v1 -z --untracked-files=all`` so paths are never quoted,
    renames carry both paths, and untracked directories list their files.
    Raises ``RuntimeError`` when git fails, so an error never reads as "clean".
    """
    cmd = ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"]
    specs = list(pathspecs)
    if specs:
        cmd += ["--", *specs]
    tokens = _checked_raw_stdout(cmd, cwd).split("\0")
    entries: list[DirtyEntry] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if len(token) < 4:
            continue
        status, path = token[:2], token[3:]
        orig_path = None
        if "R" in status or "C" in status:
            orig_path = tokens[index]
            index += 1
        entries.append(DirtyEntry(status=status, path=path, orig_path=orig_path))
    return entries


def split_generated(
    cwd: Path, patterns: Iterable[str]
) -> tuple[list[DirtyEntry], list[DirtyEntry]]:
    """Split dirty entries into ``(other, generated)`` using git's own matching.

    Git, not Python, decides which entries match the generated patterns, so a
    pattern means the same here as in ``commits_since`` and in a restore.

    An entry counts as generated only when the filtered status reports it
    exactly as the full status does. A rename from a non-generated path into
    a generated one reads as ``A`` under the filter but ``R`` in full, so it
    stays in *other*: restoring it would leave the source deletion behind.
    """
    specs = generated_pathspecs(patterns)
    everything = dirty_entries(cwd)
    if not specs:
        return everything, []
    filtered_keys = {(entry.status, entry.path) for entry in dirty_entries(cwd, specs)}
    other: list[DirtyEntry] = []
    generated: list[DirtyEntry] = []
    for entry in everything:
        bucket = generated if (entry.status, entry.path) in filtered_keys else other
        bucket.append(entry)
    return other, generated


def commits_since(
    cwd: Path,
    ref: str,
    *,
    exclude: Iterable[str] = (),
    paths: Iterable[str] = (),
) -> list[str]:
    """Return ``%h %s`` lines for commits in ``<ref>..HEAD`` touching *paths*.

    *exclude* patterns use the same glob pathspecs as generated paths. A file
    that records HEAD can exclude itself, so "one commit behind" is its
    resting state. An unknown ref raises ``RuntimeError`` instead of
    returning ``[]``.
    """
    _reject_option_like(ref)
    positive = generated_pathspecs(paths) or [":/"]
    specs = [*positive, *generated_pathspecs(exclude, exclude=True)]
    out = capture_checked(
        ["git", "log", f"{ref}..HEAD", "--pretty=format:%h %s", "--", *specs], cwd
    )
    return [line for line in out.splitlines() if line]

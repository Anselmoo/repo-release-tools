"""`rrt git catch-up`: merge the default branch and regenerate rrt-owned files.

Catching up merges the default branch into the current branch and rebuilds the
rrt-owned files the merge made stale inside the merge commit, so a lock file that
two branches both rewrote never needs a hand edit. The planning half checks every refusal
before anything changes, predicts the conflicts of the merge without performing
it, and decides which writer owns each conflicted path. The applying half runs
the merge, resolves what rrt owns, runs the writers and commits.

Planning never prints and never writes. The preview changes nothing apart from
the fetch of the base. A merge or rebase that is already in progress is a
refusal: it is never touched, never aborted and never continued. A merge that
rrt started and cannot finish is aborted, and the worktree and index are
restored to their state before the run. Nothing is ever pushed or rebased.

rrt:docs-exempt — published through the `rrt git` topic doc in workflow/git.py.
"""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import shlex
import subprocess
import sys
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Literal

from repo_release_tools.commands._check_fix import add_json_flag, json_stdout_guard
from repo_release_tools.commands._cli_shared import add_dry_run_flag
from repo_release_tools.commands.docs_map import MAP_ANCHOR_ID
from repo_release_tools.commands.git_inspect import collect_generated_paths
from repo_release_tools.config import RrtConfig, is_missing_tool_rrt_error, load_config
from repo_release_tools.state import (
    ARCH_BASELINE_DEFAULT,
    ARTIFACTS_LOCK_DEFAULT,
    DOCS_LOCK_DEFAULT,
    DOCS_MAP_LOCK_DEFAULT,
    DRIFT_LOCK_DEFAULT,
    GATES_DEFAULT,
    HEALTH_LOCK_DEFAULT,
    TREE_LOCK_DEFAULT,
    TREE_MANIFEST_GZ_NAME,
    TREE_MANIFEST_NAME,
    docs_lock_path,
    merge_gates,
    parse_gates,
    render_gates,
)
from repo_release_tools.tools.inject import ANCHOR_END_TOKEN, ANCHOR_START_TOKEN
from repo_release_tools.ui import DryRunPrinter
from repo_release_tools.workflow import git

GIT_CATCH_UP_EXAMPLES = """\
  $ rrt git catch-up
  $ rrt git catch-up --dry-run
  $ rrt git catch-up --apply
  $ rrt git catch-up --base origin/develop --no-fetch
  $ rrt git catch-up --json"""

Owner = Literal[
    "tree-lock",
    "docs-map",
    "artifacts-lock",
    "drift-lock",
    "health-lock",
    "gates",
    "git-generated",
    "rrt-state",
]

_STATE_PREFIX = posixpath.dirname(TREE_LOCK_DEFAULT) + "/"
_LOCK_OWNERS: dict[str, Owner] = {
    TREE_LOCK_DEFAULT: "tree-lock",
    GATES_DEFAULT: "gates",
    ARTIFACTS_LOCK_DEFAULT: "artifacts-lock",
    DRIFT_LOCK_DEFAULT: "drift-lock",
    HEALTH_LOCK_DEFAULT: "health-lock",
}
_STATE_FILES: frozenset[str] = frozenset(
    {
        DOCS_LOCK_DEFAULT,
        DOCS_MAP_LOCK_DEFAULT,
        ARCH_BASELINE_DEFAULT,
        _STATE_PREFIX + TREE_MANIFEST_NAME,
        _STATE_PREFIX + TREE_MANIFEST_GZ_NAME,
    }
)
_COMMANDS: dict[Owner, tuple[str, ...]] = {
    "tree-lock": ("tree", "--snapshot"),
    "docs-map": ("docs", "map"),
    "artifacts-lock": ("artifacts", "--snapshot"),
    "drift-lock": ("drift", "generate"),
    "health-lock": ("doctor", "--snapshot"),
}
_ALWAYS_RUN: frozenset[Owner] = frozenset({"tree-lock", "docs-map"})
_ORDER: tuple[Owner, ...] = (
    "git-generated",
    "rrt-state",
    "docs-map",
    "artifacts-lock",
    "drift-lock",
    "health-lock",
    "gates",
    "tree-lock",
)
_PREDICTION_UNAVAILABLE = "conflict prediction unavailable"
_UNRELATED = "git refuses to merge unrelated histories: {base} shares no commit with HEAD"
_DIRTY_LINES_SHOWN = 10


class CatchUpError(Exception):
    """A precondition failed before anything was changed.

    Attributes:
        details: Extra lines that tell the caller what to do next.
    """

    def __init__(self, message: str, details: list[str] | None = None) -> None:
        """Store the headline *message* and optional detail lines."""
        super().__init__(message)
        self.details = details or []


@dataclass(frozen=True)
class CatchUpOptions:
    """Typed view of the ``rrt git catch-up`` arguments.

    Attributes:
        base: Ref to merge in, or ``None`` for ``<primary_remote>/<default branch>``.
        apply: Perform the merge instead of previewing it.
        fetch: Fetch a ``<remote>/<branch>`` base before planning.
    """

    base: str | None
    apply: bool
    fetch: bool = True


@dataclass(frozen=True)
class Regenerator:
    """One writer that rebuilds rrt-owned paths inside the merge.

    Attributes:
        owner: The owner whose paths this writer rebuilds.
        argv: Arguments of the writer. For an rrt owner they follow ``rrt``;
            for ``git-generated`` they are the configured command. ``None``
            means "take the base branch version", or an in-process resolution
            (gates, docs-map hunks).
        paths: Repo-relative paths the writer owns, staged after it runs.
    """

    owner: Owner
    argv: tuple[str, ...] | None
    paths: tuple[str, ...]


@dataclass(frozen=True)
class CatchUpPlan:
    """Everything the catch-up decided before changing anything.

    Attributes:
        root: Repository root.
        base_ref: The base as given or derived, for example ``origin/main``.
        base_sha: Commit the base resolves to.
        head_sha: Commit ``HEAD`` resolves to.
        behind: Commits the base has that ``HEAD`` lacks.
        predicted_conflicts: Paths the merge is predicted to conflict on, or
            ``None`` when the git in use cannot predict.
        refused: Predicted conflicts that no rrt writer owns.
        owned: Every rrt-owned path with its owner, sorted by path.
        regenerators: The writers to run, in order; empty when the branch is
            already up to date, because ``--apply`` then merges and writes nothing.
        notes: Warnings about the plan itself.
        config: The rrt configuration the plan was made with, or ``None``.
        blocked: Whether a real merge would fail outright, as for unrelated
            histories. A blocked plan is never applied.
    """

    root: Path
    base_ref: str
    base_sha: str
    head_sha: str
    behind: int
    predicted_conflicts: list[str] | None
    refused: list[str]
    owned: list[tuple[str, Owner]]
    regenerators: list[Regenerator]
    notes: list[str]
    config: RrtConfig | None = None
    blocked: bool = False


def _configured_state_files(config: RrtConfig | None) -> frozenset[str]:
    """Return the ``.rrt/`` paths that a configured lock file name resolves to.

    ``[tool.rrt.docs].lock_file`` and the retired ``[tool.rrt.docs.map].lock_file``
    are resolved as ``state.py`` does: a bare name lives in ``.rrt/``. A path that
    resolves outside ``.rrt/`` is not state and is left out.
    """
    docs = config.docs if config is not None else None
    names = [] if docs is None else [docs.lock_file]
    if docs is not None and docs.map is not None:
        names.append(docs.map.lock_file)
    resolved = (posixpath.normpath(docs_lock_path(Path(), name).as_posix()) for name in names)
    return frozenset(path for path in resolved if path.startswith(_STATE_PREFIX))


def owner_of(path: str, sources: Mapping[str, str], config: RrtConfig | None) -> Owner | None:
    """Return the rrt writer that owns *path*, or ``None`` for a path rrt never touches.

    Under ``.rrt/`` only generated state is owned: the tree, artifacts, drift and
    health locks and the gates file have their own owner, and the remaining
    state files rrt writes (the docs lock, the tree manifest and the architecture
    baseline) are ``rrt-state``, and so is a docs lock file that the configuration
    moves or renames inside ``.rrt/``. Any other ``.rrt/`` path, such as a hand-written
    template, is not owned. Outside ``.rrt/``, a docs-map target is ``docs-map``,
    and a path that ``[tool.rrt.git].generated`` names is ``git-generated``. The
    patterns also claim a path that *sources* lacks, such as a file only the
    other side added.

    Args:
        path: Repo-relative POSIX path.
        sources: ``{path: source}`` from :func:`collect_generated_paths`.
        config: The loaded rrt configuration, or ``None`` without one.
    """
    if path in _LOCK_OWNERS:
        return _LOCK_OWNERS[path]
    if path in _STATE_FILES or path in _configured_state_files(config):
        return "rrt-state"
    source = sources.get(path)
    if source == "docs-map":
        return "docs-map"
    if source == "git.generated":
        return "git-generated"
    if config is not None and any(git.glob_match(path, item) for item in config.git.generated):
        return "git-generated"
    return None


_MARK_OPEN = "<<<<<<< "
_MARK_BASE = "||||||| "
_MARK_MIDDLE = "======="
_MARK_CLOSE = ">>>>>>> "


def _is_middle(line: str) -> bool:
    """Return whether *line* is the ``=======`` separator of a conflict hunk."""
    return line.rstrip("\r\n") == _MARK_MIDDLE


def has_conflict_markers(text: str) -> bool:
    """Return whether *text* still holds an unresolved conflict hunk.

    A hunk is a line starting ``<<<<<<< ``, a later line ``=======`` and a later
    line starting ``>>>>>>> ``, all at column 0. A lone ``=======`` does not
    count, because it is also the underline of a Markdown or reStructuredText heading.
    """
    stage = 0
    for line in text.splitlines(keepends=True):
        if stage == 0 and line.startswith(_MARK_OPEN):
            stage = 1
        elif stage == 1 and _is_middle(line):
            stage = 2
        elif stage == 2 and line.startswith(_MARK_CLOSE):
            return True
    return False


def _anchor_marker(token: str, anchor_id: str) -> re.Pattern[str]:
    """Return the matcher for the ``<!-- <token><anchor_id> -->`` marker line."""
    return re.compile(rf"^\s*<!--\s*{re.escape(token + anchor_id)}\s*-->\s*$")


def resolve_anchor_conflicts(text: str, *, anchor_id: str) -> str | None:
    """Resolve conflict hunks that lie inside the *anchor_id* block, or return ``None``.

    The docs map regenerates the anchored block, so a hunk inside it needs no
    careful merge: each hunk is replaced by its "ours" side. Anything else is a
    conflict in prose that rrt does not own, and it is never guessed.

    The result is ``None`` when a hunk lies outside the anchors, when a hunk
    holds an anchor marker line, when a hunk is not closed, when the anchor is
    not closed, and when *text* holds no hunk at all, as in a modify/delete
    conflict.

    Args:
        text: The conflicted file as git wrote it, for any conflict style.
        anchor_id: Identifier of the generated block, for example ``rrt-docs-map``.
    """
    start = _anchor_marker(ANCHOR_START_TOKEN, anchor_id)
    end = _anchor_marker(ANCHOR_END_TOKEN, anchor_id)
    lines = text.splitlines(keepends=True)
    kept: list[str] = []
    inside = False
    hunks = 0
    index = 0
    while index < len(lines):
        line = lines[index]
        if line.startswith(_MARK_OPEN):
            close = _hunk_end(lines, index)
            if not inside or close is None:
                return None
            body = lines[index + 1 : close]
            if any(start.match(item) or end.match(item) for item in body):
                return None
            kept.extend(_ours_side(body))
            hunks += 1
            index = close + 1
            continue
        if line.startswith(_MARK_CLOSE):
            return None
        inside = (inside or bool(start.match(line))) and not end.match(line)
        kept.append(line)
        index += 1
    return "".join(kept) if hunks and not inside else None


def _hunk_end(lines: list[str], open_index: int) -> int | None:
    """Return the index of the line that closes the hunk opened at *open_index*, if well formed."""
    close = next(
        (i for i in range(open_index + 1, len(lines)) if lines[i].startswith(_MARK_CLOSE)),
        None,
    )
    if close is None or not any(_is_middle(item) for item in lines[open_index + 1 : close]):
        return None
    return close


def _ours_side(body: list[str]) -> list[str]:
    """Return the "ours" lines of a hunk *body*, which holds a ``=======`` line.

    With ``merge.conflictStyle=diff3`` the "ours" side also ends at the
    ``|||||||`` line that starts the ancestor.
    """
    cut = next(i for i, line in enumerate(body) if line.startswith(_MARK_BASE) or _is_middle(line))
    return body[:cut]


def union_gates(stages: Mapping[int, bytes]) -> str | None:
    """Merge the exceptions of both sides of a conflicted gates file, or return ``None``.

    Each key is merged on its own by :func:`repo_release_tools.state.merge_gates`.
    The result is ``None`` when both sides changed one key to different
    purposes, when a side deleted the file, or when a stage is not a valid
    exceptions file. A missing ancestor stands for an empty file.

    Args:
        stages: File content by index stage: 1 ancestor, 2 ours, 3 theirs.

    Returns:
        The merged file text, ready to write.
    """
    if 2 not in stages or 3 not in stages:
        return None
    try:
        base, ours, theirs = (parse_gates(stages.get(stage, b"")) for stage in (1, 2, 3))
    except ValueError:
        return None
    merged, conflicts = merge_gates(base, ours, theirs)
    return None if conflicts else render_gates(merged)


def _decode(raw: bytes | None) -> str | None:
    """Return *raw* as UTF-8 text, or ``None`` when it is missing or not UTF-8."""
    if raw is None:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _docs_map_resolution(raw: bytes | None) -> str | None:
    """Return the text of a conflicted docs-map file with its in-anchor hunks resolved."""
    text = _decode(raw)
    return None if text is None else resolve_anchor_conflicts(text, anchor_id=MAP_ANCHOR_ID)


def _gates_resolution(root: Path, stages: Mapping[int, str]) -> str | None:
    """Return the union of a conflicted gates file given its index *stages* (blob ids)."""
    blobs = {stage: git.blob_bytes(root, oid) for stage, oid in stages.items()}
    if any(blob is None for blob in blobs.values()):
        return None
    return union_gates({stage: blob for stage, blob in blobs.items() if blob is not None})


def _generator_for(path: str, config: RrtConfig | None) -> tuple[str, ...] | None:
    """Return the configured command that writes *path*, or ``None`` when there is none."""
    if config is None:
        return None
    for target in config.artifact_targets:
        if target.command and git.glob_match(path, target.path):
            return tuple(target.command)
    for group in config.version_groups:
        for asset in group.generated_assets:
            if (config.root / path) == asset.path:
                return tuple(asset.command)
    return None


def _generated_regenerators(
    paths: Sequence[str], config: RrtConfig | None, conflicted: set[str]
) -> list[Regenerator]:
    """Group generated *paths* by their generator and keep the groups that conflicted.

    A group without a generator keeps only its conflicted paths, since "take the
    base branch version" has nothing to do for the others. Groups without a
    generator come first, then the rest ordered by command.
    """
    groups: dict[tuple[str, ...] | None, list[str]] = {}
    for path in paths:
        groups.setdefault(_generator_for(path, config), []).append(path)
    found: list[Regenerator] = []
    for argv in sorted(groups, key=lambda item: (item is not None, item or ())):
        members = groups[argv]
        hit = [path for path in members if path in conflicted]
        if hit:
            found.append(Regenerator("git-generated", argv, tuple(members if argv else hit)))
    return found


def _docs_map_configured(config: RrtConfig | None) -> bool:
    """Return whether ``[tool.rrt.docs.map]`` is configured."""
    return config is not None and config.docs is not None and config.docs.map is not None


def regenerators_for(
    owned: Sequence[tuple[str, Owner]], config: RrtConfig | None, *, conflicted: set[str]
) -> list[Regenerator]:
    """Return the writers to run, in order, for the rrt-owned paths of a merge.

    The tree lock and the docs map always run once the repository has them: both
    are deterministic and write only on a change. Every other writer runs only
    when one of its paths conflicted. The order is git-generated, rrt state,
    docs map, artifacts, drift, health, gates and the tree lock last, because
    the tree lock records the files the other writers produce.

    Args:
        owned: ``(path, owner)`` pairs of every rrt-owned path.
        config: The loaded rrt configuration, or ``None`` without one.
        conflicted: Paths the merge conflicts on.
    """
    by_owner: dict[Owner, list[str]] = {}
    for path, owner in owned:
        by_owner.setdefault(owner, []).append(path)
    found: list[Regenerator] = []
    for owner in _ORDER:
        paths = sorted(by_owner.get(owner, ()))
        if owner == "git-generated":
            found.extend(_generated_regenerators(paths, config, conflicted))
            continue
        argv = _COMMANDS.get(owner)
        hit = [path for path in paths if path in conflicted]
        if owner in _ALWAYS_RUN and (
            paths or (owner == "docs-map" and _docs_map_configured(config))
        ):
            found.append(Regenerator(owner, argv, tuple(paths)))
        elif owner not in _ALWAYS_RUN and hit:
            found.append(Regenerator(owner, argv, tuple(paths if argv else hit)))
    return found


def _require_clean_repository(cwd: Path) -> Path:
    """Return the repository root, or raise when catching up must not start.

    Checks, in order, that *cwd* is inside a work tree, that no merge or rebase is
    in progress and that the worktree is clean. Untracked files count as dirty
    whatever ``status.showUntrackedFiles`` says. None of them changes anything.

    Raises:
        CatchUpError: On the first failed check.
    """
    found = git.repository_root(cwd)
    if found is None:
        raise CatchUpError(f"{cwd} is not inside a Git work tree.")
    root = found.resolve()
    operation = git.in_progress_operation(root)
    if operation is not None:
        raise CatchUpError(
            f"A {operation} is already in progress.",
            ["Finish or abort it yourself first; catch-up never touches it."],
        )
    try:
        lines = git.status_porcelain(root, untracked_files="normal")
    except RuntimeError as exc:
        raise CatchUpError(str(exc)) from exc
    if lines:
        shown = lines[:_DIRTY_LINES_SHOWN]
        if len(lines) > len(shown):
            shown.append(f"... and {len(lines) - len(shown)} more")
        raise CatchUpError(
            "The worktree has uncommitted changes.",
            [*shown, "Commit or stash them, then run catch-up again."],
        )
    return root


def _load_config(root: Path) -> RrtConfig | None:
    """Return the rrt configuration of *root*, or ``None`` when it has none.

    Raises:
        CatchUpError: When the configuration exists but is invalid.
    """
    try:
        return load_config(root)
    except FileNotFoundError:
        return None
    except ValueError as exc:
        if is_missing_tool_rrt_error(exc):
            return None
        raise CatchUpError(f"Failed to load rrt configuration: {exc}") from exc


def _default_base(root: Path, remote: str) -> str:
    """Return ``<remote>/<default branch>``.

    Raises:
        CatchUpError: When the default branch of *remote* is unknown.
    """
    branch = git.default_branch(root, remote)
    if branch is None:
        raise CatchUpError(
            f"Cannot find the default branch of remote {remote!r}.",
            ["Pass the base explicitly with --base <ref>."],
        )
    return f"{remote}/{branch}"


def _fetch_base(root: Path, base_ref: str) -> None:
    """Fetch *base_ref* when it names a branch of a configured remote.

    A local ref, a tag or a sha has nothing to fetch.

    Raises:
        CatchUpError: When the fetch fails.
    """
    if base_ref.startswith("-"):
        return
    for remote in sorted(git.remote_names(root), key=len, reverse=True):
        prefix = f"{remote}/"
        if base_ref.startswith(prefix) and len(base_ref) > len(prefix):
            try:
                git.capture_checked(["git", "fetch", "--", remote, base_ref[len(prefix) :]], root)
            except RuntimeError as exc:
                raise CatchUpError(
                    f"Could not fetch {base_ref}: {exc}",
                    ["Pass --no-fetch to plan against the local copy of the base."],
                ) from exc
            return


def _owned_paths(
    root: Path,
    config: RrtConfig | None,
    conflicts: Sequence[str],
    base_sha: str,
    exclude: Collection[str] = (),
) -> list[tuple[str, Owner]]:
    """Return every rrt-owned path of *root*, plus the owned paths among *conflicts*.

    The tree lock counts as owned when the base has it, even if ``HEAD`` does
    not: the merge brings it in and it must be regenerated. Untracked files that
    are not ignored count too, so a file a writer just created under a generated
    glob is owned, except those in *exclude*: untracked files that were there before
    the run are the user's and are never staged. Planning never sees any, because it
    needs a clean worktree.

    Raises:
        CatchUpError: When the owned paths cannot be listed.
    """
    try:
        _, entries = collect_generated_paths(root)
        untracked = git.untracked_paths(root)
    except (RuntimeError, ValueError) as exc:
        raise CatchUpError(str(exc)) from exc
    sources = dict(entries)
    owned: dict[str, Owner] = {}
    for path in [*sources, *conflicts, *(item for item in untracked if item not in exclude)]:
        owner = owner_of(path, sources, config)
        if owner is not None:
            owned.setdefault(path, owner)
    if git.blob_bytes(root, f"{base_sha}:{TREE_LOCK_DEFAULT}") is not None:
        owned.setdefault(TREE_LOCK_DEFAULT, "tree-lock")
    return sorted(owned.items())


def _is_resolvable(
    root: Path, prediction: git.MergePrediction, path: str, owner: Owner | None
) -> bool:
    """Return whether rrt resolves the predicted conflict on *path*, which *owner* owns.

    A conflict on a path nobody owns is never resolvable. A docs-map file is
    resolvable only when every conflict hunk lies inside the anchors, judged on
    the conflicted blob in the predicted tree. A gates file is resolvable only
    when both sides agree on every purpose, judged on the three stages.
    """
    if owner is None:
        return False
    if owner == "gates":
        return _gates_resolution(root, prediction.stages[path]) is not None
    if owner == "docs-map":
        return _docs_map_resolution(git.blob_bytes(root, f"{prediction.tree}:{path}")) is not None
    return True


def plan_catch_up(cwd: Path, opts: CatchUpOptions) -> CatchUpPlan:
    """Check every refusal, fetch and resolve the base, and return the plan.

    Nothing is merged and nothing in the worktree or the index changes. The only
    write is the fetch of a ``<remote>/<branch>`` base, skipped with
    ``fetch=False``. The base defaults to ``<primary_remote>/<default branch>``.

    Args:
        cwd: Directory to run in.
        opts: The parsed options.

    Returns:
        The plan. ``refused`` holds the predicted conflicts rrt does not resolve:
        those no writer owns, prose conflicts in a docs-map file and gates
        conflicts where both sides gave one path different purposes. A base that
        shares no commit with ``HEAD`` gives a blocked plan.

    Raises:
        CatchUpError: When *cwd* is not in a work tree, a merge or rebase is in
            progress, the worktree is dirty, the configuration is invalid, or the
            base cannot be fetched or resolved.
    """
    root = _require_clean_repository(cwd)
    head_sha = git.resolve_commit(root, "HEAD")
    if head_sha is None:
        raise CatchUpError("The repository has no commits yet.")
    config = _load_config(root)
    base_ref = opts.base or _default_base(root, config.primary_remote if config else "origin")
    if opts.fetch:
        _fetch_base(root, base_ref)
    base_sha = git.resolve_commit(root, base_ref)
    if base_sha is None:
        raise CatchUpError(f"Cannot resolve the base {base_ref!r} to a commit.")

    unrelated = git.merge_base(root, head_sha, base_sha) is None
    prediction = None if unrelated else git.predict_merge(root, head_sha, base_sha)
    conflicts = prediction.conflicts if prediction else []
    owned = _owned_paths(root, config, conflicts, base_sha)
    owners = dict(owned)
    notes = [_UNRELATED.format(base=base_ref)] if unrelated else []
    if prediction is None and not unrelated:
        notes.append(_PREDICTION_UNAVAILABLE)
    behind = git.ahead_behind(root, base_sha)[1]
    return CatchUpPlan(
        root=root,
        base_ref=base_ref,
        base_sha=base_sha,
        head_sha=head_sha,
        behind=behind,
        predicted_conflicts=None if prediction is None else conflicts,
        refused=[
            path
            for path in conflicts
            if prediction is not None
            and not _is_resolvable(root, prediction, path, owners.get(path))
        ],
        owned=owned,
        regenerators=[]
        if behind == 0
        else regenerators_for(owned, config, conflicted=set(conflicts)),
        notes=notes,
        config=config,
        blocked=unrelated,
    )


# ---------------------------------------------------------------------------
# Applying
# ---------------------------------------------------------------------------

Runner = Callable[[Sequence[str], Path], int]
"""Runs *argv* in a directory and returns its exit code."""


def _run_logged(argv: Sequence[str], root: Path) -> int:
    """Run *argv* in *root* without a shell and return its exit code.

    The output goes to stderr, so a ``--json`` object or an MCP stdio stream on
    stdout stays clean. A program that cannot start gives 127.
    """
    try:
        result = subprocess.run(list(argv), cwd=root, capture_output=True, text=True, check=False)
    except OSError as exc:
        sys.stderr.write(f"{exc}\n")
        return 127
    for text in (result.stdout, result.stderr):
        if text:
            sys.stderr.write(text)
    return result.returncode


def _run_rrt(argv: Sequence[str], root: Path) -> int:
    """Run ``rrt <argv>`` in *root* through the interpreter that runs this process."""
    return _run_logged([sys.executable, "-m", "repo_release_tools", *argv], root)


def _run_command(argv: Sequence[str], root: Path) -> int:
    """Run a configured generator command in *root*, exactly as configured."""
    return _run_logged(argv, root)


@dataclass
class CatchUpOutcome:
    """What ``apply_catch_up`` did, or what a preview would do.

    Attributes:
        base: The base as given or derived; ``None`` when the run failed before there was one.
        dry_run: Whether this describes a preview.
        merged: Whether a merge commit was created.
        conflicts_resolved: Conflicted paths rrt resolved.
        refused: Conflicted paths rrt does not resolve; the merge was aborted.
        regenerated: Paths a writer with a command rebuilt.
        warnings: Things the caller should know about, such as a kept base version.
        commit: Sha of the merge commit, or ``None``.
        error: Why the run stopped, or ``None``.
    """

    base: str | None
    dry_run: bool
    merged: bool = False
    conflicts_resolved: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)
    regenerated: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    commit: str | None = None
    error: str | None = None


class _Stop(Exception):
    """The merge cannot be finished; the caller aborts it and reports *refused* and the message."""

    def __init__(self, message: str, refused: Sequence[str] = ()) -> None:
        """Store the *message* and the *refused* paths."""
        super().__init__(message)
        self.refused = list(refused)


def _git_env() -> dict[str, str]:
    """Return the environment of every git call: no editor can open, ever."""
    return {**os.environ, "GIT_EDITOR": "true", "GIT_MERGE_AUTOEDIT": "no"}


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    """Run ``git <args>`` in *root*. Every git call of the applying half goes through here."""
    return subprocess.run(
        ["git", *args], cwd=root, env=_git_env(), capture_output=True, check=False
    )


def _tail(result: subprocess.CompletedProcess[bytes]) -> str:
    """Return the last non-empty line git printed, for an error message."""
    text = os.fsdecode(result.stderr or result.stdout)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else f"git exited with {result.returncode}"


_REF_KINDS: tuple[tuple[str, str], ...] = (
    ("refs/remotes/", "remote-tracking branch"),
    ("refs/heads/", "branch"),
    ("refs/tags/", "tag"),
)
"""Ref namespaces and the word git's default merge message uses for each."""


_COMMIT_OUTPUT_LINES = 40
"""How many of the last lines of a failed commit's output the error keeps."""


def _commit_failure(result: subprocess.CompletedProcess[bytes]) -> str:
    """Return the error for a failed ``git commit``, with everything it and its hooks printed.

    The headline keeps git's last line. When there is more than that line, each
    line of stdout and stderr follows, escaped for display, because a commit hook
    explains itself there and the last line is often only "files were modified".
    Only the last ``_COMMIT_OUTPUT_LINES`` lines are kept, so a noisy hook cannot
    flood the JSON ``error`` field or an MCP result.
    """
    text = os.fsdecode(result.stdout) + "\n" + os.fsdecode(result.stderr)
    lines = [_shown(line.rstrip()) for line in text.splitlines() if line.strip()]
    headline = f"git commit failed: {_tail(result)}"
    if len(lines) < 2:
        return headline
    shown = lines[-_COMMIT_OUTPUT_LINES:]
    omitted = len(lines) - len(shown)
    body = [f"  ({omitted} earlier lines omitted)"] if omitted else []
    body.extend(f"  {line}" for line in shown)
    return "\n".join([headline, "Output of the commit and its hooks:", *body])


def _merge_message(plan: CatchUpPlan) -> str | None:
    """Return git's usual merge subject for the base, or ``None`` to use git's own.

    The merge names an exact sha so a ref that moves cannot change what is merged,
    and git would then call it ``Merge commit '<sha>'``. For a branch, a
    remote-tracking branch or a tag this asks ``git fmt-merge-msg`` for the subject
    that merging the ref by name would give, for example
    ``Merge remote-tracking branch 'origin/main' into feat/x``.
    """
    full = os.fsdecode(_git(plan.root, "rev-parse", "--symbolic-full-name", plan.base_ref).stdout)
    kind = next((word for prefix, word in _REF_KINDS if full.startswith(prefix)), None)
    if kind is None:
        return None
    line = f"{plan.base_sha}\t\t{kind} '{plan.base_ref}' of .\n"
    result = subprocess.run(
        ["git", "fmt-merge-msg"],
        cwd=plan.root,
        env=_git_env(),
        input=line.encode(),
        capture_output=True,
        check=False,
    )
    return os.fsdecode(result.stdout).strip() or None


def _literal(paths: Sequence[str]) -> list[str]:
    """Return *paths* as literal pathspecs, so a glob character or a leading ``:`` is plain."""
    return [f":(literal){path}" for path in paths]


def _take_theirs(root: Path, path: str) -> bool:
    """Resolve *path* to the merged-in side, deleting it when that side deleted it."""
    if _git(root, "checkout", "--theirs", "--", *_literal([path])).returncode == 0:
        return True
    return _git(root, "rm", "-q", "--", *_literal([path])).returncode == 0


def _resolve_conflict(
    root: Path, path: str, owner: Owner, stages: Mapping[str, Mapping[int, str]]
) -> bool:
    """Pre-resolve the conflicted *path* of *owner* in the worktree; return whether rrt could.

    A gates file gets the union of both sides and a docs-map file its in-anchor
    hunks resolved to "ours". Every other owned file takes the merged-in side;
    a writer rebuilds it afterwards, where there is one.
    """
    if owner == "gates":
        merged = _gates_resolution(root, stages.get(path, {}))
        if merged is not None:
            (root / path).write_text(merged, encoding="utf-8")
        return merged is not None
    if owner == "docs-map":
        resolved = _docs_map_resolution((root / path).read_bytes())
        if resolved is not None:
            (root / path).write_text(resolved, encoding="utf-8")
        return resolved is not None
    return _take_theirs(root, path)


def _stage(root: Path, paths: Sequence[str]) -> None:
    """Stage the *paths* git can add: tracked ones, and untracked ones that are not ignored.

    Raises:
        _Stop: When ``git add`` fails.
    """
    listing = _git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--")
    known = {os.fsdecode(item) for item in listing.stdout.split(b"\0") if item}
    addable = [path for path in paths if path in known]
    if addable:
        added = _git(root, "add", "--", *_literal(addable))
        if added.returncode != 0:
            raise _Stop(f"git add failed: {_tail(added)}")


def _warning_for(path: str, owner: Owner) -> str | None:
    """Return the warning for *path* resolved to the base version with no writer, if any."""
    if owner == "git-generated":
        return f"{path}: no generator configured; kept the default branch version"
    if owner == "rrt-state":
        return (
            f"{path}: rrt state file; kept the default branch version, re-run its command if needed"
        )
    return None


def _run_regenerators(
    root: Path,
    regenerators: Sequence[Regenerator],
    owners: Mapping[str, Owner],
    outcome: CatchUpOutcome,
    runners: tuple[Runner, Runner],
    owned_now: Callable[[], Sequence[str]],
) -> None:
    """Run each writer in order and stage everything rrt owns afterwards.

    A writer can create a file nobody owned before it ran, such as the purpose
    doc of a directory the merge brought in. After each writer that ran a command,
    its own paths and every path ``owned_now`` reports are staged, so no
    regenerated file is left out of the merge commit. A step without a command
    writes nothing, so only its own paths are staged.

    Raises:
        _Stop: When a writer exits non-zero or staging fails.
    """
    rrt_runner, command_runner = runners
    for item in regenerators:
        if item.argv is None:
            outcome.warnings.extend(
                warning
                for path in item.paths
                if (warning := _warning_for(path, owners[path])) is not None
            )
            _stage(root, item.paths)
            continue
        runner = command_runner if item.owner == "git-generated" else rrt_runner
        code = runner(item.argv, root)
        if code != 0:
            raise _Stop(f"{_describe(item)} failed (exit {code})")
        _stage(root, [*item.paths, *owned_now()])


def _left_out(root: Path, before: Collection[str] = ()) -> list[str]:
    """Return every path that is modified but unstaged, or untracked and not ignored.

    The worktree was clean when the run began, and ``_require_clean_repository``
    counts untracked files as dirty whatever ``status.showUntrackedFiles`` says, so
    nothing like this existed before the merge; *before* names the untracked files
    that did, as defence in depth. After the writers have run and everything rrt
    owns is staged, whatever is left is a change that the merge commit would not
    contain. Submodules are ignored: a merge that moves a submodule pointer leaves
    the checked-out submodule behind on purpose, and the commit records the pointer.
    """
    unstaged = _git(root, "diff", "--name-only", "--ignore-submodules=all", "-z", "--")
    untracked = _git(root, "ls-files", "--others", "--exclude-standard", "-z", "--")
    found = {
        os.fsdecode(item)
        for result in (unstaged, untracked)
        for item in result.stdout.split(b"\0")
        if item
    }
    return sorted(found.difference(before))


def _verify_resolved(root: Path, conflicts: Sequence[str]) -> None:
    """Check that nothing is left unmerged and no resolved file holds conflict markers.

    Raises:
        _Stop: Naming the offending paths.
    """
    left = git.unmerged_paths(root)
    if left:
        raise _Stop("Some conflicts are still unresolved.", left)
    for path in conflicts:
        text = _decode(git.blob_bytes(root, f":0:{path}"))
        if text is not None and has_conflict_markers(text):
            raise _Stop(f"{path} still holds conflict markers.", [path])


def _clean_new_files(
    root: Path, owned: Collection[str], untracked_before: Collection[str]
) -> tuple[list[str], list[str]]:
    """Remove the new untracked files rrt owns; return those left in place and the problems.

    The two steps that can fail are named in the problems: listing the untracked
    files, and ``git clean``. A failed listing leaves nothing to name, so no file
    is reported as left in place; a failed ``git clean`` still reports them.
    """
    try:
        created = [path for path in git.untracked_paths(root) if path not in untracked_before]
    except RuntimeError as exc:
        return [], [f"could not list the new untracked files, so none were removed: {exc}"]
    removable = [path for path in created if path in owned]
    problems: list[str] = []
    if removable:
        try:
            cleaned = _git(root, "clean", "-fdq", "--", *_literal(removable)).returncode == 0
        except OSError as exc:
            problems.append(f"git clean could not run, so the new files rrt owns stay: {exc}")
        else:
            if not cleaned:
                problems.append("git clean did not remove the new files rrt owns; check git status")
    _remove_empty_parents(root, removable)
    return [path for path in created if path not in owned], problems


def _abort_merge(
    plan: CatchUpPlan, untracked_before: set[str]
) -> tuple[bool, list[str], list[str]]:
    """Abort the merge rrt started and restore the worktree.

    Returns whether ``git merge --abort`` and the restore worked, the new untracked
    paths that were left in place, and the problems of the cleanup of new files.

    ``git merge --abort`` keeps unstaged edits that a writer made to a file the
    merge did not touch, and it keeps files a writer created. The worktree was
    clean when the run began, so tracked files are restored from ``HEAD``. Of the
    untracked files that were not there before, only those rrt owns are removed:
    a file another process created during the run is not rrt's to delete, so it
    stays and the caller names it. Ownership is read from the merged worktree
    before the abort, because a directory the merge brought in is gone afterwards.
    When it cannot be read, for any reason, nothing is removed and the abort still runs.
    A cleanup that cannot list the untracked files or run ``git clean`` never
    raises, so the caller still reports the original error.
    """
    root = plan.root
    try:
        owned = _owned_in_merge(plan, untracked_before)
    except Exception:  # noqa: BLE001 - the abort below must run whatever happens here
        owned = set()
    aborted = _git(root, "merge", "--abort").returncode == 0
    restored = _git(root, "restore", "--worktree", "--source=HEAD", "--", ".").returncode == 0
    kept, problems = _clean_new_files(root, owned, untracked_before)
    return aborted and restored, kept, problems


def _owned_in_merge(plan: CatchUpPlan, untracked_before: Collection[str]) -> set[str]:
    """Return the paths rrt owns in the merged worktree, or none when they cannot be read.

    The merged configuration is used when it loads, so a directory the merge made
    a docs-map target counts; otherwise the configuration the plan was made with.
    """
    try:
        config = _load_config(plan.root)
    except CatchUpError:
        config = plan.config
    try:
        owned = _owned_paths(plan.root, config, [], plan.base_sha, untracked_before)
    except CatchUpError:
        return set()
    return {path for path, _ in owned}


def _remove_empty_parents(root: Path, paths: Sequence[str]) -> None:
    """Remove the directories that removing *paths* left empty, up to but excluding *root*."""
    for path in paths:
        for parent in Path(path).parents:
            if parent == Path("."):
                break
            try:
                (root / parent).rmdir()
            except OSError:
                break


def _merged_config(root: Path) -> RrtConfig | None:
    """Return the configuration the merged worktree carries.

    Raises:
        _Stop: When the merged configuration is invalid.
    """
    try:
        return _load_config(root)
    except CatchUpError as exc:
        raise _Stop(str(exc)) from exc


def _merged_ownership(
    plan: CatchUpPlan,
    config: RrtConfig | None,
    conflicts: Sequence[str],
    before: Collection[str],
) -> list[tuple[str, Owner]]:
    """Return the rrt-owned paths of the worktree as it is now.

    The merge can bring in a lock or a source directory the plan did not know, and
    a writer can create files, so ownership is read again from the worktree.

    Raises:
        _Stop: When the owned paths cannot be read.
    """
    try:
        return _owned_paths(plan.root, config, conflicts, plan.base_sha, before)
    except CatchUpError as exc:
        raise _Stop(str(exc)) from exc


def _conclude(
    plan: CatchUpPlan,
    outcome: CatchUpOutcome,
    runners: tuple[Runner, Runner],
    untracked_before: Collection[str],
) -> None:
    """Resolve, regenerate, verify and commit the merge that is waiting in the worktree.

    The merged configuration is loaded once. Ownership is read again after the
    conflicts are resolved and after every writer that ran a command, and everything
    rrt owns then is staged. Before the commit, any unstaged change or untracked file
    left in the worktree aborts the run instead of leaving a partial merge commit.

    Raises:
        _Stop: When the merge cannot be finished.
    """
    root = plan.root
    conflicts = git.unmerged_paths(root)
    owners = dict(plan.owned)
    for path in conflicts:
        owner = owner_of(path, {}, plan.config)
        if owner is not None:
            owners.setdefault(path, owner)
    if (root / TREE_LOCK_DEFAULT).exists():
        owners.setdefault(TREE_LOCK_DEFAULT, "tree-lock")

    stages = git.unmerged_stages(root)
    refused = [
        path
        for path in conflicts
        if path not in owners or not _resolve_conflict(root, path, owners[path], stages)
    ]
    if refused:
        raise _Stop("Conflicts rrt cannot resolve; nothing was merged.", refused)

    config = _merged_config(root)
    owners.update(_merged_ownership(plan, config, conflicts, untracked_before))
    regenerators = regenerators_for(sorted(owners.items()), config, conflicted=set(conflicts))

    def owned_now() -> list[str]:
        return [path for path, _ in _merged_ownership(plan, config, conflicts, untracked_before)]

    _run_regenerators(root, regenerators, owners, outcome, runners, owned_now)
    outcome.conflicts_resolved = list(conflicts)
    outcome.regenerated = _regenerated_in(regenerators)
    _verify_resolved(root, conflicts)

    left = _left_out(root, untracked_before)
    if left:
        shown = ", ".join(_shown(path) for path in left)
        raise _Stop(f"Regenerated files would be missing from the merge commit: {shown}")

    committed = _git(root, "commit", "--no-edit", "--cleanup=strip")
    if committed.returncode != 0:
        raise _Stop(_commit_failure(committed))
    outcome.commit = git.resolve_commit(root, "HEAD")
    outcome.merged = True


def apply_catch_up(
    plan: CatchUpPlan,
    *,
    runner: Runner = _run_rrt,
    generator_runner: Runner = _run_command,
) -> CatchUpOutcome:
    """Merge the base into the current branch, regenerate rrt-owned files and commit.

    The steps run in this order, and every one that can fail happens before the
    commit. ``git merge --no-commit --no-ff`` starts the merge. An already
    up-to-date branch ends the run with ``merged=False``. Conflicts that no
    writer owns, or that rrt cannot resolve safely, abort the merge and are
    listed in ``refused``. The rest are resolved, the writers run in plan order
    with their files staged, and ``git commit --no-edit --cleanup=strip`` makes the
    merge commit, so git's ``# Conflicts:`` comment block never reaches the message.
    Its subject is the one git writes for merging the base by name, such as
    ``Merge remote-tracking branch 'origin/main'``. A failure at any point aborts the merge and
    restores the worktree and index. A merge or rebase that rrt did not start is
    never touched. Nothing is pushed and nothing is rebased.

    Args:
        plan: The plan from :func:`plan_catch_up`.
        runner: Runs an rrt writer; it receives the arguments that follow ``rrt``.
        generator_runner: Runs a configured generator command, as configured.

    Returns:
        The outcome. ``error`` is set when the run stopped.
    """
    outcome = CatchUpOutcome(base=plan.base_ref, dry_run=False, warnings=list(plan.notes))
    if plan.blocked:
        outcome.error = _blocked_error(plan)
        return outcome
    try:
        untracked_before = set(_require_clean_and_untracked(plan.root))
    except CatchUpError as exc:
        outcome.error = " ".join([str(exc), *exc.details])
        return outcome
    message = _merge_message(plan)
    named = ["-m", message] if message else []
    started = _git(plan.root, "merge", "--no-commit", "--no-ff", *named, plan.base_sha)
    if git.in_progress_operation(plan.root) != "merge":
        if started.returncode != 0:
            outcome.error = f"git merge failed: {_tail(started)}"
        return outcome
    try:
        _conclude(plan, outcome, (runner, generator_runner), untracked_before)
    except (_Stop, RuntimeError, OSError) as exc:
        _fail(plan, outcome, exc, untracked_before)
    except BaseException:
        _abort_merge(plan, untracked_before)
        raise
    return outcome


def _blocked_error(plan: CatchUpPlan) -> str:
    """Return the reason a blocked *plan* cannot be merged, from its notes."""
    return "The merge cannot run: " + "; ".join(plan.notes)


def _require_clean_and_untracked(root: Path) -> list[str]:
    """Re-check that the worktree is clean and return its untracked paths.

    Raises:
        CatchUpError: When a merge or rebase is in progress or the worktree is dirty.
    """
    _require_clean_repository(root)
    return git.untracked_paths(root)


def _fail(
    plan: CatchUpPlan,
    outcome: CatchUpOutcome,
    exc: _Stop | RuntimeError | OSError,
    untracked_before: set[str],
) -> None:
    """Abort the merge and turn *exc* into the error and refused paths of *outcome*.

    The warnings a run added, such as "kept the default branch version", describe
    work that is now undone, so only the plan notes stay. A new untracked file that
    rrt does not own is left in place and named in a warning.
    """
    outcome.conflicts_resolved = []
    outcome.regenerated = []
    outcome.warnings = list(plan.notes)
    outcome.refused = exc.refused if isinstance(exc, _Stop) else []
    outcome.error = str(exc)
    restored, kept, problems = _abort_merge(plan, untracked_before)
    outcome.warnings.extend(problems)
    if not restored:
        outcome.warnings.append("git merge --abort did not finish; check git status")
    if kept:
        shown = ", ".join(_shown(path) for path in kept)
        outcome.warnings.append(
            f"left in place, because rrt does not own them and they appeared during the run: {shown}"
        )


def _regenerated_in(regenerators: Sequence[Regenerator]) -> list[str]:
    """Return the paths a writer with a command rebuilds, without repeats."""
    seen: dict[str, None] = {}
    for item in regenerators:
        if item.argv is not None:
            seen.update(dict.fromkeys(item.paths))
    return list(seen)


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


def _shown(text: str) -> str:
    """Return *text* safe to print: undecodable bytes and control characters are spelled out."""
    raw = text.encode("utf-8", "backslashreplace").decode("utf-8")
    return "".join(
        char if char.isprintable() else char.encode("unicode_escape").decode("ascii")
        for char in raw
    )


def _describe(item: Regenerator) -> str:
    """Return the line a preview shows for *item*."""
    paths = ", ".join(_shown(path) for path in item.paths)
    if item.argv is None:
        if item.owner == "gates":
            return f"merge the exceptions of both sides: {paths}"
        return f"take the base branch version: {paths}"
    prefix = () if item.owner == "git-generated" else ("rrt",)
    return shlex.join((*prefix, *(_shown(arg) for arg in item.argv)))


def _owned_conflicts(plan: CatchUpPlan) -> list[str]:
    """Return the predicted conflicts that an rrt writer resolves."""
    return [path for path in plan.predicted_conflicts or [] if path not in plan.refused]


def preview_outcome(plan: CatchUpPlan) -> CatchUpOutcome:
    """Return what applying *plan* would do, as an outcome with ``dry_run=True``.

    ``merged`` is false because a preview merges nothing, and the plan notes
    are the warnings. A blocked plan also sets ``error`` to the blocking reason,
    exactly as applying it would.
    """
    return CatchUpOutcome(
        base=plan.base_ref,
        dry_run=True,
        conflicts_resolved=_owned_conflicts(plan),
        refused=list(plan.refused),
        regenerated=_regenerated_in(plan.regenerators),
        warnings=list(plan.notes),
        error=_blocked_error(plan) if plan.blocked else None,
    )


def outcome_payload(outcome: CatchUpOutcome) -> dict[str, object]:
    """Return the ``--json`` object of *outcome*."""
    return {
        "base": outcome.base,
        "dry_run": outcome.dry_run,
        "merged": outcome.merged,
        "conflicts_resolved": outcome.conflicts_resolved,
        "refused": outcome.refused,
        "regenerated": outcome.regenerated,
        "warnings": outcome.warnings,
        "commit": outcome.commit,
        "error": outcome.error,
    }


def _error_payload(base: str | None, message: str, *, dry_run: bool) -> dict[str, object]:
    """Return the ``--json`` object of a run that stopped before it had a plan.

    *dry_run* is false when ``--apply`` was given, so the object never claims a
    preview for a run that was meant to merge.
    """
    return outcome_payload(CatchUpOutcome(base=base, dry_run=dry_run, error=message))


def _behind_text(plan: CatchUpPlan) -> str:
    """Return the ``Behind`` header value of *plan*."""
    return f"{plan.behind} commit{'' if plan.behind == 1 else 's'}"


def render_preview(p: DryRunPrinter, plan: CatchUpPlan) -> None:
    """Print a preview in the house dry-run layout.

    It shows the base, the behind count, the predicted conflicts split into the
    ones rrt regenerates and the ones it refuses, and the writer commands. A
    refused preview ends with the same dry-run completion line as a clean one.
    """
    p.blank_line()
    p.header(
        f"Catch up with {_shown(plan.base_ref)}",
        Base=f"{_shown(plan.base_ref)} ({plan.base_sha[:12]})",
        Behind=_behind_text(plan),
    )
    owned_conflicts = _owned_conflicts(plan)
    if owned_conflicts:
        p.section("Conflicts regenerated by rrt")
        for path in owned_conflicts:
            p.file_entry("conflict", _shown(path))
    if plan.refused:
        p.section("Conflicts refused")
        for path in plan.refused:
            p.file_entry("conflict", _shown(path))
        p.warn("rrt cannot resolve these conflicts; resolve them yourself.")
    if plan.regenerators:
        p.section("Regenerators")
        for item in plan.regenerators:
            if item.argv is None:
                p.would(_describe(item))
            else:
                p.would_run(_describe(item))
    for note in plan.notes:
        p.warn(_shown(note))
    if plan.refused or plan.blocked:
        p.line("The merge would be refused.", ok=False)
        p.completion()
    elif plan.behind == 0:
        p.footer("Already up to date; nothing to merge.")
    else:
        p.footer("Preview only; pass --apply to merge.")


def render_outcome(p: DryRunPrinter, plan: CatchUpPlan, outcome: CatchUpOutcome) -> None:
    """Print the result of ``--apply``: what was resolved, rebuilt, kept and committed."""
    p.blank_line()
    p.header(
        f"Catch up with {_shown(plan.base_ref)}",
        Base=f"{_shown(plan.base_ref)} ({plan.base_sha[:12]})",
        Behind=_behind_text(plan),
    )
    if outcome.refused:
        p.section("Conflicts refused")
        for path in outcome.refused:
            p.file_entry("conflict", _shown(path))
    if outcome.conflicts_resolved:
        p.section("Conflicts resolved by rrt")
        for path in outcome.conflicts_resolved:
            p.file_entry("conflict", _shown(path))
    if outcome.regenerated:
        p.section("Regenerated")
        for path in outcome.regenerated:
            p.file_entry("update", _shown(path))
    for warning in outcome.warnings:
        p.warn(_shown(warning))
    if outcome.error is not None:
        first, *rest = outcome.error.splitlines() or [""]
        p.line(_shown(first), ok=False, stream=sys.stderr)
        for extra in rest:
            p.action(_shown(extra), stream=sys.stderr)
        p.line("The merge was aborted; the worktree is as it was.", ok=False, stream=sys.stderr)
    elif outcome.merged:
        p.footer(
            f"Merged {_shown(plan.base_ref)} as {(outcome.commit or '')[:12]}; nothing pushed."
        )
    else:
        p.footer("Already up to date; nothing to merge.")


def _report_error(p: DryRunPrinter, exc: CatchUpError) -> None:
    """Print a refusal and its detail lines on stderr."""
    p.line(str(exc), ok=False, stream=sys.stderr)
    for detail in exc.details:
        p.action(_shown(detail), stream=sys.stderr)


def _write_json(out: IO[str], payload: Mapping[str, object]) -> None:
    """Write *payload* as one ASCII JSON line, which cannot fail on an undecodable name."""
    out.write(json.dumps(payload) + "\n")


def cmd_catch_up(args: argparse.Namespace) -> int:
    """Preview or perform merging the default branch into the current branch.

    Without ``--apply`` this previews and exits 1 when a refusal is predicted or
    a precondition fails. With ``--apply`` it merges, regenerates and commits,
    and exits 1 when it refused or stopped. Either way, with ``--json`` stdout
    carries one object and human lines go to stderr.
    """
    opts = CatchUpOptions(base=args.base, apply=bool(args.apply), fetch=not args.no_fetch)
    as_json = bool(getattr(args, "json", False))
    p = DryRunPrinter(not opts.apply, verbose=getattr(args, "verbose", 0) or 0)
    with json_stdout_guard(as_json) as json_out:
        try:
            plan = plan_catch_up(Path.cwd(), opts)
        except (CatchUpError, RuntimeError) as exc:
            error = exc if isinstance(exc, CatchUpError) else CatchUpError(str(exc))
            _report_error(p, error)
            if as_json:
                _write_json(json_out, _error_payload(opts.base, str(error), dry_run=not opts.apply))
            return 1
        if not opts.apply:
            render_preview(p, plan)
            if as_json:
                _write_json(json_out, outcome_payload(preview_outcome(plan)))
            return 1 if plan.refused or plan.blocked else 0
        outcome = apply_catch_up(plan)
        render_outcome(p, plan, outcome)
        if as_json:
            _write_json(json_out, outcome_payload(outcome))
    return 1 if outcome.error is not None else 0


def register_catch_up(git_sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``rrt git catch-up``."""
    parser = git_sub.add_parser(
        "catch-up",
        help="Merge the default branch into this branch and regenerate rrt files (preview by default).",
        description=(
            "Merge the default branch into the current branch. Without --apply this only "
            "previews. rrt-owned files that conflict are regenerated inside the merge commit; "
            "a conflict in any other file is refused and the merge is aborted. A merge or "
            "rebase already in progress and a dirty worktree are refused before anything "
            "changes. Never pushes and never rebases."
        ),
        epilog=GIT_CATCH_UP_EXAMPLES,
    )
    parser.add_argument(
        "--base",
        metavar="REF",
        default=None,
        help="Ref to merge in (default: <primary_remote>/<default branch>).",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="Perform the merge and commit it instead of previewing.",
    )
    add_dry_run_flag(
        mode,
        help_text="Preview the merge without changing anything (the default); not with --apply.",
    )
    parser.add_argument(
        "--no-fetch",
        action="store_true",
        default=False,
        help="Do not fetch the base first; plan against the local copy.",
    )
    add_json_flag(parser)
    parser.set_defaults(handler=cmd_catch_up)

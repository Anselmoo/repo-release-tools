"""`rrt git catch-up`: plan, preview and refuse a merge of the default branch.

Catching up merges the default branch into the current branch and regenerates
every rrt-owned file inside the merge commit, so a lock file that two branches
both rewrote never needs a hand edit. This module holds the planning half. It
checks every refusal before anything changes, predicts the conflicts of the
merge without performing it, and decides which writer owns each conflicted path.

The planning half never prints and never writes. The CLI handler renders its
plan, and the preview changes nothing apart from the fetch of the base. A merge
or rebase that is already in progress is a refusal: it is never touched, never
aborted and never continued.

rrt:docs-exempt — published through the `rrt git` topic doc in workflow/git.py.
"""

from __future__ import annotations

import argparse
import json
import posixpath
import shlex
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Literal

from repo_release_tools.commands._check_fix import add_json_flag, json_stdout_guard
from repo_release_tools.commands.git_inspect import collect_generated_paths
from repo_release_tools.config import RrtConfig, is_missing_tool_rrt_error, load_config
from repo_release_tools.state import (
    ARTIFACTS_LOCK_DEFAULT,
    DRIFT_LOCK_DEFAULT,
    GATES_DEFAULT,
    HEALTH_LOCK_DEFAULT,
    TREE_LOCK_DEFAULT,
)
from repo_release_tools.ui import DryRunPrinter
from repo_release_tools.workflow import git

GIT_CATCH_UP_EXAMPLES = """\
  $ rrt git catch-up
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
_PREDICTION_UNAVAILABLE = "conflict prediction unavailable (git < 2.38)"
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
        regenerators: The writers to run, in order.
        notes: Warnings about the plan itself.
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


def owner_of(path: str, sources: Mapping[str, str], config: RrtConfig | None) -> Owner | None:
    """Return the rrt writer that owns *path*, or ``None`` for a path rrt never touches.

    Anything under ``.rrt/`` is rrt state: the tree, artifacts, drift and health
    locks and the gates file have their own owner and every other file is
    ``rrt-state``. Outside ``.rrt/``, a docs-map target is ``docs-map``, and a
    path that ``[tool.rrt.git].generated`` names is ``git-generated``. The
    patterns also claim a path that *sources* lacks, such as a file only the
    other side added.

    Args:
        path: Repo-relative POSIX path.
        sources: ``{path: source}`` from :func:`collect_generated_paths`.
        config: The loaded rrt configuration, or ``None`` without one.
    """
    if path.startswith(_STATE_PREFIX):
        return _LOCK_OWNERS.get(path, "rrt-state")
    source = sources.get(path)
    if source == "docs-map":
        return "docs-map"
    if source == "git.generated":
        return "git-generated"
    if config is not None and any(git.glob_match(path, item) for item in config.git.generated):
        return "git-generated"
    return None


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
    in progress and that the worktree is clean. None of them changes anything.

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
    if not git.working_tree_clean(root):
        lines = git.status_porcelain(root)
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
    root: Path, config: RrtConfig | None, conflicts: Sequence[str]
) -> list[tuple[str, Owner]]:
    """Return every rrt-owned path of *root*, plus the owned paths among *conflicts*.

    Raises:
        CatchUpError: When the owned paths cannot be listed.
    """
    try:
        _, entries = collect_generated_paths(root)
    except (RuntimeError, ValueError) as exc:
        raise CatchUpError(str(exc)) from exc
    sources = dict(entries)
    owned: dict[str, Owner] = {}
    for path in [*sources, *conflicts]:
        owner = owner_of(path, sources, config)
        if owner is not None:
            owned.setdefault(path, owner)
    return sorted(owned.items())


def plan_catch_up(cwd: Path, opts: CatchUpOptions) -> CatchUpPlan:
    """Check every refusal, fetch and resolve the base, and return the plan.

    Nothing is merged and nothing in the worktree or the index changes. The only
    write is the fetch of a ``<remote>/<branch>`` base, skipped with
    ``fetch=False``. The base defaults to ``<primary_remote>/<default branch>``.

    Args:
        cwd: Directory to run in.
        opts: The parsed options.

    Returns:
        The plan. ``refused`` holds the predicted conflicts no rrt writer owns.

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

    predicted = git.predict_merge_conflicts(root, head_sha, base_sha)
    conflicts = predicted or []
    owned = _owned_paths(root, config, conflicts)
    owners = dict(owned)
    return CatchUpPlan(
        root=root,
        base_ref=base_ref,
        base_sha=base_sha,
        head_sha=head_sha,
        behind=git.ahead_behind(root, base_sha)[1],
        predicted_conflicts=predicted,
        refused=[path for path in conflicts if path not in owners],
        owned=owned,
        regenerators=regenerators_for(owned, config, conflicted=set(conflicts)),
        notes=[_PREDICTION_UNAVAILABLE] if predicted is None else [],
    )


def _shown(text: str) -> str:
    """Return *text* with undecodable name bytes spelled out, so printing cannot raise."""
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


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


def _regenerated_paths(plan: CatchUpPlan) -> list[str]:
    """Return the paths a writer with a command rebuilds, without repeats."""
    seen: dict[str, None] = {}
    for item in plan.regenerators:
        if item.argv is not None:
            seen.update(dict.fromkeys(item.paths))
    return list(seen)


def _preview_payload(plan: CatchUpPlan) -> dict[str, object]:
    """Return the ``--json`` object of a preview.

    ``conflicts_resolved`` and ``regenerated`` list what would happen, and
    ``merged`` is false because a preview merges nothing.
    """
    return {
        "base": plan.base_ref,
        "dry_run": True,
        "merged": False,
        "conflicts_resolved": _owned_conflicts(plan),
        "refused": plan.refused,
        "regenerated": _regenerated_paths(plan),
        "warnings": plan.notes,
        "commit": None,
        "error": None,
    }


def _error_payload(base: str | None, message: str) -> dict[str, object]:
    """Return the ``--json`` object of a run that stopped before it had a plan."""
    return {
        "base": base,
        "dry_run": True,
        "merged": False,
        "conflicts_resolved": [],
        "refused": [],
        "regenerated": [],
        "warnings": [],
        "commit": None,
        "error": message,
    }


def render_preview(p: DryRunPrinter, plan: CatchUpPlan) -> None:
    """Print a preview in the house dry-run layout.

    It shows the base, the behind count, the predicted conflicts split into the
    ones rrt regenerates and the ones it refuses, and the writer commands.
    """
    p.blank_line()
    p.header(
        f"Catch up with {_shown(plan.base_ref)}",
        Base=f"{_shown(plan.base_ref)} ({plan.base_sha[:12]})",
        Behind=f"{plan.behind} commit{'' if plan.behind == 1 else 's'}",
    )
    if plan.behind == 0:
        p.ok("Already up to date; there is nothing to merge.")
    owned_conflicts = _owned_conflicts(plan)
    if owned_conflicts:
        p.section("Conflicts regenerated by rrt")
        for path in owned_conflicts:
            p.file_entry("conflict", _shown(path))
    if plan.refused:
        p.section("Conflicts refused")
        for path in plan.refused:
            p.file_entry("conflict", _shown(path))
        p.warn("rrt never resolves conflicts in files it does not own; resolve them yourself.")
    if plan.regenerators:
        p.section("Regenerators")
        for item in plan.regenerators:
            if item.argv is None:
                p.would(_describe(item))
            else:
                p.would_run(_describe(item))
    for note in plan.notes:
        p.warn(note)
    if plan.refused:
        p.line("The merge would be refused.", ok=False)
    else:
        p.footer("Preview only; pass --apply to merge.")


def _report_error(p: DryRunPrinter, exc: CatchUpError) -> None:
    """Print a refusal and its detail lines on stderr."""
    p.line(str(exc), ok=False, stream=sys.stderr)
    for detail in exc.details:
        p.action(_shown(detail), stream=sys.stderr)


def _write_json(out: IO[str], payload: Mapping[str, object]) -> None:
    """Write *payload* as one ASCII JSON line, which cannot fail on an undecodable name."""
    out.write(json.dumps(payload) + "\n")


def cmd_catch_up(args: argparse.Namespace) -> int:
    """Preview merging the default branch into the current branch.

    Exit 1 when a refusal is predicted or a precondition fails, otherwise 0.
    With ``--json`` stdout carries one object and human lines go to stderr.

    Raises:
        NotImplementedError: With ``--apply``, which has no implementation yet.
    """
    opts = CatchUpOptions(base=args.base, apply=bool(args.apply), fetch=not args.no_fetch)
    if opts.apply:
        raise NotImplementedError("rrt git catch-up --apply is not available yet; run a preview.")
    as_json = bool(getattr(args, "json", False))
    p = DryRunPrinter(True, verbose=getattr(args, "verbose", 0) or 0)
    with json_stdout_guard(as_json) as json_out:
        try:
            plan = plan_catch_up(Path.cwd(), opts)
        except (CatchUpError, RuntimeError) as exc:
            error = exc if isinstance(exc, CatchUpError) else CatchUpError(str(exc))
            _report_error(p, error)
            if as_json:
                _write_json(json_out, _error_payload(opts.base, str(error)))
            return 1
        render_preview(p, plan)
        if as_json:
            _write_json(json_out, _preview_payload(plan))
    return 1 if plan.refused else 0


def register_catch_up(git_sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register ``rrt git catch-up``."""
    parser = git_sub.add_parser(
        "catch-up",
        help="Preview merging the default branch into this branch and regenerating rrt files.",
        description=(
            "Preview merging the default branch into the current branch. rrt-owned files "
            "that conflict are regenerated inside the merge; a conflict in any other file "
            "is refused. A merge or rebase already in progress and a dirty worktree are "
            "refused before anything changes. Never pushes."
        ),
        epilog=GIT_CATCH_UP_EXAMPLES,
    )
    parser.add_argument(
        "--base",
        metavar="REF",
        default=None,
        help="Ref to merge in (default: <primary_remote>/<default branch>).",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="Perform the merge instead of previewing it.",
    )
    parser.add_argument(
        "--no-fetch",
        action="store_true",
        default=False,
        help="Do not fetch the base first; plan against the local copy.",
    )
    add_json_flag(parser)
    parser.set_defaults(handler=cmd_catch_up)

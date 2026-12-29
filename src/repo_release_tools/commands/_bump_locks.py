"""Keep the ``.rrt/`` fingerprint locks current across a version bump.

A bump rewrites files that ``docs.lock.toml``, ``drift.lock.toml`` and
``artifacts.lock.toml`` fingerprint: pins in a ``SKILL.md``, docstrings that
name the release, generated assets. Left alone, those locks are stale in the
very commit that is about to be released.

:class:`BumpLocks` measures the locks before anything is written and brings
them up to date afterwards. ``rrt bump`` (single and batch) and the MCP
``rrt_bump`` tool share it, so all three behave alike:

====================  =========================  ==============================
Before the bump       After the bump             Effect
====================  =========================  ==============================
lock file missing     any                        ignored, never created
unreadable            any                        warning, bump continues
current               current                    left byte-identical
current               stale                      regenerated and staged
current               stale, ``inputs`` changed  warning (artifacts lock only)
current               unreadable                 warning, bump continues
stale                 current                    left byte-identical
stale                 stale                      warning naming the fix command
====================  =========================  ==============================

A lock that was stale beforehand is never regenerated, because that would
silently accept drift the release did not cause. An artifact target whose
``inputs`` changed may have outdated outputs, so a new snapshot would record
them as correct. ``tree.lock.toml`` and ``health.lock.toml`` do not fingerprint
file content and are not handled here.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from repo_release_tools.commands._check_fix import repo_relative
from repo_release_tools.commands.artifacts_cmd import _artifacts_check_fix, _target_dicts
from repo_release_tools.commands.docs_cmd import _build_docs_lock_sources
from repo_release_tools.commands.drift_cmd import DriftSourceError, _collect_drift_sources
from repo_release_tools.config import DocsConfig, RrtConfig, VersionGroup
from repo_release_tools.docs.extractor import extract_docs_from_dir
from repo_release_tools.docs.formats import render_toml
from repo_release_tools.state import (
    artifact_inputs_hashes,
    artifacts_lock_is_current,
    artifacts_lock_path,
    build_artifacts_lock,
    build_lock,
    docs_lock_path,
    drift_lock_path,
    lock_is_current,
    read_lock,
    write_lock,
)
from repo_release_tools.ui import DryRunPrinter
from repo_release_tools.workflow import git

_LOCK_ERRORS = (OSError, ValueError, AttributeError, TypeError, DriftSourceError)
"""Everything a lock or a fingerprinted source raises when it cannot be used.

``ValueError`` covers invalid TOML and invalid UTF-8. ``AttributeError`` and
``TypeError`` cover valid TOML of the wrong shape, such as ``sources = 3``.
"""


@dataclass(frozen=True)
class _Reading:
    """One measurement of a lock against the working tree.

    Attributes:
        problems: Drift messages; empty when the lock is current.
        inputs: Combined ``inputs`` hash per artifact target, in config order.
            Empty for the other locks.
        error: Why the lock could not be measured, or ``None``.
    """

    problems: tuple[str, ...] = ()
    inputs: tuple[str | None, ...] = ()
    error: str | None = None


@dataclass(frozen=True)
class _TrackedLock:
    """How to measure, rewrite and repair one lock file.

    Attributes:
        path: Location of the lock.
        table: Top-level table whose keys are the fingerprinted files.
        check: Command that verifies the lock by hand.
        drift: Returns the current drift messages.
        write: Regenerates the lock from the working tree.
        fix: Maps drift messages to the command that repairs them.
        targets: Artifact targets in config order; empty for the other locks.
    """

    path: Path
    table: str
    check: str
    drift: Callable[[], list[str]]
    write: Callable[[], object]
    fix: Callable[[list[str]], str]
    targets: tuple[dict[str, Any], ...] = ()


def _docs_lock(config: RrtConfig, root: Path) -> _TrackedLock:
    """Describe the docs lock, written exactly as ``rrt docs generate --format toml`` does."""
    docs = config.docs if config.docs is not None else DocsConfig()
    path = docs_lock_path(root, docs.lock_file)

    def drift() -> list[str]:
        entries = extract_docs_from_dir(root, docs)
        return lock_is_current(path, _build_docs_lock_sources(entries))[1]

    return _TrackedLock(
        path=path,
        table="sources",
        check="rrt docs check",
        drift=drift,
        write=lambda: render_toml(extract_docs_from_dir(root, docs), docs, root=root),
        fix=lambda _problems: "rrt docs generate --format toml",
    )


def _drift_lock(root: Path) -> _TrackedLock:
    """Describe the agent-surface lock, written as ``rrt drift generate`` does."""
    path = drift_lock_path(root)
    return _TrackedLock(
        path=path,
        table="sources",
        check="rrt drift check",
        drift=lambda: lock_is_current(path, _collect_drift_sources(root))[1],
        write=lambda: write_lock(path, build_lock(_collect_drift_sources(root))),
        fix=lambda _problems: "rrt drift generate",
    )


def _artifacts_lock(config: RrtConfig, root: Path) -> _TrackedLock:
    """Describe the artifact lock, written as ``rrt artifacts --snapshot`` does."""
    path = artifacts_lock_path(root)
    targets = _target_dicts(config)
    return _TrackedLock(
        path=path,
        table="files",
        check="rrt artifacts --check",
        drift=lambda: artifacts_lock_is_current(path, targets, root)[1],
        write=lambda: write_lock(path, build_artifacts_lock(targets, root)),
        fix=lambda problems: _artifacts_check_fix(problems, targets, root, path).command,
        targets=tuple(targets),
    )


def _tracked_locks(config: RrtConfig, root: Path) -> list[_TrackedLock]:
    """Return the locks that exist, artifacts last because it may fingerprint the others.

    Without ``artifact_targets`` the artifact lock is unused, so it is left out.
    """
    locks = [_docs_lock(config, root), _drift_lock(root)]
    if config.artifact_targets:
        locks.append(_artifacts_lock(config, root))
    return [lock for lock in locks if lock.path.exists()]


def _measure(lock: _TrackedLock, root: Path) -> _Reading:
    """Compare *lock* with the working tree; a failure becomes ``error``."""
    try:
        return _Reading(
            problems=tuple(lock.drift()),
            inputs=tuple(artifact_inputs_hashes(list(lock.targets), root)),
        )
    except _LOCK_ERRORS as exc:
        return _Reading(error=str(exc))


def _changed_inputs_fix(changed: list[dict[str, Any]]) -> str:
    """Return how to rebuild the outputs of the *changed* targets, then the snapshot.

    ``--regenerate`` skips targets without a ``command``, so those need a
    manual rebuild first.
    """
    if all(target.get("command") for target in changed):
        return "run `rrt artifacts --regenerate`"
    return "rebuild the outputs, then run `rrt artifacts --snapshot`"


class BumpLocks:
    """The ``.rrt/`` locks of one repository, measured before a bump writes anything.

    Create it with :meth:`measure` after the base branch is checked out and
    before the first file is written. In a batch every group needs its own.
    Call :meth:`refresh` once all files of the group are written and before
    the release branch is created.
    """

    def __init__(self, root: Path, readings: list[tuple[_TrackedLock, _Reading]]) -> None:
        """Store the readings taken by :meth:`measure`."""
        self._root = root
        self._readings = readings

    @classmethod
    def measure(cls, config: RrtConfig, root: Path, *, enabled: bool = True) -> BumpLocks:
        """Note which locks exist and whether each one is current.

        Args:
            config: Loaded configuration; supplies the docs settings and artifact targets.
            root: Repository root.
            enabled: ``False`` (``--no-update``) measures nothing, so
                :meth:`refresh` does nothing either.

        Returns:
            The baseline for :meth:`refresh`.
        """
        locks = _tracked_locks(config, root) if enabled else []
        return cls(root, [(lock, _measure(lock, root)) for lock in locks])

    def refresh(
        self,
        group: VersionGroup,
        changed_paths: list[Path],
        *,
        changelog: bool,
        dry_run: bool,
        verbose: int = 0,
    ) -> list[Path]:
        """Regenerate every lock the bump made stale and report the others.

        Never raises for an unreadable lock or source; it warns instead. The
        module docstring lists the outcome of each case. Prints nothing when
        the repository has no lock.

        A dry run writes nothing. The new content does not exist yet, so it
        previews the current locks that list a file the bump would rewrite.

        Args:
            group: Version group being bumped.
            changed_paths: Version-target and pin files of the bump.
            changelog: Whether the bump updates the changelog.
            dry_run: Preview instead of writing.
            verbose: Verbosity passed to the printer.

        Returns:
            Refreshed locks to stage. In a dry run, those that would be. Locks
            outside the repository or ignored by git are refreshed but omitted.
        """
        if not self._readings:
            return []
        p = DryRunPrinter(dry_run, verbose=verbose)
        p.section("Refreshing .rrt locks")
        touched = {*changed_paths, *group.generated_files}
        touched.update(asset.path for asset in group.generated_assets)
        if changelog:
            touched.add(group.changelog_file)

        refreshed: list[Path] = []
        for lock, before in self._readings:
            name = repo_relative(lock.path, self._root)
            if before.error is not None:
                self._warn_unreadable(p, lock, before.error)
            elif dry_run:
                if self._preview(p, lock, before, touched):
                    refreshed.append(lock.path)
            elif self._refresh_one(p, lock, before):
                p.ok(f"{name} refreshed")
                refreshed.append(lock.path)
        return self._stageable(refreshed)

    def _refresh_one(self, p: DryRunPrinter, lock: _TrackedLock, before: _Reading) -> bool:
        """Regenerate *lock* when the bump alone made it stale; return whether it was written."""
        after = _measure(lock, self._root)
        if after.error is not None:
            self._warn_unreadable(p, lock, after.error)
            return False
        if not after.problems:
            p.ok(f"{repo_relative(lock.path, self._root)} is current")
            return False
        if before.problems:
            self._warn_stale(p, lock, before)
            return False
        changed = [
            target
            for target, old, new in zip(lock.targets, before.inputs, after.inputs, strict=True)
            if old != new
        ]
        if changed:
            self._warn_inputs(p, lock, changed)
            return False
        try:
            lock.write()
        except _LOCK_ERRORS as exc:
            self._warn_unreadable(p, lock, str(exc))
            return False
        return True

    def _preview(
        self, p: DryRunPrinter, lock: _TrackedLock, before: _Reading, touched: set[Path]
    ) -> bool:
        """Say what a real run would do to *lock*; return whether it may be rewritten."""
        if before.problems:
            self._warn_stale(p, lock, before)
            return False
        changed = [
            target
            for target in lock.targets
            if any(touched.intersection(self._root.glob(glob)) for glob in target["inputs"])
        ]
        if changed:
            self._warn_inputs(p, lock, changed)
            return False
        name = repo_relative(lock.path, self._root)
        listed = {self._root / key for key in read_lock(lock.path).get(lock.table, {})}
        files = sorted(repo_relative(path, self._root) for path in touched & listed)
        if not files:
            p.would(f"{name} stays as it is: it lists no file this bump rewrites")
            return False
        p.would_write(name, f"refresh if a fingerprint changes ({', '.join(files)})")
        return True

    def _stageable(self, paths: list[Path]) -> list[Path]:
        """Drop the *paths* that ``git add`` would refuse: outside the root, or ignored."""
        return [
            path
            for path in paths
            if path.is_relative_to(self._root)
            and not git.is_ignored(self._root, repo_relative(path, self._root))
        ]

    def _warn_unreadable(self, p: DryRunPrinter, lock: _TrackedLock, error: str) -> None:
        """Warn that *lock* could not be measured or written and was not refreshed."""
        name = repo_relative(lock.path, self._root)
        p.warn(f"{name} was not refreshed: {error}. Check it with `{lock.check}`.")

    def _warn_stale(self, p: DryRunPrinter, lock: _TrackedLock, before: _Reading) -> None:
        """Warn that *lock* was stale before the bump and name its fix command."""
        name = repo_relative(lock.path, self._root)
        fix = lock.fix(list(before.problems))
        p.warn(f"{name} was already stale before this bump; left as it is. Fix: `{fix}`.")

    def _warn_inputs(
        self, p: DryRunPrinter, lock: _TrackedLock, changed: list[dict[str, Any]]
    ) -> None:
        """Warn that the bump changes the inputs of the *changed* artifact targets."""
        name = repo_relative(lock.path, self._root)
        outputs = ", ".join(str(target["path"]) for target in changed)
        fix = _changed_inputs_fix(changed)
        p.warn(f"{name} left as it is: this bump changes the inputs of {outputs}; {fix}.")

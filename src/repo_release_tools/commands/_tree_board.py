"""Base-ref resolution and gate classification for `rrt tree board`.

The board compares the working tree against a base commit. The base is picked
from, in order, the `--base` flag, the GitLab merge-request variable, the
GitHub pull-request variable, the GitHub event payload and the merge-base with
the remote default branch. The first source that is set wins. If it cannot be
resolved the result is unreachable. A lower-priority source is never tried, so
a shallow CI clone cannot silently diff against the wrong base.

Every candidate is reduced to its merge-base with `HEAD`. A base tip that
moved after the pull request opened therefore never shows default-branch
commits as departures. The environment is passed in explicitly; only the CLI
and MCP edges read `os.environ`.

Gate classification maps one changed path to a verdict. Generated paths are
exempt. A repo-root file is never gated and needs a declaration. A path inside
the architecture root follows the architecture model, and a declaration never
overrides it. Any other path is allowed by a declaration or by a gate glob from
`[tool.rrt.tree]`, and is otherwise outside every gate. A repository without
rrt config or without `[tool.rrt.architecture]` loads an empty policy.
Declarations come from `.rrt/gates.toml` and apply even without rrt config.

The board turns a list of diff entries into rows, grouped as arrivals,
departures, gate changes and regenerated paths. Building is pure: it reads no
file and runs no git command. A departure is never a violation. A failing row
carries the command that cures it, and a second one where two cures exist.
Where only a config edit cures it, the row carries a hint and no command.
A `"."` key in `[tool.rrt.docs.map].purpose` is ignored, because only
directories below the map root carry a purpose.

rrt:docs-exempt — published through the `rrt tree` topic doc in commands/tree.py.
"""

from __future__ import annotations

import json
import posixpath
import shlex
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath
from typing import Literal

from repo_release_tools.architecture.core import arch_root_prefix, classify_arch_entry
from repo_release_tools.commands._check_fix import CheckFix
from repo_release_tools.commands.docs_map import SOURCE_EXTENSIONS
from repo_release_tools.commands.git_inspect import collect_generated_paths
from repo_release_tools.config import (
    ArchitectureConfig,
    MapConfig,
    ignore_dir_names,
    is_missing_tool_rrt_error,
    load_config,
)
from repo_release_tools.state import (
    arch_baseline_path,
    gates_path,
    read_arch_baseline,
    read_gates,
)
from repo_release_tools.workflow import git
from repo_release_tools.workflow.git import ChangeKind, DiffEntry

BaseSource = Literal["flag", "gitlab-mr", "github-pr", "merge-base"]

_GITLAB_TARGET_VAR = "CI_MERGE_REQUEST_TARGET_BRANCH_SHA"
_GITLAB_VAR = "CI_MERGE_REQUEST_DIFF_BASE_SHA"
_GITHUB_VAR = "GITHUB_BASE_SHA"
_GITHUB_EVENT_VAR = "GITHUB_EVENT_PATH"


@dataclass(frozen=True)
class BaseResolution:
    """Outcome of resolving the board base.

    Attributes:
        sha: Full sha of the merge-base the board diffs against, or ``None``
            when the base is unreachable.
        source: Which source was selected, or ``None`` when none was available.
        default_ref: The remote default branch ref such as ``origin/main``, or
            ``None`` when the default branch is unknown.
        default_moved: ``True`` when ``default_ref`` resolves to a commit other
            than ``sha``, meaning the default branch advanced past the base.
        error: Human-readable reason the base is unreachable, else ``None``.
    """

    sha: str | None
    source: BaseSource | None
    default_ref: str | None
    default_moved: bool
    error: str | None

    @property
    def reachable(self) -> bool:
        """Return whether a base sha was resolved."""
        return self.sha is not None


def _event_base_sha(path_text: str) -> str | None:
    """Return the base sha from a GitHub event payload file, or ``None``.

    Reads ``pull_request.base.sha`` and falls back to ``merge_group.base_sha``.
    A missing file, invalid JSON or an unexpected shape means "not set".
    """
    try:
        payload = json.loads(Path(path_text).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    pull_request = payload.get("pull_request")
    base = pull_request.get("base") if isinstance(pull_request, dict) else None
    candidate = base.get("sha") if isinstance(base, dict) else None
    if not (isinstance(candidate, str) and candidate):
        group = payload.get("merge_group")
        candidate = group.get("base_sha") if isinstance(group, dict) else None
    return candidate if isinstance(candidate, str) and candidate else None


def _explicit_source(
    flag: str | None, env: Mapping[str, str]
) -> tuple[BaseSource, str, str] | None:
    """Return ``(source, candidate, label)`` for the first explicit source set, else ``None``."""
    if flag:
        return "flag", flag, "--base"
    # GitLab sets the target sha only in merged-results and merge-train
    # pipelines, where the diff base would also list other merge requests.
    for name in (_GITLAB_TARGET_VAR, _GITLAB_VAR):
        gitlab = env.get(name, "").strip()
        if gitlab:
            return "gitlab-mr", gitlab, name
    github = env.get(_GITHUB_VAR, "").strip()
    if github:
        return "github-pr", github, _GITHUB_VAR
    event_path = env.get(_GITHUB_EVENT_VAR)
    event_sha = _event_base_sha(event_path) if event_path else None
    if event_sha:
        return "github-pr", event_sha, f"{_GITHUB_EVENT_VAR} payload"
    return None


def _fetch_hint(remote: str, default: str | None) -> str:
    """Return the closing advice shared by every unreachable-base error."""
    branch = default or "<default-branch>"
    return f"fetch more history (actions/checkout fetch-depth: 0, or git fetch {remote} {branch})"


def resolve_base(
    repo_root: Path,
    *,
    flag: str | None,
    env: Mapping[str, str],
    remote: str = "origin",
    branch_candidates: Sequence[str] = ("main", "master"),
) -> BaseResolution:
    """Resolve the commit the board diffs against.

    Args:
        repo_root: Repository working directory.
        flag: Value of ``--base``, or ``None``.
        env: Environment mapping to read CI variables from.
        remote: Remote whose default branch anchors the merge-base source.
        branch_candidates: Default-branch names tried when the remote has no
            ``HEAD`` symbolic ref.

    Returns:
        A ``BaseResolution``. The first set source wins; if it cannot be
        resolved to a merge-base with ``HEAD``, the result is unreachable and
        names that source in ``error``. An option-like *remote* is unreachable
        without running git. CI variable values are stripped of whitespace.
    """
    try:
        git._reject_option_like(remote)
    except ValueError:
        error = f"remote name must not start with '-': {remote!r}"
        return BaseResolution(None, None, None, False, error)
    default = git.default_branch(repo_root, remote, branch_candidates)
    default_ref = f"{remote}/{default}" if default else None
    hint = _fetch_hint(remote, default)

    explicit = _explicit_source(flag, env)
    if explicit is not None:
        source, candidate, label = explicit
        tip = git.resolve_commit(repo_root, candidate)
        sha = git.merge_base(repo_root, tip, "HEAD") if tip else None
        error = None if sha else f"base from {label} ({candidate}) is not reachable; {hint}"
    elif default_ref is not None:
        source = "merge-base"
        sha = git.merge_base(repo_root, default_ref, "HEAD")
        error = None if sha else f"no merge-base between {default_ref} and HEAD; {hint}"
    else:
        source, sha = None, None
        error = f"no base found: no --base, CI variable or {remote} default branch; {hint}"

    default_tip = git.resolve_commit(repo_root, default_ref) if default_ref else None
    moved = sha is not None and default_tip is not None and default_tip != sha
    return BaseResolution(sha, source, default_ref, moved, error)


RowReason = Literal[
    "generated",
    "arch-unit",
    "arch-top-level-file",
    "arch-ignored",
    "arch-baselined",
    "gate-glob",
    "declared",
    "departure",
    "undeclared-root-file",
    "outside-gates",
    "arch-undeclared",
    "arch-unplaced",
    "purpose-missing",
    "unconfigured",
]

#: Reasons that break the architecture model; a declaration cannot cure them.
FORBIDDEN_REASONS = frozenset({"arch-undeclared", "arch-unplaced"})

#: Reasons that a declaration in the exceptions file cures.
UNDECLARED_REASONS = frozenset({"undeclared-root-file", "outside-gates", "purpose-missing"})

_GATE_GENERATED = "(generated)"
_GATE_REPO_ROOT = "(repo root)"
_GATE_DECLARED = "(declared)"
_GATE_NONE = "(no gate)"
_GATE_UNCONFIGURED = "(unconfigured)"

#: Shown on a board of a repository that declares no gates and no architecture.
UNCONFIGURED_HINT = (
    "No gates configured; only root files are checked. "
    "Add [tool.rrt.tree] gates or [tool.rrt.architecture] to check folders."
)

_ARCH_ALLOWED_REASONS: dict[str, RowReason] = {
    "unit": "arch-unit",
    "top-level-file": "arch-top-level-file",
    "ignored": "arch-ignored",
}


@dataclass(frozen=True)
class GatePolicy:
    """Everything `classify_path` needs, loaded once per board run.

    Attributes:
        arch: The ``[tool.rrt.architecture]`` declaration, or ``None``.
        arch_baseline: Baselined architecture finding ids such as
            ``undeclared:src/acme/stray.py``.
        gate_globs: ``[tool.rrt.tree].gates`` glob patterns.
        generated: Tracked or existing rrt-owned paths that are generated.
        generated_patterns: ``[tool.rrt.git].generated`` glob patterns, which
            also cover a path that no longer exists.
        exceptions: Declared paths and folders (a key ending in ``/``) mapped
            to their purpose.
        map_config: The ``[tool.rrt.docs.map]`` config that supplies folder
            purposes, or ``None``.
        board_strict: ``[tool.rrt.tree].board_strict``.
        primary_remote: Remote whose default branch anchors the base; ``origin``
            without config.
    """

    arch: ArchitectureConfig | None
    arch_baseline: frozenset[str]
    gate_globs: tuple[str, ...]
    generated: frozenset[str]
    generated_patterns: tuple[str, ...]
    exceptions: Mapping[str, str]
    map_config: MapConfig | None
    board_strict: bool
    primary_remote: str = "origin"

    @property
    def configured(self) -> bool:
        """Return whether folders can be checked: an architecture or a gate glob exists."""
        return self.arch is not None or bool(self.gate_globs)


@dataclass(frozen=True)
class GateVerdict:
    """The outcome of classifying one path.

    Attributes:
        gate: Label of the gate the row is grouped under, such as
            ``arch src/acme``, a gate glob, ``(declared)`` or ``(no gate)``.
        allowed: Whether the path needs no further action.
        reason: Why the path got this verdict.
        purpose: Declared or docs-map purpose, or ``None``.
        hint: How to cure an architecture violation, else ``None``.
    """

    gate: str
    allowed: bool
    reason: RowReason
    purpose: str | None
    hint: str | None


def _empty_policy(exceptions: Mapping[str, str]) -> GatePolicy:
    """Return the policy of a repository without rrt configuration.

    The declared *exceptions* still apply, so a declaration written in such a
    repository is honored.
    """
    return GatePolicy(None, frozenset(), (), frozenset(), (), exceptions, None, False)


def _load_exceptions(repo_root: Path) -> dict[str, str]:
    """Return the declared exceptions of *repo_root*; a missing file is empty."""
    path = gates_path(repo_root)
    try:
        return read_gates(path)
    except (OSError, ValueError) as exc:
        raise ValueError(f"Failed to read the exceptions file {path}: {exc}") from exc


def _load_baseline(repo_root: Path) -> frozenset[str]:
    """Return the baselined architecture finding ids; a missing baseline is empty."""
    path = arch_baseline_path(repo_root)
    try:
        return frozenset(read_arch_baseline(path) or ())
    except (OSError, ValueError) as exc:
        raise ValueError(f"Failed to read the architecture baseline {path}: {exc}") from exc


def load_gate_policy(repo_root: Path) -> GatePolicy:
    """Load the gate policy of *repo_root*.

    Args:
        repo_root: Repository root.

    Returns:
        The policy. A missing config file or a config without ``[tool.rrt]``
        gives an empty policy that still carries the declared exceptions.

    Raises:
        ValueError: When the rrt config, the exceptions file or the
            architecture baseline is invalid, or git cannot list the
            generated paths.
    """
    exceptions = _load_exceptions(repo_root)
    try:
        config = load_config(repo_root)
    except FileNotFoundError:
        return _empty_policy(exceptions)
    except ValueError as exc:
        if is_missing_tool_rrt_error(exc):
            return _empty_policy(exceptions)
        raise ValueError(f"Failed to load rrt configuration: {exc}") from exc
    try:
        patterns, owned = collect_generated_paths(repo_root)
    except RuntimeError as exc:
        raise ValueError(f"Could not list generated paths: {exc}") from exc
    return GatePolicy(
        arch=config.architecture,
        arch_baseline=_load_baseline(repo_root) if config.architecture else frozenset(),
        gate_globs=config.tree.gates,
        generated=frozenset(path for path, _source in owned),
        generated_patterns=patterns,
        exceptions=exceptions,
        map_config=config.docs.map if config.docs is not None else None,
        board_strict=config.tree.board_strict,
        primary_remote=config.primary_remote,
    )


def _declared_key(path: str, exceptions: Mapping[str, str]) -> str | None:
    """Return the exceptions key that declares *path*, or ``None``.

    An exact path wins. Otherwise the longest folder key (ending in ``/``)
    that is a prefix of *path* applies.
    """
    if path in exceptions:
        return path
    folders = [key for key in exceptions if key.endswith("/") and path.startswith(key)]
    return max(folders, key=len, default=None)


def purpose_for(path: str, policy: GatePolicy) -> str | None:
    """Return the purpose text to show next to *path*, or ``None``.

    A declared purpose comes first. Otherwise the purpose of the nearest
    directory, the path itself or an ancestor, that has an entry in
    ``[tool.rrt.docs.map].purpose``.
    """
    key = _declared_key(path, policy.exceptions)
    if key is not None:
        return policy.exceptions[key]
    if policy.map_config is None:
        return None
    current = path
    while current:
        if current in policy.map_config.purpose:
            return policy.map_config.purpose[current]
        current = posixpath.dirname(current)
    return None


def _is_generated(path: str, policy: GatePolicy) -> bool:
    """Return whether *path* is rrt-owned, generated or matches a generated pattern."""
    return (
        path.startswith(".rrt/")
        or path in policy.generated
        or any(git.glob_match(path, pattern) for pattern in policy.generated_patterns)
    )


def _classify_arch(path: str, policy: GatePolicy) -> GateVerdict | None:
    """Classify *path* when it lies inside the architecture root, else return ``None``."""
    arch = policy.arch
    if arch is None:
        return None
    root, prefix = arch_root_prefix(arch)
    if not path.startswith(prefix):
        return None
    entry = path[len(prefix) :].split("/", 1)[0]
    placement, unit = classify_arch_entry(arch, entry)
    gate, purpose = f"arch {root}", purpose_for(path, policy)
    if placement in _ARCH_ALLOWED_REASONS:
        return GateVerdict(gate, True, _ARCH_ALLOWED_REASONS[placement], purpose, None)
    if f"{placement}:{prefix}{entry}" in policy.arch_baseline:
        return GateVerdict(gate, True, "arch-baselined", purpose, None)
    if unit is None:
        hint = "declare it as a unit in [tool.rrt.architecture]"
        return GateVerdict(gate, False, "arch-undeclared", purpose, hint)
    hint = f"place unit '{unit.name}' in [tool.rrt.architecture].layers"
    return GateVerdict(gate, False, "arch-unplaced", purpose, hint)


def classify_path(path: str, policy: GatePolicy) -> GateVerdict:
    """Classify one changed repo-relative path; the first matching rule wins.

    The rules, in order: generated, repo root, architecture root, declared
    exception, gate glob, outside every gate. A policy with no architecture and
    no gate glob is unconfigured: after the repo-root rule every path is allowed
    under the gate ``(unconfigured)``, because no folder can be checked.

    Args:
        path: Repository-relative POSIX path, which may no longer exist.
        policy: The loaded gate policy.

    Returns:
        The verdict, including the purpose to display and an architecture hint.
    """
    if _is_generated(path, policy):
        return GateVerdict(_GATE_GENERATED, True, "generated", None, None)
    purpose = purpose_for(path, policy)
    if "/" not in path:
        declared = path in policy.exceptions
        reason: RowReason = "declared" if declared else "undeclared-root-file"
        return GateVerdict(_GATE_REPO_ROOT, declared, reason, purpose, None)
    if not policy.configured:
        return GateVerdict(_GATE_UNCONFIGURED, True, "unconfigured", purpose, None)
    arch_verdict = _classify_arch(path, policy)
    if arch_verdict is not None:
        return arch_verdict
    if _declared_key(path, policy.exceptions) is not None:
        return GateVerdict(_GATE_DECLARED, True, "declared", purpose, None)
    for pattern in policy.gate_globs:
        if git.glob_match(path, pattern):
            return GateVerdict(pattern, True, "gate-glob", purpose, None)
    return GateVerdict(_GATE_NONE, False, "outside-gates", purpose, None)


BoardGroup = Literal["arrivals", "departures", "gate-change", "regenerated"]
Status = Literal["ok", "undeclared", "forbidden-gate", "base-unreachable", "error"]

#: Display and sort order of the row groups.
GROUP_ORDER: tuple[BoardGroup, ...] = ("arrivals", "departures", "gate-change", "regenerated")


def _byte_glob(path: str) -> str:
    """Return *path* with each undecodable byte replaced by the glob ``?``."""
    return "".join("?" if 0xDC80 <= ord(char) <= 0xDCFF else char for char in path)


def _non_utf8_hint(path: str) -> str:
    """Return the hint for a name that is not valid UTF-8, with a byte glob to remove it."""
    glob = shlex.quote(_byte_glob(path))
    return (
        "name is not valid UTF-8 (shown escaped); "
        f"remove it with a byte glob such as git rm -- {glob}"
    )


def display_path(path: str) -> str:
    r"""Return *path* with undecodable bytes shown as ``\xNN`` escapes.

    Git names are decoded with surrogate escapes. Printing or UTF-8 encoding
    such a name raises, so every displayed or serialized path goes through here.
    """
    return path.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")


@dataclass(frozen=True)
class BoardRow:
    """One line of the board.

    Attributes:
        group: The group the row is listed under.
        path: Repo-relative path after the change. A new directory row ends in ``/``.
            May hold surrogate escapes; use ``display_path`` to show it.
        change: What git reported for the path.
        from_path: The old path of a rename or copy, else ``None``.
        gate: Label of the gate the row is grouped under.
        purpose: Declared or docs-map purpose, or ``None``.
        allowed: Whether the row needs no action.
        reason: Why the row got its verdict.
        fix: The primary repair of a failing row, else ``None``.
        alt_fix: The second repair, such as ``git rm`` next to a declaration.
        hint: Guidance without a command, such as an architecture rule.
    """

    group: BoardGroup
    path: str
    change: ChangeKind
    from_path: str | None
    gate: str
    purpose: str | None
    allowed: bool
    reason: RowReason
    fix: CheckFix | None
    alt_fix: CheckFix | None
    hint: str | None


@dataclass(frozen=True)
class Board:
    """What a branch brings in, ready to render.

    Attributes:
        base: How the base was resolved.
        head: Full sha of ``HEAD``, or ``None`` when it is unknown.
        rows: Rows ordered by group, then gate, then path.
        untracked: Untracked, non-ignored paths. They warn and are not rows.
        strict: Whether violations fail the command.
        error: Message of a failure that stopped the board, else ``None``.
        hint: A note about the board that is not a problem, such as the
            unconfigured-mode advice, else ``None``. It never changes ``status``.
    """

    base: BaseResolution
    head: str | None
    rows: tuple[BoardRow, ...]
    untracked: tuple[str, ...]
    strict: bool
    error: str | None = None
    hint: str | None = None

    @property
    def failing(self) -> tuple[BoardRow, ...]:
        """Return the rows that are not allowed."""
        return tuple(row for row in self.rows if not row.allowed)

    @property
    def status(self) -> Status:
        """Return the cause of the outcome, most severe first.

        The order is ``error``, ``base-unreachable``, ``forbidden-gate``,
        ``undeclared`` and ``ok``.
        """
        if self.error is not None:
            return "error"
        if not self.base.reachable:
            return "base-unreachable"
        if any(row.reason in FORBIDDEN_REASONS for row in self.failing):
            return "forbidden-gate"
        return "undeclared" if self.failing else "ok"

    @property
    def exit_code(self) -> int:
        """Return 1 for an error, an unreachable base or a strict violation, else 0."""
        if self.status in ("error", "base-unreachable"):
            return 1
        return 1 if self.strict and self.status != "ok" else 0

    @property
    def counts(self) -> dict[str, int]:
        """Return the row counts keyed as in the JSON ``counts`` object."""
        failing = self.failing
        return {
            "arrivals": sum(row.group == "arrivals" for row in self.rows),
            "departures": sum(row.group == "departures" for row in self.rows),
            "gate_changes": sum(row.group == "gate-change" for row in self.rows),
            "regenerated": sum(row.group == "regenerated" for row in self.rows),
            "undeclared": sum(row.reason in UNDECLARED_REASONS for row in failing),
            "forbidden": sum(row.reason in FORBIDDEN_REASONS for row in failing),
        }


def _is_utf8(path: str) -> bool:
    """Return whether *path* can be stored as UTF-8 without surrogate escapes."""
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _shallowest_new_dir(path: str, new_dirs: frozenset[str]) -> str | None:
    """Return the shallowest ancestor directory of *path* that is new on the branch, or ``None``."""
    parts = path.split("/")[:-1]
    for depth in range(1, len(parts) + 1):
        candidate = "/".join(parts[:depth])
        if candidate in new_dirs:
            return candidate
    return None


def _fixes_for(
    entry: DiffEntry, verdict: GateVerdict, new_dirs: frozenset[str] = frozenset()
) -> tuple[CheckFix | None, CheckFix | None, str | None]:
    """Return ``(fix, alt_fix, hint)`` for a classified diff *entry*.

    An allowed path needs none. A failing rename is best undone, so its fix
    is ``git mv`` back to the old path, and a declaration is the alternative
    unless the architecture forbids it. Otherwise an architecture violation,
    or a name that cannot be declared, gets only ``git rm``. An outside-gates
    path inside a directory that is new on this branch declares the
    shallowest such directory once, so every arrival under it shares one fix.
    Any other path is declared by itself. ``git rm`` is the alternative.
    Commands quote the displayed path, so they never raise.
    """
    path = entry.path
    if verdict.allowed:
        return None, None, verdict.hint
    shown = display_path(path)
    remove = CheckFix(f"git rm -- {shlex.quote(shown)}", (shown,))
    undo: CheckFix | None = None
    origin = entry.from_path
    if entry.change == "renamed" and origin is not None and _is_utf8(origin) and _is_utf8(path):
        old = display_path(origin)
        undo = CheckFix(f"git mv -- {shlex.quote(shown)} {shlex.quote(old)}", (old, shown))
    if verdict.reason in FORBIDDEN_REASONS and _is_utf8(path):
        return undo or remove, None, verdict.hint
    if verdict.reason in FORBIDDEN_REASONS:
        return remove, None, f"{verdict.hint}; {_non_utf8_hint(path)}"
    if not _is_utf8(path):
        return remove, None, _non_utf8_hint(path)
    target = shown
    folder = _shallowest_new_dir(path, new_dirs) if verdict.reason == "outside-gates" else None
    if folder is not None:
        target = f"{display_path(folder)}/"
    declare = CheckFix(
        f'rrt tree declare {shlex.quote(target)} "<purpose>"',
        (".rrt/gates.toml",),
    )
    if undo is not None:
        return undo, declare, verdict.hint
    return declare, remove, verdict.hint


def _row_for_entry(
    entry: DiffEntry, policy: GatePolicy, new_dirs: frozenset[str] = frozenset()
) -> BoardRow | None:
    """Return the board row for one diff entry, or ``None`` when it has none.

    Generated paths always list as regenerated. Otherwise an added or copied
    path is an arrival, a renamed path a gate change classified at its new
    path, and a deleted path an allowed departure without a fix.
    """
    verdict = classify_path(entry.path, policy)
    group: BoardGroup
    if verdict.reason == "generated":
        group = "regenerated"
    elif entry.change in ("added", "copied"):
        group = "arrivals"
    elif entry.change == "renamed":
        group = "gate-change"
    elif entry.change == "deleted":
        group = "departures"
        verdict = GateVerdict(verdict.gate, True, "departure", None, None)
    else:
        return None
    fix, alt_fix, hint = _fixes_for(entry, verdict, new_dirs)
    return BoardRow(
        group,
        entry.path,
        entry.change,
        entry.from_path,
        verdict.gate,
        verdict.purpose,
        verdict.allowed,
        verdict.reason,
        fix,
        alt_fix,
        hint,
    )


def _is_map_target(directory: str, config: MapConfig) -> bool:
    """Return whether *directory* is selected by the docs-map root, include and exclude rules.

    Mirrors the directory filter of ``rrt docs map`` without touching the disk.
    """
    root = PurePosixPath(config.root.strip("/")).as_posix()
    if root != ".":
        if not directory.startswith(f"{root}/"):
            return False
        relative = directory[len(root) + 1 :]
    else:
        relative = directory
    ignored = ignore_dir_names()
    if any(part in ignored or part.startswith(".") for part in relative.split("/")):
        return False
    if any(fnmatch(directory, pattern) for pattern in config.exclude):
        return False
    return not config.include or any(fnmatch(directory, pattern) for pattern in config.include)


def inside_arch_root(path: str, arch: ArchitectureConfig) -> bool:
    """Return whether *path* lies where the architecture model decides.

    Mirrors the board's classification: a sibling such as `src/acme2` is
    outside the root `src/acme`, and with a root of `.` repo-root files stay
    declarable because the board handles them before the architecture.
    """
    _root, prefix = arch_root_prefix(arch)
    return path.startswith(prefix) and (bool(prefix) or "/" in path)


def _purpose_fix(directory: str, policy: GatePolicy) -> tuple[CheckFix | None, str]:
    """Return the fix and the hint of a new docs-map directory that lacks a purpose.

    Only a declaration or a ``[tool.rrt.docs.map.purpose]`` entry clears the
    row; ``rrt docs map`` does not. Inside the architecture root `rrt tree
    declare` refuses, and a name that is not UTF-8 cannot be declared, so
    those rows carry the hint alone.
    """
    shown = display_path(directory)
    key = f'add [tool.rrt.docs.map.purpose] "{shown}"'
    if not _is_utf8(directory):
        return None, f"{key}; {_non_utf8_hint(directory)}"
    if policy.arch is not None and inside_arch_root(f"{directory}/", policy.arch):
        return None, key
    command = f'rrt tree declare {shlex.quote(f"{shown}/")} "<purpose>"'
    return CheckFix(command, (".rrt/gates.toml",)), f"or {key}"


def _new_dir_rows(
    new_dirs: frozenset[str], entries: Sequence[DiffEntry], policy: GatePolicy
) -> list[BoardRow]:
    """Return one failing ``purpose-missing`` row per new docs-map target without a purpose.

    A directory is a target only when a new source file sits directly in it,
    as ``rrt docs map`` skips directories without source files. A purpose
    exists when ``[tool.rrt.docs.map].purpose`` or the exceptions file names
    the directory exactly. An ancestor's purpose does not count.
    """
    config = policy.map_config
    if config is None:
        return []
    arrived: dict[str, str] = {}
    for entry in entries:
        if entry.change in ("added", "copied", "renamed"):
            if PurePosixPath(entry.path).suffix in SOURCE_EXTENSIONS:
                arrived.setdefault(posixpath.dirname(entry.path), entry.path)
    rows: list[BoardRow] = []
    for directory in sorted(new_dirs):
        if directory not in arrived or not _is_map_target(directory, config):
            continue
        if config.purpose.get(directory, "").strip() or f"{directory}/" in policy.exceptions:
            continue
        fix, hint = _purpose_fix(directory, policy)
        gate = classify_path(arrived[directory], policy).gate
        rows.append(
            BoardRow(
                "arrivals",
                f"{directory}/",
                "added",
                None,
                gate,
                None,
                False,
                "purpose-missing",
                fix,
                None,
                hint,
            )
        )
    return rows


def build_board(
    entries: Sequence[DiffEntry],
    policy: GatePolicy,
    *,
    base: BaseResolution,
    head: str | None,
    new_dirs: frozenset[str],
    untracked: Sequence[str],
    strict: bool,
) -> Board:
    """Build the board for a diff. This function is pure.

    Args:
        entries: The diff between the base and ``HEAD``.
        policy: The loaded gate policy.
        base: How the base was resolved.
        head: Full sha of ``HEAD``, or ``None`` when unknown.
        new_dirs: Directories that exist at ``HEAD`` but not at the base.
        untracked: Untracked, non-ignored paths, which only warn.
        strict: Whether violations fail the command.

    Returns:
        The board. A modified or type-changed path gives no row unless it is
        generated. A departure is allowed and has no fix, even when its path
        would fail classification. An unconfigured policy adds the advice to
        ``hint``. Each new directory that is a docs-map
        target without a purpose adds a ``purpose-missing`` arrival.
    """
    rows = [
        row for entry in entries if (row := _row_for_entry(entry, policy, new_dirs)) is not None
    ]
    rows.extend(_new_dir_rows(new_dirs, entries, policy))
    rows.sort(key=lambda row: (GROUP_ORDER.index(row.group), row.gate, row.path))
    hint = None if policy.configured else UNCONFIGURED_HINT
    return Board(base, head, tuple(rows), tuple(untracked), strict, hint=hint)

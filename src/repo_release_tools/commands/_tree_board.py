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

rrt:docs-exempt — published through the `rrt tree` topic doc in commands/tree.py.
"""

from __future__ import annotations

import json
import posixpath
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from repo_release_tools.architecture.core import arch_root_prefix, classify_arch_entry
from repo_release_tools.commands.git_inspect import collect_generated_paths
from repo_release_tools.config import (
    ArchitectureConfig,
    MapConfig,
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

BaseSource = Literal["flag", "gitlab-mr", "github-pr", "merge-base"]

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
    gitlab = env.get(_GITLAB_VAR, "").strip()
    if gitlab:
        return "gitlab-mr", gitlab, _GITLAB_VAR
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
]

#: Reasons that break the architecture model; a declaration cannot cure them.
FORBIDDEN_REASONS = frozenset({"arch-undeclared", "arch-unplaced"})

#: Reasons that a declaration in the exceptions file cures.
UNDECLARED_REASONS = frozenset({"undeclared-root-file", "outside-gates", "purpose-missing"})

_GATE_GENERATED = "(generated)"
_GATE_REPO_ROOT = "(repo root)"
_GATE_DECLARED = "(declared)"
_GATE_NONE = "(no gate)"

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
    """

    arch: ArchitectureConfig | None
    arch_baseline: frozenset[str]
    gate_globs: tuple[str, ...]
    generated: frozenset[str]
    generated_patterns: tuple[str, ...]
    exceptions: Mapping[str, str]
    map_config: MapConfig | None
    board_strict: bool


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
    exception, gate glob, outside every gate.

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
    arch_verdict = _classify_arch(path, policy)
    if arch_verdict is not None:
        return arch_verdict
    if _declared_key(path, policy.exceptions) is not None:
        return GateVerdict(_GATE_DECLARED, True, "declared", purpose, None)
    for pattern in policy.gate_globs:
        if git.glob_match(path, pattern):
            return GateVerdict(pattern, True, "gate-glob", purpose, None)
    return GateVerdict(_GATE_NONE, False, "outside-gates", purpose, None)

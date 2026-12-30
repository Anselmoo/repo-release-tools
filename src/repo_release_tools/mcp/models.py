"""Pydantic response models for the rrt MCP server tools.

## Overview

All rrt MCP tools return typed Pydantic models rather than raw dicts.  This guarantees
that every tool response is schema-valid and serialisable to JSON, which FastMCP converts
to a structured `TextContent` payload the AI assistant can parse reliably.

## Design principles

- **Immutable by default** — models are created once per tool call and not mutated
- **Optional error fields** — each model that can fail carries an `error: str | None` field;
  the assistant checks this before acting on the primary fields
- **Flat structure** — models are kept shallow (one level of nesting at most) so the AI can
  read the output without recursive traversal

## Model index

### `CheckResult`
Result of a single automation health check (pre-commit, lefthook, husky, or CI workflow).

Fields:
- `message` — human-readable outcome text
- `ok` — `True` when the check passed
- `severity` — one of `"ok"`, `"obsolete"`, `"warning"`, `"error"`

### `DoctorResponse`
Aggregated result of `rrt_doctor`, which checks whether a project's automation tooling
(pre-commit hooks, lefthook, husky, GitHub Actions workflows, and CI artifact-protection
policy) is correctly wired.

Fields — one `CheckResult` per toolchain component:
- `pre_commit`
- `lefthook`
- `husky`
- `workflows`
- `artifact_protection` — mirrors the CLI's `_check_artifact_protection` lens
  (`commands/doctor.py`), joining scanned CI artifact fetches against the declared
  `[tool.rrt.artifact_protection.consumed]` policy
- `distribution` — whether version targets, `server.json` and the Dockerfile label agree;
  `None` when the repository has only one version target

### `VersionGroupResult`
Reports the current version string for one version group as defined in `[tool.rrt]`.

Fields:
- `group` — the group name (defaults to `"default"` when there is only one group)
- `version` — current version string (e.g. `"1.4.2"`)
- `error` — set when the version file is missing or the pattern doesn't match

### `BumpGroupResult`
Preview or result of a version bump for one version group.  Always returned from
`rrt_bump`; `applied=False` and `new=None` when `dry_run=True`.

Fields:
- `group` — version group name
- `current` — version before bump (may be `None` on read error)
- `new` — version after bump (may be `None` when dry_run or on error)
- `dry_run` — whether the bump was simulated only
- `applied` — `True` when the file was actually written
- `error` — set when bumping failed (e.g. version file missing)

### `BranchValidationResult`
Result of `rrt_validate_branch` for a single branch name.

Fields:
- `valid` — `True` when the branch name satisfies the configured allow-list
- `branch` — the branch name that was validated
- `reason` — human-readable failure reason when `valid=False`

### `CommitValidationResult`
Result of `rrt_validate_commit` for a single commit subject line.

Fields:
- `valid` — `True` when the subject is a well-formed Conventional Commit
- `subject` — the subject that was validated
- `reason` — human-readable failure reason when `valid=False`

### `ChangelogResponse`
Content extracted from `CHANGELOG.md` by `rrt_changelog`.

Fields:
- `path` — absolute path of the changelog file
- `section` — the section that was read (e.g. `"Unreleased"`, `"1.4.0"`)
- `entries` — list of bullet-point strings within that section
- `content` — raw section text (set when `raw=True` is requested)

### `LockError`
Returned by lock-inspection tools when the requested lock file does not exist or
cannot be parsed.

Fields:
- `error` — error description
- `hint` — optional suggestion (e.g. `"Run rrt drift update to create the lock"`)

### `ConfigError`
Returned by config-reading tools when `[tool.rrt]` cannot be loaded.

Fields:
- `error` — error description

### `BranchResult`
Result of `rrt_branch_new` (create or preview a conventional branch).

Fields:
- `branch` — the full branch name that was created or would be created
- `created` — `True` when the branch was actually created in git
- `dry_run` — whether the operation was a preview only
- `suggested_commit_title` — a Conventional Commit title derived from the branch name,
  ready to paste into `rrt git commit`
- `error` — set when branch creation failed (e.g. branch already exists)

### `PublishFinding` / `PublishReviewResult`
Result of `rrt_publish_review`: the object of `rrt git publish-review --json` without
`page`, plus `target`, `reasons` (why no approval counts) and `error`. A `PublishFinding`
names rule, place and fingerprint, never the matched text.

### `PublishSnapshotResult`
Result of `rrt_publish_snapshot`. `review` is a `PublishReviewResult` when the target
requires an approval, otherwise empty.

### `EolCheckEntry` / `EolResponse`
Result of `rrt_eol`: one entry per host-runtime/project-minimum check, aggregated into
`EolResponse.checks` with an overall `all_ok` flag.

### `ReleaseCheckEntry` / `ReleaseGroupCheck` / `ReleaseCheckResponse`
Result of `rrt_release_check`: one `ReleaseCheckEntry` per version-target, pin-target, or
changelog-file check, grouped into a `ReleaseGroupCheck` per `[tool.rrt]` version group,
aggregated into `ReleaseCheckResponse.groups` with an overall `all_ok` flag.

### `ReleaseVerifyResponse`
Result of `rrt_release_verify`, the same object as `rrt release verify --json`. `status`
is `found`, `not-found`, `unreachable` or `error`, so a registry that gave no answer is
never mistaken for a missing version. `published_as` is the registry's own spelling.
`listed_without_files` marks a version that PyPI lists although it holds no file.

### `PreflightCheckEntry` / `ReleaseJobEntry` / `ReleasePreflightResponse`
Result of `rrt_release_preflight`, the same object as `rrt release preflight --json`: one
`PreflightCheckEntry` per check with a `status` of `ok`, `warn`, `fail` or `skipped`. `ok`
is false when a check failed or when `error` says why no check ran. `jobs` holds one
`ReleaseJobEntry` per workflow job that the release starts, with a `status` of `starts`,
`conditional` or `unknown`. It is a best effort and never changes `ok`.

### `PlanItemEntry` / `PlanPinEntry` / `ServerJsonPackageEntry` / `ServerJsonEntry` / `ReleasePlanResponse`
Result of `rrt_release_plan`, the same object as `rrt release plan --json`: one
`PlanItemEntry` per destination with `publish` and its `reason`, the image references in
`oci_tags`, the rendered `server_json` fields and the pins a bump would still move. When
`error` is set, `ok` is false and nothing is published.

### `DistArtifactEntry` / `VerifyDistResponse`
Result of `rrt_verify_dist`, the same object as `rrt release verify-dist --json`: one
`DistArtifactEntry` per built file with a `status` of `ok`, `mismatch`, `unreadable` or
`not-checked`, and the versions `found` and `expected`.

### `SyncCheckResponse`
Result of `rrt_sync_check`: upstream package versions newer than the current project
version for one version group's `[tool.rrt.upstream]` package.

### `FolderViolationEntry` / `FolderTargetEntry` / `FolderCheckResponse`
Result of `rrt_folder_check`: one `FolderViolationEntry` per policy violation, grouped into
a `FolderTargetEntry` per matched target path, aggregated into `FolderCheckResponse` with
an overall `ok` flag and `violation_count`.

### `ArchFindingEntry` / `ArchTemplateEntry` / `ArchCheckResponse`
Result of `rrt_arch_check`: one `ArchFindingEntry` per finding or stale baseline entry,
each with a `new`, `baselined` or `stale` status. `ArchTemplateEntry` holds the optional
template self-test. `ArchCheckResponse` carries the counts, `ok` and the CLI `exit_code`.

### `DocsCheckResponse`
Result of `rrt_docs_check`: whether `.rrt/docs.lock.toml` is current against source-owned
docs, with a `messages` list describing any drift found and a `skeleton_issues` list of
published-docstring skeleton violations.

### `DirtyEntryModel` / `DirtyTreeResult`
Result of `rrt_git_dirty_tree`: every dirty path, each marked `generated` when it
matches `[tool.rrt.git].generated`, so a caller can decide instead of guessing.

Fields:
- `clean` — `True` when no entry counts as dirty (generated entries excluded when
  `ignore_generated=True`)
- `entries` — `status` (porcelain `XY`), `path`, `orig_path` (renames), `generated`
- `patterns` — the configured generated patterns

### `CommitsSinceResult`
Result of `rrt_git_commits_since`: `%h %s` lines for `<ref>..HEAD` with `exclude`
pathspecs left out, plus `count`.

### `LandStepModel` / `LandResult`
Result of `rrt_git_land`. One `LandStepModel` per step (`fast-forward`,
`restore-generated`, `remove-untracked-generated`, `remove-worktree`,
`delete-branch`) with `status` one of `done`, `skipped`, `would-run`, `failed`,
`not-run`. `details` lists precondition problems when nothing ran.

### `MergeCatchUpResult`
Result of `rrt_git_catch_up`, a preview or the applied merge of the default branch.
`conflicts_resolved` lists the conflicted paths rrt resolves, `refused` the ones it
does not (the merge is aborted), `regenerated` the paths a writer rebuilt and `warnings`
what the caller should know, such as a path kept at the default branch version. `merged`
is true only after a merge commit exists, and `commit` is its sha. `notes` holds context
such as how far behind the base the branch is. `error` is set when the run stopped.

### `GateLineModel` / `GateRunResult`
Result of `rrt_gate_run`: one `GateLineModel` per gate with `exit`, `expected_exit`
and `ok`, so "failed as designed" is distinguishable from "failed". `exit` is `None`
for a dry run, a missing executable, or a timeout.

### `CheckFixModel` / `TreeBoardBaseModel` / `TreeBoardRowModel` / `TreeBoardResult`
Result of `rrt_tree_board`: the arrivals board of the branch. `TreeBoardResult` carries the
`status` (`ok`, `undeclared`, `forbidden-gate`, `base-unreachable` or `error`), the CLI
`exit_code`, the `counts`, one `TreeBoardRowModel` per file and the untracked paths. Each
row names its `gate`, `reason` and, when it fails and a command cures it, a `CheckFixModel`
with that `command` and the files it `touches`. A row that only a config edit cures has a
`hint` and no fix. `TreeBoardBaseModel` says how the
base commit was resolved. The rename source of a row is `from_path`, because Pydantic
cannot name a field `from`; the CLI's `--json` object calls it `from`.

Fields of `TreeBoardResult`:
- `error` — the board error or the unreachable-base message, with its `fetch` hint
- `hint` — advice that is not a problem, such as the unconfigured-mode note
- `markdown_first_line` — the stable first line of `rrt tree board --markdown`

### `RawLockData`
Passthrough wrapper for arbitrary lock-style data when a structured tool model is not needed.

Fields:
- `data` — the parsed TOML dictionary

Methods:
- `to_flat()` — returns `self.data` directly; convenience method for tool handlers
  that flatten the response before serialisation
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class CheckResult(BaseModel):
    """Result of a single automation health check."""

    message: str
    ok: bool
    severity: str


class DoctorResponse(BaseModel):
    """Aggregated doctor check results."""

    pre_commit: CheckResult
    lefthook: CheckResult
    husky: CheckResult
    workflows: CheckResult
    artifact_protection: CheckResult
    distribution: CheckResult | None = None


class VersionGroupResult(BaseModel):
    """Current version for one version group."""

    group: str
    version: str
    error: str | None = None


class BumpGroupResult(BaseModel):
    """Bump preview or result for one version group."""

    group: str
    current: str | None = None
    new: str | None = None
    dry_run: bool = True
    applied: bool = False
    changed_paths: list[str] = []
    error: str | None = None


class BranchValidationResult(BaseModel):
    """Result of a branch name validation."""

    valid: bool
    branch: str
    reason: str | None = None


class CommitValidationResult(BaseModel):
    """Result of a commit subject validation."""

    valid: bool
    subject: str
    reason: str | None = None


class ChangelogResponse(BaseModel):
    """Changelog content response."""

    path: str
    section: str
    entries: list[str] = Field(default_factory=list)
    content: str | None = None


class LockError(BaseModel):
    """Returned when a lock file is missing."""

    error: str
    hint: str = ""


class ConfigError(BaseModel):
    """Returned when config cannot be loaded."""

    error: str


class BranchResult(BaseModel):
    """Result of a branch creation (or dry-run preview)."""

    branch: str
    created: bool
    dry_run: bool
    suggested_commit_title: str
    error: str | None = None


class PublishFinding(BaseModel):
    """One match of a content rule, without the matched text."""

    rule: str
    path: str
    line: int
    fingerprint: str
    reason: str | None = None


class PublishReviewResult(BaseModel):
    """What a publish would make public, as in `rrt git publish-review --json`."""

    target: str
    kind: str = "snapshot"
    commit: str | None = None
    digest: str | None = None
    needs_approval: bool = False
    approved: bool = False
    approved_files: list[str] = Field(default_factory=list)
    open_files: list[str] = Field(default_factory=list)
    new: list[str] = Field(default_factory=list)
    changed: list[str] = Field(default_factory=list)
    removed: list[str] = Field(default_factory=list)
    unchecked: list[str] = Field(default_factory=list)
    findings: list[PublishFinding] = Field(default_factory=list)
    excepted: list[PublishFinding] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    error: str | None = None


class PublishSnapshotResult(BaseModel):
    """Result of a publish-snapshot preview or force-push."""

    remote: str
    branch: str
    published: bool
    dry_run: bool
    error: str | None = None
    excluded_paths: tuple[str, ...] = ()
    review: PublishReviewResult | None = None
    mirror_only_commits: list[str] = Field(default_factory=list)
    up_to_date: bool = False


class EolCheckEntry(BaseModel):
    """One EOL check result (host runtime or project minimum) for one language."""

    name: str
    status: str
    message: str


class EolResponse(BaseModel):
    """Aggregated EOL check results across all requested languages."""

    all_ok: bool
    checks: list[EolCheckEntry] = Field(default_factory=list)
    error: str | None = None


class ReleaseCheckEntry(BaseModel):
    """One release-check status line (version target, pin target, or changelog file)."""

    message: str
    ok: bool
    severity: str


class ReleaseGroupCheck(BaseModel):
    """Aggregated release-check results for one version group."""

    group: str
    ok: bool
    entries: list[ReleaseCheckEntry] = Field(default_factory=list)


class ReleaseCheckResponse(BaseModel):
    """Aggregated rrt_release_check results across all configured version groups."""

    all_ok: bool
    groups: list[ReleaseGroupCheck] = Field(default_factory=list)
    error: str | None = None


class FileComparisonEntry(BaseModel):
    """One built file compared with the package index by SHA-256."""

    name: str
    status: Literal["same", "differs", "missing", "only-on-index"]
    local: str | None = None
    published: str | None = None


class ReleaseVerifyResponse(BaseModel):
    """Whether one version is on its registry; the ``rrt release verify --json`` object."""

    status: Literal["found", "not-found", "mismatch", "unreachable", "error"]
    message: str
    group: str | None = None
    version: str | None = None
    registry: str | None = None
    package: str | None = None
    index_url: str | None = None
    published_as: str | None = None
    listed_without_files: bool = False
    files: list[FileComparisonEntry] = Field(default_factory=list)


class PreflightCheckEntry(BaseModel):
    """One preflight check; ``skipped`` means it got no answer and did not pass."""

    name: str
    status: Literal["ok", "warn", "fail", "skipped"]
    message: str


class ReleaseJobEntry(BaseModel):
    """One workflow job that a release starts; ``unknown`` means it could not be read."""

    workflow: str
    job: str | None = None
    name: str | None = None
    effect: str
    irreversible: bool | None = None
    condition: str | None = None
    status: Literal["starts", "conditional", "unknown"]


class ReleasePreflightResponse(BaseModel):
    """Blockers and started jobs of a release; the ``rrt release preflight --json`` object."""

    ok: bool
    group: str | None = None
    version: str | None = None
    checks: list[PreflightCheckEntry] = Field(default_factory=list)
    jobs: list[ReleaseJobEntry] = Field(default_factory=list)
    error: str | None = None


class PlanItemEntry(BaseModel):
    """One destination of a release; ``publish`` says whether the tag reaches it."""

    kind: Literal["package", "image", "mcp-registry", "mcpb", "github-release"]
    destination: str
    version: str
    publish: bool
    reason: str


class PlanPinEntry(BaseModel):
    """A pinned version that a bump to the planned version would still move."""

    path: str
    pinned: str
    version: str


class ServerJsonPackageEntry(BaseModel):
    """One ``packages`` entry of the rendered ``server.json``."""

    registry_type: str | None = None
    identifier: str | None = None
    version: str | None = None


class ServerJsonEntry(BaseModel):
    """The version fields of ``server.json`` as the MCP Registry receives them."""

    version: str
    packages: list[ServerJsonPackageEntry] = Field(default_factory=list)


class ReleasePlanResponse(BaseModel):
    """What one tag publishes; the ``rrt release plan --json`` object."""

    ok: bool
    group: str | None = None
    version: str | None = None
    tag: str | None = None
    source_version: str | None = None
    channel: Literal["final", "post", "prerelease", "dev"] | None = None
    is_prerelease: bool = False
    publish: bool = False
    items: list[PlanItemEntry] = Field(default_factory=list)
    oci_tags: list[str] = Field(default_factory=list)
    move_latest: bool = False
    mcp_registry_publish: bool = False
    mcpb_version: str | None = None
    server_json: ServerJsonEntry | None = None
    notes_path: str | None = None
    pins: list[PlanPinEntry] = Field(default_factory=list)
    error: str | None = None


class DistArtifactEntry(BaseModel):
    """The version inside one built file, compared with the release plan."""

    path: str
    kind: Literal["wheel", "sdist", "mcpb", "image", "other"]
    status: Literal["ok", "mismatch", "unreadable", "not-checked"]
    message: str
    found: str | None = None
    expected: str | None = None


class VerifyDistResponse(BaseModel):
    """Built files against the release plan; the ``rrt release verify-dist --json`` object."""

    ok: bool
    directory: str | None = None
    group: str | None = None
    version: str | None = None
    tag: str | None = None
    artifacts: list[DistArtifactEntry] = Field(default_factory=list)
    error: str | None = None


class SyncCheckResponse(BaseModel):
    """Newer upstream package versions available for a version group's tracked package."""

    group: str
    current: str | None = None
    upstream_package: str | None = None
    upstream_provider: str | None = None
    newer_versions: list[str] = Field(default_factory=list)
    error: str | None = None


class FolderViolationEntry(BaseModel):
    """One folder-policy violation."""

    code: str
    path: str
    message: str
    severity: str = "error"


class FolderTargetEntry(BaseModel):
    """Folder check result for one matched target path."""

    rule_name: str
    selector: str
    base_path: str
    ok: bool
    violations: list[FolderViolationEntry] = Field(default_factory=list)


class FolderCheckResponse(BaseModel):
    """Aggregated folder structure policy check results."""

    mode: str
    ok: bool
    violation_count: int
    targets: list[FolderTargetEntry] = Field(default_factory=list)
    error: str | None = None


class ArchFindingEntry(BaseModel):
    """One `rrt arch check` finding, classified against the baseline."""

    kind: str
    id: str
    path: str
    message: str
    status: Literal["new", "baselined", "stale"]


class ArchTemplateEntry(BaseModel):
    """Self-test result for one `.rrt/templates/` kind."""

    kind: str
    ok: bool
    problems: list[str] = Field(default_factory=list)


class ArchCheckResponse(BaseModel):
    """Architecture findings against `.rrt/architecture.baseline.toml`.

    `exit_code` is what `rrt arch check` (plus `rrt arch new --check-templates`
    when requested) would return with the same `strict` setting.
    """

    ok: bool
    exit_code: int
    strict: bool
    root: str | None = None
    baseline: str | None = None
    new_count: int = 0
    baselined_count: int = 0
    stale_count: int = 0
    findings: list[ArchFindingEntry] = Field(default_factory=list)
    templates: list[ArchTemplateEntry] | None = None
    error: str | None = None


class DocsCheckResponse(BaseModel):
    """Docs lockfile (.rrt/docs.lock.toml) drift status and skeleton conformance."""

    is_current: bool
    messages: list[str] = Field(default_factory=list)
    skeleton_issues: list[str] = Field(default_factory=list)
    error: str | None = None


class RawLockData(BaseModel):
    """Passthrough wrapper for arbitrary lock file data."""

    data: dict[str, Any]

    def to_flat(self) -> dict[str, Any]:
        """Return the raw lock data as a flat dict."""
        return self.data


class DirtyEntryModel(BaseModel):
    """One uncommitted path, marked when it matches a generated pattern."""

    status: str
    path: str
    orig_path: str | None = None
    generated: bool = False


class DirtyTreeResult(BaseModel):
    """Result of the dirty-tree check with generated-path awareness."""

    clean: bool
    ignore_generated: bool
    entries: list[DirtyEntryModel] = Field(default_factory=list)
    patterns: list[str] = Field(default_factory=list)
    error: str | None = None


class CommitsSinceResult(BaseModel):
    """Commits in ``<ref>..HEAD`` with excluded pathspecs left out."""

    ref: str
    exclude: list[str] = Field(default_factory=list)
    commits: list[str] = Field(default_factory=list)
    count: int = 0
    error: str | None = None


class LandStepModel(BaseModel):
    """One step of ``rrt_git_land`` and what happened to it."""

    name: str
    command: str
    status: str
    detail: str = ""


class LandResult(BaseModel):
    """Result of ``rrt_git_land`` (preview or applied)."""

    branch: str
    onto: str
    dry_run: bool
    landed: bool = False
    worktree: str | None = None
    steps: list[LandStepModel] = Field(default_factory=list)
    worktrees_before: int | None = None
    worktrees_after: int | None = None
    branches_before: int | None = None
    branches_after: int | None = None
    cwd_removed: bool = False
    notes: list[str] = Field(default_factory=list)
    details: list[str] = Field(default_factory=list)
    error: str | None = None


class MergeCatchUpResult(BaseModel):
    """Result of ``rrt_git_catch_up`` (preview or applied)."""

    base: str | None
    dry_run: bool
    merged: bool = False
    conflicts_resolved: list[str] = Field(default_factory=list)
    refused: list[str] = Field(default_factory=list)
    regenerated: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    commit: str | None = None
    notes: list[str] = Field(default_factory=list)
    error: str | None = None


class GateLineModel(BaseModel):
    """One gate line judged against its expected exit."""

    name: str
    command: str
    exit: int | None = None
    expected_exit: int
    ok: bool
    error: str | None = None
    output_tail: str = ""


class GateRunResult(BaseModel):
    """Result of ``rrt_gate_run``."""

    ok: bool
    dry_run: bool
    lines: list[GateLineModel] = Field(default_factory=list)
    error: str | None = None


class CheckFixModel(BaseModel):
    """The command that cures one finding and the files it rewrites."""

    command: str
    touches: list[str] = Field(default_factory=list)


class TreeBoardBaseModel(BaseModel):
    """How the base commit of the board was resolved.

    ``sha`` is ``None`` when no base could be resolved. ``source`` is ``flag``,
    ``gitlab-mr``, ``github-pr`` or ``merge-base``.
    """

    sha: str | None = None
    source: str | None = None
    default_ref: str | None = None
    default_moved: bool = False


class TreeBoardRowModel(BaseModel):
    """One file the branch adds, removes, renames or regenerates.

    ``from_path`` is the rename source; the CLI's ``--json`` object calls it ``from``.
    """

    group: str
    path: str
    change: str
    from_path: str | None = None
    gate: str
    purpose: str | None = None
    allowed: bool
    reason: str
    fix: CheckFixModel | None = None
    alt_fix: CheckFixModel | None = None
    hint: str | None = None


class TreeBoardResult(BaseModel):
    """Result of ``rrt_tree_board``.

    ``exit_code`` is what ``rrt tree board`` would return with the same ``strict``
    setting. ``error`` is set for an ``error`` or ``base-unreachable`` board.
    """

    status: str
    ok: bool
    strict: bool
    exit_code: int
    head: str | None = None
    base: TreeBoardBaseModel
    counts: dict[str, int] = Field(default_factory=dict)
    rows: list[TreeBoardRowModel] = Field(default_factory=list)
    untracked: list[str] = Field(default_factory=list)
    markdown_first_line: str | None = None
    hint: str | None = None
    error: str | None = None

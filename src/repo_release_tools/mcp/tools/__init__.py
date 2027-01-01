"""Tool registration for the rrt MCP server — structured tool modules.

## Overview

This package houses all rrt **MCP tools** — the callable functions that AI assistants
invoke to inspect and mutate repo state.  Each module corresponds to one functional domain
and exposes a single `register(mcp)` function that attaches its tools to the FastMCP
instance.

`register_tools(mcp)` (the public entry-point in this `__init__`) calls every module
registration in dependency order.

## Tool modules

### `config_tools` → `rrt_config`, `rrt_doctor`

- **`rrt_config`** — Returns the current `[tool.rrt]` configuration as a JSON object.
  When no config is found the tool returns `{"error": "..."}` rather than raising.
- **`rrt_doctor`** — Checks whether the project's automation tooling is wired correctly:
  pre-commit hooks, lefthook, husky, and GitHub Actions workflow files.  Also compares
  the files that ship a release.  Returns a `DoctorResponse` with a `CheckResult` per
  component.

### `lock_tools` → `rrt_health`, `rrt_drift`, `rrt_tree`, `rrt_artifacts`

- **`rrt_health`** — Reads `.rrt/health.lock.toml` and returns all health check entries
  (status, message, updated_at) as a list.
- **`rrt_drift`** — Reads `.rrt/drift.lock.toml` and returns source drift entries.
  Drift indicates that source files have changed since the last `rrt drift update`.
- **`rrt_tree`** — Reads `.rrt/tree.lock.toml` and returns the raw lock plus `summary`
  (schema, entry_count, tree_hash, paths).
- **`rrt_artifacts`** — Reads `.rrt/artifacts.lock.toml` and returns registered artifact
  file metadata (path, description, hash, updated_at).
### `version_tools` → `rrt_version`, `rrt_bump`

- **`rrt_version`** — Returns the current version for each configured version group.
  Safe to call at any time; never modifies files.
- **`rrt_bump`** — Preview or apply a semver bump across all version targets.  Defaults to
  `dry_run=True` for safety; set `dry_run=False` only after the user explicitly confirms.
  Accepts `level` = `"major"`, `"minor"`, `"patch"`, `"alpha"`, `"beta"`, or `"rc"`.
  Optional `base` = `"patch"`, `"minor"`, `"major"`, or `"auto"` picks the core an
  alpha/beta/rc bump targets from a final version, like the CLI's `--base`; omitted, it
  falls back to the group's `prerelease_base` config (default: next patch).
  Optional `scheme` = `"semver"`, `"pep440"`, or `"calver"` names the version grammar,
  like the CLI's `--scheme`; omitted, it falls back to the group's `version_scheme`
  config, which is inferred from the primary target when unset.
  Optional `pin_sync` = true or false updates every pin target or none, like the CLI's
  `--pin-sync` / `--no-pin-sync`; omitted, it falls back to `pin_policy` (default:
  final releases only).

### `validation_tools` → `rrt_validate_branch`, `rrt_validate_commit`

- **`rrt_validate_branch`** — Validates a branch name against the project's configured
  allow-list (conventional branch types + optional `extra_branch_types`).  Returns a
  `BranchValidationResult` with `valid`, `branch`, and an optional `reason` on failure.
- **`rrt_validate_commit`** — Validates a commit subject line against the Conventional
  Commits spec as enforced by rrt's hook.  Returns a `CommitValidationResult`.

### `changelog_tools` → `rrt_changelog`

- **`rrt_changelog`** — Reads `CHANGELOG.md` and returns the entries for a given section
  (default: `"Unreleased"`). Returns a `ChangelogResponse`.

### `git_tools` → `rrt_branch_new`, `rrt_git_dirty_tree`, `rrt_git_commits_since`, `rrt_git_land`, `rrt_git_catch_up`

- **`rrt_branch_new`** — Creates (or previews) a conventional branch from a type + slug.
  Uses rrt branch naming helpers and runs `git checkout -b` when `dry_run=False`.
  Always defaults to `dry_run=True`. Returns a `BranchResult` with the full branch name
  and a suggested commit title.
- **`rrt_git_dirty_tree`** — Lists every dirty path, each marked `generated` when it
  matches `[tool.rrt.git].generated`. Read-only. Returns a `DirtyTreeResult`.
- **`rrt_git_commits_since`** — Lists commits in `<ref>..HEAD` with `exclude` pathspecs
  left out. Read-only. Returns a `CommitsSinceResult`.
- **`rrt_git_land`** — Fast-forwards `onto`, removes the branch's worktree and deletes the
  branch in one call, sharing `plan_land` / `apply_land` with `rrt git land`. Always
  defaults to `dry_run=True`. Returns a `LandResult` with one entry per step.
- **`rrt_git_catch_up`** — Merges the default branch into the current branch and rebuilds
  rrt-owned files inside the merge commit, sharing `plan_catch_up` / `apply_catch_up` with
  `rrt git catch-up`. A conflict rrt cannot resolve aborts the merge and is listed in
  `refused`. Never pushes. Always defaults to `dry_run=True`. Returns a `MergeCatchUpResult`.

### `gate_tools` → `rrt_gate_run`

- **`rrt_gate_run`** — Runs `[[tool.rrt.gates]]` lines and returns `exit`,
  `expected_exit` and `ok` per line. Always defaults to `dry_run=True`, because the lines
  are repository-declared commands. Returns a `GateRunResult`.

### `publish_tools` → `rrt_publish_snapshot`, `rrt_publish_review`

- **`rrt_publish_snapshot`** — Force-pushes a single-commit snapshot of tracked content
  to a secondary remote. Refuses to run when `remote` resolves to the same URL as
  `origin`, or when a git operation (rebase, merge, etc.) is already in progress.
  Always defaults to `dry_run=True`. Returns a `PublishSnapshotResult`. A `target` with
  `history = "keep"` gets one commit on top of its own history. A `target` with
  `require_approval` is only published with the approval of a person. `tree` publishes
  a finished tree that was reviewed.
- **`rrt_publish_review`** — Compares the snapshot of a publish target with its mirror.
  Lists new files, findings without their text, and whether an approval exists.
  `tree` or `commit` reviews a finished tree or a single commit instead.
  Read-only, needs network access, and cannot approve. Returns a `PublishReviewResult`.

### `eol_tools` → `rrt_eol`

- **`rrt_eol`** — Checks host runtime and project minimum versions against EOL policy
  for one or more languages. Read-only — never writes `.rrt/health.lock.toml`. Returns
  an `EolResponse` with one `EolCheckEntry` per host/project check.

### `release_tools` → `rrt_release_check`, `rrt_release_verify`, `rrt_release_preflight`, `rrt_release_plan`, `rrt_verify_dist`

- **`rrt_release_check`** — Validates version targets, pin targets, and changelog files
  for every configured version group. Read-only — never modifies files. Returns a
  `ReleaseCheckResponse` with one `ReleaseGroupCheck` per version group.
- **`rrt_release_verify`** — Asks the package registry once whether a version is
  published. `dist` compares the SHA-256 of built files with the index as well.
  Read-only, needs network access, not idempotent. Returns a
  `ReleaseVerifyResponse` that keeps "not found" apart from "unreachable".
- **`rrt_release_preflight`** — Compares the version with the newest draft release and
  checks the release branch, the watched workflows and the registry. Read-only, needs
  network access, not idempotent. Returns a `ReleasePreflightResponse`; without a GitHub
  token its GitHub checks are `skipped`. A project on GitLab is asked there.
- **`rrt_release_plan`** — Lists what a release tag publishes: package, image tags, MCP
  Registry entry, `.mcpb` bundle and GitHub release. Read-only and offline. Returns a
  `ReleasePlanResponse` with one `PlanItemEntry` per destination.
- **`rrt_verify_dist`** — Compares the version inside built files with the release plan.
  Read-only and offline; every path stays inside the repository. `require` names kinds
  that must be there. Returns a
  `VerifyDistResponse` with one `DistArtifactEntry` per file.

### `sync_tools` → `rrt_sync_check`

- **`rrt_sync_check`** — Lists upstream package versions newer than the current project
  version for a version group's `[tool.rrt.upstream]` package. Read-only — never applies
  a bump. Requires network access to the configured registry; not idempotent since new
  upstream releases can appear between calls.

### `folder_tools` → `rrt_folder_check`

- **`rrt_folder_check`** — Validates the repository folder structure against
  `[tool.rrt.folders]` policy or named built-in templates. Read-only — never scaffolds
  files. Returns a `FolderCheckResponse` with one `FolderTargetEntry` per matched target.

### `docs_tools` → `rrt_docs_check`

- **`rrt_docs_check`** — Checks whether `.rrt/docs.lock.toml` is current against
  source-owned docs. Read-only — never regenerates or writes files. Returns a
  `DocsCheckResponse` with `is_current` and any drift `messages`.

### `arch_tools` → `rrt_arch_check`

- **`rrt_arch_check`** — Checks the tree against `[tool.rrt.architecture]` and
  `.rrt/architecture.baseline.toml`, optionally self-testing `.rrt/templates/` kinds.
  Read-only — never writes the baseline or renders a template. Returns an
  `ArchCheckResponse` with one `ArchFindingEntry` per finding (`new`, `baselined`, `stale`).

### `tree_tools` → `rrt_tree_board`

- **`rrt_tree_board`** — Lists the files the branch adds, removes or renames, each with its
  gate, reason and the fix command for a failing one. Read-only — never writes
  `.rrt/gates.toml`; `rrt tree declare` stays CLI-only. Shares `run_board` with
  `rrt tree board`. Returns a `TreeBoardResult` with one `TreeBoardRowModel` per file.

## Response conventions

All tools return Pydantic models (see `mcp.models`) serialised to JSON by FastMCP.
Tools that can fail return an `error` field rather than raising an exception, so the
AI assistant can report the failure gracefully without a tool error traceback.

All mutating tools (`rrt_bump`, `rrt_branch_new`, `rrt_publish_snapshot`,
`rrt_git_land`, `rrt_git_catch_up`, `rrt_gate_run`) default to `dry_run=True`.

## Adding a new tool module

1. Create `src/repo_release_tools/mcp/tools/my_tools.py` with a `register(mcp)` function.
2. Import and call it in `register_tools()` here.
3. Add corresponding tests in `tests/mcp/test_tools.py`.
"""

from __future__ import annotations

from fastmcp import FastMCP

from .arch_tools import register as register_arch
from .changelog_tools import register as register_changelog
from .config_tools import register as register_config
from .docs_tools import register as register_docs
from .eol_tools import register as register_eol
from .folder_tools import register as register_folder
from .gate_tools import register as register_gate
from .git_tools import register as register_git
from .lock_tools import register as register_locks
from .publish_tools import register as register_publish
from .release_tools import register as register_release
from .sync_tools import register as register_sync
from .tree_tools import register as register_tree
from .validation_tools import register as register_validation
from .version_tools import register as register_version


def register_tools(mcp: FastMCP) -> None:
    """Register all rrt tools on the given FastMCP instance."""
    register_config(mcp)
    register_locks(mcp)
    register_version(mcp)
    register_validation(mcp)
    register_changelog(mcp)
    register_git(mcp)
    register_publish(mcp)
    register_eol(mcp)
    register_release(mcp)
    register_sync(mcp)
    register_folder(mcp)
    register_docs(mcp)
    register_arch(mcp)
    register_gate(mcp)
    register_tree(mcp)

## [Unreleased]

## [2.3.0] - 2027-01-01
### Added
- **publish**: keep the file list and search rules in a private rules_file
- **publish**: publish a finished tree that was reviewed with publish-snapshot --tree
- **publish**: ask for approval of every changed file with require_approval_for_changes

### Changed
- **publish**: a finished tree always needs an approval, because its message and identity are new, and approvals of `--tree` reviews recorded by 2.2 may no longer count

### Fixed
- **publish**: show a waiting tree on the review page and keep approvals after a publish
- **publish**: close ways past the review of a finished tree and the rules file

## [2.2.0] - 2026-12-30
### Added
- **publish**: add `include` to a publish target, so that a new file stays private until it is named
- **publish**: add `history = "keep"`, which adds a commit to the mirror instead of replacing its history and names the source commit in a trailer
- **publish**: review a finished tree or a single commit with `publish-review --tree` and `--commit`, and approve single files with `--file`
- **publish**: search archives, notebooks, images and PDF files with the content rules
- **release**: compare the SHA-256 of built files with the index in `rrt release verify --dist`
- **release**: add `--require` to `rrt release verify-dist`, which fails when a wheel, sdist or bundle is missing
- **release**: read upcoming releases and pipelines from GitLab in `rrt release preflight`
- **release**: add `tag_spelling` to name a pre-release tag `v1.2.0rc1` or `v1.2.0-rc.1`
- **ci-version**: number development versions by commit time with `--dev-number commit-time`
- **tree**: filter the shown tree with `--only` and `--exclude`
- **version**: add `citation_cff`, `codemeta_json` and `zenodo_json` targets, which change version and date

### Changed
- **bump**: run `uv lock` instead of `uv lock -U` by default, so a bump no longer upgrades dependencies
- **bump**: write `package.json` and `Cargo.toml` in the SemVer spelling, unless `ci_format` is `pep440`
- **tree**: `rrt-hooks lock-merge` refuses a missing or old merge base, because deleted paths came back without it
- **publish**: approvals recorded by 2.1 no longer count, because the digest covers more

### Fixed
- **bump**: write `0.2.0a3` instead of `0.2.0-alpha.3` when `version_scheme` is `pep440`
- **publish**: leave the snapshot commit out of `rrt git backport-from-target`

## [2.1.0] - 2026-12-30
### Added
- **version**: add a package_lock_json version target
- **config**: add the mcp-server preset and detect an MCP server.json
- **release**: list the workflow jobs that a release starts in rrt release preflight
- **release**: report disagreeing versions, server.json fields and image labels in rrt release check and rrt doctor
- **release**: add rrt release plan and verify-dist to show and check what a tag publishes
- **publish**: require a person's approval before a snapshot becomes public
- **pins**: report a pin target that matches nothing at all
- **version**: add an mcpb_manifest version target
- **config**: add the release table for registry, package and watched workflows
- **mcp**: add rrt_release_verify and rrt_release_preflight
- **release**: add rrt release preflight
- **release**: add rrt release verify
- **bump**: follow pin_policy and add --pin-sync
- **pins**: add the pin_policy config key

### Fixed
- **mcp**: start the MCP server of the same version from the .mcpb bundle
- **publish**: apply excludes to non-ASCII file names and from subdirectories
- **publish**: refuse to publish uncommitted changes
- **publish**: honor the exclude list of a publish target
- **bump**: check the files of the base branch before the bump
- **version**: render each server.json field in its own format
- close review findings on pins, locks and image tags
- **bump**: keep the .rrt locks current across a bump
- **bump**: announce when a changelog section is generated
- **mcp**: survive a process that exits at the rrt_init_run timeout
- **pins**: replace the full pinned version including its suffix

### Changed
- **publish**: build snapshots without a checkout, so commit hooks no longer run on them

## [2.0.0] - 2026-12-11
### Breaking Changes
- **tree**: `.rrt/tree.lock.toml` uses schema 2: git-tracked leaf paths only, hash-ordered, no timestamps or totals. rrt 1.x cannot read it, so every clone and CI job needs rrt 2.0
- **tree**: the lock lists symlinks as leaves and leaves out untracked files and implied parent directories, so the first `rrt tree --snapshot` rewrites most of the file
- **docs**: `.rrt/docs_map.lock.toml` is retired. `rrt docs map --check` compares the target files directly, and `[tool.rrt.docs.map].lock_file` is accepted but ignored
- **migration**: upgrade rrt to 2.0 everywhere, run `rrt tree --snapshot` on the default branch and merge it into open branches, then `git rm .rrt/docs_map.lock.toml`. Optionally add `.rrt/tree.lock.toml merge=rrt-tree-lock` to `.gitattributes` and register the driver per clone: `git config merge.rrt-tree-lock.driver "rrt-hooks lock-merge %O %A %B %P"`

### Fixed
- **tree**: list a symlink as a leaf and report unreadable drift and artifact files as errors
- **tree**: keep tracked names that are not valid UTF-8 from breaking the tree lock
- **cli**: report a lock file with merge conflict markers as a failed check with a fix instead of a traceback
- **docs**: settle nested docs map files in one run and stop reporting drift that `on_conflict = "skip"` cannot fix

### Added
- **git**: add `rrt git catch-up`, which previews merging the default branch and with `--apply` merges it and regenerates rrt-owned files in the merge commit; MCP `rrt_git_catch_up` previews by default
- **hooks**: add the advisory `rrt-tree-board` hook, the `check-tree-board` Action input and the read-only MCP tool `rrt_tree_board`
- **tree**: add `rrt tree declare` and the hash-ordered `.rrt/gates.toml` for files that sit outside every gate
- **tree**: add `rrt tree board`, which lists the files a branch adds, removes or moves against the declared gates as text, `--json` or `--markdown`, with `--strict` for CI
- **tree**: store only git-tracked leaf paths in `.rrt/tree.lock.toml`, one per line in path-hash order with no timestamps, rewritten only when the paths change
- **hooks**: add the `rrt-tree-update` hook and an optional `rrt-hooks lock-merge` git merge driver for the tree lock, plus `check-tree` and `check-docs-map` Action inputs
- **docs**: `rrt docs map --check` compares each generated block with its target file, so `.rrt/docs_map.lock.toml` is no longer read or written
- **docs**: `rrt docs map` draws README trees from git-tracked paths and strips the block from purpose files outside every target directory
- **cli**: failing `--check` runs of `rrt tree`, `rrt artifacts`, `rrt drift`, `rrt doctor` and `rrt docs map` print one `Fix:` line and accept `--json`
- **git**: add `rrt git generated` to list the paths rrt owns
- **mcp**: show tree lock entry counts and hashes from the schema-aware lock summary

## [1.20.0] - 2026-11-10
### Added
- **config**: typed `[[tool.rrt.commit_types]]` and `[[tool.rrt.branch_types]]` definitions (description, changelog section, changelog_required, bump impact, allowed commit types per branch type, slug policy); built-in types can be overridden field by field and `extra_*` lists stay as shorthand
- **hooks**: commit-msg rejects a commit type the current branch type does not allow; errors list each type with its description; `check-commit-subject --branch` and MCP `rrt_validate_commit(branch=...)` apply the same restriction
- **config**: `rrt config` lists every resolved commit and branch type
- **arch**: `rrt arch check [--strict]`, `rrt arch baseline` and `rrt arch new` check and scaffold a declared `[tool.rrt.architecture]` skeleton: units, roles, layers, required files, Python layer imports read with `ast`, import-linter `layers-sync`, a shrink-only `.rrt/architecture.baseline.toml`, and `string.Template` kinds under `.rrt/templates/`
- **arch**: `rrt-arch-check` pre-commit hook (`rrt-hooks arch-check [--check-templates] [--root PATH]`) and read-only MCP tool `rrt_arch_check`, which classifies each finding as new, baselined or stale

### Fixed
- **hooks**: require exactly one space after the colon and none before it in commit subjects (`feat:x` and `feat : x` were accepted); changelog and bump history parsing stay lenient
- **changelog**: apply `extra_section_map` and custom commit types when rendering the changelog and `[Unreleased]` (custom-type commits were dropped)
- **branch**: `rrt branch new`, `rrt git commit` and MCP `rrt_branch_new` accept the repository's custom types, as the hooks do
- **hooks**: accept the Revert "…" and Reapply "…" subjects that git revert writes
- **hooks**: accept release branches from every version group's release_branch template, with SemVer, PEP 440 or CalVer versions
- **docs**: `rrt docs map` and the `docs-map-update` / `docs-map-check` hooks work with the default relative root (they failed with `is not in the subpath of '.'`)

## [1.19.0] - 2026-11-08
### Fixed
- **hooks**: honour extra_commit_types in commit-msg, check-commit-subject and MCP rrt_validate_commit
- **version**: add prerelease_base config, rrt bump --base and MCP rrt_bump base (patch|minor|major|auto)
- **version**: start alpha/beta/rc from a final version on the next patch (1.0.0 -> 1.0.1-rc.1, was 1.0.0-rc.1)
- **version**: make the Action detect-version step call rrt ci-version compute
- **version**: make workspace bump exit 1 cleanly on invalid bumps and accept release
- **version**: resolve the latest tag per tag_prefix by version precedence
- **version**: sort pre-releases by SemVer 2.0 precedence (rc.2 < rc.10)

### Added
- **mcp**: add rrt_git_land, rrt_git_dirty_tree, rrt_git_commits_since, rrt_gate_run
- **gate**: add rrt gate run for check lines with expected exits
- **git**: add rrt git land — fast-forward, remove worktree, delete branch
- **git**: add rrt git commits-since with --exclude pathspecs
- **git**: check-dirty-tree --ignore-generated on rrt git and rrt-hooks
- **config**: add [tool.rrt.git].generated and [[tool.rrt.gates]]
- **git**: add checked worktree, dirty-entry and commits-since primitives

### Documentation
- **git**: document land, commits-since, generated paths and exit-code hazards

## [1.18.0] - 2026-09-21
### Added
- **docs**: enforce the published-docstring skeleton
- **docs**: publish fields, artifacts and docs topic pages
- **docs**: widen generated-page validation to every topic page
- **docs**: add unwired docstring skeleton validator

### Fixed
- **docs**: extract SOURCE_OWNED_TOPIC_DOCS via AST, not regex
- **docs**: make publisher H1 detection fence-aware

### Changed
- **commands**: make __doc__ canonical for bump and sync
- **docs**: drop the orphaned INDEX_DOC

### Documentation
- record the published-docstring skeleton contract
- conform published docstrings to the skeleton

## [1.17.1] - 2026-08-30

### Fixed
- MCP Registry publish 403: `server.json` name, the README `mcp-name` marker, and the Dockerfile `io.modelcontextprotocol.server.name` label used the wrong namespace casing (`io.github.anselmoo`); corrected to the registry-required `io.github.Anselmoo` to match the GitHub OIDC repository-owner claim exactly

## [1.17.0] - 2026-08-30

_No notable changes recorded._

## [1.16.0] - 2026-08-23
### Added
- **mcp**: mirror the artifact-protection lens
- **doctor**: add artifact-protection lens
- **config**: add [tool.rrt.artifact_protection]
- **tools**: scan CI config for cross-pipeline artifact fetches

### Fixed
- **version**: address Copilot review findings on PR #233
- **version**: reconcile SemVer bump semantics with PEP 440 publishability
- **tools**: anchor GitHub artifact-fetch scan to the step's list-item boundary
- **doctor**: close artifact-protection false negatives found in final review
- **doctor**: emit valid TOML for GitHub fetches and surface stale entries alongside failures
- **mcp**: correct CLI invocations and overclaims flagged by code review
- **mcp**: make the MCP server instructions and tool metadata trigger-shaped

### Documentation
- **mcp**: document when to reach for the MCP server over the CLI

### Documentation
- **doctor**: correct artifact-protection scan scope and lead with the failure
- document the artifact-protection lens

## [1.15.0] - 2026-08-13
### Added
- add content assertions to folder check templates (#198)
- add AI-agent-optimized PR and issue templates

### Documentation
- point Claude at the PR/issue templates in CLAUDE.md

### Fixed
- resolve PR review findings in agent templates

### Changed
- collapse version target read/write dispatch into a shared table (#210)
- consolidate dry-run flag into shared helper (#207)
- extract shared install-family logic into `_install_shared.py` (#208)
- harmonize config-load error handling, dedupe test repo fixtures, and route `sync_cmd.py` dry-run output through `DryRunPrinter`

## [1.14.1] - 2026-07-30

### Added
- **bump,tag**: support comma-separated --group batches and {group} prefix token (#192)
- **git**: add backport-from-target; fix(artifacts): guard vacuous check pass (#184)
- **fields**: support Markdown/MDX/RST anchor targets via existing inject primitive (#183)

## [1.14.0] - 2026-07-17

### Added
- enhance project configuration options
- add rrt fields command for field-level manifest sync (#179)

## [1.13.1] - 2026-07-16

### Fixed
- **bump**: resolve changelog mode from the resolved group, not the ambiguous config (#176)

## [1.13.0] - 2026-07-12

### Added
- **release**: warn on pin_target version drift in release check (#171)

### Fixed
- **release,mcp,docs**: polish pass on docs/MCP surface after publish-snapshot rollout (#170)
- **git**: force-remove excluded paths on orphan snapshot branch (#165) (#166)

## [1.12.0] - 2026-07-11
### Breaking Changes
- remove hooks.py legacy compat shim
- remove docs/markdown.py legacy compat shim

### Fixed
- **action**: use env-var indirection for `verbose` and `changelog-file` Action inputs instead of interpolating them directly into shell script text (SEC-001)
- **action**: correct the changelog-status grep so a populated `[Unreleased]` section is classified `dirty` instead of always falling through to `clean` (D8)
- **action**: build the `health-summary` output with `jq -nc` instead of string interpolation, preventing a `"` in the detected version from corrupting the JSON output (SEC-006)
- **mcp**: require a bearer token (`--auth-token` / `RRT_MCP_AUTH_TOKEN`) for the MCP server's `--transport http` mode, refusing to start an unauthenticated HTTP listener; `stdio` transport is unaffected (SEC-002)

## [1.11.2] - 2026-07-10
### Added
- Add exclude glob patterns to publish-snapshot targets and CLI flag
- Publish rrt-publish-snapshot pre-commit hook (manual stage)
- Add dedicated publish-snapshot GitHub composite action

## [1.11.1] - 2026-07-09

### Fixed
- **git**: make publish-snapshot's protected remote configurable (#136)
- **docs**: fix header layout collapse, missing favicon, and dead design tokens (#134)

### Documentation
- migrate Jekyll to Astro Starlight, port Reto design system (#130)

## [1.11.0] - 2026-07-05
### Added
- Add `rrt git publish-snapshot` to force-push a single-commit snapshot of tracked content to a secondary remote
- Refuse `publish-snapshot` when `--remote` resolves to the same URL as `origin`, normalized across URL forms
- Require `--yes-i-know-this-overwrites-remote-history` before `publish-snapshot` runs beyond a `--dry-run` preview
- Support `[tool.rrt.publish_targets.<name>]` config entries for `publish-snapshot` remote/branch/message defaults
- Add `rrt_publish_snapshot` MCP tool mirroring the CLI command's origin-equality safety guard

## [1.10.1] - 2026-06-26

### Added
- publish rrt-tag-check hook (pre-push)
- publish rrt-changelog-lint hook (pre-commit, hard-fail)
- publish rrt-config-validate and config-reference hooks
- add rrt-hooks config-validate and config-reference-check
- add 'rrt config reference' command and generate docs/rrt-config-reference.toml
- add schema-to-TOML config reference generator
- add rrt sync --bump mirror orchestration (commit/tag/dry-run)
- add [tool.rrt.upstream] commit_message config field
- add rrt-hooks sync wrapper, rrt-sync manifest entry, and upstream schema
- add rrt sync command for multi-provider version discovery
- parse and validate [tool.rrt.upstream] config
- add multi-provider version fetcher (npm, nuget, crates, packagist)
- add PyPI version fetcher (stdlib HTTP)
- add Version.sort_key and newer_versions helper
- publish rrt-tree-check, rrt-drift-check, and rrt-changelog-postcorrect hooks
- add rrt-hooks drift-check subcommand
- add rrt-hooks tree-check subcommand
- add check-artifacts input to GitHub Action
- add check-folder input to GitHub Action

### Fixed
- validate upstream commit_message template in rrt sync --bump
- remove double [DRY RUN] prefix in config reference dry-run header
- emit scalars before tables in config reference (correct TOML nesting)
- handle invalid --group in rrt sync with clean exit

### Changed
- move config-reference auto-update to a repo-local hook
- extract apply_version helper for bump and sync reuse
- import PROVIDERS as single source of truth for upstream validation
- remove unused _PROVIDERS set in sync providers

### Documentation
- document config-validate, config-reference, changelog-lint, and tag-check hooks
- migrate prose into source — hooks, bump, release, sync, action
- clarify pin_target_missing scope and remove misleading workspace bump note
- add dedicated rrt release check section to repo-health
- document kind='pattern' targets, pin_target_missing, and version_groups

## [1.10.0] - 2026-06-25

### Added
- pattern version target (#107)

## [1.9.1] - 2026-06-22
### Added

- `rrt release repair` — fix or recreate a release branch after a polluted PR. Verify mode (`rrt release repair`) walks every version target, pin target, and `[VERSION]`/`[Unreleased]` section and prints drift; `--yes` rewrites the drifted files and commits `chore(release): repair v{ver}`. Recreate mode (`--from BASE --yes`) rewinds the current branch to `BASE`, restores the `[VERSION]` body from HEAD (or `--changelog-from PATH`), and replays the bump as a single `chore: bump version to v{ver}` commit. Safety: writes a `repair/backup/<branch>-<ts>` ref before any destructive operation, refuses when the working tree is dirty or the branch is ahead of `origin/<branch>` (use `--force-allow-pushed`), and supports a `--hotfix` mode that implies `--yes` and tags the commit as `chore(release): repair v{ver}` for express recovery.
- `clear_unreleased_section(content, fmt)` public helper in `changelog.py` — removes every entry under `[Unreleased]` while keeping the header. Used by `rrt release repair` for the `changelog_unreleased_dirty` drift case.

### Fixed

- `rrt release repair` no longer aborts when a pin file exists but its configured pattern does not match. Both `_recreate` and `_apply_drift_fixes` now guard pin rewrites with `search_pattern`, mirroring the drift-detection rule and matching the verify-mode "no-match is not drift" policy.
- `rrt release repair` no longer duplicates the `[VERSION]` section when fixing `changelog_unreleased_dirty` drift. The two changelog drift kinds now take distinct fix paths: `changelog_missing_section` stamps a new section from the resolved body; `changelog_unreleased_dirty` clears `[Unreleased]` via the new `clear_unreleased_section` helper without touching the already-promoted versioned section below.
- `rrt release repair --yes` (verify+fix mode) now refuses to apply when the changelog lacks a `[VERSION]` section and no `--changelog-from PATH` was provided, instead of silently writing an empty release section and dropping the intended notes. The refuse message mirrors recreate mode's safety guard.

## [1.9.0] - 2026-06-10
### Added

- `rrt release notes --version VERSION` and `rrt release notes --latest-released` so CI release jobs can emit notes for the just-promoted section after `rrt bump`. Closes the failure mode where a tag-triggered release job ran `release notes` against an already-empty `[Unreleased]` section.
- `rrt release notes --output PATH` writes the rendered body to a file instead of stdout.
- `rrt tree PATH` positional argument as an ergonomic shorthand for `--root PATH`; the positional wins when both are given.
- `rrt tree --format json` emits a deterministic nested document with `name`, `is_dir`, `path`, and `children`.
- `rrt tree --format flat` emits one POSIX path per line and pairs with `--dirs-only` to render a pure folder skeleton for prompts.
- `rrt tree --absolute` switches `json` and `flat` outputs to absolute paths.
- `rrt tree --output PATH` writes the rendered tree to a file instead of stdout (warnings still surface on the printer).
- `rrt tree --fix-empty-dirs` gains a `git-rm` resolution action that stages the removal via `git rm -rf`, plus an `--auto-resolve {gitkeep,delete,hard,git-rm}` flag for unattended runs.
- `rrt project info` reads `name`, `version`, `description`, `authors`, `license`, and `urls` from `pyproject.toml`, `Cargo.toml`, or `package.json`. Supports `--format {text,json}`, `--key KEY`, and `--output PATH`.
- `rrt mcp tool new <name>` scaffolds a starter `mcp/tools/<name>_tools.py` mirroring the existing register pattern; supports `--title`, `--description`, `--into`, `--dry-run`, and `--force`.

### Changed

- `rrt release notes` empty-section error now names the requested section so CI logs make the failure obvious.

## [1.8.3] - 2026-06-06

### Added
- introduce obsolete status for hook-manager integrations and update related messaging (#95)

## [1.8.2] - 2026-06-05

### Added
- support incremental changelog strategy (#93)

## [1.8.1] - 2026-06-02

### Fixed
- readme banner reto style (#91)

## [1.8.0] - 2026-06-02
### Added

- `rrt tree --strict-empty-dirs` flag that exits 1 when untrackable empty
  directories are present (git cannot track empty directories, so these cause
  local/CI manifest drift).
- `rrt tree --fix-empty-dirs` interactive mode that adds `.gitkeep` or removes
  empty directories. Supports `--dry-run` and `--yes`.
- `phantom_empty_dirs` counter persisted in `.rrt/tree.lock.toml [snapshot]`
  for drift diagnostics.

### Changed

- `rrt tree` no longer warns about directories that already contain `.gitkeep`;
  the warning is reserved for truly untrackable empty directories.
- CI workflows now invoke `rrt tree --check --strict --strict-empty-dirs`
  so phantom-empty-dir drift fails fast in PRs.

## [1.7.0] - 2026-05-26

### Added
- **mcp**: rich Prefab UI dashboards, GenerativeUI, init form, and docs (#78)
- **docs**: add version-release documentation and implement format re… (#76)
- add artifacts integrity tracking with UI layer migration (#74)

### Fixed
- update documentation and commands to include generated-asset handling in bump process (#80)
- badge links in README.md (#79)
- tree lock (#77)
- add artifacts snapshot to resolve strict artifacts check failure
- add tree snapshot to resolve strict tree check failure
- add health snapshot to resolve strict doctor check failure (#75)

### Documentation
- add Husky v9 support to hooks.md alongside pre-commit and Lefthook (#72)

## [1.6.2] - 2026-05-20

### Added
- enhance PNG assets and improve banner rendering in banner.py (#70)

## [1.6.1] - 2026-05-19

### Added
- update and replace banner assets

### Documentation
- update ascii art (#68)

## [1.6.0] - 2026-05-18

### Added
- Enhance documentation generation and management features (#64)
- expand release workflow tooling (#63)
- **docs**: shell-language extraction (bash/fish/powershell), API index command, and extractor refactors (#62)

### Documentation
- repo injector (#61)

## [1.5.0] - 2026-05-13

### Added
- finalize hook and workspace automation updates (#58)

## [1.4.0] - 2026-05-10

### Added
- enhance documentation and add docstring checks (#55)

### Fixed
- docs minimum length (#56)

## [1.3.0] - 2026-05-08

### Added
- Enhance coverage instructions and add folder configuration tests (#52)

### Documentation
- fix all legacy H1 headers and add Jekyll frontmatter for consistent naming (#53)

## [1.2.0] - 2026-05-05
### Added
- `rrt eol` command and `rrt-hooks check-eol` hook for tracking language end-of-life (Python, Go, Node.js, Rust)
- `[tool.rrt.eol]` config block with `languages`, `warn_days`, `error_days`, `fetch_live`, `allow_eol`, and per-cycle `overrides`
- `rrt-eol-check` pre-commit hook definition and `check-eol` GitHub Action input
- EOL status integrated into `rrt doctor` when `[tool.rrt.eol]` is configured

### Changed
- `git.py` module docstring now documents all 11 workflow patterns and full command surface

## [1.1.0] - 2026-04-28

### Added
- Enhance CLI help and add mastery skill (#35)
- Add repo-release-tools CLI skill installation and evaluation features (#34)

## [1.0.0] - 2026-04-20

### Added
- enhance progress line handling with clear and overwrite functionalityru (#32)
- implement shared progress line and spinner updates for version bump and CI commands (#31)
- Add comprehensive tests for branch management and versioning features (#29)

### Fixed
- changelog squash (#30)

## [0.1.10] - 2026-04-19

### Added
- add --force option to bump command for resetting existing release branches (#26)
- enhance changelog management with unreleased section handling and coverage reporting (#24)

## [0.1.9] - 2026-04-18

### Added
- enhance glyph rendering with support for rounded and bold box styles, and improve terminal detection (#19)
- add support for python_version and go_version target kinds with… (#17)

## [0.1.8] - 2026-04-18

### Added
- add support for custom branch types and enhance validation for bot branches (#15)
- post-correction mode for changelog hook after squash merges (#13)

# Changelog

## [0.1.7] - 2026-04-06

### Added
- richer terminal glyph helpers, including table and boxed-rendering helpers
  plus tree and progress glyph groups in the shared registry
- shared display-width and right-padding utilities for terminal-safe alignment

### Changed
- panel rendering now keeps title, rows, separators, and borders at consistent
  width for branch and release summaries
- docs examples now reference `v0.1.7`

## [0.1.6] - 2026-04-05

### Added
- `rrt git` workflow commands for status, log, doctor, sync, move, commit,
  commit-all, squash-local, undo-safe, rebootstrap, and dirty-tree checks
- reusable dirty-tree enforcement through `rrt-hooks check-dirty-tree` and an
  optional GitHub Action input
- a dedicated glyph registry for compact Git and diff rendering in terminal
  output

### Changed
- CLI output now uses compact Git summaries and typed worktree entries for
  status-oriented commands
- documentation now includes a dedicated Git workflow page and a fuller
  `rrt git` command reference

"""Validate the core automation health of the resolved rrt configuration.

## Overview

`rrt doctor` is the basics-first repository health check. It focuses on the
shared automation wiring around the resolved configuration — local hooks, CI
workflows, and guidance to the feature-specific checks that own deeper policy
validation.

## What it checks

The command checks the automation surfaces that tell you whether repository
basics are wired correctly:

- `.pre-commit-config.yaml` when present
- `lefthook.yml` when present
- `.husky/*` hook scripts when present
- `.github/workflows/*.yml` / `.yaml` when present
- CI config for cross-pipeline artifact fetches, cross-checked against
  `[tool.rrt.artifact_protection]` — see [Artifact protection](#artifact-protection)
  below
- the files that ship a release, when a version group has more than one version
  target or an MCP Registry `server.json` (see [Distribution](#distribution))

The checks are intentionally light-touch: they verify presence, readability,
and whether the file appears to reference repo-release-tools policy checks.
They do **not** replace the deeper feature validators.

## Distribution

One release names its version in several files. This check fails when they disagree.
It compares the version targets of each group, the fields of `server.json`, and the
server name label in the Dockerfile. `rrt release check` runs the same comparison and
describes the rules.

The check is absent when there is nothing to compare. A health lock from an older rrt
does not know it. `rrt doctor --check` then reports it only if it finds a problem.

## Artifact protection

Some CI jobs fetch a build artifact produced by a *different* pipeline run.
A docs job might pull a report built by an earlier release pipeline. That
dependency lives only in the *consuming* job's config, never on the artifact
itself. Nothing on the forge side can infer that it exists, so a storage
cleanup or retention policy has no way to know the artifact is still needed.
When the artifact expires, the consuming job breaks.

Degrading gracefully is not the safer outcome. A consumer that skips the
missing artifact and carries on hides the broken dependency instead of
surfacing it. Graceful degradation and silent breakage are the same failure
underneath, only harder to notice.

`rrt doctor` closes this gap. It scans CI config for **cross-pipeline
artifact fetches**, meaning steps that download an artifact built by a
different pipeline run. Each fetch is cross-checked against an optional
`[tool.rrt.artifact_protection]` declaration, where `consumed_by` records
the CI file that performs the fetch.

This is unrelated to `rrt artifacts`. That feature tracks content-addressed
integrity of generated files kept in the repo, and only shares a name
fragment.

The scanner recognizes two forms:

- GitLab `.../jobs/artifacts/<ref>/raw/<path>?job=<name>` URLs. These match
  in **every** CI file the scanner reads: `.gitlab-ci.yml`, any
  `.gitlab/**/*.yml` or `*.yaml` file, and also `.github/workflows/*.yml`
  or `*.yaml`. The `.gitlab/` tree is scanned recursively, because GitLab's
  `include: local:` accepts any filename in any subdirectory. Covering
  GitHub files is deliberate. A job running on GitHub Actions can still
  `curl` an artifact out of a GitLab instance, and scoping the check to
  `.gitlab*` files would make that fetch invisible. One physical line can
  carry several fetches, as in chained `curl ... && curl ...` commands.
  Every fetch on the line is found, not just the first.
- GitHub Actions `actions/download-artifact@…` steps carrying `run-id:` in
  `.github/workflows/*.yml` or `*.yaml`. Same-pipeline downloads omit
  `run-id` and are ignored, because they are not cross-pipeline. A step
  with `run-id:` but no `name:` is still recorded. That is standard GitHub
  usage meaning "download every artifact from this run", and it is common
  in publish and release jobs. See "Download-all fetches" below. GitLab's
  same-pipeline equivalent is out of scope for the same reason. A job
  declaring `needs: [other_job]` with `artifacts: true` pulls output from
  the *same* pipeline run. Those artifacts are never at risk from a
  retention cleanup of *other* pipelines, so the scanner does not look for
  `needs:` at all.

Declare what each fetch is allowed to depend on:

```toml
[tool.rrt.artifact_protection]
protected_refs = ["main"]  # reserved: parsed but not yet enforced, see below

[[tool.rrt.artifact_protection.consumed]]
job = "build:report_html"
ref = "main"
artifacts = ["public/report.html"]
consumed_by = [".gitlab/65-docs.yml"]
reason = "Docs pipeline embeds the report built by this job."
```

`protected_refs` above is shown for illustration only. It is parsed and
validated, but no check reads it yet. Do not rely on it to protect `main`.
See "`protected_refs` is reserved, not yet enforced" below.

Each `consumed` entry uses five fields. `job` and `ref` identify the fetch,
as described under "Matching" below. `artifacts` lists the paths the fetch
may pull. `consumed_by` names the CI files that perform the fetch. `reason`
records why the dependency exists. The last two are documentation only, and
nothing in the check validates them. Matching uses `job`, `ref`, and `path`
when known.

The check fails when a scanned fetch has no matching `consumed` entry. The
failure message names the CI file and line. It also prints a ready-to-paste
`[[tool.rrt.artifact_protection.consumed]]` block.

The check warns without failing when a `consumed` entry matches no scanned
fetch. A stale declaration protects nothing real, and trains people to
ignore the check. Both directions can be reported together in one run.

When no cross-pipeline fetches are found and no
`[tool.rrt.artifact_protection]` block is configured, the check is a soft
warning rather than a failure. There is nothing to protect yet.

### Matching: `(job, ref)`, plus `path` when known

A fetch is declared only when a `consumed` entry matches on **both** `job`
and `ref`. Matching on `job` alone is not enough. One correctly-filled entry
would then mask an unrelated, undeclared fetch that merely shares its job
string. Generic names such as `build`, `report`, `dist` and `coverage` are
common. GitLab's `job` holds a job name while GitHub's holds an artifact
name, so two namespaces share a single match field.

Neither `job` nor `ref` is ever split, lowercased, or otherwise normalized.
Job names may legitimately contain colons. For example,
`build:report_html:bundle` is a distinct job from `build:report_html`.

When the fetch's `path` is known, the matched entry's `artifacts` list must
also contain that exact path. Otherwise the fetch still counts as
undeclared. GitLab always sets `path`. Declaring that job X at ref Y
protects artifacts `[a, b]` must not silently cover a fetch of a *different*
artifact `c` from that same job and ref.

GitHub Actions `download-artifact` exposes no per-file path, so `path` is
always `None`. For GitHub fetches the check degrades to `(job, ref)` only.
That is the best available signal for that provider.

### GitHub vs. GitLab: `job` means different things

`job` is part of the join key, but what it identifies depends on the
provider:

- **GitLab** — the real job name, taken from the fetch URL's `?job=`
  parameter.
- **GitHub Actions** — `actions/download-artifact` exposes no job identifier
  at all, so the scanner records the artifact's `name:` field instead.

When you write a `consumed` entry for a GitHub Actions fetch, put the
**artifact name** in `job`, not a job or workflow name — otherwise the entry
will never match, and `rrt doctor` will keep reporting the fetch as
undeclared no matter what you write in `job`.

### Download-all fetches (no `name:`)

`actions/download-artifact` with `run-id:` but no `name:` downloads **every**
artifact produced by that run — a common pattern in publish/release jobs. The
scanner cannot name a single artifact for it, so it records the fetch with
`job` set to the literal marker `"*"` (GitHub forbids `"`, `:`, `<`, `>`,
`|`, `*`, `?`, CR, and LF in real artifact names, so `"*"` can never collide
with one). Declare it the same way as any other GitHub fetch, using the
marker verbatim:

```toml
[[tool.rrt.artifact_protection.consumed]]
job = "*"
ref = "12345"
artifacts = ["TODO: list the artifact-relative path(s) this job consumes"]
consumed_by = [".github/workflows/publish.yml"]
reason = "Publish job downloads every artifact from the referenced run."
```

### Unedited TODO placeholders mean fictional protection

When `rrt doctor` finds an undeclared fetch, it prints a ready-to-paste
`[[tool.rrt.artifact_protection.consumed]]` block. For GitHub Actions
fetches, the artifact-relative path cannot be inferred from
`download-artifact` alone, so the suggested `artifacts` value is a
placeholder:

```toml
artifacts = ["TODO: list the artifact-relative path(s) this job consumes"]
```

**This block loads successfully as written.** Nothing in config loading
requires `artifacts` entries to point at real paths. For GitLab fetches the
check verifies the declared `path` appears in `artifacts` (see the matching
rules above), so a GitLab TODO placeholder is caught immediately. For GitHub
fetches `path` is always unknown, so the check cannot verify it — an
unedited GitHub TODO placeholder loads cleanly and the very next `rrt doctor`
run will report that fetch as satisfied, even though nothing is actually
protected. Always replace both the `artifacts` TODO and the `reason` TODO
with real values before trusting a green result — an unedited placeholder
is fictional protection, not real protection.

### `protected_refs` is reserved, not yet enforced

`protected_refs` is parsed, validated, and schema-checked, but **no check in
`rrt doctor` currently reads it.** Setting `protected_refs = ["main"]` records
your intent but enforces nothing today — it does not, by itself, block
anything from being deleted or flag any ref as protected. Treat it as
reserved for a future check; do not rely on it to harden anything yet.

## Output and severity

The command prints one grouped report for the core automation surfaces and an
overall status at the end.

- unreadable automation files are errors
- missing hook-manager surfaces are obsolete when another hook manager is active
- missing optional integration surfaces are warnings when no equivalent surface is active
- surfaces that exist but do not appear to reference repo-release-tools are warnings
- readable, recognized surfaces are reported as OK
- shipped files that disagree about the version are errors
- undeclared cross-pipeline artifact fetches are errors; stale `consumed`
  entries are warnings (see [Artifact protection](#artifact-protection))

At the end, `rrt doctor` also points you to the feature-specific commands that
own deeper validation, such as `rrt release check`, `rrt docs check`, and
`rrt eol`.

## Config discovery behavior

If no config file can be found, the command prints repository guidance and
exits with an error.

If a config is auto-detected, the command emits a notice on stderr before the
main report so you can tell that rrt did not use an explicitly selected file.

## Examples

```bash
rrt doctor
rrt doctor --check --json
```

## Caveats

- The command reports core automation health for the resolved configuration,
    not just the visible file in the current directory.
- Feature-specific checks belong to their own surfaces: `rrt release check`,
    `rrt docs check`, and `rrt eol`.
- A warning does not fail the command; only error-level findings do.
- On a regression, `--check` prints a `Fix:` line naming the repair command and
    the files it rewrites. With `--json`, stdout carries one JSON object instead.

## Related docs

- [Runtime EOL tracking](/repo-release-tools/commands/eol_check/)
- [rrt eol (CLI)](/repo-release-tools/commands/rrt-cli/)
- [rrt release check](/repo-release-tools/commands/rrt-cli/)
- [pre-commit / lefthook / husky](/repo-release-tools/commands/hooks/)
- [GitHub Action](/repo-release-tools/action/)
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from repo_release_tools.changelog import (
    RST_UNRELEASED_PLACEHOLDER,
    UNRELEASED_PLACEHOLDER,
    ChangelogFormat,
    detect_changelog_format,
    has_unreleased_section,
)
from repo_release_tools.commands._check_fix import (
    LOCK_UNREADABLE_ERRORS,
    CheckFix,
    add_json_flag,
    emit_check_error,
    emit_check_failure,
    emit_check_ok,
    json_stdout_guard,
    repo_relative,
    report_unreadable_lock,
)
from repo_release_tools.commands._common import describe_config_load_error
from repo_release_tools.commands._registry import CommandCategory, CommandGroup, register_command
from repo_release_tools.config import (
    ConsumedArtifact,
    RrtConfig,
    find_repo_root,
    format_autodetected_config_notice,
    iter_config_files,
    load_or_autodetect_config,
)
from repo_release_tools.state import (
    build_health_lock,
    health_lock_is_current,
    health_lock_path,
    write_lock,
)
from repo_release_tools.tools.ci_artifact_refs import ArtifactFetch, scan_ci_config
from repo_release_tools.ui import VerbosePrinter
from repo_release_tools.version.distribution import (
    check_distribution,
    has_counterpart,
    read_targets,
)

DOCTOR_EPILOG = "  $ rrt doctor\n  $ rrt release check\n  $ rrt docs check"

# Docs live in the module docstring above — consistent with bump.py / ci_version.py.
SOURCE_OWNED_TOPIC_DOCS: tuple[tuple[str, str], ...] = (("doctor", __doc__ or ""),)


def _read_text(path: Path) -> str:
    """Return text content for a repository automation file."""
    return path.read_text(encoding="utf-8")


def _check_text_integration(
    root: Path,
    relative_path: str,
    *,
    markers: tuple[str, ...],
    success_message: str,
    warning_message: str,
) -> tuple[str, bool, str]:
    """Check a text-based automation surface for repo-release-tools markers."""
    path = root / relative_path
    if not path.exists():
        return f"{relative_path} not configured", True, "warning"

    try:
        text = _read_text(path)
    except OSError as exc:
        return f"{relative_path} unreadable: {exc}", False, "error"

    if any(marker in text for marker in markers):
        return success_message, True, "ok"
    return warning_message, True, "warning"


def _check_github_workflows(root: Path) -> tuple[str, bool, str]:
    """Inspect workflow files for repo-release-tools policy usage."""
    workflows_dir = root / ".github" / "workflows"
    if not workflows_dir.exists():
        return ".github/workflows not configured", True, "warning"

    workflow_files = sorted({*workflows_dir.glob("*.yml"), *workflows_dir.glob("*.yaml")})
    if not workflow_files:
        return ".github/workflows contains no workflow files", True, "warning"

    markers = (
        "Anselmoo/repo-release-tools",
        "repo-release-tools",
        "rrt-hooks",
        "check-doctor",
        "check-release-health",
    )
    matching: list[str] = []
    for workflow_file in workflow_files:
        try:
            text = _read_text(workflow_file)
        except OSError as exc:
            return f"{workflow_file.relative_to(root)} unreadable: {exc}", False, "error"
        if any(marker in text for marker in markers):
            matching.append(workflow_file.name)

    if matching:
        files = ", ".join(matching)
        return (
            f".github/workflows includes repo-release-tools policy checks ({files})",
            True,
            "ok",
        )

    return (
        ".github/workflows has workflow files but no repo-release-tools policy step detected",
        True,
        "warning",
    )


def _check_husky(root: Path) -> tuple[str, bool, str]:
    """Inspect Husky hook scripts for repo-release-tools usage."""
    husky_dir = root / ".husky"
    if not husky_dir.exists():
        return ".husky not configured", True, "warning"

    try:
        hook_files = sorted(
            path
            for path in husky_dir.iterdir()
            if path.is_file() and not path.name.startswith((".", "_"))
        )
    except OSError as exc:
        return f".husky unreadable: {exc}", False, "error"

    if not hook_files:
        return ".husky contains no hook scripts", True, "warning"

    markers = ("rrt-hooks", "repo-release-tools")
    matching: list[str] = []
    for hook_file in hook_files:
        try:
            text = _read_text(hook_file)
        except OSError as exc:
            return f"{hook_file.relative_to(root)} unreadable: {exc}", False, "error"
        if any(marker in text for marker in markers):
            matching.append(hook_file.name)

    if matching:
        hooks = ", ".join(matching)
        return f".husky includes repo-release-tools hooks ({hooks})", True, "ok"

    return ".husky exists but no repo-release-tools hooks were detected", True, "warning"


def _obsolete_hook_check(message: str, active_names: list[str]) -> tuple[str, bool, str]:
    """Return an obsolete hook-manager result for a missing inactive surface."""
    active = ", ".join(active_names)
    return f"{message} (obsolete: {active} already configured)", True, "obsolete"


def _check_hook_integrations(root: Path) -> dict[str, tuple[str, bool, str]]:
    """Inspect hook-manager integrations and mark inactive alternatives obsolete."""
    checks: dict[str, tuple[str, bool, str]] = {
        "pre_commit": _check_text_integration(
            root,
            ".pre-commit-config.yaml",
            markers=("repo-release-tools", "rrt-"),
            success_message=".pre-commit-config.yaml includes repo-release-tools hooks",
            warning_message=(
                ".pre-commit-config.yaml exists but no repo-release-tools hooks were detected"
            ),
        ),
        "lefthook": _check_text_integration(
            root,
            "lefthook.yml",
            markers=("rrt-hooks", "repo-release-tools"),
            success_message="lefthook.yml includes repo-release-tools hooks",
            warning_message="lefthook.yml exists but no repo-release-tools hooks were detected",
        ),
        "husky": _check_husky(root),
    }
    active_names = [name for name, (_message, _ok, severity) in checks.items() if severity == "ok"]
    if not active_names:
        return checks

    return {
        name: (
            _obsolete_hook_check(message, active_names)
            if severity == "warning" and message.endswith(" not configured")
            else (message, ok, severity)
        )
        for name, (message, ok, severity) in checks.items()
    }


_ARTIFACT_PROTECTION_NOT_CONFIGURED = (
    "No cross-pipeline artifact fetches found in CI config; "
    "[tool.rrt.artifact_protection] not configured"
)


def _consumed_entry_toml(fetch: ArtifactFetch) -> str:
    """Render the ``[[tool.rrt.artifact_protection.consumed]]`` block to add for *fetch*.

    ``fetch.job`` is used verbatim (never split/normalized) — on GitLab it is the
    real job name from ``?job=``, on GitHub it is the artifact's ``name:`` (see
    :mod:`repo_release_tools.tools.ci_artifact_refs`) — either way it is exactly
    the string a ``consumed`` entry must declare to match.

    ``artifacts`` must always come out non-empty: :meth:`ConsumedArtifact.validate`
    requires at least one entry, and GitHub-provenance fetches never carry a
    ``path`` (``download-artifact`` exposes no per-file path, only ``name:``).
    When the real path is unknown, emit an unmistakable placeholder — marked the
    same way ``reason`` is — rather than an empty list a user could paste
    straight into a config that then fails to load.
    """
    artifacts = (
        f'["{fetch.path}"]'
        if fetch.path
        else '["TODO: list the artifact-relative path(s) this job consumes"]'
    )
    return (
        "[[tool.rrt.artifact_protection.consumed]]\n"
        f'job = "{fetch.job}"\n'
        f'ref = "{fetch.ref or ""}"\n'
        f"artifacts = {artifacts}\n"
        f'consumed_by = ["{fetch.source_file}"]\n'
        'reason = "TODO: explain why this artifact must be protected"'
    )


def _undeclared_fetch_report(fetches: list[ArtifactFetch], *, configured: bool) -> str:
    """Render the failure detail naming each undeclared fetch's file:line and its fix."""
    plural = "es" if len(fetches) != 1 else ""
    if configured:
        header = (
            f"{len(fetches)} cross-pipeline artifact fetch{plural} not declared in "
            "[tool.rrt.artifact_protection.consumed]:"
        )
    else:
        verb = "were" if len(fetches) != 1 else "was"
        header = (
            "[tool.rrt.artifact_protection] is not configured, but "
            f"{len(fetches)} cross-pipeline artifact fetch{plural} {verb} found in CI config:"
        )
    entries = "\n\n".join(
        f"{fetch.source_file}:{fetch.line} fetches job {fetch.job!r} — not declared. Add:\n"
        f"{_consumed_entry_toml(fetch)}"
        for fetch in fetches
    )
    return f"{header}\n\n{entries}"


def _stale_consumed_report(stale: list[ConsumedArtifact]) -> str:
    """Render the warning detail for consumed entries matching no scanned fetch."""
    plural = "ies" if len(stale) != 1 else "y"
    names = ", ".join(repr(entry.job) for entry in stale)
    return (
        f"[tool.rrt.artifact_protection.consumed] has {len(stale)} entr{plural} matching no "
        f"scanned CI fetch: {names}. Remove the entry or confirm the fetch was not renamed."
    )


def _fetch_is_declared(entry: ConsumedArtifact, fetch: ArtifactFetch) -> bool:
    """Return True if *entry* declares *fetch* as protected.

    Matches on ``(job, ref)`` — both are required, non-empty fields on
    ``ConsumedArtifact`` — never ``job`` alone: a bare-``job`` match lets one
    declared entry mask an unrelated undeclared fetch that merely shares a
    (common) job name at a different ref, and GitLab's ``job`` is a job name
    while GitHub's is an artifact name, two namespaces sharing one field.

    When ``fetch.path`` is known (GitLab always sets it), the matched entry's
    ``artifacts`` must additionally contain that path — declaring "job X at
    ref Y protects artifacts [a, b]" must not silently cover a fetch of a
    *different* artifact ``c`` from that same job and ref. GitHub fetches never
    carry a path (``download-artifact`` exposes no per-file path), so there the
    check degrades to ``(job, ref)`` — the best available for that provider.
    """
    if entry.job != fetch.job or entry.ref != fetch.ref:
        return False
    if fetch.path is not None and fetch.path not in entry.artifacts:
        return False
    return True


def _check_artifact_protection(root: Path, config: RrtConfig | None) -> tuple[str, bool, str]:
    """Join scanned CI artifact fetches against the declared artifact-protection policy.

    Fails when a cross-pipeline fetch (found by
    :func:`~repo_release_tools.tools.ci_artifact_refs.scan_ci_config`) has no
    matching ``[[tool.rrt.artifact_protection.consumed]]`` entry — matched on
    ``(job, ref)`` and, when known, ``path`` membership in ``artifacts`` (see
    :func:`_fetch_is_declared`); never on ``job`` alone, and never
    split/normalized/lowercased, since job names may legitimately contain
    colons. Warns (without failing) when a ``consumed`` entry matches no
    scanned fetch, since a protection list that silently over-protects rots
    and trains people to ignore it.
    """
    fetches = scan_ci_config(root)
    protection = config.artifact_protection if config is not None else None

    if not fetches and protection is None:
        return _ARTIFACT_PROTECTION_NOT_CONFIGURED, True, "warning"

    consumed = protection.consumed if protection is not None else ()

    undeclared = [
        fetch for fetch in fetches if not any(_fetch_is_declared(e, fetch) for e in consumed)
    ]
    stale = [entry for entry in consumed if not any(_fetch_is_declared(entry, f) for f in fetches)]

    if undeclared:
        # The failure dominates the returned severity, but a concurrent stale
        # entry must not go invisible behind it — appended so both directions
        # stay visible in the same report instead of one masking the other
        # across however many `rrt doctor` runs it takes to clear the failure.
        report = _undeclared_fetch_report(undeclared, configured=protection is not None)
        if stale:
            report = f"{report}\n\n{_stale_consumed_report(stale)}"
        return report, False, "error"

    if stale:
        return _stale_consumed_report(stale), True, "warning"

    if not fetches:
        return (
            "[tool.rrt.artifact_protection] declares no consumed artifacts to check "
            "(no cross-pipeline fetches found in CI config)",
            True,
            "ok",
        )

    plural = "es" if len(fetches) != 1 else ""
    return (
        f"All {len(fetches)} cross-pipeline artifact fetch{plural} declared in "
        "[tool.rrt.artifact_protection.consumed]",
        True,
        "ok",
    )


def check_distribution_health(root: Path, config: RrtConfig | None) -> tuple[str, bool, str] | None:
    """Return one result for the files that ship a release, or None without a counterpart.

    Runs :func:`~repo_release_tools.version.distribution.check_distribution` for every
    group that names its version more than once. All findings share one message, one per
    line, with the group's name in front when the repository has several groups.
    """
    groups = [group for group in config.version_groups if has_counterpart(group)] if config else []
    if config is None or not groups:
        return None
    findings: list[tuple[str, bool, str]] = []
    for group in groups:
        prefix = f"[{group.name}] " if len(config.version_groups) > 1 else ""
        entries = check_distribution(group, root)
        total = len(group.version_targets)
        if unread := total - len(read_targets(group)):
            verb = "were" if unread > 1 else "was"
            message = (
                f"{unread} of {total} version targets could not be read and {verb} not "
                "compared; run 'rrt release check'"
            )
            entries.append((message, True, "warning"))
        findings += [(f"{prefix}{message}", ok, severity) for message, ok, severity in entries]
    ranks = ("ok", "warning", "error")
    worst = max((severity for _, _, severity in findings), key=ranks.index)
    shown = [message for message, _, severity in findings if worst == "ok" or severity != "ok"]
    return "\n".join(shown), worst != "error", worst


def _fix_missing_unreleased(root: Path, config: object, *, dry_run: bool) -> list[str]:
    """Add a missing [Unreleased] section to each group's changelog.

    Returns a list of human-readable messages describing what was (or would be) changed.
    """
    changes: list[str] = []
    from repo_release_tools.config import RrtConfig

    if not isinstance(config, RrtConfig):
        return changes

    for group in config.version_groups:
        changelog = group.changelog_file
        if not changelog.exists():
            continue
        content = changelog.read_text(encoding="utf-8")
        fmt = detect_changelog_format(changelog)
        if has_unreleased_section(content, fmt=fmt):
            continue

        if fmt == ChangelogFormat.RST:
            placeholder = RST_UNRELEASED_PLACEHOLDER
        else:
            placeholder = UNRELEASED_PLACEHOLDER

        rel = changelog.relative_to(root) if changelog.is_relative_to(root) else changelog
        if dry_run:
            changes.append(f"Would insert [Unreleased] section into {rel}")
        else:
            updated = f"{placeholder}\n{content}"
            changelog.write_text(updated, encoding="utf-8")
            changes.append(f"Inserted [Unreleased] section into {rel}")

    return changes


@dataclass(frozen=True)
class Options:
    """Typed view of ``argparse.Namespace`` for ``rrt doctor``.

    Built once via :meth:`from_args` at the top of :func:`cmd_doctor` so every
    flag has a single, typed read site instead of scattered
    ``getattr(args, ..., default)`` calls throughout the function body.
    """

    fix: bool
    fix_dry_run: bool
    snapshot: bool
    check: bool
    strict: bool
    verbose: int
    json: bool

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> Options:
        """Build an :class:`Options` from a parsed ``argparse.Namespace``."""
        # NOTE: every flag below is given a real default by doctor.py's own
        # register() (or, for --verbose, by cli.py's global parser), so a
        # Namespace produced by argparse always carries every attribute.
        # The getattr fallbacks here exist only because some unit tests in
        # tests/commands/test_doctor.py construct sparse argparse.Namespace
        # objects by hand instead of going through register(); this is the
        # single translation point that absorbs that, so the rest of
        # cmd_doctor can read opts.x unconditionally.
        return cls(
            fix=getattr(args, "fix", False),
            fix_dry_run=getattr(args, "fix_dry_run", False),
            snapshot=getattr(args, "snapshot", False),
            check=getattr(args, "check", False),
            strict=getattr(args, "strict", False),
            verbose=getattr(args, "verbose", 0) or 0,
            json=getattr(args, "json", False),
        )


def _render_doctor_report(
    p: VerbosePrinter,
    named_checks: list[tuple[str, tuple[str, bool, str]]],
    config: RrtConfig,
) -> bool:
    """Render the core automation report and feature-specific-checks guidance.

    Returns ``True`` when every check in ``named_checks`` passed (``all_ok``).
    """
    all_ok = True
    p.section("Core automation checks")
    for _name, (message, ok, severity) in named_checks:
        p.verbose_line(f"  {_name}: {severity}", level=1)
        match severity:
            case "ok":
                p.line(f"  {message}", ok=True)
            case "obsolete":
                p.obsolete(f"  {message}")
            case "warning":
                p.warn(f"  {message}")
            case _:
                p.line(f"  {message}", ok=False)
        if not ok:
            all_ok = False

    p.blank_line()
    if all_ok:
        p.ok("Core automation checks passed.")
    else:
        p.line("One or more core automation checks failed.", ok=False)

    p.blank_line()
    p.warn(
        "Compatibility note: release-target validation lives in 'rrt release check'. "
        "Use both checks for historical doctor coverage.",
    )
    p.blank_line()
    p.section("Feature-specific checks")
    p.action("Run 'rrt release check' for version targets, pin targets, and changelog files.")
    if config.docs is not None:
        p.action("Run 'rrt docs check' for source-owned docs lockfile and marker health.")
    if config.eol is not None:
        p.action("Run 'rrt eol' for runtime support and end-of-life policy checks.")

    return all_ok


def _run_health_check(
    p: VerbosePrinter,
    root: Path,
    check_results: list[dict[str, str]],
    *,
    strict: bool,
    as_json: bool,
    json_out: IO[str],
) -> int:
    """Compare ``check_results`` with the health lock and report regressions.

    Advisory by default (exit 0); ``strict`` makes any regression exit 1. A
    regression in either mode ends with the shared fix hint, or with one JSON
    object when ``as_json`` is set.
    """
    lock_path = health_lock_path(root)
    fix = CheckFix(command="rrt doctor --snapshot", touches=(repo_relative(lock_path, root),))
    try:
        current, regressions = health_lock_is_current(lock_path, check_results)
    except LOCK_UNREADABLE_ERRORS as exc:
        return report_unreadable_lock(
            p,
            check="health",
            fix=fix,
            strict=strict,
            as_json=as_json,
            error=exc,
            json_out=json_out,
        )
    if current:
        p.ok("No health regressions detected.")
        emit_check_ok(p, check="health", as_json=as_json, json_out=json_out)
        return 0
    for msg in regressions:
        p.warn(f"  {msg}")
    if strict:
        p.line("Health regressions detected (--strict mode).", ok=False, stream=sys.stderr)
    else:
        p.warn("Health regressions detected (advisory). Use --strict to block.")
    emit_check_failure(
        p,
        check="health",
        problems=regressions,
        fix=fix,
        as_json=as_json,
        json_out=json_out,
    )
    return 1 if strict else 0


def cmd_doctor(args: argparse.Namespace) -> int:
    """Check the health of the rrt configuration.

    With ``--check --json`` every human line goes to stderr and stdout carries
    exactly one JSON object; ``--json`` has no effect in any other mode.
    """
    as_json = bool(getattr(args, "json", False) and getattr(args, "check", False))
    with json_stdout_guard(as_json) as json_out:
        return _cmd_doctor(args, json_out)


def _cmd_doctor(args: argparse.Namespace, json_out: IO[str]) -> int:
    """Run :func:`cmd_doctor`; ``json_out`` receives the ``--check --json`` object."""
    opts = Options.from_args(args)
    as_json = opts.json and opts.check
    root = find_repo_root(Path.cwd())
    verbose = opts.verbose

    try:
        config = load_or_autodetect_config(root)
    except FileNotFoundError as exc:
        err = describe_config_load_error(exc, root, no_config_file_checked=iter_config_files(root))
        p = VerbosePrinter(verbose=verbose)
        p.line(err.text, ok=False, stream=sys.stderr)
        emit_check_error(p, check="health", message=err.text, as_json=as_json, json_out=json_out)
        return 1
    except (ValueError, RuntimeError) as exc:
        err = describe_config_load_error(exc, root)
        p = VerbosePrinter(verbose=verbose)
        if err.kind == "missing_tool_rrt":
            p.warn("No [tool.rrt] configuration found.", stream=sys.stderr)
            p.action(err.text, stream=sys.stderr)
        else:
            p.line(err.text, ok=False, stream=sys.stderr)
        emit_check_error(p, check="health", message=err.text, as_json=as_json, json_out=json_out)
        return 1

    p = VerbosePrinter(verbose=verbose)
    if config.autodetected:
        p.warn(format_autodetected_config_notice(config), stream=sys.stderr)

    source = "(auto-detected)" if config.autodetected else str(config.config_file.relative_to(root))
    group_count = len(config.version_groups)
    plural = "group" if group_count == 1 else "groups"
    p.ok("rrt doctor")
    p.action(f"Config file: {source}")
    p.action(f"Version groups: {group_count} {plural}")
    p.verbose_line(f"doctor: {root}", level=1)
    p.verbose_line(f"  config: {source}", level=2)
    p.verbose_line(f"  groups: {group_count}", level=2)
    p.blank_line()

    hook_checks = _check_hook_integrations(root)
    named_checks: list[tuple[str, tuple[str, bool, str]]] = [
        ("pre_commit", hook_checks["pre_commit"]),
        ("lefthook", hook_checks["lefthook"]),
        ("husky", hook_checks["husky"]),
        ("workflows", _check_github_workflows(root)),
        ("artifact_protection", _check_artifact_protection(root, config)),
    ]
    if (distribution := check_distribution_health(root, config)) is not None:
        named_checks.append(("distribution", distribution))

    # Structured results for snapshot/check
    check_results: list[dict[str, str]] = [
        {"name": name, "status": severity, "message": message}
        for name, (message, _ok, severity) in named_checks
    ]

    if opts.snapshot:
        lock_data = build_health_lock(check_results)
        write_lock(health_lock_path(root), lock_data)
        p.ok("Health snapshot written to .rrt/health.lock.toml")
        emit_check_ok(p, check="health", as_json=as_json, json_out=json_out)
        return 0

    if opts.check:
        return _run_health_check(
            p,
            root,
            check_results,
            strict=opts.strict,
            as_json=as_json,
            json_out=json_out,
        )

    all_ok = _render_doctor_report(p, named_checks, config)

    if opts.fix or opts.fix_dry_run:
        fixes = _fix_missing_unreleased(root, config, dry_run=opts.fix_dry_run)
        if fixes:
            p.blank_line()
            p.section("Auto-fix results")
            for msg in fixes:
                p.ok(f"  {msg}")
        else:
            p.blank_line()
            p.ok("Nothing to fix — all auto-fixable issues are already resolved.")

    return 0 if all_ok else 1


@register_command(name="doctor", category=CommandCategory.READ, group=CommandGroup.REPO_HEALTH)
def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register the doctor command."""
    parser = subparsers.add_parser(
        "doctor",
        help="Check core automation wiring for the resolved rrt configuration.",
        description=(
            "Validate the core automation wiring for the current repository.\n\n"
            "Use `rrt doctor` for repository basics, then run feature-specific checks like "
            "`rrt release check`, `rrt docs check`, or `rrt eol` for deeper validation."
        ),
        epilog=DOCTOR_EPILOG,
    )
    parser.set_defaults(handler=cmd_doctor)
    parser.add_argument(
        "--fix",
        action="store_true",
        default=False,
        help="Auto-repair fixable issues (e.g. missing [Unreleased] changelog section).",
    )
    parser.add_argument(
        "--fix-dry-run",
        dest="fix_dry_run",
        action="store_true",
        default=False,
        help="Preview what --fix would change without writing files.",
    )
    snapshot_group = parser.add_mutually_exclusive_group()
    snapshot_group.add_argument(
        "--snapshot",
        action="store_true",
        default=False,
        help="Write current health check results to .rrt/health.lock.toml as a baseline.",
    )
    snapshot_group.add_argument(
        "--check",
        action="store_true",
        default=False,
        help="Compare current health against .rrt/health.lock.toml and report regressions.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        default=False,
        help="With --check: exit 1 on any regression (default: advisory, exit 0).",
    )
    add_json_flag(parser)

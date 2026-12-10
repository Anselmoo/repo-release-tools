"""rrt docs — extract and manage source-owned documentation blocks.

## Overview

`rrt docs` provides a specialized toolset for managing documentation that lives
directly within the source code. By extracting inline blocks from multiple
programming languages and verifying them against a cryptographic lockfile, the
tool ensures that your documentation stays accurate, up-to-date, and tightly
coupled with the implementation.

It supports a variety of languages including Python, TypeScript, Go, Rust, and
several shell dialects, using regex-based extraction that doesn't require
heavyweight AST parsers.

## Responsibilities

- extract inline documentation blocks from source files recursively
- generate documentation in multiple formats (Markdown, JSON, TOML, Rich)
- maintain a documentation lockfile (`docs.lock.toml`) to detect drift in CI
- emit machine-readable indices of CLI commands and arguments
- suggest or scaffold missing module docstrings for project alignment

## Sub-actions

- **generate**: Scans the source tree and emits documentation. Use `--format toml`
  to write or update the documentation lockfile.
- **check**: Validates that the current documentation lockfile matches the
  source tree. Exits with a non-zero status if drift is detected.
- **publish**: Generates the complete Markdown reference documentation from
  the live CLI parser.
- **inject**: Synchronizes shared anchor blocks (headers, footers) across
  multiple Markdown files.
- **suggest**: Analyzes Python modules for missing or thin docstrings and
  provides scaffolded improvements.
- **api**: Emits a structured index of all `rrt` commands for use in
  external tooling.

## Extraction modes

Controlled by `[tool.rrt.docs] extraction_mode` in config:

- `explicit` (default): only extract blocks preceded by a ``# sym: NAME``
  (Python/Bash/PowerShell) or ``// sym: NAME`` (JS/TS/Go/Rust) marker.
  PowerShell also supports ``<# sym: NAME #>``.
- `implicit`: extract language-native docstrings / comment blocks.
- `both`: explicit markers take priority; fall back to implicit.

## Supported languages

| Slug        | Extensions               |
|-------------|--------------------------|
| python      | .py                      |
| ts          | .ts, .tsx                |
| js          | .js, .mjs, .cjs, .jsx    |
| go          | .go                      |
| rust        | .rs                      |
| bash        | .sh, .bash, .zsh         |
| fish        | .fish                    |
| powershell  | .ps1, .psm1, .psd1       |

## Lockfile

`rrt docs generate --format toml` writes `.rrt/docs.lock.toml` (default),
a human-readable TOML file tracking each source file's SHA-256 hash and the
symbols it exports.  Use `rrt docs check` or the `rrt-docs-check` pre-commit
hook to fail fast when docs drift from source.

## Examples

```bash
rrt docs generate --format rich            # colourised terminal preview
rrt docs generate --format toml --dry-run  # show lock without writing
rrt docs check                             # exits 1 if lockfile is stale
rrt docs api --format json                 # machine-readable API index
```

## Caveats

Extraction is regex-based, not AST-based. Unusual formatting around a
docstring or an explicit `sym:` marker can cause a block to be missed.

In `explicit` mode, the marker comment must directly precede the block it
names; a stray blank line or unrelated comment breaks the association.

`rrt docs check` only compares against whatever `.rrt/docs.lock.toml` last
recorded. Run `rrt docs generate --format toml` again after editing
docstrings, or drift goes undetected until the next regeneration.

`rrt docs publish` renders each reference page from the live CLI parser and
source docstrings, then overwrites the target file. Manual edits to a
generated page are lost on the next publish; edit the source docstring
instead.

## Related docs

- [CLI reference](/repo-release-tools/commands/rrt-cli/)
- [Project tree command](/repo-release-tools/commands/tree/)
"""

from __future__ import annotations

import argparse
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import IO, TYPE_CHECKING

from repo_release_tools.commands._check_fix import (
    CheckFix,
    add_json_flag,
    emit_check_error,
    emit_check_failure,
    emit_check_ok,
    json_stdout_guard,
)
from repo_release_tools.commands._cli_shared import add_dry_run_flag
from repo_release_tools.commands._registry import CommandCategory, CommandGroup, register_command
from repo_release_tools.commands.docs_suggest import cmd_docs_suggest
from repo_release_tools.config import (
    DocsConfig,
    RrtConfig,
    is_missing_tool_rrt_error,
    load_config,
)
from repo_release_tools.docs.extractor import DocEntry, extract_docs_from_dir
from repo_release_tools.docs.formats import render
from repo_release_tools.state import build_lock, docs_lock_path, lock_is_current
from repo_release_tools.tools.inject import ANCHOR_START_TOKEN as _MD_ANCHOR_START_TOKEN
from repo_release_tools.tools.inject import (
    MDX_ANCHOR_START_TOKEN,
    _detect_inject_format,
    apply_generated_docs,
    ensure_anchor_stub,
    insert_anchor_stub_str,
    replace_anchored_block,
)
from repo_release_tools.tools.platform import (
    PLATFORM_URL_TEMPLATES,
    detect_platform,
    render_badge,
)
from repo_release_tools.tools.toc import parse_headings, render_toc
from repo_release_tools.ui import DryRunPrinter, VerbosePrinter

if TYPE_CHECKING:
    from repo_release_tools.commands.docs_map_lock import DriftItem
    from repo_release_tools.config import MapConfig

# ---------------------------------------------------------------------------
# Source-owned topic docs
# ---------------------------------------------------------------------------

SOURCE_OWNED_TOPIC_DOCS = (("docs", __doc__ or ""),)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _config_for_cwd(cwd: Path) -> DocsConfig:
    cfg = load_config(cwd)
    return cfg.docs if cfg.docs is not None else DocsConfig()


def _build_docs_lock_sources(entries: list[DocEntry]) -> list[dict[str, object]]:
    """Group extracted doc entries into the lockfile source schema."""
    from collections import defaultdict

    from repo_release_tools.state import hash_content

    by_file: dict[str, list[DocEntry]] = defaultdict(list)
    for entry in entries:
        by_file[entry.source_file].append(entry)

    sources: list[dict[str, object]] = []
    for src_file, src_entries in by_file.items():
        sorted_entries = sorted(src_entries, key=lambda e: e.name)
        combined = "".join(e.hash for e in sorted_entries)
        sources.append(
            {
                "source_file": src_file,
                "hash": hash_content(combined),
                "symbols": [e.name for e in sorted_entries],
                "lang": src_entries[0].lang,
            },
        )
    return sources


# ---------------------------------------------------------------------------
# generate sub-action
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GenerateOptions:
    """Typed view of ``argparse.Namespace`` for ``rrt docs generate``.

    Built once via :meth:`from_args` at the top of :func:`_cmd_generate` so
    every flag has a single, typed read site instead of scattered
    ``getattr(args, ..., default)`` / ``args.x`` calls throughout the
    function body.
    """

    verbose: int
    root: str
    dry_run: bool
    lang: str | None
    format: str | None

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> GenerateOptions:
        """Build a :class:`GenerateOptions` from a parsed ``argparse.Namespace``.

        Every flag below is given a real default by ``register()`` (or, for
        ``--verbose``, by cli.py's global parser), so a Namespace produced by
        argparse's own ``rrt docs generate`` parser always carries every
        attribute. The getattr fallbacks here absorb two other real callers:
        unit tests in tests/commands/test_docs_cmd.py that construct sparse
        ``argparse.Namespace`` objects by hand, and workflow/hooks.py's
        ``docs-generate`` dispatch case, which always sets ``root``,
        ``dry_run``, ``format``, and ``lang`` explicitly but relies on this
        fallback for ``verbose`` timing.
        """
        return cls(
            verbose=getattr(args, "verbose", 0) or 0,
            root=getattr(args, "root", "."),
            dry_run=getattr(args, "dry_run", False),
            lang=getattr(args, "lang", None),
            format=getattr(args, "format", None),
        )


def _cmd_generate(args: argparse.Namespace) -> int:
    opts = GenerateOptions.from_args(args)
    cwd = Path(opts.root)
    p = DryRunPrinter(dry_run=opts.dry_run, verbose=opts.verbose)
    p.header("rrt docs generate")

    config = _config_for_cwd(cwd)

    # Override languages / formats from CLI if provided
    if opts.lang:
        raw_langs = [l.strip().lower() for l in opts.lang.split(",") if l.strip()]  # noqa: E741
        from repo_release_tools.config import _VALID_LANGUAGES

        if invalid := [ln for ln in raw_langs if ln not in _VALID_LANGUAGES]:
            p.line(
                f"Unsupported languages: {invalid}. Supported: {list(_VALID_LANGUAGES)}",
                ok=False,
                stream=sys.stderr,
            )
            return 1
        from dataclasses import replace as dc_replace

        config = dc_replace(config, languages=tuple(raw_langs))

    fmt = opts.format or config.formats[0]

    p.section("Scanning sources")
    entries = extract_docs_from_dir(cwd, config)
    if not entries:
        p.warn("No documentation entries found.")
        return 0

    p.ok(f"Found {len(entries)} doc entries")

    p.section(f"Rendering ({fmt})")

    if opts.dry_run and fmt == "toml":
        # In dry-run mode: build lock but don't write
        sources = _build_docs_lock_sources(entries)
        build_lock(sources)  # validate structure; don't write
        lock_path = docs_lock_path(cwd, config.lock_file)
        p.would_write(str(lock_path), "docs lockfile (dry-run, not written)")
        return 0

    output = render(fmt, entries, config, root=cwd)

    match fmt:
        case "toml":
            lock_path = docs_lock_path(cwd, config.lock_file)
            p.ok(f"Lockfile written: {lock_path}")
        case "md" | "txt" | "json":
            sys.stdout.write(output)
        case "rich":
            sys.stdout.write(output + "\n")
        case "clipboard":
            sys.stdout.write(output)
            p.ok("Output written to stdout (pipe to clipboard utility if needed)")

    p.footer("Done.")
    return 0


# ---------------------------------------------------------------------------
# check sub-action
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CheckOptions:
    """Typed view of ``argparse.Namespace`` for ``rrt docs check``.

    Built once via :meth:`from_args` at the top of :func:`_cmd_check` so
    every flag has a single, typed read site instead of ``getattr(args,
    ..., default)`` / ``args.x`` calls throughout the function body.
    """

    verbose: int
    root: str
    lock_file: str | None

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> CheckOptions:
        """Build a :class:`CheckOptions` from a parsed ``argparse.Namespace``.

        ``root`` and ``lock_file`` are given real defaults by ``register()``
        (or, for ``--verbose``, by cli.py's global parser), so a Namespace
        produced by argparse's own ``rrt docs check`` parser always carries
        every attribute. The getattr fallbacks here absorb unit tests in
        tests/commands/test_docs_cmd.py that construct sparse
        ``argparse.Namespace`` objects by hand; ``check-docs`` is not
        currently dispatched from workflow/hooks.py.
        """
        return cls(
            verbose=getattr(args, "verbose", 0) or 0,
            root=getattr(args, "root", "."),
            lock_file=getattr(args, "lock_file", None),
        )


def collect_skeleton_issues(root: Path) -> list[str]:
    """Return published-docstring skeleton violations under *root*.

    Returns an empty list when the project has no ``[tool.rrt.docs.skeleton]``
    table, so a downstream consumer never inherits a gate it did not opt into.
    """
    from repo_release_tools.docs import skeleton as docs_skeleton  # noqa: PLC0415

    try:
        cfg = load_config(root)
    except (FileNotFoundError, ValueError):
        return []

    skeleton_cfg = getattr(cfg.docs, "skeleton", None) if cfg and cfg.docs else None
    if skeleton_cfg is None:
        return []
    return docs_skeleton.validate_skeleton(root / skeleton_cfg.root, skeleton_cfg)


def _report_skeleton_issues(issues: list[str], *, verbose: int = 0) -> None:
    """Render skeleton violations to stderr, grouped by source file."""
    p = VerbosePrinter(verbose=verbose)
    p.line(
        f"published docstrings violate the skeleton: {len(issues)} issue(s)",
        ok=False,
        stream=sys.stderr,
    )
    for issue in issues:
        p.warn(issue, stream=sys.stderr)
    p.line(
        "See [tool.rrt.docs.skeleton] for the configured contract.",
        ok=False,
        stream=sys.stderr,
    )


def _cmd_check(args: argparse.Namespace) -> int:
    opts = CheckOptions.from_args(args)
    cwd = Path(opts.root)
    p = VerbosePrinter(verbose=opts.verbose)
    config = _config_for_cwd(cwd)

    lock_file = opts.lock_file or config.lock_file
    lock_path = docs_lock_path(cwd, lock_file)

    entries = extract_docs_from_dir(cwd, config)

    sources = _build_docs_lock_sources(entries)

    is_current, messages = lock_is_current(lock_path, sources)
    skeleton_issues = collect_skeleton_issues(cwd)

    if is_current and not skeleton_issues:
        p.ok("docs lockfile is current")
        return 0

    if not is_current:
        p.line("docs lockfile is stale:", ok=False, stream=sys.stderr)
        for msg in messages:
            p.warn(msg, stream=sys.stderr)
        p.line(
            "Run 'rrt docs generate --format toml' to regenerate the lockfile.",
            ok=False,
            stream=sys.stderr,
        )

    if skeleton_issues:
        _report_skeleton_issues(skeleton_issues, verbose=opts.verbose)

    return 1


# ---------------------------------------------------------------------------
# Publish (generate + write CLI reference docs)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PublishOptions:
    """Typed view of ``argparse.Namespace`` for ``rrt docs publish``.

    Built once via :meth:`from_args` at the top of :func:`_cmd_publish` so
    every flag has a single, typed read site instead of scattered
    ``getattr(args, ..., default)`` calls throughout the function body.
    """

    verbose: int
    root: str
    check: bool
    dry_run: bool
    fail_on_change: bool

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> PublishOptions:
        """Build a :class:`PublishOptions` from a parsed ``argparse.Namespace``.

        Every flag below is given a real default by ``register()`` (or, for
        ``--verbose``, by cli.py's global parser), so a Namespace produced by
        argparse's own ``rrt docs publish`` parser always carries every
        attribute. The getattr fallbacks here absorb two other real callers:
        unit tests in tests/commands/test_docs_cmd.py that construct sparse
        ``argparse.Namespace`` objects by hand, and workflow/hooks.py's
        ``docs-publish`` dispatch case, which always sets ``root``, ``check``,
        ``dry_run``, and ``fail_on_change`` explicitly but relies on this
        fallback for ``verbose`` timing.
        """
        return cls(
            verbose=getattr(args, "verbose", 0) or 0,
            root=getattr(args, "root", "."),
            check=getattr(args, "check", False),
            dry_run=getattr(args, "dry_run", False),
            fail_on_change=getattr(args, "fail_on_change", False),
        )


def _cmd_publish(args: argparse.Namespace) -> int:
    """Write all generated CLI-reference doc files to disk (or check for staleness)."""
    opts = PublishOptions.from_args(args)
    from repo_release_tools.docs import publisher as docs_publisher  # noqa: PLC0415

    check: bool = opts.check
    dry_run: bool = opts.dry_run
    fail_on_change: bool = opts.fail_on_change
    root = Path(opts.root).resolve()

    cfg = None
    try:
        cfg = load_config(root)
    except (FileNotFoundError, ValueError):
        pass

    rendered_targets: list[tuple[docs_publisher.DocTarget, str]] = []
    consistency_issues: list[str] = []
    for target in docs_publisher.iter_generated_doc_targets():
        rendered = target.render()
        rendered_targets.append((target, rendered))
        consistency_issues.extend(docs_publisher.validate_generated_page(target, rendered))

    if consistency_issues:
        p = VerbosePrinter(verbose=opts.verbose)
        p.line(
            f"generated pages are inconsistent: {len(consistency_issues)} issue(s)",
            ok=False,
            stream=sys.stderr,
        )
        for issue in consistency_issues:
            p.warn(issue, stream=sys.stderr)
        return 1

    skeleton_issues = collect_skeleton_issues(root)
    if skeleton_issues:
        _report_skeleton_issues(skeleton_issues, verbose=opts.verbose)
        return 1

    if dry_run:
        p = DryRunPrinter(dry_run=True, verbose=opts.verbose)
        for target, _rendered in rendered_targets:
            p.would_write(str(target.output_path))
        return 0

    exit_code = 0
    for target, content in rendered_targets:
        full_content = (
            _embed_shared_blocks_in_content(content, target.output_path, root, cfg)
            if target.anchor_id is None
            else content
        )
        full_content = _embed_toc_in_content(full_content, target.output_path)
        exit_code = max(
            exit_code,
            apply_generated_docs(
                full_content,
                output_path=target.output_path,
                check=check,
                write=not check,
                fail_on_change=fail_on_change,
                stdout=sys.stdout,
                stderr=sys.stderr,
                anchor_id=target.anchor_id,
            ),
        )
    return exit_code


# ---------------------------------------------------------------------------
# Inject (shared anchor blocks from config)
# ---------------------------------------------------------------------------


def _effective_platform(docs: DocsConfig) -> str:
    """Return the effective platform, auto-detecting from source_repo_url if needed."""
    if docs.platform:
        return docs.platform
    if docs.source_repo_url:
        return detect_platform(docs.source_repo_url)
    return "generic"


def _effective_source_url_template(docs: DocsConfig, platform: str) -> str:
    """Return the source URL template, defaulting to the per-platform template."""
    if docs.source_url_template:
        return docs.source_url_template
    return PLATFORM_URL_TEMPLATES.get(platform, PLATFORM_URL_TEMPLATES["generic"])


def _badge_assets_dir_for_target(docs: DocsConfig) -> str:
    """Return the root-absolute badge assets URL path for *docs*.

    Astro serves everything under a project's ``public/`` directory at the
    site root, so the physical ``docs/public/...`` prefix is stripped and the
    configured ``base_url`` (e.g. an Astro/Starlight ``base:`` path such as
    ``/repo-release-tools``) is prepended. The result is a single root-absolute
    URL path that is valid regardless of which page embeds the badge — unlike
    the old Jekyll-era approach, no per-target-location depth math is needed.

    Args:
        docs: Docs configuration holding badge style, configured assets dir,
            and the site's ``base_url``.

    Returns:
        A POSIX-style, root-absolute path string suitable for markdown image
        links from any page in the site.
    """
    if docs.badge_style != "svg":
        return docs.badge_assets_dir

    assets_path = Path(docs.badge_assets_dir)
    public_prefix = Path("docs/public")
    try:
        served_path = assets_path.relative_to(public_prefix)
    except ValueError:
        served_path = assets_path

    base_url = docs.base_url.rstrip("/")
    return f"{base_url}/{served_path.as_posix()}"


def _expand_platform_vars(content: str, docs: DocsConfig) -> str:
    """Expand {platform}, {platform_label}, {platform_badge}, {platform_badge_inline}."""
    from repo_release_tools.tools.platform import get_display_label  # noqa: PLC0415

    platform = _effective_platform(docs)
    label = get_display_label(platform)
    repo_url = docs.source_repo_url or ""
    badge_assets_dir = _badge_assets_dir_for_target(docs)

    if "{platform_badge}" in content or "{platform_badge_inline}" in content:
        badge_linked = render_badge(
            platform,
            repo_url=repo_url,
            badge_style=docs.badge_style,
            badge_assets_dir=badge_assets_dir,
            badge_variant=docs.badge_variant,
            label=label,
            linked=True,
        )
        badge_inline = render_badge(
            platform,
            repo_url=repo_url,
            badge_style=docs.badge_style,
            badge_assets_dir=badge_assets_dir,
            badge_variant=docs.badge_variant,
            label=label,
            linked=False,
        )
        content = content.replace("{platform_badge}", badge_linked)
        content = content.replace("{platform_badge_inline}", badge_inline)

    # Expand specific variants if requested
    for variant in [
        "color",
        "dark",
        "light",
        "reto_dark",
        "reto_light",
        "adaptive",
        "adaptive_reto",
    ]:
        var_name = f"{{platform_badge_{variant}}}"
        actual_variant = variant.replace("_", "-")
        if var_name in content:
            badge = render_badge(
                platform,
                repo_url=repo_url,
                badge_style=docs.badge_style,
                badge_assets_dir=badge_assets_dir,
                badge_variant=actual_variant,
                label=label,
                linked=True,
            )
            content = content.replace(var_name, badge)

    content = content.replace("{platform}", platform)
    content = content.replace("{platform_label}", label)
    return content


@dataclass(frozen=True)
class InjectOptions:
    """Typed view of ``argparse.Namespace`` for ``rrt docs inject``.

    Built once via :meth:`from_args` at the top of :func:`_cmd_inject` so
    every flag has a single, typed read site instead of scattered
    ``getattr(args, ..., default)`` calls throughout the function body.
    """

    verbose: int
    root: str
    check: bool
    dry_run: bool
    add_anchors: bool

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> InjectOptions:
        """Build an :class:`InjectOptions` from a parsed ``argparse.Namespace``.

        Every flag below is given a real default by ``register()`` (or, for
        ``--verbose``, by cli.py's global parser), so a Namespace produced by
        argparse's own ``rrt docs inject`` parser always carries every
        attribute. The getattr fallbacks here absorb two other real callers:
        unit tests in tests/commands/test_docs_cmd.py that construct sparse
        ``argparse.Namespace`` objects by hand, and workflow/hooks.py's
        ``docs-inject`` dispatch case, which always sets ``root``, ``check``,
        ``dry_run``, and ``add_anchors`` explicitly but relies on this
        fallback for ``verbose`` timing.
        """
        return cls(
            verbose=getattr(args, "verbose", 0) or 0,
            root=getattr(args, "root", "."),
            check=getattr(args, "check", False),
            dry_run=getattr(args, "dry_run", False),
            add_anchors=getattr(args, "add_anchors", False),
        )


def _cmd_inject(args: argparse.Namespace) -> int:
    """Inject or verify all shared anchor blocks from [tool.rrt.docs.shared_blocks]."""
    opts = InjectOptions.from_args(args)
    from repo_release_tools import __version__ as rrt_version  # noqa: PLC0415

    check: bool = opts.check
    dry_run: bool = opts.dry_run
    add_anchors: bool = opts.add_anchors
    root = Path(opts.root).resolve()

    cfg = None
    try:
        cfg = load_config(root)
    except FileNotFoundError:
        pass
    except ValueError as exc:
        if not is_missing_tool_rrt_error(exc):
            raise

    if cfg is None:
        p = VerbosePrinter(verbose=opts.verbose)
        p.action("No rrt config found; skipping shared_blocks injection.")
        return 0

    if cfg.docs is not None and cfg.docs.shared_blocks:
        if dry_run:
            p = DryRunPrinter(dry_run=True, verbose=opts.verbose)
            for block in cfg.docs.shared_blocks:
                p.would_write(", ".join(block.targets), detail=f"anchor: {block.anchor_id!r}")
            return 0

        repo_url = (cfg.docs.source_repo_url or "") if cfg.docs else ""
        p = VerbosePrinter(verbose=opts.verbose)

        exit_code = 0
        for block in cfg.docs.shared_blocks:
            content = block.content.rstrip("\n")

            content = content.replace("{version}", rrt_version)
            content = content.replace("{repo_url}", repo_url)

            matched = sorted({p for pattern in block.targets for p in root.glob(pattern)})
            if not matched:
                p.warn(f"SharedBlock {block.anchor_id!r}: no target files matched.")
                continue

            for target_path in matched:
                rendered_content = content
                if cfg.docs:
                    rendered_content = _expand_platform_vars(rendered_content, cfg.docs)
                if add_anchors:
                    _prepend_anchor_if_missing(
                        target_path,
                        block.anchor_id,
                        position=block.position,
                        before_blank_lines=block.before_blank_lines,
                        after_blank_lines=block.after_blank_lines,
                    )
                exit_code = max(
                    exit_code,
                    apply_generated_docs(
                        rendered_content,
                        output_path=target_path,
                        check=check,
                        write=not check,
                        fail_on_change=False,
                        stdout=sys.stdout,
                        stderr=sys.stderr,
                        anchor_id=block.anchor_id,
                        stale_hint="rrt docs inject --check",
                    ),
                )

        return exit_code

    return 0


def _embed_shared_blocks_in_content(
    content: str,
    target_output_path: Path,
    root: Path,
    cfg: RrtConfig | None,
) -> str:
    """Return *content* with all matching shared blocks embedded in-memory.

    For each shared block whose target glob matches *target_output_path*, an
    anchor stub is inserted and immediately filled with the expanded block
    content.  This lets ``rrt docs publish`` produce the complete expected file
    state — including header/footer regions — so that ``publish --check`` and
    a subsequent ``rrt docs inject`` are both consistent.
    """
    from repo_release_tools import __version__ as rrt_version  # noqa: PLC0415

    if not (cfg and cfg.docs and cfg.docs.shared_blocks):
        return content

    repo_url = cfg.docs.source_repo_url or ""
    abs_target = (root / target_output_path).resolve()

    for block in cfg.docs.shared_blocks:
        matched = {p.resolve() for pattern in block.targets for p in root.glob(pattern)}
        if abs_target not in matched:
            continue

        block_content = block.content.rstrip("\n")
        block_content = block_content.replace("{version}", rrt_version)
        block_content = block_content.replace("{repo_url}", repo_url)
        block_content = _expand_platform_vars(block_content, cfg.docs)

        content = insert_anchor_stub_str(
            content,
            block.anchor_id,
            position=block.position,
            before_blank_lines=block.before_blank_lines,
            after_blank_lines=block.after_blank_lines,
        )
        replaced = replace_anchored_block(content, anchor_id=block.anchor_id, content=block_content)
        if replaced is not None:
            content = replaced

    return content


_TOC_ANCHOR = "toc"


def _embed_toc_in_content(
    content: str,
    output_path: Path,
    *,
    min_level: int = 2,
    max_level: int = 3,
) -> str:
    fmt = _detect_inject_format(output_path)
    toc_start = (
        f"{{/* {MDX_ANCHOR_START_TOKEN}{_TOC_ANCHOR} */}}"
        if fmt == "mdx"
        else f"<!-- {_MD_ANCHOR_START_TOKEN}{_TOC_ANCHOR} -->"
    )
    if toc_start not in content:
        return content
    headings = parse_headings(content)
    if not headings:
        return content
    toc = render_toc(headings, min_level=min_level, max_level=max_level)
    try:
        replaced = replace_anchored_block(content, anchor_id=_TOC_ANCHOR, content=toc, fmt=fmt)
    except ValueError:
        return content
    return replaced if replaced is not None else content


def _restore_shared_block_stubs(root: Path, rendered_targets: list) -> None:
    """Re-add anchor stubs for full-replacement targets after publish."""
    cfg = None
    try:
        cfg = load_config(root)
    except (FileNotFoundError, ValueError):
        return
    if not (cfg and cfg.docs and cfg.docs.shared_blocks):
        return
    for target, _content in rendered_targets:
        if target.anchor_id is not None:
            continue
        abs_target = (root / target.output_path).resolve()
        for block in cfg.docs.shared_blocks:
            matched = {p.resolve() for pattern in block.targets for p in root.glob(pattern)}
            if abs_target in matched:
                _prepend_anchor_if_missing(
                    abs_target,
                    block.anchor_id,
                    position=block.position,
                    before_blank_lines=block.before_blank_lines,
                    after_blank_lines=block.after_blank_lines,
                )


def _prepend_anchor_if_missing(
    path: Path,
    anchor_id: str,
    *,
    position: str = "prepend",
    before_blank_lines: int = 0,
    after_blank_lines: int = 1,
) -> None:
    """Ensure an empty anchor pair exists using the requested placement."""
    ensure_anchor_stub(
        path,
        anchor_id,
        position=position,
        before_blank_lines=before_blank_lines,
        after_blank_lines=after_blank_lines,
    )


# ---------------------------------------------------------------------------
# Badges (generate platform SVG badge files)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BadgesOptions:
    """Typed view of ``argparse.Namespace`` for ``rrt docs badges``.

    Built once via :meth:`from_args` at the top of :func:`_cmd_badges` so
    every flag has a single, typed read site instead of scattered
    ``getattr(args, ..., default)`` calls throughout the function body.
    """

    verbose: int
    root: str
    check: bool
    dry_run: bool
    output_dir: str | None
    all_platforms: bool
    platform: str | None
    variant: str | None

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> BadgesOptions:
        """Build a :class:`BadgesOptions` from a parsed ``argparse.Namespace``.

        Every flag below is given a real default by ``register()`` (or, for
        ``--verbose``, by cli.py's global parser), so a Namespace produced by
        argparse's own ``rrt docs badges`` parser always carries every
        attribute. The getattr fallbacks here exist only because some unit
        tests in tests/commands/test_docs_cmd.py / test_docs_api.py construct
        sparse ``argparse.Namespace`` objects by hand; ``rrt docs badges`` is
        not currently dispatched from workflow/hooks.py.
        """
        return cls(
            verbose=getattr(args, "verbose", 0) or 0,
            root=getattr(args, "root", "."),
            check=getattr(args, "check", False),
            dry_run=getattr(args, "dry_run", False),
            output_dir=getattr(args, "output_dir", None),
            all_platforms=getattr(args, "all_platforms", False),
            platform=getattr(args, "platform", None),
            variant=getattr(args, "variant", None),
        )


def _cmd_badges(args: argparse.Namespace) -> int:
    """Generate platform SVG badge files into docs/public/assets/badges/."""
    opts = BadgesOptions.from_args(args)
    from repo_release_tools.tools.platform import KNOWN_LABEL_KEYS, get_badge_svg  # noqa: PLC0415

    check: bool = opts.check
    dry_run: bool = opts.dry_run
    root = Path(opts.root).resolve()
    output_dir_arg: str | None = opts.output_dir
    all_platforms: bool = opts.all_platforms
    platform_arg: str | None = opts.platform
    variant_arg: str | None = opts.variant

    cfg = None
    try:
        cfg = load_config(root)
    except (FileNotFoundError, ValueError):
        pass

    docs = (cfg.docs if cfg and cfg.docs else None) or DocsConfig()
    assets_dir = output_dir_arg or docs.badge_assets_dir
    output_path = root / assets_dir

    if all_platforms or platform_arg is None:
        platforms = list(KNOWN_LABEL_KEYS)
    else:
        platforms = [platform_arg]

    variants = (
        ["color", "dark", "light", "reto-dark", "reto-light"]
        if variant_arg is None
        else [variant_arg]
    )

    p = DryRunPrinter(dry_run=dry_run, verbose=opts.verbose)
    p.header("rrt docs badges")

    exit_code = 0
    for plat in platforms:
        for variant in variants:
            svg = get_badge_svg(plat, variant)
            suffix = f"-{variant}" if variant != "color" else ""
            dest = output_path / f"{plat}{suffix}.svg"
            if dry_run:
                p.would_write(str(dest), detail=f"platform: {plat!r}, variant: {variant!r}")
                continue
            exit_code = max(
                exit_code,
                apply_generated_docs(
                    svg,
                    output_path=dest,
                    check=check,
                    write=not check,
                    fail_on_change=False,
                    stdout=sys.stdout,
                    stderr=sys.stderr,
                    stale_hint="rrt docs badges",
                ),
            )

    return exit_code


# ---------------------------------------------------------------------------
# API index sub-action
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ApiOptions:
    """Typed view of ``argparse.Namespace`` for ``rrt docs api``.

    Built once via :meth:`from_args` at the top of :func:`_cmd_api` so every
    flag has a single, typed read site instead of scattered ``getattr(args,
    ..., default)`` calls throughout the function body.
    """

    verbose: int
    root: str
    format: str
    output: str | None
    dry_run: bool

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> ApiOptions:
        """Build an :class:`ApiOptions` from a parsed ``argparse.Namespace``.

        Every flag below is given a real default by ``register()`` (or, for
        ``--verbose``, by cli.py's global parser), so a Namespace produced by
        argparse's own ``rrt docs api`` parser always carries every
        attribute. The getattr fallbacks here exist only because some unit
        tests in tests/commands/test_docs_api*.py construct sparse
        ``argparse.Namespace`` objects by hand; ``rrt docs api`` is not
        currently dispatched from workflow/hooks.py.
        """
        return cls(
            verbose=getattr(args, "verbose", 0) or 0,
            root=getattr(args, "root", "."),
            format=getattr(args, "format", None) or "md",
            output=getattr(args, "output", None),
            dry_run=getattr(args, "dry_run", False),
        )


def _cmd_api(args: argparse.Namespace) -> int:
    """Emit a structured index of all rrt CLI commands and arguments."""
    opts = ApiOptions.from_args(args)
    from repo_release_tools.cli import build_parser  # noqa: PLC0415
    from repo_release_tools.docs.api_index import (  # noqa: PLC0415
        build_api_index,
        load_hooks,
        render_api_json,
        render_api_md,
        render_api_txt,
    )

    fmt: str = opts.format
    output_arg: str | None = opts.output
    dry_run: bool = opts.dry_run
    root = Path(opts.root).resolve()

    p = DryRunPrinter(dry_run=dry_run, verbose=opts.verbose)

    # When the rendered payload goes directly to stdout, suppress the status
    # header/footer so callers can safely pipe output (e.g. to `jq`).
    emit_to_stdout = not output_arg

    if not emit_to_stdout:
        p.header("rrt docs api")

    hook_map = load_hooks(root)
    parser = build_parser()
    entries = build_api_index(parser, hook_map=hook_map)

    match fmt:
        case "md":
            rendered = render_api_md(entries)
        case "txt":
            rendered = render_api_txt(entries)
        case "json":
            rendered = render_api_json(entries)
        case _:
            p.line(
                f"Unsupported API format {fmt!r}. Use md, txt, or json.",
                ok=False,
                stream=sys.stderr,
            )
            return 1

    if output_arg and not dry_run:
        output_path = Path(output_arg)
        if not output_path.is_absolute():
            output_path = root / output_path
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(rendered, encoding="utf-8")
        p.ok(f"API index written: {output_path}")
    elif dry_run and output_arg:
        output_path = Path(output_arg)
        if not output_path.is_absolute():
            output_path = root / output_path
        p.would_write(str(output_path), detail=f"rrt API index ({fmt})")
    else:
        sys.stdout.write(rendered)

    if not emit_to_stdout:
        p.footer("Done.")
    return 0


# ---------------------------------------------------------------------------
# Suggest docstrings (scaffold + lint)
# ---------------------------------------------------------------------------


def _cmd_suggest(args: argparse.Namespace) -> int:
    """Suggest or apply rich module docstrings for command modules."""
    return cmd_docs_suggest(args)


# ---------------------------------------------------------------------------
# Map (per-directory purpose docs)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MapOptions:
    """Typed view of ``argparse.Namespace`` for ``rrt docs map``.

    Built once via :meth:`from_args` at the top of :func:`_cmd_map` so every
    flag has a single, typed read site instead of scattered ``getattr(args,
    ..., default)`` / ``args.x`` calls throughout the function body.
    """

    verbose: int
    root: str
    dry_run: bool
    check: bool
    json: bool = False

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> MapOptions:
        """Build a :class:`MapOptions` from a parsed ``argparse.Namespace``.

        Every flag below is given a real default by ``register()`` (or, for
        ``--verbose``, by cli.py's global parser), so a Namespace produced by
        argparse's own ``rrt docs map`` parser always carries every
        attribute. The getattr fallbacks here absorb two other real callers:
        unit tests in tests/commands/test_docs_map_cli.py that construct
        sparse ``argparse.Namespace`` objects by hand, and
        workflow/hooks.py's ``docs-map-update``/``docs-map-check`` dispatch
        cases, which always set ``root``, ``check``, and ``dry_run``
        explicitly but rely on this fallback for ``verbose`` timing.
        """
        return cls(
            verbose=getattr(args, "verbose", 0) or 0,
            root=getattr(args, "root", "."),
            dry_run=getattr(args, "dry_run", False),
            check=getattr(args, "check", False),
            json=getattr(args, "json", False),
        )


def _warn_legacy_map_lock(p: DryRunPrinter, lock: Path | None, cwd: Path) -> None:
    """Warn on stderr that a leftover docs-map lock file is ignored.

    Args:
        p: Printer used for the warning.
        lock: Path returned by ``legacy_lockfile``, or ``None`` when absent.
        cwd: Resolved project root; the lock is shown relative to it when it lies below it.
    """
    if lock is None:
        return
    shown = lock.relative_to(cwd).as_posix() if lock.is_relative_to(cwd) else lock.as_posix()
    p.warn(f"{shown} is no longer used by rrt docs map; delete it.", stream=sys.stderr)


def _map_check_fix(
    opts: MapOptions, drift: list[DriftItem], map_cfg: MapConfig, repo_root: Path
) -> CheckFix | None:
    """Build the repair for a failing ``rrt docs map --check``.

    A ``malformed-anchor`` item is not a repair target: ``rrt docs map`` skips
    that file, so only a person can fix it. When nothing else drifted there is
    no command to offer.

    The files listed are those a real run writes, which can include a parent
    whose own block is current: creating a child file changes the parent's tree.

    Args:
        opts: Parsed options; a non-default ``--root`` is repeated in the command.
        drift: The drift items found; each names a directory whose purpose file changes.
        map_cfg: Map configuration; names the purpose file.
        repo_root: Resolved repository root.

    Returns:
        ``rrt docs map`` and the purpose files it rewrites, relative to the root,
        or ``None`` when every item needs a manual repair.
    """
    from repo_release_tools.commands.docs_map_lock import (  # noqa: PLC0415
        MALFORMED_ANCHOR,
        repair_directories,
    )

    if all(item.kind == MALFORMED_ANCHOR for item in drift):
        return None
    command = "rrt docs map"
    if opts.root != ".":
        command += f" --root {shlex.quote(opts.root)}"
    touches = [
        f"{rel}/{map_cfg.file_name}" for rel in repair_directories(map_cfg, repo_root, drift)
    ]
    return CheckFix(command=command, touches=tuple(touches))


def _drift_problem(item: DriftItem, file_name: str) -> str:
    """Describe one drift item; a malformed anchor also names the manual repair."""
    from repo_release_tools.commands.docs_map_lock import MALFORMED_ANCHOR  # noqa: PLC0415

    problem = f"{item.kind}: {item.directory}"
    if item.kind == MALFORMED_ANCHOR:
        problem += f" (restore the end marker in {item.directory}/{file_name})"
    return problem


def _check_map(
    p: DryRunPrinter, opts: MapOptions, map_cfg: MapConfig, cwd: Path, json_out: IO[str]
) -> int:
    """Compare the generated blocks with the files and report drift, the fix and JSON."""
    from repo_release_tools.commands.docs_map_lock import detect_drift  # noqa: PLC0415

    drift = detect_drift(map_cfg, cwd)
    if not drift:
        p.ok("docs map is up-to-date.")
        emit_check_ok(p, check="docs-map", as_json=opts.json, json_out=json_out)
        return 0
    p.line(
        f"docs map is stale: {len(drift)} drift item(s).",
        ok=False,
        stream=sys.stderr,
    )
    problems = [_drift_problem(item, map_cfg.file_name) for item in drift]
    for problem in problems:
        p.line(problem, ok=None, stream=sys.stderr)
    emit_check_failure(
        p,
        check="docs-map",
        problems=problems,
        fix=_map_check_fix(opts, drift, map_cfg, cwd),
        as_json=opts.json,
        json_out=json_out,
    )
    return 1


def _cmd_map(args: argparse.Namespace) -> int:
    """Generate or check per-directory purpose docs via `rrt docs map`.

    With ``--check --json`` every human line goes to stderr and stdout carries
    exactly one JSON object; ``--json`` has no effect without ``--check``.
    """
    as_json = bool(getattr(args, "json", False) and getattr(args, "check", False))
    with json_stdout_guard(as_json) as json_out:
        return _run_map(args, json_out)


def _run_map(args: argparse.Namespace, json_out: IO[str]) -> int:
    """Run :func:`_cmd_map`; ``json_out`` receives the ``--check --json`` object."""
    from repo_release_tools.commands.docs_map import generate  # noqa: PLC0415
    from repo_release_tools.commands.docs_map_lock import legacy_lockfile  # noqa: PLC0415

    opts = MapOptions.from_args(args)
    as_json = opts.json and opts.check
    # Resolve once at the boundary: the map helpers resolve the map root and
    # call ``relative_to(repo_root)``, which fails against a relative ``"."``.
    cwd = Path(opts.root).resolve()
    p = DryRunPrinter(dry_run=opts.dry_run, verbose=opts.verbose)
    try:
        docs_cfg = _config_for_cwd(cwd)
    except (FileNotFoundError, ValueError) as exc:
        if not as_json:
            raise
        p.line(str(exc), ok=False, stream=sys.stderr)
        emit_check_error(p, check="docs-map", message=str(exc), as_json=as_json, json_out=json_out)
        return 1

    if docs_cfg.map is None:
        message = "[tool.rrt.docs.map] is not configured."
        p.line(message, ok=False, stream=sys.stderr)
        emit_check_error(p, check="docs-map", message=message, as_json=as_json, json_out=json_out)
        return 1

    map_cfg = docs_cfg.map
    _warn_legacy_map_lock(p, legacy_lockfile(map_cfg, cwd), cwd)

    if opts.check:
        return _check_map(p, opts, map_cfg, cwd, json_out)

    p.header(
        "Generating purpose docs",
        Root=str(cwd / map_cfg.root),
        File=map_cfg.file_name,
        on_conflict=map_cfg.on_conflict,
    )
    p.section("Results")

    results = generate(map_cfg, cwd, dry_run=p.dry_run)
    counts: dict[str, int] = {}
    for r in results:
        counts[r.status] = counts.get(r.status, 0) + 1
        rel = r.file_path.relative_to(cwd).as_posix()
        if r.status == "malformed":
            p.warn(
                f"malformed-anchor: {rel} has no end marker; restore it by hand.",
                stream=sys.stderr,
            )
        elif p.dry_run:
            p.would_write(rel, detail=r.status)
        else:
            p.action(f"{r.status}: {rel}")

    summary = ", ".join(f"{count} {status}" for status, count in sorted(counts.items()))
    p.footer(f"Done. {summary or 'no target directories'}")
    return 0


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DispatchOptions:
    """Typed view of ``argparse.Namespace`` for the ``rrt docs`` dispatcher.

    Built once via :meth:`from_args` at the top of :func:`cmd_docs` so both
    flags it reads directly have typed read sites instead of
    ``getattr(args, ..., default)`` calls; each sub-action re-reads the full
    Namespace via its own Options class.
    """

    verbose: int
    docs_action: str

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> DispatchOptions:
        """Build a :class:`DispatchOptions` from a parsed ``argparse.Namespace``.

        ``docs_action`` is set by every dispatch path (register()'s
        subparsers default to ``None``, but the top-level ``rrt docs``
        parser and every workflow/hooks.py case set it explicitly), so the
        getattr fallback here exists only for unit tests that construct a
        bare ``argparse.Namespace()`` without it.
        """
        return cls(
            verbose=getattr(args, "verbose", 0) or 0,
            docs_action=getattr(args, "docs_action", "generate"),
        )


def cmd_docs(args: argparse.Namespace) -> int:
    """Dispatch rrt docs sub-actions."""
    opts = DispatchOptions.from_args(args)
    sub = opts.docs_action
    match sub:
        case "generate":
            return _cmd_generate(args)
        case "check":
            return _cmd_check(args)
        case "publish":
            return _cmd_publish(args)
        case "inject":
            return _cmd_inject(args)
        case "suggest":
            return _cmd_suggest(args)
        case "badges":
            return _cmd_badges(args)
        case "api":
            return _cmd_api(args)
        case "map":
            return _cmd_map(args)
    p = VerbosePrinter(verbose=opts.verbose)
    p.line(f"Unknown docs action: {sub!r}", ok=False, stream=sys.stderr)
    return 1


# ---------------------------------------------------------------------------
# register
# ---------------------------------------------------------------------------

_FORMATS = ["md", "txt", "rich", "clipboard", "json", "toml"]

DOCS_EPILOG = """\
Examples:
  rrt docs generate                         # explicit mode, md output to stdout
  rrt docs generate --format toml           # write .rrt/docs.lock.toml
  rrt docs generate --format rich           # colourised terminal preview
    rrt docs check                            # exits 1 if lockfile is stale
    rrt docs suggest                          # suggest rich module docstrings
  rrt docs generate --lang python,go        # multi-language extraction
  rrt docs api                              # emit rrt API index (Markdown)
  rrt docs api --format json                # emit rrt API index as JSON
"""


def _add_docs_generate_arguments(parser: argparse.ArgumentParser) -> None:
    """Register the ``docs generate`` flag set on ``parser``.

    Single source of truth for this sub-action's flags. Consumed by both the
    real ``rrt docs generate`` subparser built in :func:`register` and by
    ``workflow/hooks.py``'s ``docs-generate`` subparser, so the two surfaces
    can no longer drift out of sync.
    """
    parser.add_argument(
        "--format",
        choices=_FORMATS,
        default=None,
        help="Output format (default: first format in config, usually md).",
    )
    parser.add_argument(
        "--lang",
        default=None,
        metavar="LANGS",
        help="Comma-separated language filter, e.g. python,go (overrides config).",
    )
    parser.add_argument(
        "--root",
        default=".",
        metavar="PATH",
        help="Project root directory (default: current directory).",
    )
    add_dry_run_flag(parser)


def _add_docs_publish_arguments(parser: argparse.ArgumentParser) -> None:
    """Register the ``docs publish`` flag set on ``parser``.

    Single source of truth for this sub-action's flags. Consumed by both the
    real ``rrt docs publish`` subparser built in :func:`register` and by
    ``workflow/hooks.py``'s ``docs-publish`` subparser.
    """
    parser.add_argument(
        "--check",
        action="store_true",
        default=False,
        help="Fail if any generated file is stale; do not write.",
    )
    parser.add_argument(
        "--fail-on-change",
        action="store_true",
        default=False,
        help="Exit 1 after writing (for pre-commit hook workflows).",
    )
    add_dry_run_flag(parser)


def _add_docs_inject_arguments(parser: argparse.ArgumentParser) -> None:
    """Register the ``docs inject`` flag set on ``parser``.

    Single source of truth for this sub-action's flags. Consumed by both the
    real ``rrt docs inject`` subparser built in :func:`register` and by
    ``workflow/hooks.py``'s ``docs-inject`` subparser.
    """
    parser.add_argument(
        "--check",
        action="store_true",
        default=False,
        help="Fail if any anchor block is stale; do not write.",
    )
    parser.add_argument(
        "--root",
        default=".",
        metavar="PATH",
        help="Project root directory (default: current directory).",
    )
    add_dry_run_flag(parser, verb="updating files")
    parser.add_argument(
        "--add-anchors",
        action="store_true",
        default=False,
        help="Prepend missing anchor stubs to target files (first-time setup).",
    )


def _add_docs_map_arguments(parser: argparse.ArgumentParser) -> None:
    """Register the ``docs map`` flag set on ``parser``.

    Single source of truth for this sub-action's flags. Consumed by both the
    real ``rrt docs map`` subparser built in :func:`register` and by
    ``workflow/hooks.py``'s ``docs-map-update``/``docs-map-check`` subparsers
    (the latter overrides ``--check``'s default to ``True`` via
    ``set_defaults`` so it fails closed without exposing an extra flag).
    """
    parser.add_argument(
        "--check",
        action="store_true",
        default=False,
        help="Fail if any directory's purpose doc differs from the generated block.",
    )
    parser.add_argument(
        "--root",
        default=".",
        metavar="PATH",
        help="Project root directory (default: current directory).",
    )
    add_json_flag(parser)
    add_dry_run_flag(parser, verb="writing files")


@register_command(name="docs", category=CommandCategory.READ, group=CommandGroup.REPO_HEALTH)
def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register the docs command."""
    parser = subparsers.add_parser(
        "docs",
        help="Extract and manage source-owned documentation blocks.",
        description=(
            "Scan source files and extract inline documentation blocks\n"
            "across Python, TypeScript/JavaScript, Go, Rust, Bash/Zsh, Fish, and PowerShell.\n\n"
            "Sub-actions: generate (default), check, publish, inject, suggest, api"
        ),
        epilog=DOCS_EPILOG,
    )
    parser.add_argument(
        "--root",
        default=".",
        metavar="PATH",
        help="Project root directory (default: current directory).",
    )
    add_dry_run_flag(parser)

    sub = parser.add_subparsers(dest="docs_action")

    # ── generate ──────────────────────────────────────────────────────────
    gen_p = sub.add_parser(
        "generate",
        help="Extract docs and emit in the selected format.",
    )
    _add_docs_generate_arguments(gen_p)

    # ── check ─────────────────────────────────────────────────────────────
    chk_p = sub.add_parser(
        "check",
        help="Exit 1 if the docs lockfile is stale.",
    )
    chk_p.add_argument(
        "--lock-file",
        default=None,
        metavar="PATH",
        help="Path to the lock file (default: from config or .rrt/docs.lock.toml).",
    )
    chk_p.add_argument(
        "--root",
        default=".",
        metavar="PATH",
        help="Project root directory (default: current directory).",
    )

    parser.set_defaults(handler=cmd_docs)
    gen_p.set_defaults(handler=cmd_docs)
    chk_p.set_defaults(handler=cmd_docs)

    # ── publish ───────────────────────────────────────────────────────────
    pub_p = sub.add_parser(
        "publish",
        help="Write CLI-reference docs from the live rrt parser.",
    )
    _add_docs_publish_arguments(pub_p)
    pub_p.set_defaults(handler=cmd_docs)

    # ── inject ────────────────────────────────────────────────────────────
    inj_p = sub.add_parser(
        "inject",
        help="Inject shared anchor blocks defined in [tool.rrt.docs.shared_blocks].",
    )
    _add_docs_inject_arguments(inj_p)
    inj_p.set_defaults(handler=cmd_docs)

    # ── suggest ───────────────────────────────────────────────────────────
    sug_p = sub.add_parser(
        "suggest",
        help="Suggest or scaffold rich module docstrings for Python files.",
    )
    sug_p.add_argument(
        "paths",
        nargs="*",
        default=(),
        help="Optional files or directories to scan; defaults to the command modules.",
    )
    sug_p.add_argument(
        "--root",
        default=".",
        metavar="PATH",
        help="Project root directory (default: current directory).",
    )
    sug_p.add_argument(
        "--min-chars",
        type=int,
        default=None,
        metavar="N",
        help="Minimum docstring length to accept (default: config or 150).",
    )
    sug_p.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="Write scaffold docstrings back into the target files.",
    )
    sug_p.set_defaults(handler=cmd_docs)

    # ── badges ────────────────────────────────────────────────────────────
    bdg_p = sub.add_parser(
        "badges",
        help="Generate platform SVG badge files into docs/public/assets/badges/.",
    )
    bdg_p.add_argument(
        "--platform",
        default=None,
        metavar="PLATFORM",
        help="Generate badge for a single platform (e.g. github, gitlab).",
    )
    bdg_p.add_argument(
        "--all-platforms",
        action="store_true",
        default=False,
        help="Generate badges for all known platforms (default when --platform is omitted).",
    )
    bdg_p.add_argument(
        "--output-dir",
        default=None,
        metavar="PATH",
        help="Override output directory (default: badge_assets_dir from config).",
    )
    bdg_p.add_argument(
        "--check",
        action="store_true",
        default=False,
        help="Fail if any badge file is stale; do not write.",
    )
    bdg_p.add_argument(
        "--root",
        default=".",
        metavar="PATH",
        help="Project root directory (default: current directory).",
    )
    add_dry_run_flag(bdg_p)
    bdg_p.add_argument(
        "--variant",
        default=None,
        choices=["color", "dark", "light", "reto-dark", "reto-light"],
        help="Generate only one visual variant (default: all available).",
    )
    bdg_p.set_defaults(handler=cmd_docs)

    # ── api ───────────────────────────────────────────────────────────────
    api_p = sub.add_parser(
        "api",
        help="Emit a structured index of all rrt CLI commands and arguments.",
    )
    api_p.add_argument(
        "--format",
        choices=["md", "txt", "json"],
        default="md",
        help="Output format for the API index (default: md).",
    )
    api_p.add_argument(
        "--output",
        default=None,
        metavar="FILE",
        help="Write output to FILE instead of stdout.",
    )
    api_p.add_argument(
        "--root",
        default=".",
        metavar="PATH",
        help="Project root directory (default: current directory).",
    )
    add_dry_run_flag(api_p)
    api_p.set_defaults(handler=cmd_docs)

    # ── map ───────────────────────────────────────────────────────────────
    map_p = sub.add_parser(
        "map",
        help="Generate per-directory purpose docs from [tool.rrt.docs.map].",
    )
    _add_docs_map_arguments(map_p)
    map_p.set_defaults(handler=cmd_docs)

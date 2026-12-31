"""Configuration loading for rrt."""

from __future__ import annotations

import difflib
import glob
import json
import tomllib
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from glob import has_magic
from pathlib import Path, PurePosixPath
from typing import Any, cast
from urllib.parse import urlsplit

from repo_release_tools.conventions import TypeRegistry, build_registry

from .arch_config import _load_architecture_config
from .artifact_protection import _load_artifact_protection
from .docs_config import _VALID_LANGUAGES, _load_docs_config, _load_eol_config
from .folders_config import _load_folders_config
from .git_config import _load_gates, _load_git_config, _load_tree_config
from .model import (
    _AUTO,
    _BRANCH_TYPE_IDENTIFIER_RE,
    _IGNORE_DIR_NAMES,
    _PYTHON_VERSION_VAR_RE,
    _RESERVED_BRANCH_TYPES,
    AUTODETECTED_CONFIG_BASENAME,
    CONFIG_FILE_CANDIDATES,
    CONFIG_SECTION_BY_FILE,
    DEFAULT_APPROVAL_ENVIRONMENT,
    DEFAULT_APPROVAL_SOURCES,
    DEFAULT_CHANGELOG,
    DEFAULT_CHANGELOG_WORKFLOW,
    DEFAULT_INIT_CONFIG,
    DEFAULT_LOCK_COMMAND,
    DEFAULT_PIN_POLICY,
    DEFAULT_PRERELEASE_BASE,
    DEFAULT_RELEASE_BRANCH,
    DEFAULT_SNAPSHOT_MESSAGES,
    DEFAULT_TAG_PREFIX,
    GENERIC_TOOL_RRT_EXAMPLE,
    GO_TOOL_RRT_EXAMPLE,
    MCP_SERVER_TOOL_RRT_EXAMPLE,
    MCPB_TARGET_COMMENT,
    NODE_TOOL_RRT_EXAMPLE,
    PYTHON_TOOL_RRT_EXAMPLE,
    RUST_TOOL_RRT_EXAMPLE,
    VALID_CHANGELOG_WORKFLOWS,
    VALID_CI_FORMATS,
    VALID_PIN_POLICIES,
    VALID_PIN_TARGET_MISSING,
    VALID_PRERELEASE_BASES,
    VALID_TAG_SPELLINGS,
    VALID_TARGET_KINDS,
    VALID_UPSTREAM_PROVIDERS,
    VALID_VERSION_SCHEMES,
    ArchitectureConfig,
    ArchLayer,
    ArchLayerEntry,
    ArchUnit,
    ArtifactProtection,
    ArtifactTarget,
    CommandGroupEntry,
    ConsumedArtifact,
    ContentException,
    ContentRule,
    DocsConfig,
    DocsSkeletonConfig,
    EolConfig,
    EolOverride,
    FieldTarget,
    FieldTargetEntry,
    FolderContentCheck,
    FolderPolicyConfig,
    FolderRule,
    FolderScaffoldFile,
    FolderTemplate,
    GateSpec,
    GeneratedAsset,
    GitConfig,
    MapConfig,
    MissingRrtConfigError,
    PinTarget,
    PublishTarget,
    ReleaseConfig,
    RrtConfig,
    SharedBlock,
    TopicPageEntry,
    TreeConfig,
    VersionGroup,
    VersionTarget,
    find_changelog_file,
    is_missing_tool_rrt_error,
)
from .release_config import _load_mcp_config, _load_release_config


def load_config(root: Path) -> RrtConfig:
    """Load explicit rrt config, or fall back to supported zero-config detection."""
    missing_tool_rrt: list[Path] = []
    for config_file in iter_config_files(root):
        try:
            return load_config_from_path(root, config_file)
        except MissingRrtConfigError:
            missing_tool_rrt.append(config_file)
        except ValueError:
            raise

    autodetected = autodetect_config(root)
    if autodetected is not None:
        return autodetected

    if missing_tool_rrt:
        checked = ", ".join(str(path.relative_to(root)) for path in missing_tool_rrt)
        raise ValueError(f"Missing rrt configuration in supported config files: {checked}")

    expected = ", ".join(CONFIG_FILE_CANDIDATES)
    raise FileNotFoundError(f"Missing supported config file in {root} (checked: {expected})")


def load_extra_branch_types(cwd: Path) -> tuple[str, ...]:
    """Load extra_branch_types from the rrt config in *cwd*, if available.

    Returns an empty tuple when no config file exists or when the config does not
    contain an ``[tool.rrt]`` section.  Raises ``ValueError`` for any other
    configuration error (e.g. TOML parse errors or invalid ``extra_branch_types``
    values) so that misconfiguration is visible rather than silently ignored.
    """
    try:
        cfg = load_config(cwd)
        return cfg.extra_branch_types
    except FileNotFoundError:
        return ()
    except ValueError as exc:
        if is_missing_tool_rrt_error(exc):
            return ()
        raise ValueError(f"Failed to load extra_branch_types configuration: {exc}") from exc


def load_release_branch_templates(cwd: Path) -> tuple[str, ...]:
    """Load the ``release_branch`` templates of every version group in *cwd*.

    Returns the default template when no config file exists or when the config
    does not contain an ``[tool.rrt]`` section.  Raises ``ValueError`` for any
    other configuration error, like :func:`load_extra_branch_types`.
    """
    try:
        cfg = load_config(cwd)
    except FileNotFoundError:
        return (DEFAULT_RELEASE_BRANCH,)
    except ValueError as exc:
        if is_missing_tool_rrt_error(exc):
            return (DEFAULT_RELEASE_BRANCH,)
        raise ValueError(f"Failed to load release_branch configuration: {exc}") from exc
    return tuple(dict.fromkeys(group.release_branch for group in cfg.version_groups))


def load_extra_commit_types(cwd: Path) -> tuple[str, ...]:
    """Load extra_commit_types from the rrt config in *cwd*, if available.

    Returns an empty tuple when no config file exists or when the config does not
    contain an ``[tool.rrt]`` section.  Raises ``ValueError`` for any other
    configuration error (e.g. TOML parse errors or invalid ``extra_commit_types``
    values) so that misconfiguration is visible rather than silently ignored.
    """
    try:
        cfg = load_config(cwd)
        return cfg.extra_commit_types
    except FileNotFoundError:
        return ()
    except ValueError as exc:
        if is_missing_tool_rrt_error(exc):
            return ()
        raise ValueError(f"Failed to load extra_commit_types configuration: {exc}") from exc


def load_type_registry(cwd: Path) -> TypeRegistry:
    """Load the resolved commit and branch types for the repository in *cwd*.

    Returns the built-in registry when no config file exists or when the
    config has no ``[tool.rrt]`` section. Raises ``ValueError`` for any other
    configuration error, so a broken type definition is never silently
    replaced by the defaults.
    """
    try:
        return load_config(cwd).types
    except FileNotFoundError:
        return TypeRegistry()
    except ValueError as exc:
        if is_missing_tool_rrt_error(exc):
            return TypeRegistry()
        raise ValueError(f"Failed to load commit/branch type configuration: {exc}") from exc


def load_primary_remote(cwd: Path) -> str:
    """Load primary_remote from the rrt config in *cwd*, if available.

    Returns ``"origin"`` when no config file exists or when the config does not
    contain an ``[tool.rrt]`` section. Raises ``ValueError`` for any other
    configuration error (e.g. TOML parse errors or an invalid ``primary_remote``
    value) so that misconfiguration is visible rather than silently ignored.
    """
    try:
        cfg = load_config(cwd)
        return cfg.primary_remote
    except FileNotFoundError:
        return "origin"
    except ValueError as exc:
        if is_missing_tool_rrt_error(exc):
            return "origin"
        raise ValueError(f"Failed to load primary_remote configuration: {exc}") from exc


def load_publish_targets(cwd: Path) -> dict[str, PublishTarget]:
    """Load ``[tool.rrt.publish_targets]`` from the rrt config in *cwd*, if available.

    Only this table is read, so a problem elsewhere in the config cannot hide a target
    that needs an approval. Returns an empty dict when no config file or no
    ``[tool.rrt]`` section exists.

    Raises:
        ValueError: When the config cannot be read or the table is invalid.
    """
    for config_file in iter_config_files(cwd):
        try:
            raw = _load_raw_config(config_file)
            return _load_publish_targets(raw.get("publish_targets", {}))
        except MissingRrtConfigError:
            continue
        except (OSError, ValueError) as exc:
            raise ValueError(f"Failed to load the publish targets: {exc}") from exc
    return {}


def load_git_config(cwd: Path) -> GitConfig:
    """Load ``[tool.rrt.git]`` from the rrt config in *cwd*, if available.

    Returns an empty :class:`GitConfig` when no config file exists or when the
    config has no ``[tool.rrt]`` section. Any other configuration error raises
    ``ValueError`` so misconfiguration stays visible.
    """
    try:
        return load_config(cwd).git
    except FileNotFoundError:
        return GitConfig()
    except ValueError as exc:
        if is_missing_tool_rrt_error(exc):
            return GitConfig()
        raise ValueError(f"Failed to load [tool.rrt.git] configuration: {exc}") from exc


def load_gates(cwd: Path) -> tuple[GateSpec, ...]:
    """Load ``[[tool.rrt.gates]]`` from the rrt config in *cwd*, if available.

    Returns ``()`` when no config file or ``[tool.rrt]`` section exists. Any
    other configuration error raises ``ValueError``.
    """
    try:
        return load_config(cwd).gates
    except FileNotFoundError:
        return ()
    except ValueError as exc:
        if is_missing_tool_rrt_error(exc):
            return ()
        raise ValueError(f"Failed to load [[tool.rrt.gates]] configuration: {exc}") from exc


def ignore_dir_names() -> frozenset[str]:
    """Return directory names skipped during recursive source scanning."""
    return _IGNORE_DIR_NAMES


def find_config_file(root: Path) -> Path:
    """Find the first supported config file that contains [tool.rrt]."""
    return load_config(root).config_file


def iter_config_files(root: Path) -> list[Path]:
    """Return supported config files that exist in discovery order."""
    return [root / candidate for candidate in CONFIG_FILE_CANDIDATES if (root / candidate).exists()]


def find_repo_root(start: Path) -> Path:
    """Return the nearest ancestor that looks like an rrt repository root.

    The search walks upward from *start* and stops at the first directory that
    either contains a supported rrt config file or can be auto-detected as a
    valid zero-config repository root.  If nothing matches, the resolved
    starting directory is returned unchanged so callers can still emit the
    existing "no config found" guidance from that location.
    """
    resolved = start.resolve()
    for candidate in (resolved, *resolved.parents):
        if iter_config_files(candidate):
            return candidate
        if autodetect_config(candidate) is not None:
            return candidate
    return resolved


def load_or_autodetect_config(root: Path) -> RrtConfig:
    """Load explicit config, or fall back to safe auto-detection."""
    try:
        return load_config(root)
    except FileNotFoundError:
        autodetected = autodetect_config(root)
        if autodetected is not None:
            return autodetected
        raise
    except ValueError as exc:
        if not is_missing_tool_rrt_error(exc):
            raise
        autodetected = autodetect_config(root)
        if autodetected is not None:
            return autodetected
        raise


def autodetect_config(root: Path) -> RrtConfig | None:
    """Build an implicit config from common root-level version files.

    An MCP Registry ``server.json`` joins the detected manifests when a bump could keep
    it in step with them (:func:`_add_server_json`).
    """
    config = _autodetect_manifests(root)
    return None if config is None else _add_server_json(config)


def _add_server_json(config: RrtConfig) -> RrtConfig:
    """Return *config* with the root's MCP Registry ``server.json`` as its last target.

    The file joins only when it already holds the version of the primary target in all
    of its fields. Otherwise the config stays as it is, with a note for
    :func:`format_autodetected_config_notice`. A repository that released without
    ``server.json`` so far keeps doing so, instead of failing on a file it never listed.
    """
    path = config.root / "server.json"
    if not _is_mcp_server_json(path):
        return config
    group = config.resolve_group()
    primary = group.primary_target()
    if reason := _server_json_obstacle(path, primary):
        return replace(config, autodetect_notes=(f"server.json was left out: {reason}",))
    server = VersionTarget(path=path, kind="mcp_server_json")
    joined = replace(
        group, version_targets=[*group.version_targets, server], version_source=primary.path
    )
    return replace(config, version_groups=[joined])


def _is_mcp_server_json(path: Path) -> bool:
    """Return whether *path* is a versioned document with the MCP Registry schema."""
    if not _json_string_field_exists(path, field="version"):
        return False
    schema = json.loads(path.read_text(encoding="utf-8")).get("$schema")
    try:
        host = urlsplit(schema).hostname if isinstance(schema, str) else None
    except ValueError:
        return False
    return f".{host}".endswith(".modelcontextprotocol.io")


def _server_json_obstacle(path: Path, primary: VersionTarget) -> str | None:
    """Return why the server.json at *path* cannot follow *primary*, or None.

    The version helpers are imported here because their module imports this package.
    """
    from repo_release_tools.sync.matching import same_in_any_spelling
    from repo_release_tools.version.targets import (
        parse_version_string,
        read_version_string,
        server_json_problems,
    )

    try:
        version = read_version_string(primary)
    except (OSError, RuntimeError, ValueError):
        return f"the version in {primary.path.name} could not be read"
    text = path.read_text(encoding="utf-8")
    found = parse_version_string(VersionTarget(path=path, kind="mcp_server_json"), text)
    if not same_in_any_spelling(found, version):
        return f"it holds {found!r}, but {primary.path.name} holds {version!r}"
    problems = server_json_problems(text, path.name, version)
    return problems[0].removeprefix(f"{path.name} ").rstrip(".") if problems else None


def _autodetect_manifests(root: Path) -> RrtConfig | None:
    """Build an implicit config from the package manifests in *root*."""
    targets = _autodetect_version_targets(root)
    if len(targets) > 1:
        lock_cmd, gen_files = _recommended_lock_settings(root, targets)
        group = VersionGroup(
            name="default",
            release_branch=DEFAULT_RELEASE_BRANCH,
            changelog_file=root / find_changelog_file(root),
            lock_command=lock_cmd,
            generated_files=[root / f for f in gen_files],
            version_targets=targets,
            version_source=targets[0].path,
        )
        return RrtConfig(
            root=root,
            config_file=root / AUTODETECTED_CONFIG_BASENAME,
            version_groups=[group],
            default_group_name="default",
            autodetected=True,
        )

    single = auto_detect_config(root)
    if single is not None:
        return RrtConfig(
            root=single.root,
            config_file=single.config_file,
            version_groups=single.version_groups,
            default_group_name=single.default_group_name,
            autodetected=True,
        )

    return None


def format_autodetected_config_notice(config: RrtConfig) -> str:
    """Describe the implicit version targets chosen for zero-config mode."""
    group = config.resolve_group()
    targets = ", ".join(
        _describe_version_target(target, root=config.root) for target in group.version_targets
    )
    file_guidance = "; ".join(
        f"{name} \u2192 {CONFIG_SECTION_BY_FILE[name]}" for name in CONFIG_FILE_CANDIDATES
    )
    notes = "".join(f"{note}. " for note in config.autodetect_notes)
    return (
        "Using auto-detected version targets: "
        f"{targets}. {notes}For optional fine-tuning (groups, release branches, changelog path, "
        "lock commands, generated files, or custom patterns), add rrt config using the "
        f"appropriate section for your project file: {file_guidance}. "
        f"Run `rrt init` to write the recommended {DEFAULT_INIT_CONFIG}."
    )


def format_missing_tool_rrt_guidance(root: Path, checked_files: list[Path] | None = None) -> str:
    """Render actionable setup guidance when [tool.rrt] is missing."""
    checked_files = iter_config_files(root) if checked_files is None else checked_files

    lines: list[str] = []
    if checked_files:
        checked = ", ".join(str(path.relative_to(root)) for path in checked_files)
        lines.append(f"No rrt configuration was found in supported config files: {checked}")
    else:
        supported = ", ".join(CONFIG_FILE_CANDIDATES)
        lines.append(f"No supported config file was found. Supported locations: {supported}")

    lines.extend(
        [
            "",
            "Zero-config mode auto-detects these version files:",
            "  - pyproject.toml -> [project].version",
            "  - src/<package>/__init__.py, src/<package>/__version__.py -> __version__",
            "  - package.json -> top-level version",
            "  - Cargo.toml -> [package].version",
            "  - server.json (MCP Registry) -> every version field, next to one of the above",
            "",
            "If none of those exist, add rrt config using the appropriate section for your project file:",
        ],
    )
    lines.extend(
        f"  - {name} \u2192 {CONFIG_SECTION_BY_FILE[name]}" for name in CONFIG_FILE_CANDIDATES
    )

    lines.extend(
        [
            "",
            f"Run `rrt init` to generate a recommended {DEFAULT_INIT_CONFIG} starter.",
            "",
            "Examples:",
            "",
            "Python / PEP 621:",
            *[f"    {line}" for line in PYTHON_TOOL_RRT_EXAMPLE.splitlines()],
            "",
            "Node / package.json:",
            *[f"    {line}" for line in NODE_TOOL_RRT_EXAMPLE.splitlines()],
            "",
            "Rust / Cargo.toml:",
            *[f"    {line}" for line in RUST_TOOL_RRT_EXAMPLE.splitlines()],
            "",
            "Go example (Go projects with an in-file version constant or variable):",
            *[f"    {line}" for line in GO_TOOL_RRT_EXAMPLE.splitlines()],
            "",
            "Local repo config works too: put that table in .rrt.toml or .config/rrt.toml",
            "if you do not want to keep release-tool config in pyproject.toml.",
        ],
    )
    return "\n".join(lines)


def _find_python_version_files(root: Path) -> list[Path]:
    """Find Python files that declare ``__version__`` in common src/flat package layouts.

    Scans one level deep under ``src/`` and directly under *root* for
    ``__version__.py`` and ``__init__.py`` files that contain a
    ``__version__ = ...`` assignment.  Common non-package directories are
    skipped.
    """
    found: list[Path] = []
    seen: set[Path] = set()
    for base in (root / "src", root):
        if not base.is_dir():
            continue
        try:
            children = sorted(base.iterdir())
        except OSError:
            continue
        for pkg_dir in children:
            if not pkg_dir.is_dir() or pkg_dir.name in _IGNORE_DIR_NAMES:
                continue
            for name in ("__version__.py", "__init__.py"):
                candidate = pkg_dir / name
                if candidate in seen or not candidate.exists():
                    continue
                try:
                    text = candidate.read_text(encoding="utf-8")
                except OSError:
                    continue
                if _PYTHON_VERSION_VAR_RE.search(text):
                    seen.add(candidate)
                    found.append(candidate)
    return found


def _autodetect_version_targets(root: Path) -> list[VersionTarget]:
    """Discover common version targets in the repository root."""
    targets: list[VersionTarget] = []

    pyproject = root / "pyproject.toml"
    if _toml_string_field_exists(pyproject, section="project", field="version"):
        targets.append(VersionTarget(path=pyproject, kind="pep621", ci_format="pep440"))
    elif _toml_string_field_exists(pyproject, section="tool.poetry", field="version"):
        targets.append(
            VersionTarget(
                path=pyproject,
                section="tool.poetry",
                field="version",
                ci_format="pep440",
            ),
        )

    package_json = root / "package.json"
    if _json_string_field_exists(package_json, field="version"):
        targets.append(
            VersionTarget(path=package_json, kind="package_json", ci_format="semver_pre"),
        )

    cargo_toml = root / "Cargo.toml"
    if _toml_string_field_exists(cargo_toml, section="package", field="version"):
        targets.append(
            VersionTarget(
                path=cargo_toml,
                section="package",
                field="version",
                ci_format="semver_pre",
            ),
        )
    elif _toml_string_field_exists(cargo_toml, section="workspace.package", field="version"):
        targets.append(
            VersionTarget(
                path=cargo_toml,
                section="workspace.package",
                field="version",
                ci_format="semver_pre",
            ),
        )

    # Python __version__ variable files (secondary targets alongside pep621/poetry).
    has_python = any(t.kind == "pep621" or t.section == "tool.poetry" for t in targets)
    if has_python:
        for py_file in _find_python_version_files(root):
            if not any(t.path == py_file for t in targets):
                targets.append(
                    VersionTarget(path=py_file, kind="python_version", ci_format="pep440")
                )

    return targets


def _toml_string_field_exists(path: Path, *, section: str, field: str) -> bool:
    """Return whether a TOML file contains a string field in a named section."""
    if not path.exists():
        return False

    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except (tomllib.TOMLDecodeError, OSError):
        return False

    current: object = data
    for part in section.split("."):
        if not isinstance(current, dict) or part not in current:
            return False
        current = current[part]

    return isinstance(current, dict) and isinstance(current.get(field), str)


def _json_string_field_exists(path: Path, *, field: str) -> bool:
    """Return whether a JSON file contains a string field at the top level."""
    if not path.exists():
        return False

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False

    return isinstance(data, dict) and isinstance(data.get(field), str)


def _describe_version_target(target: VersionTarget, *, root: Path) -> str:
    """Render a short human label for a version target."""
    relative = str(target.path.relative_to(root))
    match target.kind:
        case "pep621":
            return f"{relative} ([project].version)"
        case "package_json" | "package_lock_json" | "mcp_server_json" | "mcpb_manifest":
            return f"{relative} (version)"
        case "citation_cff" | "codemeta_json" | "zenodo_json":
            return f"{relative} (version and date)"
        case "python_version":
            return f"{relative} (__version__)"
        case "go_version":
            return f"{relative} (Version)"
    if target.section and target.field:
        return f"{relative} ([{target.section}].{target.field})"
    if target.pattern:
        return f"{relative} (pattern)"
    return relative


def find_explicit_config_file(root: Path) -> Path | None:
    """Return the first config file that contains explicit rrt configuration."""
    for config_file in iter_config_files(root):
        try:
            load_config_from_path(root, config_file)
        except MissingRrtConfigError:
            continue
        return config_file
    return None


def recommend_init_config(root: Path) -> str:
    """Return a recommended .rrt.toml file for the current repository."""
    config = autodetect_config(root)
    if config is not None:
        return _render_recommended_rrt_toml(root, config.resolve_group())

    if (root / "go.mod").exists():
        return "\n".join(
            [
                "# Edit the starter target below before using `rrt bump`.",
                GO_TOOL_RRT_EXAMPLE,
            ],
        )

    return GENERIC_TOOL_RRT_EXAMPLE


def recommend_init_section_for_pyproject(root: Path) -> str:
    """Return a [tool.rrt] TOML snippet to append to an existing pyproject.toml."""
    config = autodetect_config(root)
    if config is not None:
        return _render_recommended_rrt_toml(root, config.resolve_group())
    return PYTHON_TOOL_RRT_EXAMPLE


def recommend_init_section_for_cargo(root: Path) -> str:
    """Return a [package.metadata.rrt] TOML snippet to append to an existing Cargo.toml."""
    config = autodetect_config(root)
    if config is not None:
        return _render_recommended_rrt_toml(
            root,
            config.resolve_group(),
            prefix="package.metadata.rrt",
        )
    return RUST_TOOL_RRT_EXAMPLE


def recommend_init_section_for_node(root: Path) -> dict[str, object]:
    """Return a dict representing the rrt config to embed under the 'rrt' key in package.json."""
    config = autodetect_config(root)
    if config is not None:
        return _render_recommended_rrt_dict(root, config.resolve_group())
    return {
        "release_branch": "release/v{version}",
        "version_targets": [
            {"path": "package.json", "kind": "package_json", "ci_format": "semver_pre"},
        ],
    }


def recommend_init_config_for_go(root: Path) -> str:
    """Return a .rrt.toml config string for a Go repository.

    Uses the Go version-file starter template.  Falls back to auto-detected
    config when the repo already has discoverable targets (e.g. a ``go.mod``
    was detected alongside a version file).
    """
    config = autodetect_config(root)
    if config is not None:
        return _render_recommended_rrt_toml(root, config.resolve_group())
    return "\n".join(
        [
            "# Edit the starter target below before using `rrt bump`.",
            GO_TOOL_RRT_EXAMPLE,
        ],
    )


def recommend_init_config_for_mcp_server(root: Path) -> str:
    """Return a .rrt.toml config string for a repository that ships an MCP server.

    Keeps the detected manifests and always adds ``server.json``, also when
    autodetection leaves it out. The target for an ``.mcpb`` bundle is a comment.
    """
    config = autodetect_config(root)
    if config is None:
        body = f"# Edit the starter targets below before using `rrt bump`.\n{MCP_SERVER_TOOL_RRT_EXAMPLE}"
    else:
        group = config.resolve_group()
        server = VersionTarget(path=root / "server.json", kind="mcp_server_json")
        if server not in group.version_targets:
            group = replace(
                group,
                version_targets=[*group.version_targets, server],
                version_source=group.primary_target().path,
            )
        body = _render_recommended_rrt_toml(root, group)
    return f"{body}\n\n{MCPB_TARGET_COMMENT}"


def _render_recommended_rrt_dict(root: Path, group: VersionGroup) -> dict[str, object]:
    """Render the rrt config as a plain Python dict (for embedding in JSON files)."""
    result: dict[str, object] = {
        "release_branch": group.release_branch,
        "changelog_file": str(group.changelog_file.relative_to(root)),
    }

    lock_command, generated_files = _recommended_lock_settings(root, group.version_targets)
    if lock_command:
        result["lock_command"] = lock_command
    if generated_files:
        result["generated_files"] = generated_files
    if len(group.version_targets) > 1:
        result["version_source"] = str(group.primary_target().path.relative_to(root))
    if group.version_scheme is not None:
        result["version_scheme"] = group.version_scheme

    targets: list[dict[str, object]] = []
    for target in group.version_targets:
        t: dict[str, object] = {"path": str(target.path.relative_to(root))}
        if target.kind is not None:
            t["kind"] = target.kind
        if target.pattern is not None:
            t["pattern"] = target.pattern
        if target.section is not None:
            t["section"] = target.section
        if target.field is not None:
            t["field"] = target.field
        if target.ci_format is not None:
            t["ci_format"] = target.ci_format
        targets.append(t)
    result["version_targets"] = targets
    return result


def _render_recommended_rrt_toml(
    root: Path,
    group: VersionGroup,
    *,
    prefix: str = "tool.rrt",
) -> str:
    """Render an rrt config block mirroring the current recommended defaults.

    *prefix* controls the TOML table header used (e.g. ``tool.rrt`` for
    ``.rrt.toml`` / ``pyproject.toml``, or ``package.metadata.rrt`` for
    ``Cargo.toml``).
    """
    lines = [
        f"[{prefix}]",
        f"release_branch = {_toml_basic_string(group.release_branch)}",
        f"changelog_file = {_toml_basic_string(str(group.changelog_file.relative_to(root)))}",
    ]

    lock_command, generated_files = _recommended_lock_settings(root, group.version_targets)
    if lock_command:
        lines.append(f"lock_command = {_toml_string_list(lock_command)}")
    if generated_files:
        lines.append(f"generated_files = {_toml_string_list(generated_files)}")
    if len(group.version_targets) > 1:
        lines.append(
            f"version_source = {_toml_basic_string(str(group.primary_target().path.relative_to(root)))}",
        )
    if group.version_scheme is not None:
        lines.append(f"version_scheme = {_toml_basic_string(group.version_scheme)}")

    for target in group.version_targets:
        lines.extend(["", f"[[{prefix}.version_targets]]"])
        lines.append(f"path = {_toml_basic_string(str(target.path.relative_to(root)))}")
        if target.kind is not None:
            lines.append(f"kind = {_toml_basic_string(target.kind)}")
        if target.pattern is not None:
            lines.append(f"pattern = {_toml_literal_string(target.pattern)}")
        if target.section is not None:
            lines.append(f"section = {_toml_basic_string(target.section)}")
        if target.field is not None:
            lines.append(f"field = {_toml_basic_string(target.field)}")
        if target.ci_format is not None:
            lines.append(f"ci_format = {_toml_basic_string(target.ci_format)}")

    return "\n".join(lines)


def _recommended_lock_settings(
    root: Path,
    targets: list[VersionTarget],
) -> tuple[list[str], list[str]]:
    """Return lockfile settings worth materialising into generated local config."""
    ecosystems = {_target_ecosystem(target) for target in targets}
    ecosystems.discard(None)
    if len(ecosystems) != 1:
        return [], []

    ecosystem = next(iter(ecosystems))
    if ecosystem == "python-pep621":
        return list(DEFAULT_LOCK_COMMAND), ["uv.lock"]
    if ecosystem == "python-poetry":
        return ["poetry", "lock"], ["poetry.lock"]
    if ecosystem in {"node", "rust", "go"}:
        return _detect_lock_and_files(root, targets)
    return [], []


def _target_ecosystem(target: VersionTarget) -> str | None:
    """Classify a version target by ecosystem for config recommendations."""
    match target.kind:
        case "pep621":
            return "python-pep621"
        case "package_json":
            return "node"
        case "python_version":
            # Ecosystem-neutral: a secondary __version__ file inherits the lock
            # settings of whatever primary target (pep621/poetry) it accompanies.
            return None
        case "go_version":
            return "go"
    if target.section == "tool.poetry":
        return "python-poetry"
    if target.path.name == "Cargo.toml" and target.section in {"package", "workspace.package"}:
        return "rust"
    if target.path.name == "go.mod" or target.path.suffix == ".go":
        return "go"
    return None


def _toml_basic_string(value: str) -> str:
    """Render a TOML basic string."""
    return json.dumps(value)


def _toml_literal_string(value: str) -> str:
    """Render a TOML literal string."""
    return "'" + value.replace("'", "''") + "'"


def _toml_string_list(values: list[str]) -> str:
    """Render a TOML string list."""
    rendered = ", ".join(_toml_basic_string(value) for value in values)
    return f"[{rendered}]"


def load_config_from_path(root: Path, config_file: Path) -> RrtConfig:
    """Load native rrt configuration from a specific config file."""
    raw = _load_raw_config(config_file)
    if not isinstance(raw, dict):
        raise ValueError(f"rrt configuration in {config_file.name} must be a table/object")

    raw_groups = raw.get("version_groups")
    has_flat_targets = "version_targets" in raw
    if raw_groups is not None and has_flat_targets:
        raise ValueError("Use either flat version_targets or version_groups, not both")

    default_group_name = raw.get("default_group")
    if default_group_name is not None and not isinstance(default_group_name, str):
        raise ValueError("tool.rrt.default_group must be a string")

    raw_extra_branch_types = raw.get("extra_branch_types", [])
    if not isinstance(raw_extra_branch_types, list) or not all(
        isinstance(item, str) for item in raw_extra_branch_types
    ):
        raise ValueError("tool.rrt.extra_branch_types must be a list of strings")
    typed_extra_branch_types = cast("list[str]", raw_extra_branch_types)
    seen_extra: set[str] = set()
    extra_branch_types_list: list[str] = []
    for raw_item in typed_extra_branch_types:
        normalized = raw_item.strip().lower()
        if not normalized:
            raise ValueError("tool.rrt.extra_branch_types entries must be non-empty identifiers")
        if not _BRANCH_TYPE_IDENTIFIER_RE.fullmatch(normalized):
            raise ValueError(
                f"tool.rrt.extra_branch_types entry {raw_item!r} is not a valid identifier "
                "(use lowercase letters, digits, hyphens, or underscores, starting with a letter)",
            )
        if normalized in _RESERVED_BRANCH_TYPES:
            raise ValueError(
                f"tool.rrt.extra_branch_types entry {normalized!r} overlaps with a built-in "
                "branch type and must not be listed here",
            )
        if normalized not in seen_extra:
            seen_extra.add(normalized)
            extra_branch_types_list.append(normalized)
    extra_branch_types = tuple(extra_branch_types_list)
    extra_commit_types = _load_extra_commit_types(raw.get("extra_commit_types", []))
    extra_section_map = _load_extra_section_map(raw.get("extra_section_map", {}))

    global_release = _load_release_config(raw.get("release"))
    group_defaults: dict[str, object] = {
        "release_branch": raw.get("release_branch", DEFAULT_RELEASE_BRANCH),
        "changelog_file": raw.get("changelog_file", DEFAULT_CHANGELOG),
        "changelog_workflow": raw.get("changelog_workflow", DEFAULT_CHANGELOG_WORKFLOW),
        "tag_prefix": raw.get("tag_prefix", DEFAULT_TAG_PREFIX),
        "prerelease_base": _validate_prerelease_base(
            raw.get("prerelease_base", DEFAULT_PRERELEASE_BASE)
        ),
        "version_scheme": _validate_version_scheme(raw.get("version_scheme")),
        "tag_spelling": _validate_tag_spelling(raw.get("tag_spelling")),
        "lock_command": raw.get("lock_command", _default_lock_command(config_file)),
        "generated_files": raw.get("generated_files", _default_generated_files(config_file)),
        "generated_assets": raw.get("generated_assets", []),
        "release": global_release,
    }

    if raw_groups is None:
        version_groups = [
            _load_version_group(
                root,
                config_file=config_file,
                group_name="default",
                raw_group=raw,
                defaults=group_defaults,
            ),
        ]
        default_group_name = "default"
    else:
        if not isinstance(raw_groups, list):
            raise ValueError("tool.rrt.version_groups must be an array of tables")
        if len(raw_groups) > 1 and global_release.package is not None:
            raise ValueError(
                "tool.rrt.release.package must be set per version group "
                "([tool.rrt.version_groups.release]) when several groups are configured"
            )
        version_groups = []
        seen_names: set[str] = set()
        for item in raw_groups:
            if not isinstance(item, dict):
                raise ValueError("Each tool.rrt.version_groups entry must be a table")
            typed_item = cast("dict[str, object]", item)
            name = typed_item.get("name")
            if not isinstance(name, str) or not name:
                raise ValueError("Each tool.rrt.version_groups entry needs a non-empty name")
            if name in seen_names:
                raise ValueError(f"Duplicate version group name {name!r}")
            seen_names.add(name)
            version_groups.append(
                _load_version_group(
                    root,
                    config_file=config_file,
                    group_name=name,
                    raw_group=typed_item,
                    defaults=group_defaults,
                ),
            )

        if default_group_name is not None and default_group_name not in seen_names:
            available = ", ".join(sorted(seen_names))
            raise ValueError(
                f"tool.rrt.default_group {default_group_name!r} is not defined. "
                f"Available groups: {available}",
            )

    return RrtConfig(
        root=root,
        config_file=config_file,
        version_groups=version_groups,
        default_group_name=default_group_name,
        extra_branch_types=extra_branch_types,
        global_pin_targets=_load_pin_targets(root, raw.get("pin_targets", [])),
        publish_targets=_load_publish_targets(raw.get("publish_targets", {})),
        eol=_load_eol_config(raw.get("eol")),
        docs=_load_docs_config(raw.get("docs"), root=root),
        folders=_load_folders_config(raw.get("folders")),
        architecture=_load_architecture_config(raw.get("architecture")),
        artifact_protection=_load_artifact_protection(raw.get("artifact_protection")),
        git=_load_git_config(raw.get("git")),
        mcp=_load_mcp_config(raw.get("mcp")),
        tree=_load_tree_config(raw.get("tree")),
        gates=_load_gates(raw.get("gates")),
        artifact_targets=_load_artifact_targets(raw.get("artifact_targets", [])),
        field_targets=_load_field_targets(raw.get("field_targets", [])),
        pin_target_missing=_load_pin_target_missing(raw.get("pin_target_missing")),
        pin_policy=_load_pin_policy(raw.get("pin_policy")),
        primary_remote=_load_primary_remote(raw.get("primary_remote")),
        extra_commit_types=extra_commit_types,
        extra_section_map=extra_section_map,
        types=build_registry(
            extra_commit_types=extra_commit_types,
            extra_branch_types=extra_branch_types,
            extra_section_map=extra_section_map,
            commit_types=raw.get("commit_types"),
            branch_types=raw.get("branch_types"),
        ),
    )


def _default_lock_command(config_file: Path) -> list[str] | None:
    """Return the default lock command, or None to trigger auto-detection."""
    if config_file.name == "pyproject.toml":
        return list(DEFAULT_LOCK_COMMAND)
    return _AUTO


def _default_generated_files(config_file: Path) -> list[str] | None:
    """Return default generated files, or None to trigger auto-detection."""
    return ["uv.lock"] if config_file.name == "pyproject.toml" else _AUTO


def _detect_lock_and_files(
    root: Path,
    targets: list[VersionTarget],
) -> tuple[list[str], list[str]]:
    """Infer the lock command and generated lockfiles from targets and the project root.

    Detection priority for JS/TS projects: pnpm > yarn > npm.
    Returns ``(lock_command, generated_files)`` as lists of strings.
    """
    has_package_json = any(t.kind == "package_json" for t in targets)
    if has_package_json:
        if (root / "pnpm-lock.yaml").exists():
            return ["pnpm", "install"], ["pnpm-lock.yaml"]
        if (root / "yarn.lock").exists():
            return ["yarn", "install"], ["yarn.lock"]
        if (root / "package-lock.json").exists():
            return ["npm", "install"], ["package-lock.json"]
        return [], []

    has_poetry = any(t.section == "tool.poetry" for t in targets)
    if has_poetry:
        return ["poetry", "lock"], ["poetry.lock"]

    has_cargo = (root / "Cargo.toml").exists() and any(
        target.path.name == "Cargo.toml" or target.path.suffix == ".rs" for target in targets
    )
    if has_cargo:
        if (root / "Cargo.lock").exists():
            return ["cargo", "update", "--workspace"], ["Cargo.lock"]
        return [], []

    has_go = (root / "go.mod").exists() and any(
        target.path.name == "go.mod" or target.path.suffix == ".go" for target in targets
    )
    if has_go:
        return ["go", "mod", "tidy"], ["go.mod", "go.sum"]

    return [], []


def auto_detect_config(root: Path) -> RrtConfig | None:
    """Create a synthetic RrtConfig by inspecting well-known project files.

    Supports PEP 621 (``[project]``), Poetry (``[tool.poetry]``),
    JS/TS (``package.json``), and Rust (``Cargo.toml``) projects. Returns
    *None* when no recognisable project structure is found.
    """
    pyproject = root / "pyproject.toml"

    if pyproject.exists():
        with pyproject.open("rb") as handle:
            data = tomllib.load(handle)

        project_section = data.get("project", {})
        poetry_section = data.get("tool", {}).get("poetry", {})

        # PEP 621 – requires an explicit version field.
        if isinstance(project_section, dict) and "version" in project_section:
            target = VersionTarget(path=pyproject, kind="pep621", ci_format="pep440")
            group = VersionGroup(
                name="default",
                release_branch=DEFAULT_RELEASE_BRANCH,
                changelog_file=root / find_changelog_file(root),
                lock_command=list(DEFAULT_LOCK_COMMAND),
                generated_files=[root / "uv.lock"],
                version_targets=[target],
            )
            return RrtConfig(
                root=root,
                config_file=pyproject,
                version_groups=[group],
                default_group_name="default",
            )

        # Poetry – requires an explicit version field.
        if isinstance(poetry_section, dict) and "version" in poetry_section:
            target = VersionTarget(
                path=pyproject,
                section="tool.poetry",
                field="version",
                ci_format="pep440",
            )
            lock_cmd, gen_files = _detect_lock_and_files(root, [target])
            if not lock_cmd:
                lock_cmd = ["poetry", "lock"]
                gen_files = ["poetry.lock"]
            group = VersionGroup(
                name="default",
                release_branch=DEFAULT_RELEASE_BRANCH,
                changelog_file=root / find_changelog_file(root),
                lock_command=lock_cmd,
                generated_files=[root / f for f in gen_files],
                version_targets=[target],
            )
            return RrtConfig(
                root=root,
                config_file=pyproject,
                version_groups=[group],
                default_group_name="default",
            )

    package_json = root / "package.json"
    if package_json.exists():
        target = VersionTarget(path=package_json, kind="package_json", ci_format="semver_pre")
        lock_cmd, gen_files = _detect_lock_and_files(root, [target])
        group = VersionGroup(
            name="default",
            release_branch=DEFAULT_RELEASE_BRANCH,
            changelog_file=root / find_changelog_file(root),
            lock_command=lock_cmd,
            generated_files=[root / f for f in gen_files],
            version_targets=[target],
        )
        return RrtConfig(
            root=root,
            config_file=package_json,
            version_groups=[group],
            default_group_name="default",
        )

    cargo_toml = root / "Cargo.toml"
    if cargo_toml.exists():
        with cargo_toml.open("rb") as handle:
            data = tomllib.load(handle)

        package_section = data.get("package", {})
        workspace_package_section = data.get("workspace", {}).get("package", {})

        if isinstance(package_section, dict) and "version" in package_section:
            target = VersionTarget(
                path=cargo_toml,
                section="package",
                field="version",
                ci_format="semver_pre",
            )
        elif isinstance(workspace_package_section, dict) and "version" in workspace_package_section:
            target = VersionTarget(
                path=cargo_toml,
                section="workspace.package",
                field="version",
                ci_format="semver_pre",
            )
        else:
            target = None

        if target is not None:
            lock_cmd, gen_files = _detect_lock_and_files(root, [target])
            group = VersionGroup(
                name="default",
                release_branch=DEFAULT_RELEASE_BRANCH,
                changelog_file=root / find_changelog_file(root),
                lock_command=lock_cmd,
                generated_files=[root / f for f in gen_files],
                version_targets=[target],
            )
            return RrtConfig(
                root=root,
                config_file=cargo_toml,
                version_groups=[group],
                default_group_name="default",
            )

    return None


def _load_raw_config(config_file: Path) -> dict[str, object]:
    """Load the raw rrt config object from a supported native config file."""
    if config_file.name == "package.json":
        return _load_package_json_config(config_file)
    if config_file.name == "Cargo.toml":
        return _load_cargo_toml_config(config_file)
    return _load_tool_rrt_toml_config(config_file)


def _load_tool_rrt_toml_config(config_file: Path) -> dict[str, object]:
    """Load [tool.rrt] from a TOML-based config file."""
    with config_file.open("rb") as handle:
        data = tomllib.load(handle)

    tool = data.get("tool", {})
    raw = tool.get("rrt")
    if raw is None:
        raise MissingRrtConfigError(f"Missing [tool.rrt] configuration in {config_file.name}")
    if not isinstance(raw, dict):
        raise ValueError(f"[tool.rrt] in {config_file.name} must be a table")
    return raw


def _load_package_json_config(config_file: Path) -> dict[str, object]:
    """Load the top-level rrt object from package.json."""
    data = json.loads(config_file.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{config_file.name} must contain a top-level object")

    raw = data.get("rrt")
    if raw is None:
        raise MissingRrtConfigError(f"Missing rrt configuration in {config_file.name}")
    if not isinstance(raw, dict):
        raise ValueError(f"rrt in {config_file.name} must be an object")
    return raw


def _load_cargo_toml_config(config_file: Path) -> dict[str, object]:
    """Load [package.metadata.rrt] or [workspace.metadata.rrt] from Cargo.toml."""
    with config_file.open("rb") as handle:
        data = tomllib.load(handle)

    package_rrt = data.get("package", {}).get("metadata", {}).get("rrt")
    if isinstance(package_rrt, dict):
        return package_rrt

    workspace_rrt = data.get("workspace", {}).get("metadata", {}).get("rrt")
    if isinstance(workspace_rrt, dict):
        return workspace_rrt

    if package_rrt is not None or workspace_rrt is not None:
        raise ValueError(
            "[package.metadata.rrt] or [workspace.metadata.rrt] in Cargo.toml must be a table",
        )
    raise MissingRrtConfigError(
        "Missing [package.metadata.rrt] or [workspace.metadata.rrt] configuration in Cargo.toml",
    )


def _load_extra_commit_types(raw: object) -> tuple[str, ...]:
    """Parse and validate extra_commit_types."""
    if not isinstance(raw, list):
        raise ValueError("extra_commit_types must be a list of strings")
    normalized_items: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise ValueError("extra_commit_types must be a list of strings")
        normalized = item.strip().lower()
        if not normalized or not _BRANCH_TYPE_IDENTIFIER_RE.fullmatch(normalized):
            raise ValueError(
                f"extra_commit_types entry {item!r} is not a valid identifier "
                "(use lowercase letters, digits, hyphens, or underscores, starting with a letter)"
            )
        normalized_items.append(normalized)
    return tuple(normalized_items)


def _load_extra_section_map(raw: object) -> dict[str, str]:
    """Parse and validate extra_section_map."""
    if not isinstance(raw, dict):
        raise ValueError("extra_section_map must be a table mapping commit types to section names")
    result: dict[str, str] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise ValueError("extra_section_map keys and values must be strings")
        result[k.strip().lower()] = v.strip()
    return result


def _load_pin_target_missing(value: object) -> str:
    """Parse and validate the pin_target_missing setting."""
    if value is None:
        return "error"
    if not isinstance(value, str):
        raise ValueError("pin_target_missing must be a string")
    if value not in VALID_PIN_TARGET_MISSING:
        allowed = ", ".join(sorted(VALID_PIN_TARGET_MISSING))
        raise ValueError(f"pin_target_missing must be one of {allowed}, got {value!r}")
    return value


def _load_pin_policy(value: object) -> str:
    """Parse and validate the global ``pin_policy`` setting (issue #271 decision D-6)."""
    if value is None:
        return DEFAULT_PIN_POLICY
    if not isinstance(value, str):
        raise ValueError("pin_policy must be a string")
    if value not in VALID_PIN_POLICIES:
        allowed = ", ".join(sorted(VALID_PIN_POLICIES))
        raise ValueError(f"pin_policy must be one of {allowed}, got {value!r}")
    return value


def _load_primary_remote(value: object) -> str:
    """Parse and validate the primary_remote setting."""
    if value is None:
        return "origin"
    if not isinstance(value, str) or not value.strip():
        raise ValueError("primary_remote must be a non-empty string")
    return value.strip()


_MISSING = object()


@dataclass(frozen=True)
class FieldSpec:
    """One key's type/presence/default rule, applied by ``_walk_fields``.

    Construction of domain objects (path resolution, glob expansion,
    cross-field checks) stays hand-written in the caller — this only
    validates type/presence.
    """

    key: str
    expected_type: type | tuple[type, ...]
    default: object = _MISSING
    error: str | Callable[[], str] = ""
    validator: Callable[[object], object] | None = None
    allow_none_default: bool = False


def _walk_fields(raw: dict[str, object], specs: list[FieldSpec]) -> dict[str, object]:
    """Validate ``raw`` against ``specs``; return checked values keyed by ``key``."""
    result: dict[str, object] = {}
    for spec in specs:
        value = raw.get(spec.key, spec.default)
        if spec.allow_none_default and value is None:
            result[spec.key] = None
            continue
        if not isinstance(value, spec.expected_type):
            raise ValueError(spec.error if isinstance(spec.error, str) else spec.error())
        result[spec.key] = spec.validator(value) if spec.validator else value
    return result


def _str_field(key: str, message: str, *, default: object = _MISSING) -> FieldSpec:
    """FieldSpec for a required non-empty string, reusing *message* for both checks."""

    def _non_empty(value: object) -> object:
        if not value:
            raise ValueError(message)
        return value

    return FieldSpec(key, str, default=default, error=message, validator=_non_empty)


def _str_list_field(key: str, message: str, *, default: object = _MISSING) -> FieldSpec:
    """FieldSpec for a list of non-empty strings, reusing *message* for both checks."""

    def _non_empty_items(value: object) -> object:
        if not all(isinstance(part, str) and part for part in cast("list[object]", value)):
            raise ValueError(message)
        return value

    return FieldSpec(key, list, default=default, error=message, validator=_non_empty_items)


def _opt_str_field(key: str, message: str) -> FieldSpec:
    """FieldSpec for an optional string that may be omitted (defaults to ``None``)."""
    return FieldSpec(key, str, default=None, error=message, allow_none_default=True)


_PIN_TARGET_FIELDS = [
    _str_field("path", "Each pin_targets entry must have a non-empty 'path' string"),
    _str_field("pattern", "Each pin_targets entry must have a non-empty 'pattern' string"),
    _opt_str_field("policy", "pin_targets policy must be a string"),
]


def _load_pin_targets(root: Path, raw_pins: object) -> list[PinTarget]:
    """Parse a list of pin target tables into ``PinTarget`` objects."""
    if not isinstance(raw_pins, list):
        raise ValueError("pin_targets must be an array of tables")
    pins: list[PinTarget] = []
    # Resolve the repository root once for path containment checks. We use
    # resolved paths to protect against symlink traversal and '..' escape
    # segments in configured patterns.
    try:
        root_resolved = root.resolve()
    except OSError:
        root_resolved = root
    for item in raw_pins:
        if not isinstance(item, dict):
            raise ValueError("Each pin_targets entry must be a table")
        typed_item = cast("dict[str, object]", item)
        fields = _walk_fields(typed_item, _PIN_TARGET_FIELDS)
        raw_path = cast("str", fields["path"])
        raw_pattern = cast("str", fields["pattern"])
        policy = cast("str | None", fields["policy"])

        # Reject absolute paths early — pin targets must be repository-local
        # relative paths so downstream code can safely call ``relative_to(root)``.
        if Path(raw_path).is_absolute():
            raise ValueError(
                f"pin_targets.path {raw_path!r} must be a relative path inside the repository",
            )

        if has_magic(raw_path):
            matched_paths = sorted(path for path in root.glob(raw_path) if path.is_file())
            if not matched_paths:
                raise ValueError(
                    f"pin_targets path glob {raw_path!r} matched no files under {root}",
                )
            for matched_path in matched_paths:
                # Resolve matched path and verify it is contained by the repo root.
                try:
                    matched_resolved = matched_path.resolve()
                except OSError:
                    matched_resolved = matched_path
                if not matched_resolved.is_relative_to(root_resolved):
                    raise ValueError(
                        f"pin_targets path glob {raw_path!r} resolved to {matched_resolved} which is outside repository root {root_resolved}",
                    )
                pin = PinTarget(
                    path=matched_resolved, pattern=raw_pattern, policy=policy, origin=raw_path
                )
                pin.validate()
                pins.append(pin)
            continue

        candidate = root / raw_path
        try:
            candidate_resolved = candidate.resolve()
        except OSError:
            candidate_resolved = candidate
        if not candidate_resolved.is_relative_to(root_resolved):
            raise ValueError(
                f"pin_targets path {raw_path!r} resolves to {candidate_resolved} which is outside repository root {root_resolved}",
            )
        pin = PinTarget(
            path=candidate_resolved, pattern=raw_pattern, policy=policy, origin=raw_path
        )
        pin.validate()
        pins.append(pin)
    return pins


_GENERATED_ASSET_FIELDS = [
    _str_field("path", "Each generated_assets entry must have a non-empty 'path' string"),
    _str_list_field(
        "command",
        "Each generated_assets entry must have a non-empty 'command' list of strings",
    ),
]


def _load_generated_assets(root: Path, raw_assets: object) -> list[GeneratedAsset]:
    """Parse a list of generated asset tables into ``GeneratedAsset`` objects."""
    if not isinstance(raw_assets, list):
        raise ValueError("generated_assets must be an array of tables")

    assets: list[GeneratedAsset] = []
    for item in raw_assets:
        if not isinstance(item, dict):
            raise ValueError("Each generated_assets entry must be a table")
        typed_item = cast("dict[str, object]", item)
        fields = _walk_fields(typed_item, _GENERATED_ASSET_FIELDS)
        raw_path = cast("str", fields["path"])
        raw_command = cast("list[str]", fields["command"])

        asset = GeneratedAsset(path=Path(raw_path), command=raw_command)
        asset.validate()
        assets.append(
            GeneratedAsset(path=root / asset.path, command=asset.command),
        )
    return assets


_ARTIFACT_TARGET_FIELDS = [
    _str_field("path", "Each artifact_targets entry must have a non-empty 'path' string"),
    _str_list_field(
        "command",
        "artifact_targets.command must be a list of non-empty strings",
        default=[],
    ),
    _str_list_field(
        "inputs",
        "artifact_targets.inputs must be a list of non-empty strings",
        default=[],
    ),
]


def _load_artifact_targets(raw_targets: object) -> list[ArtifactTarget]:
    """Parse a list of artifact target tables into ``ArtifactTarget`` objects."""
    if not isinstance(raw_targets, list):
        raise ValueError("artifact_targets must be an array of tables")
    targets: list[ArtifactTarget] = []
    for item in raw_targets:
        if not isinstance(item, dict):
            raise ValueError("Each artifact_targets entry must be a table")
        typed_item = cast("dict[str, object]", item)
        fields = _walk_fields(typed_item, _ARTIFACT_TARGET_FIELDS)
        description = str(typed_item.get("description", ""))
        target = ArtifactTarget(
            path=cast("str", fields["path"]),
            description=description,
            command=cast("list[str]", fields["command"]),
            inputs=cast("list[str]", fields["inputs"]),
        )
        target.validate()
        targets.append(target)
    return targets


_FIELD_TARGET_ENTRY_FIELDS = [
    _str_field("path", "Each field_targets.targets entry must have a non-empty 'path' string"),
    _opt_str_field("field", "field_targets.targets.field must be a string when provided"),
    _opt_str_field("anchor", "field_targets.targets.anchor must be a string when provided"),
]

_FIELD_TARGET_FIELDS = [
    _str_field("source", "Each field_targets entry must have a non-empty 'source' string"),
    _str_field(
        "source_field", "Each field_targets entry must have a non-empty 'source_field' string"
    ),
]


def _load_field_target_entries(raw_entries: object) -> list[FieldTargetEntry]:
    """Parse the ``targets`` list of a single ``field_targets`` entry."""
    if not isinstance(raw_entries, list):
        raise ValueError("field_targets.targets must be an array of tables")
    entries: list[FieldTargetEntry] = []
    for item in raw_entries:
        if not isinstance(item, dict):
            raise ValueError("Each field_targets.targets entry must be a table")
        typed_item = cast("dict[str, object]", item)
        fields = _walk_fields(typed_item, _FIELD_TARGET_ENTRY_FIELDS)
        entry = FieldTargetEntry(
            path=cast("str", fields["path"]),
            field=cast("str | None", fields["field"]),
            anchor=cast("str | None", fields["anchor"]),
        )
        entry.validate()
        entries.append(entry)
    return entries


def _load_field_targets(raw_targets: object) -> list[FieldTarget]:
    """Parse a list of field_targets tables into ``FieldTarget`` objects."""
    if not isinstance(raw_targets, list):
        raise ValueError("field_targets must be an array of tables")
    targets: list[FieldTarget] = []
    for item in raw_targets:
        if not isinstance(item, dict):
            raise ValueError("Each field_targets entry must be a table")
        typed_item = cast("dict[str, object]", item)
        fields = _walk_fields(typed_item, _FIELD_TARGET_FIELDS)
        target = FieldTarget(
            source=cast("str", fields["source"]),
            source_field=cast("str", fields["source_field"]),
            targets=_load_field_target_entries(typed_item.get("targets", [])),
        )
        target.validate()
        targets.append(target)
    return targets


def _refuse_unknown_keys(raw: dict[str, object], known: Iterable[str], where: str) -> None:
    """Raise ``ValueError`` when *raw* has a key that is not in *known*."""
    unknown = sorted(set(raw) - set(known))
    if unknown:
        raise ValueError(f"{where} has unknown key(s): {', '.join(unknown)}")


def _load_string_tables(raw: object, keys: tuple[str, ...], where: str) -> list[dict[str, str]]:
    """Parse an array of tables that hold exactly the non-empty strings *keys*.

    Raises:
        ValueError: When the shape is wrong, a key is missing or a key is unknown.
    """
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        raise ValueError(f"{where} must be an array of tables")
    specs = [_str_field(key, f"{where} entries must have a non-empty {key!r}") for key in keys]
    entries: list[dict[str, str]] = []
    for item in cast("list[dict[str, object]]", raw):
        _refuse_unknown_keys(item, keys, f"{where} entry")
        entries.append(cast("dict[str, str]", _walk_fields(item, specs)))
    return entries


_PUBLISH_RULE_KEYS = ("include", "exclude", "content_rules", "exceptions")
"""What ``rules_file`` may hold: the settings that tell what is private."""


def _load_publish_rule_fields(entry: dict[str, object], where: str) -> dict[str, Any]:
    """Parse :data:`_PUBLISH_RULE_KEYS` of *entry* into ``PublishTarget`` arguments."""
    include_error = f"{where}.include must be a list of non-empty strings"
    specs = [
        replace(_str_list_field("include", include_error, default=None), allow_none_default=True),
        _str_list_field(
            "exclude", f"{where}.exclude must be a list of non-empty strings", default=[]
        ),
    ]
    fields = _walk_fields(entry, specs)
    include = cast("list[str] | None", fields["include"])
    rules = _load_string_tables(
        entry.get("content_rules", []), ("name", "pattern"), f"{where}.content_rules"
    )
    exceptions = _load_string_tables(
        entry.get("exceptions", []), ("rule", "path", "finding", "reason"), f"{where}.exceptions"
    )
    return {
        "include": None if include is None else tuple(include),
        "exclude": tuple(cast("list[str]", fields["exclude"])),
        "content_rules": tuple(ContentRule(**rule) for rule in rules),
        "exceptions": tuple(ContentException(**exception) for exception in exceptions),
    }


def load_publish_rules(root: Path, name: str, target: PublishTarget) -> PublishTarget:
    """Return *target* with the content of its ``rules_file``, or as it is without one.

    The file is not read with the rest of the configuration. A public copy of the
    repository has the setting but not the file, and other commands have to work there.
    The file itself is added to the excludes.

    Args:
        root: Directory that ``rules_file`` is relative to.
        name: Name of the target, for messages.
        target: The publish target.

    Raises:
        ValueError: When the file cannot be read or holds something else than the four
            settings.
    """
    if target.rules_file is None:
        return target
    where = f"rules_file of publish_targets.{name}"
    try:
        with (root / target.rules_file).open("rb") as handle:
            entry = cast("dict[str, object]", tomllib.load(handle))
    except (OSError, ValueError) as exc:
        reason = exc.strerror if isinstance(exc, OSError) else exc
        raise ValueError(f"{where}: {target.rules_file} cannot be read: {reason}") from exc
    _refuse_unknown_keys(entry, _PUBLISH_RULE_KEYS, where)
    if not entry:
        raise ValueError(f"{where} holds none of: {', '.join(_PUBLISH_RULE_KEYS)}")
    fields = _load_publish_rule_fields(entry, where)
    fields["exclude"] += (glob.escape(PurePosixPath(target.rules_file).as_posix()),)
    loaded = replace(target, **fields)
    try:
        loaded.validate()
    except ValueError as exc:
        raise ValueError(f"{where}: {exc}") from exc
    return loaded


def _publish_target_fields(where: str, history: object) -> list[FieldSpec]:
    """Return the scalar and string-list fields of the publish target *where*.

    The default message depends on *history*, the raw value of that key.
    """

    def text(key: str, default: str) -> FieldSpec:
        return _str_field(key, f"{where} must have a non-empty {key!r}", default=default)

    template_error = f"{where}.review_template must be a non-empty string"
    return [
        text("remote", ""),
        text("branch", "main"),
        text("message", DEFAULT_SNAPSHOT_MESSAGES.get(str(history), "Initial commit")),
        text("history", "replace"),
        FieldSpec(
            "require_approval",
            bool,
            default=False,
            error=f"{where}.require_approval must be true or false",
        ),
        FieldSpec(
            "require_approval_for_changes",
            bool,
            default=False,
            error=f"{where}.require_approval_for_changes must be true or false",
        ),
        _str_list_field(
            "approval_sources",
            f"{where}.approval_sources must be a list of non-empty strings",
            default=list(DEFAULT_APPROVAL_SOURCES),
        ),
        _str_field(
            "approval_environment",
            f"{where}.approval_environment must be a non-empty string",
            default=DEFAULT_APPROVAL_ENVIRONMENT,
        ),
        replace(
            _str_field("review_template", template_error, default=None), allow_none_default=True
        ),
        replace(
            _str_field(
                "rules_file", f"{where}.rules_file must be a non-empty string", default=None
            ),
            allow_none_default=True,
        ),
    ]


_APPROVAL_KEYS = frozenset(
    {
        "approval_sources",
        "approval_environment",
        "review_template",
        "content_rules",
        "exceptions",
    }
)


def _is_about_approval(key: str) -> bool:
    """Return whether *key* shows that a publish target is meant to have the gate.

    That is a key only the gate uses, or a misspelled ``require_approval``. Such a typo
    must not switch the gate off without a word.
    """
    if key == "require_approval":
        return False
    return (
        key in _APPROVAL_KEYS
        or "approv" in key.casefold()
        or bool(difflib.get_close_matches(key.casefold(), ["require_approval"], cutoff=0.8))
    )


def _is_about_scope(key: str) -> bool:
    """Return whether *key* belongs to, or misspells, the settings that limit a publish.

    A misspelled ``include`` or ``rules_file`` would make every file public.
    """
    name = key.casefold()
    return "includ" in name or bool(
        difflib.get_close_matches(name, ["include", "history", "rules_file"], cutoff=0.8)
    )


def _load_publish_target(name: str, raw_entry: object) -> PublishTarget:
    """Parse one publish target.

    Older configurations may carry an unknown key, so it is an error only when
    :func:`_is_about_approval` or :func:`_is_about_scope` says that the gate or the scope
    of the publish is involved.
    """
    where = f"publish_targets.{name}"
    if not isinstance(raw_entry, dict):
        raise ValueError(f"{where} must be a table")
    entry = cast("dict[str, object]", raw_entry)
    fields = _walk_fields(entry, _publish_target_fields(where, entry.get("history", "replace")))
    if fields["require_approval"] or any(
        _is_about_approval(key) or _is_about_scope(key) for key in entry
    ):
        _refuse_unknown_keys(entry, PublishTarget.__dataclass_fields__, where)
    if fields["rules_file"] is not None:
        for key in _PUBLISH_RULE_KEYS:
            if key in entry:
                raise ValueError(f"{where}: {key} belongs in the rules_file when there is one")
    target = PublishTarget(
        remote=cast("str", fields["remote"]),
        branch=cast("str", fields["branch"]),
        message=cast("str", fields["message"]),
        require_approval=cast("bool", fields["require_approval"]),
        require_approval_for_changes=cast("bool", fields["require_approval_for_changes"]),
        approval_sources=tuple(cast("list[str]", fields["approval_sources"])),
        approval_environment=cast("str", fields["approval_environment"]),
        review_template=cast("str | None", fields["review_template"]),
        history=cast("str", fields["history"]),
        rules_file=cast("str | None", fields["rules_file"]),
        **_load_publish_rule_fields(entry, where),
    )
    try:
        target.validate()
    except ValueError as exc:
        raise ValueError(f"{where}: {exc}") from exc
    return target


def _refuse_shared_environment(targets: dict[str, PublishTarget]) -> None:
    """Refuse two GitHub-approved targets that share an environment.

    GitHub reports an approval per environment and run, not per target, so an approval
    of one target would count for the other. It compares the names without case.
    """
    owners: dict[str, str] = {}
    for name, target in targets.items():
        if "github" not in target.approval_sources:
            continue
        owner = owners.setdefault(target.approval_environment.casefold(), name)
        if owner != name:
            raise ValueError(
                f"publish_targets {owner!r} and {name!r} accept GitHub approvals and need "
                "different values for approval_environment"
            )


def _load_publish_targets(raw_targets: object) -> dict[str, PublishTarget]:
    """Parse a table of named publish target entries into ``PublishTarget`` objects."""
    if not isinstance(raw_targets, dict):
        raise ValueError("publish_targets must be a table of named entries")
    targets = {
        name: _load_publish_target(name, raw_entry)
        for name, raw_entry in cast("dict[str, object]", raw_targets).items()
    }
    _refuse_shared_environment(targets)
    return targets


_VERSION_TARGET_FIELDS = [
    _str_field("path", "Each version target must have a non-empty 'path' string"),
    _opt_str_field("kind", "kind must be a string when provided"),
    _opt_str_field("pattern", "pattern must be a string when provided"),
    _opt_str_field("section", "section must be a string when provided"),
    _opt_str_field("field", "field must be a string when provided"),
    _opt_str_field("ci_format", "ci_format must be a string when provided"),
]


def _validate_prerelease_base(value: object) -> str:
    """Return *value* when it is a valid ``prerelease_base`` (decision D-1), else raise.

    Shared by the global ``[tool.rrt]`` default and every version group, so an
    invalid global value is reported even when each group overrides it.
    """
    if not isinstance(value, str):
        raise ValueError("prerelease_base must be a string")
    if value not in VALID_PRERELEASE_BASES:
        allowed = ", ".join(sorted(VALID_PRERELEASE_BASES))
        raise ValueError(f"prerelease_base must be one of {allowed}, got {value!r}")
    return value


def _validate_version_scheme(value: object) -> str | None:
    """Return *value* when it is a valid ``version_scheme`` (or unset), else raise.

    ``None`` means the key is unset and the scheme is inferred from the group's
    primary target. Shared by the global ``[tool.rrt]`` value and every version
    group, so an invalid global value is reported even when each group overrides it.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("version_scheme must be a string")
    if value not in VALID_VERSION_SCHEMES:
        allowed = ", ".join(sorted(VALID_VERSION_SCHEMES))
        raise ValueError(f"version_scheme must be one of {allowed}, got {value!r}")
    return value


def _validate_tag_spelling(value: object) -> str | None:
    """Return *value* when it is a valid ``tag_spelling`` (or unset), else raise."""
    if value is None:
        return None
    if not isinstance(value, str) or value not in VALID_TAG_SPELLINGS:
        allowed = ", ".join(sorted(VALID_TAG_SPELLINGS))
        raise ValueError(f"tag_spelling must be one of {allowed}, got {value!r}")
    return value


def _load_version_group(
    root: Path,
    *,
    config_file: Path,
    group_name: str,
    raw_group: dict[str, object],
    defaults: dict[str, object],
) -> VersionGroup:
    """Load a version group using top-level defaults where appropriate."""
    raw_targets = raw_group.get("version_targets", [])
    if not isinstance(raw_targets, list) or not raw_targets:
        raise ValueError("Missing [[tool.rrt.version_targets]] configuration")

    targets: list[VersionTarget] = []
    for item in raw_targets:
        if not isinstance(item, dict):
            raise ValueError("Each version target must be a table")
        typed_item = cast("dict[str, object]", item)
        fields = _walk_fields(typed_item, _VERSION_TARGET_FIELDS)
        raw_path = cast("str", fields["path"])
        target = VersionTarget(
            path=root / raw_path,
            kind=cast("str | None", fields["kind"]),
            pattern=cast("str | None", fields["pattern"]),
            section=cast("str | None", fields["section"]),
            field=cast("str | None", fields["field"]),
            ci_format=cast("str | None", fields["ci_format"]),
        )
        target.validate()
        targets.append(target)

    simple_fields = _walk_fields(
        raw_group,
        [
            FieldSpec(
                "release_branch",
                str,
                default=defaults["release_branch"],
                error="release_branch must be a string",
            ),
            FieldSpec(
                "changelog_file",
                str,
                default=defaults["changelog_file"],
                error="changelog_file must be a string",
            ),
            FieldSpec(
                "changelog_workflow",
                str,
                default=defaults["changelog_workflow"],
                error="changelog_workflow must be a string",
            ),
            FieldSpec(
                "tag_prefix",
                str,
                default=defaults["tag_prefix"],
                error="tag_prefix must be a string",
            ),
            FieldSpec(
                "prerelease_base",
                str,
                default=defaults["prerelease_base"],
                error="prerelease_base must be a string",
            ),
            FieldSpec(
                "version_scheme",
                str,
                default=defaults["version_scheme"],
                error="version_scheme must be a string",
                allow_none_default=True,
            ),
            FieldSpec(
                "tag_spelling",
                str,
                default=defaults["tag_spelling"],
                error="tag_spelling must be a string",
                allow_none_default=True,
            ),
        ],
    )
    release_branch = cast("str", simple_fields["release_branch"])
    changelog_value = cast("str", simple_fields["changelog_file"])
    changelog_workflow = cast("str", simple_fields["changelog_workflow"])
    tag_prefix = cast("str", simple_fields["tag_prefix"])
    if changelog_workflow not in VALID_CHANGELOG_WORKFLOWS:
        allowed = ", ".join(sorted(VALID_CHANGELOG_WORKFLOWS))
        raise ValueError(f"changelog_workflow must be one of {allowed}, got {changelog_workflow!r}")
    prerelease_base = _validate_prerelease_base(simple_fields["prerelease_base"])
    version_scheme = _validate_version_scheme(simple_fields["version_scheme"])
    tag_spelling = _validate_tag_spelling(simple_fields["tag_spelling"])

    lock_command_raw = raw_group.get("lock_command", defaults["lock_command"])
    auto_gen: list[str] = []
    if lock_command_raw is None:
        # Not explicitly configured – infer from targets and project root.
        auto_lock, auto_gen = _detect_lock_and_files(root, targets)
        lock_command = auto_lock
    elif not isinstance(lock_command_raw, list) or not all(
        isinstance(part, str) for part in lock_command_raw
    ):
        raise ValueError("lock_command must be a list of strings")
    else:
        lock_command = cast("list[str]", lock_command_raw)

    generated_files_raw = raw_group.get("generated_files", defaults["generated_files"])
    if generated_files_raw is None:
        # Not explicitly configured – use whatever auto-detection produced.
        generated_files = auto_gen
    elif not isinstance(generated_files_raw, list) or not all(
        isinstance(path, str) for path in generated_files_raw
    ):
        raise ValueError("generated_files must be a list of strings")
    else:
        generated_files = cast("list[str]", generated_files_raw)

    changelog_paths_raw = raw_group.get("changelog_paths", [])
    if not isinstance(changelog_paths_raw, list) or not all(
        isinstance(item, str) for item in changelog_paths_raw
    ):
        raise ValueError("changelog_paths must be a list of strings")
    changelog_paths = cast("list[str]", changelog_paths_raw)

    generated_assets_raw = raw_group.get("generated_assets", defaults["generated_assets"])
    generated_assets = _load_generated_assets(root, generated_assets_raw)

    raw_version_source = raw_group.get("version_source")
    if raw_version_source is not None and not isinstance(raw_version_source, str):
        raise ValueError("version_source must be a string when provided")
    version_source = root / raw_version_source if isinstance(raw_version_source, str) else None
    if version_source is not None and all(target.path != version_source for target in targets):
        raise ValueError(
            f"version_source {raw_version_source!r} for group {group_name!r} does not match any target path",
        )

    upstream_tbl = raw_group.get("upstream", {})
    if not isinstance(upstream_tbl, dict):
        raise ValueError("upstream must be a table when provided")
    upstream_fields = _walk_fields(
        cast("dict[str, object]", upstream_tbl),
        [
            _opt_str_field("package", "upstream.package must be a string when provided"),
            FieldSpec("provider", str, default="pypi", error="upstream.provider must be a string"),
            FieldSpec(
                "commit_message",
                str,
                default="Mirror: {version}",
                error="upstream.commit_message must be a string",
            ),
        ],
    )
    upstream_package = cast("str | None", upstream_fields["package"])
    upstream_provider = cast("str", upstream_fields["provider"])
    if upstream_provider not in VALID_UPSTREAM_PROVIDERS:
        allowed = ", ".join(sorted(VALID_UPSTREAM_PROVIDERS))
        raise ValueError(
            f"upstream.provider {upstream_provider!r} is not valid; must be one of {allowed}"
        )
    upstream_commit_message = cast("str", upstream_fields["commit_message"])

    return VersionGroup(
        name=group_name,
        release_branch=release_branch,
        changelog_file=root / changelog_value,
        lock_command=lock_command,
        generated_files=[root / path for path in generated_files],
        version_targets=targets,
        generated_assets=generated_assets,
        version_source=version_source,
        pin_targets=_load_pin_targets(root, raw_group.get("pin_targets", [])),
        changelog_workflow=changelog_workflow,
        tag_prefix=tag_prefix,
        changelog_paths=changelog_paths,
        prerelease_base=prerelease_base,
        version_scheme=version_scheme,
        tag_spelling=tag_spelling,
        upstream_package=upstream_package,
        upstream_provider=upstream_provider,
        upstream_commit_message=upstream_commit_message,
        release=_load_release_config(
            raw_group.get("release"), defaults=cast("ReleaseConfig", defaults["release"])
        ),
    )


__all__ = [
    "AUTODETECTED_CONFIG_BASENAME",
    "CONFIG_FILE_CANDIDATES",
    "CONFIG_SECTION_BY_FILE",
    "DEFAULT_CHANGELOG",
    "DEFAULT_CHANGELOG_WORKFLOW",
    "DEFAULT_INIT_CONFIG",
    "DEFAULT_LOCK_COMMAND",
    "DEFAULT_PRERELEASE_BASE",
    "DEFAULT_RELEASE_BRANCH",
    "DEFAULT_TAG_PREFIX",
    "GENERIC_TOOL_RRT_EXAMPLE",
    "GO_TOOL_RRT_EXAMPLE",
    "NODE_TOOL_RRT_EXAMPLE",
    "PYTHON_TOOL_RRT_EXAMPLE",
    "RUST_TOOL_RRT_EXAMPLE",
    "VALID_CHANGELOG_WORKFLOWS",
    "VALID_CI_FORMATS",
    "VALID_PRERELEASE_BASES",
    "VALID_VERSION_SCHEMES",
    "VALID_TARGET_KINDS",
    "VALID_UPSTREAM_PROVIDERS",
    "_VALID_LANGUAGES",
    "ArchitectureConfig",
    "ArchLayer",
    "ArchLayerEntry",
    "ArchUnit",
    "ArtifactProtection",
    "ConsumedArtifact",
    "DocsConfig",
    "DocsSkeletonConfig",
    "EolConfig",
    "CommandGroupEntry",
    "EolOverride",
    "FolderContentCheck",
    "FolderPolicyConfig",
    "FolderRule",
    "FolderScaffoldFile",
    "FolderTemplate",
    "GateSpec",
    "GeneratedAsset",
    "GitConfig",
    "MapConfig",
    "MissingRrtConfigError",
    "PinTarget",
    "RrtConfig",
    "SharedBlock",
    "TopicPageEntry",
    "TreeConfig",
    "VersionGroup",
    "VersionTarget",
    "_autodetect_version_targets",
    "_describe_version_target",
    "_detect_lock_and_files",
    "_find_python_version_files",
    "_json_string_field_exists",
    "_load_raw_config",
    "_recommended_lock_settings",
    "_render_recommended_rrt_dict",
    "_render_recommended_rrt_toml",
    "_target_ecosystem",
    "_toml_string_field_exists",
    "auto_detect_config",
    "autodetect_config",
    "find_changelog_file",
    "find_config_file",
    "find_explicit_config_file",
    "find_repo_root",
    "format_autodetected_config_notice",
    "format_missing_tool_rrt_guidance",
    "ignore_dir_names",
    "is_missing_tool_rrt_error",
    "iter_config_files",
    "load_config",
    "load_config_from_path",
    "load_extra_branch_types",
    "load_release_branch_templates",
    "load_extra_commit_types",
    "load_type_registry",
    "load_gates",
    "load_git_config",
    "load_or_autodetect_config",
    "load_primary_remote",
    "load_publish_rules",
    "load_publish_targets",
    "recommend_init_config",
    "recommend_init_config_for_go",
    "recommend_init_section_for_cargo",
    "recommend_init_section_for_node",
    "recommend_init_section_for_pyproject",
]

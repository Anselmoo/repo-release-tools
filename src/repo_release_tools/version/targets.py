"""Read and write configured version targets."""

from __future__ import annotations

import datetime as dt
import json
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from repo_release_tools.config import PinTarget, RrtConfig, VersionGroup, VersionTarget
from repo_release_tools.config.model import PIN_POLICY_FINAL_ONLY
from repo_release_tools.sync.matching import same_in_any_spelling
from repo_release_tools.ui import GLYPHS, DryRunPrinter, VerbosePrinter
from repo_release_tools.version import pep440
from repo_release_tools.version.calver import CalVersion
from repo_release_tools.version.render import render_oci_tag, render_pep440, render_semver
from repo_release_tools.version.scheme import infer_version_scheme
from repo_release_tools.version.semver import Version

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

PEP621_PATTERN = re.compile(r'(?ms)(^\[project\]\s.*?^version\s*=\s*")([^"]+)(")')
# Allows optional leading whitespace; uses a backreference (\2) to enforce matching
# opening/closing quote types (both " or both ').
PYTHON_VERSION_PATTERN = re.compile(r'(?m)^(\s*__version__\s*=\s*)(["\'])([^"\']+)\2')
# Allows optional leading whitespace for simple declarations and also matches
# Version inside a const (...) grouped block via the (?ms) (DOTALL) alternation.
GO_VERSION_PATTERN = re.compile(
    r"(?ms)^("
    r"\s*(?:const|var)\s+Version\s*=\s*\""
    r"|"
    r"\s*(?:const|var)\s*\(\s*.*?^\s*Version\s*=\s*\""
    r')([^"]+)(")',
)
# Rust Cargo.toml: [package] section, version field.
CARGO_TOML_PATTERN = re.compile(r'(?ms)(^\[package\]\s.*?^version\s*=\s*")([^"]+)(")')
# Java Maven pom.xml: first <version> tag (project-level).
MAVEN_POM_PATTERN = re.compile(r"(<version>)([^<]+)(</version>)")
# Ruby gemspec: spec.version = "..." or s.version = "...".
GEMSPEC_VERSION_PATTERN = re.compile(r'(?m)^(\s*\w+\.version\s*=\s*)(["\'])([^"\']+)\2')
# .NET .csproj: <Version>...</Version> tag.
CSPROJ_VERSION_PATTERN = re.compile(r"(<Version>)([^<]+)(</Version>)")


# Version suffixes that may follow a pin's captured X.Y.Z, in every spelling rrt
# writes (SemVer, PEP 440, gem-like). Repetition absorbs the "-rc.2-rc.1" residue
# that bumps before issue #271 left behind.
_PIN_LABEL = r"(?:alpha|beta|rc|a|b|pre|dev|post)"
_PIN_CHANNEL = r"(?:alpha|beta|rc)"
_PIN_SUFFIX_RE = re.compile(
    rf"""
    (?:
        -0\.dev\.\d+                          # -0.dev.1
      | [-.]?{_PIN_LABEL}[-.]?\d+             # -rc.1, rc1, .dev2, .post1
      | -{_PIN_CHANNEL}(?!\w)                 # -beta, but not in -beta-users
        (?![-.](?!0\.dev\.\d | {_PIN_LABEL}[-.]?\d | {_PIN_CHANNEL}(?!\w))\w)
      | \+[0-9a-z]+(?:[-.][0-9a-z]+)*         # +build.5
    )+
    (?![0-9a-z])                              # not in -a1b2c3, but in -rc.1_amd64
    """,
    re.VERBOSE | re.IGNORECASE | re.ASCII,
)
# A calendar version, which may carry a ".N" micro counter for same-day releases.
_CALVER_CORE_RE = re.compile(r"\d{4}\.\d{1,2}(?:\.\d{1,2})?", re.ASCII)
_CALVER_MICRO_RE = re.compile(r"(?:\.\d+)+(?!\w)", re.ASCII)


@dataclass(frozen=True)
class _RegexVersionKind:
    """One regex-shaped version target: read group, write template, error label."""

    pattern: re.Pattern[str]
    read_group: int
    write_template: str
    label: str


_REGEX_KINDS: dict[str, _RegexVersionKind] = {
    "pep621": _RegexVersionKind(PEP621_PATTERN, 2, r"\g<1>{version}\g<3>", "[project].version"),
    "python_version": _RegexVersionKind(
        PYTHON_VERSION_PATTERN,
        3,
        r"\g<1>\g<2>{version}\g<2>",
        "__version__",
    ),
    "go_version": _RegexVersionKind(
        GO_VERSION_PATTERN,
        2,
        r"\g<1>{version}\g<3>",
        "Version constant/variable",
    ),
    "cargo_toml": _RegexVersionKind(
        CARGO_TOML_PATTERN,
        2,
        r"\g<1>{version}\g<3>",
        "[package].version",
    ),
    "maven_pom": _RegexVersionKind(MAVEN_POM_PATTERN, 2, r"\g<1>{version}\g<3>", "<version>"),
    "gemspec": _RegexVersionKind(
        GEMSPEC_VERSION_PATTERN,
        3,
        r"\g<1>\g<2>{version}\g<2>",
        ".version",
    ),
    "csproj": _RegexVersionKind(CSPROJ_VERSION_PATTERN, 2, r"\g<1>{version}\g<3>", "<Version>"),
}


# Kinds stored as a JSON document with a top-level "version".
_JSON_KINDS = frozenset(
    {
        "package_json",
        "package_lock_json",
        "mcp_server_json",
        "mcpb_manifest",
        "codemeta_json",
        "zenodo_json",
    }
)
# Citation files in JSON -> the field with the date of the version.
_JSON_DATE_FIELDS = {"codemeta_json": "dateModified", "zenodo_json": "publication_date"}
# Top-level fields of a CITATION.cff. Nested ones, as in preferred-citation, are indented.
_CFF_VERSION_RE = re.compile(
    r"""^(version:[ \t]*)(["']?)([^"'\s#]+)\2(?=[ \t]*(?:#|\r?$))""", re.MULTILINE
)
_CFF_DATE_RE = re.compile(
    r"""^(date-released:[ \t]*)(["']?)\d{4}-\d{2}-\d{2}\2(?=[ \t]*(?:#|\r?$))""", re.MULTILINE
)
_YAML_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?", re.ASCII)
# Of these, the ones whose "version" is always written in its SemVer spelling.
_SEMVER_KINDS = frozenset({"mcp_server_json", "mcpb_manifest"})
# Kinds whose tools accept SemVer only, unless ci_format asks for PEP 440.
_SEMVER_TOOL_KINDS = frozenset({"package_json", "package_lock_json", "cargo_toml"})
# server.json packages[].registryType -> spelling of that package's version.
_PACKAGE_RENDERERS: dict[object, Callable[[str], str]] = {
    "pypi": render_pep440,
    "oci": render_oci_tag,
}


@dataclass(frozen=True, slots=True)
class VersionWriteEvent:
    """One version-target write, actual or dry-run-previewed.

    Emitted by :func:`replace_version_in_file` and
    :func:`replace_all_versions_atomic` instead of printing directly — the
    core write primitives stay headless; callers render this event through
    whichever printer matches their surface (CLI, hooks, MCP).
    """

    path: Path
    new_version: str
    dry_run: bool


def _validate_pep440_target(target: VersionTarget, new_version: str) -> None:
    """Reject writes that would put a non-publishable version into a PyPI-facing field.

    Applies to ``kind='pep621'`` targets (the ``[project].version`` field PyPI
    reads) and any target with ``ci_format='pep440'``. SemVer build metadata
    (``+build.N``) and PEP 440's local-version segment (``+local``) look
    similar but are not interchangeable: PyPI and most public indexes reject
    a local-version upload outright, so a version reaching one of these
    targets must be valid, local-segment-free PEP 440 before it reaches disk.
    """
    if target.kind != "pep621" and target.ci_format != "pep440":
        return
    if not pep440.is_valid(new_version):
        raise RuntimeError(
            f"{target.path}: {new_version!r} is not a valid PEP 440 version identifier "
            "(required for kind='pep621' / ci_format='pep440' targets)."
        )
    if pep440.has_local_segment(new_version):
        raise RuntimeError(
            f"{target.path}: {new_version!r} carries a PEP 440 local-version segment "
            "('+...'), which PyPI and other public indexes reject on upload. Remove "
            "the build-metadata suffix before writing to a pep621/pep440 target."
        )


def _compute_updated_content(target: VersionTarget, text: str, new_version: str) -> str:
    """Compute the updated file content for a version target without writing to disk."""
    new_version = _written_version(target, new_version)
    if target.kind == "package_json":
        return replace_package_json_version(text, new_version)
    if target.kind == "package_lock_json":
        return replace_package_lock_json_version(text, new_version)
    if target.kind == "mcp_server_json":
        return replace_mcp_server_json_version(text, new_version)
    if target.kind == "mcpb_manifest":
        return replace_mcpb_manifest_version(text, new_version)
    if target.kind == "citation_cff":
        return replace_citation_cff_version(text, new_version)
    if target.kind in _JSON_DATE_FIELDS:
        return replace_dated_json_version(text, new_version, _JSON_DATE_FIELDS[target.kind])
    if target.kind == "pattern":
        assert target.pattern is not None
        return replace_kind_pattern_version(text, target.pattern, new_version)
    if target.kind is not None and (spec := _REGEX_KINDS.get(target.kind)):
        return spec.pattern.sub(spec.write_template.format(version=new_version), text, count=1)
    if target.pattern:
        return replace_pattern_version(text, target.pattern, new_version)
    return replace_toml_field(
        text,
        new_version,
        section=target.section or "",
        field=target.field or "",
    )


def _written_version(target: VersionTarget, new_version: str) -> str:
    """Return *new_version* as *target* stores it.

    MCP manifests always hold the SemVer spelling. So do npm and Cargo manifests, because
    their tools reject ``1.2.0rc1``, unless ``ci_format`` asks for PEP 440.
    """
    semver = target.kind in _SEMVER_KINDS or (
        target.ci_format != "pep440"
        and (target.kind in _SEMVER_TOOL_KINDS or target.path.name == "Cargo.toml")
    )
    return render_semver(new_version) if semver else new_version


def _read_text(path: Path) -> str:
    """Read *path* as UTF-8 text."""
    return path.read_text(encoding="utf-8")


def render_version_updates(
    targets: Iterable[VersionTarget],
    new_version: str,
    *,
    read_text: Callable[[Path], str] = _read_text,
) -> list[tuple[Path, str, str]]:
    """Return ``(path, old content, new content)`` for every target, writing nothing.

    This is the check to run before the first write of a release: it raises for
    everything that a later write of the same targets would refuse. *read_text*
    supplies the file contents, so a caller can also render a git revision.

    Raises:
        RuntimeError: When a target rejects the version, cannot be read, already
            holds it, or is a ``server.json`` whose image tag cannot be moved.
        OSError: When *read_text* cannot read a file.
    """
    updates: list[tuple[Path, str, str]] = []
    for target in targets:
        _validate_pep440_target(target, new_version)
        text = read_text(target.path)
        if parse_version_string(target, text) == _written_version(target, new_version):
            raise RuntimeError(f"{target.path} version replacement had no effect")
        updates.append((target.path, text, _compute_updated_content(target, text, new_version)))
    return updates


def validate_bump_writes(
    group: VersionGroup, version: str, config: RrtConfig | None = None
) -> None:
    """Raise when bumping *group* to *version* would fail on one of its files.

    Every bump surface runs this for all of its groups before the first write, so a
    file that cannot be updated leaves no half-finished release behind. *config* adds
    the pin targets to the check; a bump that never writes pins leaves it out.

    Raises:
        RuntimeError: As :func:`render_version_updates` and :func:`plan_pins` do, also
            for a file that cannot be read or parsed.
    """
    try:
        render_version_updates(group.version_targets, version)
        if config is not None:
            plan_pins(group.pin_targets + config.global_pin_targets, version, config)
    except (OSError, ValueError) as exc:
        raise RuntimeError(str(exc)) from exc


def replace_version_in_file(
    target: VersionTarget,
    new_version: str,
    *,
    dry_run: bool,
) -> VersionWriteEvent:
    """Update a single configured version target.

    Returns a :class:`VersionWriteEvent` describing the write (or, in
    dry-run mode, the write that would happen). This function performs no
    rendering — callers are responsible for printing.
    """
    [(path, _, updated)] = render_version_updates([target], new_version)
    if not dry_run:
        path.write_text(updated, encoding="utf-8")
    return VersionWriteEvent(
        path=path, new_version=_written_version(target, new_version), dry_run=dry_run
    )


def replace_all_versions_atomic(
    targets: list[VersionTarget],
    new_version: str,
    *,
    dry_run: bool,
) -> list[VersionWriteEvent]:
    """Update all version targets atomically: validate all substitutions first, then flush.

    If any target fails to produce a valid substitution, no files are written and
    the original content of any already-written files is restored. A dry run
    validates in the same way, so it fails wherever the real write would.

    Returns the list of :class:`VersionWriteEvent` describing every write (or,
    in dry-run mode, every write that would happen), in target order. This
    function performs no rendering — callers are responsible for printing.
    """
    pending = render_version_updates(targets, new_version)
    events = [
        VersionWriteEvent(
            path=target.path, new_version=_written_version(target, new_version), dry_run=dry_run
        )
        for target in targets
    ]
    if dry_run:
        return events

    written: list[tuple[Path, str]] = []
    try:
        for path, _old, new_content in pending:
            path.write_text(new_content, encoding="utf-8")
            written.append((path, _old))
    except Exception as exc:
        failed_restores: list[str] = []
        for path, original in written:
            try:
                path.write_text(original, encoding="utf-8")
            except OSError as restore_exc:
                failed_restores.append(f"{path}: {restore_exc}")
        if failed_restores:
            detail = "; ".join(failed_restores)
            raise RuntimeError(
                f"Atomic version write failed ({exc}) and rollback could not restore "
                f"{len(failed_restores)} file(s): {detail}. The working tree is now "
                "inconsistent and must be fixed manually."
            ) from exc
        raise

    return events


def read_current_version(config: RrtConfig) -> Version:
    """Read the current version from the first target."""
    return read_group_current_version(config.resolve_group())


def read_group_current_version(group: VersionGroup) -> Version:
    """Read the current version from a version group's canonical source."""
    return Version.parse(read_version_string(group.primary_target()))


def read_group_current_version_for_scheme(
    group: VersionGroup, *, scheme_override: str | None = None
) -> Version | CalVersion:
    """Read a group's current version, resolving its version scheme first (RRT-VER-1 T1.2).

    The effective scheme is *scheme_override* (the CLI's ``rrt bump --scheme`` or the
    MCP ``rrt_bump(scheme=...)`` parameter), else ``group.version_scheme`` (already
    merged with the global ``[tool.rrt] version_scheme``), else
    :func:`~repo_release_tools.version.scheme.infer_version_scheme` on the primary
    target's kind and raw string.

    ``calver`` parses through :class:`~repo_release_tools.version.calver.CalVersion`,
    so a zero-padded current version such as ``2026.05.15`` reads (and later bumps and
    writes back) without raising -- this is the fix for the bug where
    :func:`read_group_current_version` fed a CalVer string straight into
    :meth:`Version.parse`, which rejects the leading zero in ``05``.

    ``pep440`` parses through :meth:`Version.parse` with ``spelling="pep440"``, and an
    *explicit* ``semver`` (from *scheme_override* or ``group.version_scheme`` -- not
    merely inferred) parses with ``spelling="semver"``, so a non-SemVer current version
    under an explicitly configured semver scheme raises a clean error instead of
    silently falling back. An *inferred* ``semver`` scheme -- the fallback when nothing
    configures one -- keeps the historical ``spelling="any"`` behaviour, so an
    already-PEP 440-spelled version under an unconfigured group still reads exactly as
    it always did.
    """
    target = group.primary_target()
    raw = read_version_string(target)
    configured_scheme = scheme_override or group.version_scheme
    scheme = configured_scheme or infer_version_scheme(target.kind, raw)
    if scheme == "calver":
        return CalVersion.parse(raw)
    if scheme == "pep440":
        return Version.parse(raw, spelling="pep440")
    return Version.parse(raw, spelling="semver" if configured_scheme else "any")


def read_group_version_strings(group: VersionGroup) -> list[tuple[VersionTarget, str]]:
    """Read the current version string from every target in a group."""
    return [(target, read_version_string(target)) for target in group.version_targets]


def check_autodetected_version_consistency(config: RrtConfig) -> str | None:
    """Return an error message when auto-detected targets disagree on the version.

    Two spellings of one version agree, because a pre-release bump writes
    ``1.2.0rc1`` for PyPI and ``1.2.0-rc.1`` for the MCP Registry. Returns ``None`` when all targets agree or config is not auto-detected.
    """
    if not config.autodetected:
        return None

    group = config.resolve_group()
    versions = read_group_version_strings(group)
    if all(same_in_any_spelling(versions[0][1], version) for _, version in versions):
        return None

    details = ", ".join(f"{target.path.name}={version}" for target, version in versions)
    return (
        "Auto-detected version files do not agree: "
        f"{details}. Make them consistent, or add rrt config to choose explicit targets/groups."
    )


def read_version_string(target: VersionTarget) -> str:
    """Read the current version string from a target."""
    return parse_version_string(target, _read_text(target.path))


def parse_version_string(target: VersionTarget, text: str) -> str:
    """Return the version that *text*, the content of *target*'s file, holds."""
    if target.kind in _JSON_KINDS:
        return _parse_json_version(target.path, text)
    if target.kind == "citation_cff":
        m = _CFF_VERSION_RE.search(text)
        if m is None:
            raise RuntimeError(f"Could not find a top-level version in {target.path}")
        return m.group(3)
    if target.kind == "pattern":
        assert target.pattern is not None
        m = search_pattern(text, target.pattern)
        if m is None:
            raise RuntimeError(f"Could not match configured pattern in {target.path}")
        return m.group(1)
    if target.kind is not None and (spec := _REGEX_KINDS.get(target.kind)):
        m = spec.pattern.search(text)
        if m is None:
            raise RuntimeError(f"Could not find {spec.label} in {target.path}")
        return m.group(spec.read_group)

    if target.pattern:
        m = search_pattern(text, target.pattern)
        if m is None:
            raise RuntimeError(f"Could not match configured pattern in {target.path}")
        return m.group(2)

    return _parse_toml_field(
        target.path, text, section=target.section or "", field=target.field or ""
    )


def replace_toml_field(text: str, new_version: str, *, section: str, field: str) -> str:
    """Replace a TOML field inside a named section."""
    field_pattern = rf'(?ms)(^\[{re.escape(section)}\]\s*$.*?^{re.escape(field)}\s*=\s*")([^"]+)(")'
    pattern = re.compile(field_pattern)
    return pattern.sub(rf"\g<1>{new_version}\g<3>", text, count=1)


def read_toml_field(path: Path, *, section: str, field: str) -> str:
    """Read a field from a TOML file using a dotted section name."""
    return _parse_toml_field(path, _read_text(path), section=section, field=field)


def _parse_toml_field(path: Path, text: str, *, section: str, field: str) -> str:
    """Return a field from the TOML document *text*; *path* only names it in errors."""
    data = tomllib.loads(text)

    current: object = data
    for part in section.split("."):
        if not isinstance(current, dict) or part not in current:
            raise RuntimeError(f"Missing section [{section}] in {path}")
        current = current[part]

    if not isinstance(current, dict) or field not in current:
        raise RuntimeError(f"Missing field {field!r} in section [{section}] of {path}")
    value = current[field]
    if not isinstance(value, str):
        raise RuntimeError(f"Field {field!r} in [{section}] of {path} is not a string")
    return value


def read_package_json_version(path: Path) -> str:
    """Read the top-level version string from package.json."""
    return _parse_json_version(path, _read_text(path))


def read_mcp_server_json_version(path: Path) -> str:
    """Read the top-level version string from an MCP registry server.json."""
    return _parse_json_version(path, _read_text(path))


def _parse_json_version(path: Path, text: str) -> str:
    """Return the top-level version of the JSON document *text*; *path* names it in errors."""
    data = json.loads(text)
    if not isinstance(data, dict):
        raise RuntimeError(f"{path} must contain a top-level object")
    if "version" not in data:
        raise RuntimeError(f"Could not find top-level version in {path}")
    version = data["version"]
    if not isinstance(version, str):
        raise RuntimeError(f"Top-level version in {path} is not a string")
    return version


def _load_versioned_json(text: str, name: str) -> tuple[dict[str, object], str]:
    """Return the JSON object in *text* and its version; *name* is the file name in errors."""
    document = json.loads(text)
    if not isinstance(document, dict):
        raise RuntimeError(f"{name} must contain a top-level object")
    if "version" not in document:
        raise RuntimeError(f"Could not find top-level version in {name}")
    version = document["version"]
    if not isinstance(version, str):
        raise RuntimeError(f"Top-level version in {name} must be a string")
    return document, version


def _dump_json_like(document: dict[str, object], text: str) -> str:
    """Serialise *document* with the indentation and final newline that *text* uses."""
    indent = _detect_json_indent(text)
    updated = json.dumps(document, indent=indent, ensure_ascii=False)
    if indent is not None or text.endswith("\n"):
        updated += "\n"
    return updated


def replace_package_json_version(text: str, new_version: str) -> str:
    """Replace the top-level version field in a package.json document."""
    document, _ = _load_versioned_json(text, "package.json")
    document["version"] = new_version
    return _dump_json_like(document, text)


def replace_package_lock_json_version(text: str, new_version: str) -> str:
    """Set the version of the root package in an npm ``package-lock.json``.

    npm stores it at the top level and, since lock file version 2, once more under
    ``packages[""]``. Entries of dependencies stay as they are.
    """
    document, _ = _load_versioned_json(text, "package-lock.json")
    document["version"] = new_version
    packages = document.get("packages")
    root = packages.get("") if isinstance(packages, dict) else None
    if isinstance(root, dict) and "version" in root:
        root["version"] = new_version
    return _dump_json_like(document, text)


def _release_date() -> str:
    """Return today's date in UTC, as citation files spell it."""
    return dt.datetime.now(dt.UTC).date().isoformat()


def replace_citation_cff_version(text: str, new_version: str) -> str:
    """Set the top-level ``version`` of a CITATION.cff, and today as its ``date-released``.

    Only a date that is there is changed. A version that YAML would read as a number gets
    quotes.
    """

    def version(match: re.Match[str]) -> str:
        quote = match[2] or ('"' if _YAML_NUMBER_RE.fullmatch(new_version) else "")
        return f"{match[1]}{quote}{new_version}{quote}"

    text = _CFF_VERSION_RE.sub(version, text, count=1)
    return _CFF_DATE_RE.sub(rf"\g<1>\g<2>{_release_date()}\g<2>", text, count=1)


def replace_dated_json_version(text: str, new_version: str, date_field: str) -> str:
    """Set the version of a citation file in JSON, and today in *date_field* if it is there."""
    document, _ = _load_versioned_json(text, "the citation file")
    document["version"] = new_version
    if date_field in document:
        document[date_field] = _release_date()
    return _dump_json_like(document, text)


def replace_mcpb_manifest_version(text: str, new_version: str) -> str:
    """Set the top-level version of an ``.mcpb`` bundle's manifest.json, spelled as SemVer.

    ``manifest_version`` is the version of the manifest format and stays as it is.
    """
    document, _ = _load_versioned_json(text, "manifest.json")
    document["version"] = render_semver(new_version)
    return _dump_json_like(document, text)


@dataclass(frozen=True, slots=True)
class _ServerJsonField:
    """One place where a server.json names the release.

    Attributes:
        label: Position in the document, such as ``packages[0].version``.
        holder: The JSON object with the field.
        key: Name of the field in *holder*.
        render: Turns the old and the new version into the value of the field.
    """

    label: str
    holder: dict[str, object]
    key: str
    render: Callable[[str, str], str]


def _server_json_fields(document: dict[str, object]) -> Iterator[_ServerJsonField]:
    """Yield every version field of the server.json *document*, the top-level one first.

    This is the one definition of what a release changes there. The bump writes these
    fields, and :func:`server_json_problems` compares them.
    """
    yield _ServerJsonField("version", document, "version", lambda _old, new: render_semver(new))
    packages = document.get("packages")
    for index, package in enumerate(packages if isinstance(packages, list) else []):
        if not isinstance(package, dict):
            continue
        registry = package.get("registryType")
        render = _PACKAGE_RENDERERS.get(registry, render_semver)
        if isinstance(package.get("version"), str):
            yield _ServerJsonField(
                f"packages[{index}].version",
                package,
                "version",
                lambda _old, new, render=render: render(new),
            )
        if registry == "oci":
            yield _ServerJsonField(
                f"packages[{index}].identifier",
                package,
                "identifier",
                lambda old, new, identifier=package.get("identifier"): _move_oci_tag(
                    identifier, old, new
                ),
            )


def replace_mcp_server_json_version(text: str, new_version: str) -> str:
    """Set the version everywhere an MCP registry server.json names it.

    Each field gets the spelling its consumer uses: SemVer for the top-level
    ``version`` and for every package, except that a ``pypi`` package gets the
    PEP 440 form and an ``oci`` package a valid image tag, which is part of its
    ``identifier`` (``ghcr.io/org/image:1.2.3``). See the MCP Registry
    server.json schema (https://modelcontextprotocol.io/registry). A document
    that already holds *new_version* only has its fields normalised.

    Raises:
        RuntimeError: When the document has no version string, or an ``oci``
            identifier has no tag that can be moved (:func:`_move_oci_tag`).
    """
    document, old_version = _load_versioned_json(text, "server.json")
    for field in _server_json_fields(document):
        field.holder[field.key] = field.render(old_version, new_version)
    return _dump_json_like(document, text)


def server_json_problems(text: str, name: str, version: str) -> list[str]:
    """Return one message per field of a server.json that does not render *version*.

    A top-level version that names another release gives no message, because comparing
    the version targets already does. *name* is the file name in the messages.

    Raises:
        RuntimeError: When the document has no version string.
    """
    document, own_version = _load_versioned_json(text, name)
    behind = not same_in_any_spelling(own_version, version)
    problems: list[str] = []
    for field in _server_json_fields(document):
        if behind and field.holder is document:
            continue
        found = field.holder.get(field.key)
        try:
            expected = field.render(own_version, version)
        except RuntimeError as exc:
            reason = str(exc).removeprefix("server.json: ")
            problems.append(f"{name} {field.label}: {reason}")
        else:
            if found != expected:
                problems.append(f"{name} {field.label} is {found!r}, expected {expected!r}")
    return problems


def _move_oci_tag(identifier: object, old_version: str, new_version: str) -> str:
    """Return the image reference *identifier* with its tag set to *new_version*.

    The tag has to name the old or the new version, spelled verbatim or as
    :func:`~repo_release_tools.version.render.render_oci_tag` does; a leading ``v``
    stays (``image:v1.2.3``). A colon before
    a slash belongs to a registry port (``localhost:5000/image``), not to a tag.

    Raises:
        RuntimeError: When there is no such tag, or when a digest pins the image,
            because the digest would keep pointing at the old image.
    """
    reference = identifier if isinstance(identifier, str) else ""
    name, separator, tag = reference.rpartition(":")
    has_tag = bool(separator) and "/" not in tag
    prefix = "v" if tag[:1] == "v" else ""
    known_tags = {
        old_version,
        new_version,
        render_oci_tag(old_version),
        render_oci_tag(new_version),
    }
    if "@" in reference:
        found = "a digest"
    elif not has_tag:
        found = "no tag"
    elif tag.removeprefix("v") not in known_tags:
        found = f"tag {tag!r}"
    else:
        return f"{name}:{prefix}{render_oci_tag(new_version)}"
    raise RuntimeError(
        f"server.json: cannot move the OCI identifier {identifier!r} to "
        f"{render_oci_tag(new_version)!r}: found {found}, expected tag "
        f"{render_oci_tag(old_version)!r}. Set the identifier to '<image>:<current version>'."
    )


def replace_pattern_version(text: str, pattern: str, new_version: str) -> str:
    """Replace the first match of a regex-based version, tolerating legacy TOML escaping.

    Pin targets, which replace every match, go through :func:`replace_pins`.
    """
    for compiled in compile_pattern_variants(pattern):
        updated, n = compiled.subn(rf"\g<1>{new_version}\g<3>", text, count=1)
        if n:
            return updated
    raise RuntimeError("Configured pattern did not match the target file")


def replace_kind_pattern_version(text: str, pattern: str, new_version: str) -> str:
    """Replace the version string captured in group 1 of a kind='pattern' regex."""

    def _replacer(m: re.Match[str], _nv: str = new_version) -> str:
        return m.string[m.start(0) : m.start(1)] + _nv + m.string[m.end(1) : m.end(0)]

    for compiled in compile_pattern_variants(pattern):
        updated, n = compiled.subn(_replacer, text, count=1)
        if n:
            return updated
    raise RuntimeError("Configured pattern did not match the target file")


def search_pattern(text: str, pattern: str) -> re.Match[str] | None:
    """Search a regex pattern and a compatible legacy-escaped variant."""
    for compiled in compile_pattern_variants(pattern):
        if match := compiled.search(text):
            return match
    return None


def compile_pattern_variants(pattern: str) -> list[re.Pattern[str]]:
    """Compile the configured pattern plus a legacy de-escaped compatibility form."""
    variants = [pattern]
    legacy_variant = pattern.replace("\\\\", "\\")
    if legacy_variant != pattern:
        variants.append(legacy_variant)

    compiled: list[re.Pattern[str]] = []
    seen: set[str] = set()
    for candidate in variants:
        if candidate not in seen:
            compiled.append(re.compile(candidate, re.MULTILINE))
            seen.add(candidate)
    return compiled


def _detect_json_indent(text: str) -> int | str | None:
    """Infer indentation style from the original JSON document."""
    for line in text.splitlines():
        stripped = line.lstrip(" \t")
        if not stripped or stripped == line:
            continue
        indent = line[: len(line) - len(stripped)]
        if indent.startswith("\t"):
            return "\t"
        return len(indent)
    return None


@dataclass(frozen=True, slots=True)
class PinMatch:
    """One pinned version found in a file: its full text and its span."""

    version: str
    start: int
    end: int


def _pin_version_end(match: re.Match[str]) -> int:
    """Return where the version pinned at *match* really ends.

    That is the end of group 2, unless group 3 is empty and directly follows it:
    then the pattern says nothing about what comes next, and any version suffix
    standing there belongs to the pinned version. A sentence dot (``v1.2.3.``), an
    ordinary word (``v1.2.3-and``) and a suffix running on into more alphanumerics
    (``v1.2.3-a1b2c3``) are never part of it.
    """
    end = match.end(2)
    if match.span(3) != (end, end):
        return end
    if _CALVER_CORE_RE.fullmatch(match.group(2)) and (
        micro := _CALVER_MICRO_RE.match(match.string, end)
    ):
        end = micro.end()
    suffix = _PIN_SUFFIX_RE.match(match.string, end)
    return suffix.end() if suffix else end


def find_pins(text: str, pattern: str) -> list[PinMatch]:
    """Return every version pinned in *text*, each with its full suffix.

    Uses the first variant of *pattern* that matches (see
    :func:`compile_pattern_variants`). A match inside the previous pin's suffix is
    part of that pin and is skipped.
    """
    for compiled in compile_pattern_variants(pattern):
        pins: list[PinMatch] = []
        previous_end = 0
        for match in compiled.finditer(text):
            start = match.start(2)
            if start < previous_end:
                continue
            previous_end = _pin_version_end(match)
            pins.append(PinMatch(text[start:previous_end], start, previous_end))
        if pins:
            return pins
    return []


def replace_pins(text: str, pattern: str, new_version: str) -> str:
    """Return *text* with every version found by :func:`find_pins` set to *new_version*."""
    parts: list[str] = []
    position = 0
    for pin in find_pins(text, pattern):
        parts += [text[position : pin.start], new_version]
        position = pin.end
    return "".join(parts) + text[position:]


def pins_frozen(version: str, policy: str) -> bool:
    """Return True when *policy* keeps pins where they are for *version*.

    Only ``"final-only"`` freezes pins, and only for a pre-release or dev version.
    Post releases count as final, and so does everything that does not parse as a
    :class:`Version`, such as the zero-padded CalVer ``2026.05.15``.
    """
    if policy != PIN_POLICY_FINAL_ONLY:
        return False
    try:
        return Version.parse(version).is_pre_release()
    except ValueError:
        return False


def _is_final_before(pinned: str, version: str) -> bool:
    """Return True when *pinned* is one clean final version older than *version*."""
    try:
        parsed = Version.parse(pinned)
    except ValueError:
        return False
    return not parsed.is_pre_release() and parsed < Version.parse(version)


def find_stale_pin(text: str, pattern: str, version: str, policy: str) -> str | None:
    """Return the first version pinned in *text* that has drifted, or None.

    A pin is current when its full version equals *version*. While *policy* freezes
    pins (:func:`pins_frozen`), an older clean final release is current too; a
    different pre-release, a newer final and a corrupted pin such as
    ``1.19.0-rc.2-rc.1`` are drift.
    """
    frozen = pins_frozen(version, policy)
    for pin in find_pins(text, pattern):
        if pin.version != version and not (frozen and _is_final_before(pin.version, version)):
            return pin.version
    return None


def expected_pin(version: str, policy: str) -> str:
    """Return what a drift report names as the expected pin for *version*."""
    return f"a final release before {version}" if pins_frozen(version, policy) else version


def partition_pins(
    pins: Iterable[PinTarget], version: str, config: RrtConfig
) -> tuple[list[PinTarget], list[PinTarget]]:
    """Split *pins*, deduplicated by path and pattern, into ``(to_update, kept)``.

    *kept* holds the targets whose policy leaves them untouched for *version*.
    """
    to_update: list[PinTarget] = []
    kept: list[PinTarget] = []
    seen: set[tuple[Path, str]] = set()
    for pin in pins:
        key = (pin.path, pin.pattern)
        if key in seen:
            continue
        seen.add(key)
        frozen = pins_frozen(version, config.resolve_pin_policy(pin))
        (kept if frozen else to_update).append(pin)
    return to_update, kept


@dataclass(frozen=True, slots=True)
class DeadPinTarget:
    """One configured pin target whose pattern matches in none of its files.

    *origin* is the configured path or glob and *file_count* the number of files it
    covers. A glob where at least one file has a pin is not dead.
    """

    origin: str
    pattern: str
    file_count: int
    policy: str | None

    @property
    def message(self) -> str:
        """Return the diagnostic that every surface reports for this target."""
        noun = "file" if self.file_count == 1 else "files"
        return f"{self.origin}: pin target matched 0 pins across {self.file_count} {noun}"


def split_dead_pins(
    pins: Iterable[PinTarget],
) -> tuple[list[PinTarget], list[DeadPinTarget]]:
    """Split *pins* into the usable ones and the configured targets that match nothing.

    Pins belong to one target when they share origin and pattern; a pin without an
    origin stands alone. A target with a missing file or an invalid pattern counts as
    usable, because those have their own, more precise errors.
    """
    entries: dict[tuple[str, str], list[PinTarget]] = {}
    for pin in pins:
        entries.setdefault((pin.origin or str(pin.path), pin.pattern), []).append(pin)

    live: list[PinTarget] = []
    dead: list[DeadPinTarget] = []
    for (origin, pattern), members in entries.items():
        if any(_may_hold_pin(pin) for pin in members):
            live.extend(members)
        else:
            file_count = len({pin.path for pin in members})
            dead.append(DeadPinTarget(origin, pattern, file_count, members[0].policy))
    return live, dead


def _may_hold_pin(pin: PinTarget) -> bool:
    """Return False only when *pin*'s file is there and holds no match for its pattern."""
    if not pin.path.exists():
        return True
    try:
        return bool(find_pins(_read_text(pin.path), pin.pattern))
    except re.error:
        return True


@dataclass(frozen=True, slots=True)
class PinPlan:
    """What a bump does with its pin targets: write, leave to the policy, or only report."""

    to_update: list[PinTarget]
    kept: list[PinTarget]
    dead: list[DeadPinTarget]


def plan_pins(pins: Iterable[PinTarget], version: str, config: RrtConfig) -> PinPlan:
    """Decide what bumping to *version* does with *pins*, without writing.

    Under ``pin_target_missing = "warn"`` a target or a file without a pin is left
    for the caller to report. Targets that the pin policy keeps in place are never
    written, so they cannot fail a bump, but a dead one is still in the plan.

    Raises:
        RuntimeError: When a file to update is missing, or, unless the setting is
            ``"warn"``, when a target or file to update holds no pin.
    """
    live, dead = split_dead_pins(pins)
    to_update, kept = partition_pins(live, version, config)
    strict = config.pin_target_missing != "warn"
    for target in dead:
        if strict and not pins_frozen(version, target.policy or config.pin_policy):
            raise RuntimeError(f"{target.message}. {_PIN_WARN_HINT}")
    for pin in to_update:
        if not pin.path.exists():
            raise RuntimeError(f"Pin target file {pin.path} does not exist")
        if strict and not find_pins(_read_text(pin.path), pin.pattern):
            raise RuntimeError(_no_pin_message(pin.path))
    return PinPlan(to_update, kept, dead)


_PIN_WARN_HINT = 'Set pin_target_missing = "warn" in [tool.rrt] to downgrade to a warning.'


def _no_pin_message(path: Path) -> str:
    """Return the error for one file of a pin target that holds no pin."""
    return f"Pin pattern did not match in {path}. {_PIN_WARN_HINT}"


def count_pins(pins: Iterable[PinTarget]) -> int:
    """Count the versions pinned by *pins*; a missing file holds none."""
    return sum(
        len(find_pins(pin.path.read_text(encoding="utf-8"), pin.pattern))
        for pin in pins
        if pin.path.exists()
    )


def replace_pin_in_file(
    target: PinTarget,
    new_version: str,
    *,
    dry_run: bool,
    pin_target_missing: str = "error",
) -> None:
    """Update every pin that *target* matches in its file to ``new_version``.

    Replaces the full pinned version, suffix and residue included (see
    :func:`find_pins`). The file counts as up to date only when that changes
    nothing. The pin policy is the caller's concern (:func:`partition_pins`).

    *pin_target_missing* controls what happens when the pattern does not match:
    - ``"warn"`` (legacy): print a warning and continue without error.
    - ``"error"`` (default): raise ``RuntimeError``.
    """
    path = target.path
    text = path.read_text(encoding="utf-8")

    if not find_pins(text, target.pattern):
        p = DryRunPrinter(dry_run=dry_run)
        if pin_target_missing == "warn":
            p.warn(f"Pin pattern did not match in {path} — skipping")
            return
        raise RuntimeError(_no_pin_message(path))

    updated = replace_pins(text, target.pattern, new_version)
    if updated == text:
        p = DryRunPrinter(dry_run=dry_run)
        p.line(f"{path}  already at {new_version}", ok=None)
        return

    if dry_run:
        p = DryRunPrinter(dry_run=True)
        p.would_write(str(path), detail=f'pin = "{new_version}"')
        return

    path.write_text(updated, encoding="utf-8")
    msg = f'{path}  {GLYPHS.arrow.right}  pin = "{new_version}"'
    p = VerbosePrinter()
    p.ok(msg)

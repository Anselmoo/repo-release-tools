"""Read and write configured version targets."""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from repo_release_tools.config import PinTarget, RrtConfig, VersionGroup, VersionTarget
from repo_release_tools.config.model import PIN_POLICY_FINAL_ONLY
from repo_release_tools.ui import GLYPHS, DryRunPrinter, VerbosePrinter
from repo_release_tools.version import pep440
from repo_release_tools.version.calver import CalVersion
from repo_release_tools.version.scheme import infer_version_scheme
from repo_release_tools.version.semver import Version

if TYPE_CHECKING:
    from collections.abc import Iterable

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
    if target.kind == "package_json":
        return replace_package_json_version(text, new_version)
    if target.kind == "mcp_server_json":
        return replace_mcp_server_json_version(text, new_version)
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
    path = target.path
    _validate_pep440_target(target, new_version)
    text = path.read_text(encoding="utf-8")
    current_version = read_version_string(target)

    if current_version == new_version:
        raise RuntimeError(f"{path} version replacement had no effect")

    updated = _compute_updated_content(target, text, new_version)

    if dry_run:
        return VersionWriteEvent(path=path, new_version=new_version, dry_run=True)

    path.write_text(updated, encoding="utf-8")
    return VersionWriteEvent(path=path, new_version=new_version, dry_run=False)


def replace_all_versions_atomic(
    targets: list[VersionTarget],
    new_version: str,
    *,
    dry_run: bool,
) -> list[VersionWriteEvent]:
    """Update all version targets atomically: validate all substitutions first, then flush.

    If any target fails to produce a valid substitution, no files are written and
    the original content of any already-written files is restored.

    Returns the list of :class:`VersionWriteEvent` describing every write (or,
    in dry-run mode, every write that would happen), in target order. This
    function performs no rendering — callers are responsible for printing.
    """
    for target in targets:
        _validate_pep440_target(target, new_version)

    if dry_run:
        return [
            VersionWriteEvent(path=target.path, new_version=new_version, dry_run=True)
            for target in targets
        ]

    # Phase 1: compute all updates in memory before touching disk.
    pending: list[tuple[Path, str, str]] = []  # (path, old_content, new_content)
    for target in targets:
        path = target.path
        text = path.read_text(encoding="utf-8")
        current_version = read_version_string(target)
        if current_version == new_version:
            raise RuntimeError(f"{path} version replacement had no effect")
        updated = _compute_updated_content(target, text, new_version)
        pending.append((path, text, updated))

    # Phase 2: flush all files; roll back on any failure.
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

    return [
        VersionWriteEvent(path=path, new_version=new_version, dry_run=False)
        for path, _, _ in pending
    ]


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

    Returns ``None`` when all targets agree or config is not auto-detected.
    """
    if not config.autodetected:
        return None

    group = config.resolve_group()
    versions = read_group_version_strings(group)
    distinct_versions = {version for _, version in versions}
    if len(distinct_versions) <= 1:
        return None

    details = ", ".join(f"{target.path.name}={version}" for target, version in versions)
    return (
        "Auto-detected version files do not agree: "
        f"{details}. Make them consistent, or add rrt config to choose explicit targets/groups."
    )


def read_version_string(target: VersionTarget) -> str:
    """Read the current version string from a target."""
    text = target.path.read_text(encoding="utf-8")

    if target.kind == "package_json":
        return read_package_json_version(target.path)
    if target.kind == "mcp_server_json":
        return read_mcp_server_json_version(target.path)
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

    return read_toml_field(target.path, section=target.section or "", field=target.field or "")


def replace_toml_field(text: str, new_version: str, *, section: str, field: str) -> str:
    """Replace a TOML field inside a named section."""
    field_pattern = rf'(?ms)(^\[{re.escape(section)}\]\s*$.*?^{re.escape(field)}\s*=\s*")([^"]+)(")'
    pattern = re.compile(field_pattern)
    return pattern.sub(rf"\g<1>{new_version}\g<3>", text, count=1)


def read_toml_field(path: Path, *, section: str, field: str) -> str:
    """Read a field from a TOML file using a dotted section name."""
    with path.open("rb") as handle:
        data = tomllib.load(handle)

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
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise RuntimeError(f"{path} must contain a top-level object")
    if "version" not in data:
        raise RuntimeError(f"Could not find top-level version in {path}")
    version = data["version"]
    if not isinstance(version, str):
        raise RuntimeError(f"Top-level version in {path} is not a string")
    return version


def replace_package_json_version(text: str, new_version: str) -> str:
    """Replace the top-level version field in a package.json document."""
    current = json.loads(text)
    if not isinstance(current, dict):
        raise RuntimeError("package.json must contain a top-level object")
    if "version" not in current:
        raise RuntimeError("Could not find top-level version in package.json")
    if not isinstance(current["version"], str):
        raise RuntimeError("Top-level version in package.json must be a string")

    current["version"] = new_version
    indent = _detect_json_indent(text)
    updated = json.dumps(current, indent=indent, ensure_ascii=False)
    if indent is not None or text.endswith("\n"):
        updated += "\n"
    return updated


def read_mcp_server_json_version(path: Path) -> str:
    """Read the top-level version string from an MCP registry server.json."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise RuntimeError(f"{path} must contain a top-level object")
    if "version" not in data:
        raise RuntimeError(f"Could not find top-level version in {path}")
    version = data["version"]
    if not isinstance(version, str):
        raise RuntimeError(f"Top-level version in {path} is not a string")
    return version


def replace_mcp_server_json_version(text: str, new_version: str) -> str:
    """Replace the version everywhere it appears in an MCP registry server.json.

    Updates the top-level ``version`` field, the ``version`` field of every
    entry in ``packages[]`` that has one (e.g. ``pypi``/``npm`` entries), and
    the trailing ``:<version>`` tag of any ``oci`` package's ``identifier``
    (e.g. ``ghcr.io/org/image:1.2.3``) — the three places a server.json
    documents its own release version, per the MCP Registry server.json
    schema (https://modelcontextprotocol.io/registry).
    """
    current = json.loads(text)
    if not isinstance(current, dict):
        raise RuntimeError("server.json must contain a top-level object")
    if "version" not in current:
        raise RuntimeError("Could not find top-level version in server.json")
    old_version = current["version"]
    if not isinstance(old_version, str):
        raise RuntimeError("Top-level version in server.json must be a string")

    current["version"] = new_version
    for pkg in current.get("packages") or []:
        if not isinstance(pkg, dict):
            continue
        if isinstance(pkg.get("version"), str):
            pkg["version"] = new_version
        identifier = pkg.get("identifier")
        if (
            pkg.get("registryType") == "oci"
            and isinstance(identifier, str)
            and identifier.endswith(f":{old_version}")
        ):
            pkg["identifier"] = identifier[: -len(old_version)] + new_version

    indent = _detect_json_indent(text)
    updated = json.dumps(current, indent=indent, ensure_ascii=False)
    if indent is not None or text.endswith("\n"):
        updated += "\n"
    return updated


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
        raise RuntimeError(
            f"Pin pattern did not match in {path}. "
            'Set pin_target_missing = "warn" in [tool.rrt] to downgrade to a warning.'
        )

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

"""Configuration loading for rrt."""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from textwrap import dedent

from repo_release_tools.conventions import BUILTIN_BRANCH_TYPES, TypeRegistry
from repo_release_tools.state import DOCS_LOCK_DEFAULT, DOCS_MAP_LOCK_DEFAULT
from repo_release_tools.sync.providers import PROVIDERS as VALID_UPSTREAM_PROVIDERS  # noqa: F401
from repo_release_tools.tools.path_globs import compile_path_glob
from repo_release_tools.version.scheme import VERSION_SCHEMES
from repo_release_tools.version.semver import DEFAULT_PRERELEASE_BASE, PRERELEASE_BASES

DEFAULT_RELEASE_BRANCH = "release/v{version}"
DEFAULT_CHANGELOG = "CHANGELOG.md"
DEFAULT_CHANGELOG_WORKFLOW = "incremental"
DEFAULT_TAG_PREFIX = "v"
DEFAULT_LOCK_COMMAND = ["uv", "lock"]
DEFAULT_GENERIC_LOCK_COMMAND: list[str] = []
VALID_CHANGELOG_WORKFLOWS = frozenset({"incremental", "squash"})
# Decision D-1: which core a pre-release channel targets when started from a FINAL
# version. Mirrors version.semver.PRERELEASE_BASES so config, CLI and MCP agree.
VALID_PRERELEASE_BASES = frozenset(PRERELEASE_BASES)
# Issue #259 T1.2: the grammar a version group's version follows. Mirrors
# version.scheme.VERSION_SCHEMES so config, CLI (--scheme) and MCP (scheme) agree.
VALID_VERSION_SCHEMES = frozenset(VERSION_SCHEMES)
# How a release tag spells a pre-release: v1.2.0-rc.1 or v1.2.0rc1.
VALID_TAG_SPELLINGS = frozenset({"semver", "pep440"})
# Issue #271 decision D-6: whether a pre-release or dev bump moves pin targets.
PIN_POLICY_FINAL_ONLY = "final-only"
PIN_POLICY_ALL = "all"
DEFAULT_PIN_POLICY = PIN_POLICY_FINAL_ONLY
VALID_PIN_POLICIES = frozenset({PIN_POLICY_FINAL_ONLY, PIN_POLICY_ALL})

# Issue #332: who may approve what a publish target makes public.
VALID_APPROVAL_SOURCES = ("note", "github", "gitlab")
DEFAULT_APPROVAL_SOURCES = ("note",)
DEFAULT_APPROVAL_ENVIRONMENT = "publish"

# How publish-snapshot treats the commits that the mirror already has.
VALID_PUBLISH_HISTORIES = ("replace", "keep")
DEFAULT_SNAPSHOT_MESSAGES = {"replace": "Initial commit", "keep": "Update snapshot"}
_FINDING_RE = re.compile(r"[0-9a-f]{16}")

# Well-known changelog filenames probed in order when autodetecting.
CHANGELOG_CANDIDATES = (
    "CHANGELOG.md",
    "CHANGELOG.rst",
    "CHANGELOG.txt",
    "CHANGELOG",
    "changelog.md",
    "changelog.rst",
    "CHANGES.md",
    "CHANGES.rst",
    "CHANGES",
)

CONFIG_FILE_CANDIDATES = (
    "pyproject.toml",
    "package.json",
    "Cargo.toml",
    ".rrt.toml",
    ".config/rrt.toml",
)

# Per-file rrt config section names used in user-facing guidance messages.
CONFIG_SECTION_BY_FILE: dict[str, str] = {
    "pyproject.toml": "[tool.rrt]",
    "package.json": "rrt (top-level key)",
    "Cargo.toml": "[package.metadata.rrt] / [workspace.metadata.rrt]",
    ".rrt.toml": "[tool.rrt]",
    ".config/rrt.toml": "[tool.rrt]",
}

# Sentinel: lock_command / generated_files not explicitly configured → auto-detect.
_AUTO: list[str] | None = None

VALID_TARGET_KINDS = frozenset(
    {
        "pep621",
        "package_json",
        "package_lock_json",
        "mcp_server_json",
        "mcpb_manifest",
        "citation_cff",
        "codemeta_json",
        "zenodo_json",
        "python_version",
        "go_version",
        "cargo_toml",
        "maven_pom",
        "gemspec",
        "csproj",
    }
)

# Directory names to skip when scanning for Python __version__ files.
_IGNORE_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".venv",
        "venv",
        "env",
        ".env",
        "node_modules",
        "__pycache__",
        ".git",
        ".tox",
        "dist",
        "build",
    },
)

# Matches the first occurrence of a `__version__ = "..."` / `'...'` declaration,
# allowing optional leading whitespace before the assignment.
_PYTHON_VERSION_VAR_RE: re.Pattern[str] = re.compile(r"(?m)^\s*__version__\s*=\s*['\"]")

# Branch type prefixes that are built-in and must not appear in extra_branch_types.
# Derived from the one type registry so the reserved set cannot drift.
_RESERVED_BRANCH_TYPES = frozenset(bt.name for bt in BUILTIN_BRANCH_TYPES)

# Valid identifier pattern for extra_branch_types entries (after normalization).
# Must start with a lowercase letter; remaining chars may be lowercase letters,
# digits, hyphens, or underscores.  Empty strings and entries starting with a
# digit or special character are rejected.
_BRANCH_TYPE_IDENTIFIER_RE = re.compile(r"[a-z][a-z0-9_-]*")

VALID_CI_FORMATS = frozenset({"pep440", "semver_pre"})
VALID_FOLDER_MODES = frozenset({"strict", "warn", "off"})
VALID_TEMPLATE_STRICTNESS = frozenset({"strict", "loose"})
VALID_BADGE_STYLES = frozenset({"svg", "shields", "text"})
VALID_BADGE_VARIANTS = frozenset(
    {"color", "dark", "light", "reto-dark", "reto-light", "adaptive", "adaptive-reto"}
)

AUTODETECTED_CONFIG_BASENAME = ".rrt.autodetected.toml"
DEFAULT_INIT_CONFIG = ".rrt.toml"

PYTHON_TOOL_RRT_EXAMPLE = dedent(
    """\
    [tool.rrt]
    release_branch = "release/v{version}"

    [[tool.rrt.version_targets]]
    path = "pyproject.toml"
    kind = "pep621"
    """,
).strip()

NODE_TOOL_RRT_EXAMPLE = dedent(
    """\
    [tool.rrt]
    release_branch = "release/v{version}"

    [[tool.rrt.version_targets]]
    path = "package.json"
    kind = "package_json"
    ci_format = "semver_pre"
    """,
).strip()

RUST_TOOL_RRT_EXAMPLE = dedent(
    """\
    [package.metadata.rrt]
    release_branch = "release/v{version}"

    [[package.metadata.rrt.version_targets]]
    path = "Cargo.toml"
    section = "package"
    field = "version"
    ci_format = "semver_pre"
    """,
).strip()

GO_TOOL_RRT_EXAMPLE = dedent(
    """\
    [tool.rrt]
    release_branch = "release/v{version}"

    [[tool.rrt.version_targets]]
    path = "internal/version/version.go"
    kind = "go_version"
    """,
).strip()

MCP_SERVER_TOOL_RRT_EXAMPLE = dedent(
    """\
    [tool.rrt]
    release_branch = "release/v{version}"
    version_source = "pyproject.toml"

    [[tool.rrt.version_targets]]
    path = "pyproject.toml"
    kind = "pep621"

    [[tool.rrt.version_targets]]
    path = "server.json"
    kind = "mcp_server_json"
    """,
).strip()

MCPB_TARGET_COMMENT = dedent(
    """\
    # Uncomment when the repository builds an .mcpb bundle:
    # [[tool.rrt.version_targets]]
    # path = "manifest.json"
    # kind = "mcpb_manifest"
    """,
).strip()

GENERIC_TOOL_RRT_EXAMPLE = dedent(
    """\
    [tool.rrt]
    release_branch = "release/v{version}"
    changelog_file = "CHANGELOG.md"

    # Replace this starter target with the file that owns your version string.
    [[tool.rrt.version_targets]]
    path = "path/to/version-file"
    kind = "pattern"
    pattern = '^VERSION = "([^"]+)"$'
    """,
).strip()


def find_changelog_file(root: Path) -> str:
    """Return the name of the first existing changelog file under *root*.

    Searches ``CHANGELOG_CANDIDATES`` in order.  Falls back to
    ``DEFAULT_CHANGELOG`` when none of the candidates are found.
    """
    return next(
        (name for name in CHANGELOG_CANDIDATES if (root / name).exists()), DEFAULT_CHANGELOG
    )


@dataclass(frozen=True)
class VersionTarget:
    """A single version target."""

    path: Path
    kind: str | None = None
    pattern: str | None = None
    section: str | None = None
    field: str | None = None
    ci_format: str | None = None

    def validate(self) -> None:
        """Validate target shape.

        All checks run unconditionally so that ``ci_format`` is always
        validated regardless of which replacement mechanism is configured.
        """
        if self.kind == "pattern":
            if self.pattern is None:
                raise ValueError("kind='pattern' requires a 'pattern' field with a 1-group regex")
            if self.section is not None or self.field is not None:
                raise ValueError("kind='pattern' cannot be combined with section or field")
            try:
                compiled = re.compile(self.pattern)
            except re.error as exc:
                raise ValueError(f"kind='pattern' pattern is not a valid regex: {exc}") from exc
            if compiled.groups != 1:
                raise ValueError(
                    f"kind='pattern' pattern must have exactly 1 capture group "
                    f"(the version string); got {compiled.groups}"
                )
        else:
            if self.kind is not None and self.kind not in VALID_TARGET_KINDS:
                allowed = ", ".join(sorted(VALID_TARGET_KINDS))
                raise ValueError(f"kind must be one of {allowed}, got {self.kind!r}")

            has_kind = self.kind in VALID_TARGET_KINDS
            has_pattern = self.pattern is not None
            has_section = self.section is not None
            has_field = self.field is not None

            if has_section != has_field:
                raise ValueError("section and field must be configured together")

            has_section_field = has_section and has_field
            configured_modes = sum((has_kind, has_pattern, has_section_field))
            if configured_modes == 0:
                kind_opts = " or ".join(f"kind={k!r}" for k in sorted(VALID_TARGET_KINDS))
                raise ValueError(
                    f"Each version target must define either {kind_opts}, "
                    "pattern, or section+field",
                )
            if configured_modes > 1:
                raise ValueError(
                    "Version target replacement selectors are mutually exclusive: "
                    "use exactly one of kind, pattern, or section+field",
                )

            if has_pattern:
                assert self.pattern is not None
                re.compile(self.pattern)

        if self.ci_format is not None:
            if not isinstance(self.ci_format, str):
                raise ValueError(
                    f"ci_format must be a string equal to 'pep440' or 'semver_pre', "
                    f"got {type(self.ci_format).__name__}: {self.ci_format!r}",
                )
            if self.ci_format not in VALID_CI_FORMATS:
                raise ValueError(
                    f"ci_format must be 'pep440' or 'semver_pre', got {self.ci_format!r}",
                )


@dataclass(frozen=True)
class PinTarget:
    r"""A single doc/CI pin target updated by 'rrt bump'.

    Use it to keep version pins in documentation and CI configs (e.g.
    ``@v1.2.3`` or ``rev: v1.2.3``) in sync with releases. ``policy`` says
    which releases: ``"final-only"`` leaves the pin untouched on a
    pre-release or dev bump, ``"all"`` moves it on every bump, and ``None``
    defers to the global ``pin_policy``.
    ``rrt release check`` reads pin targets non-destructively: it warns
    (without failing) when a pinned version has drifted from what the policy
    expects, so stale pins are visible before they accumulate.

    The ``pattern`` must follow the 3-group convention used by
    ``VersionTarget`` custom patterns:
    - Group 1: constant prefix (e.g. ``(Anselmoo/repo-release-tools@v)``)
    - Group 2: bare semver being replaced (e.g. ``(\\d+\\.\\d+\\.\\d+)``)
    - Group 3: constant suffix (e.g. ``()``)

    With an empty group 3, rrt also reads the version suffix that directly
    follows group 2 (``-rc.1``, ``.dev2``, ``+build.5``), so a pattern that
    captures only ``X.Y.Z`` still replaces the whole pinned version.

    ``origin`` is the configured ``path`` before glob expansion. Pin targets that
    share it come from one ``[[pin_targets]]`` entry and are reported together. It
    is only a label, so it takes no part in equality.
    """

    path: Path
    pattern: str
    policy: str | None = None
    origin: str | None = field(default=None, compare=False)

    def validate(self) -> None:
        """Validate the pin target."""
        try:
            compiled = re.compile(self.pattern)
        except re.error as exc:
            raise ValueError(f"pin_targets pattern is not a valid regex: {exc}") from exc
        if compiled.groups != 3:
            raise ValueError(
                "pin_targets pattern must have exactly 3 capture groups (prefix, version, suffix)",
            )
        if self.policy is not None and self.policy not in VALID_PIN_POLICIES:
            allowed = ", ".join(sorted(VALID_PIN_POLICIES))
            raise ValueError(f"pin_targets policy must be one of {allowed}, got {self.policy!r}")


@dataclass(frozen=True)
class GeneratedAsset:
    """A generated repository asset refreshed during release bumping."""

    path: Path
    command: list[str]

    def validate(self) -> None:
        """Validate generated asset configuration."""
        if self.path.is_absolute():
            raise ValueError("generated_assets.path must be a relative path")
        if any(part == ".." for part in self.path.parts):
            raise ValueError("generated_assets.path must not escape the repository root")
        if not self.command or not all(isinstance(part, str) and part for part in self.command):
            raise ValueError("generated_assets.command must be a non-empty list of strings")


@dataclass(frozen=True)
class ArtifactTarget:
    """A glob pattern targeting generated files that should be integrity-tracked."""

    path: str
    description: str = ""
    command: list[str] = field(default_factory=list)
    inputs: list[str] = field(default_factory=list)

    def validate(self) -> None:
        """Validate artifact target configuration."""
        if not self.path:
            raise ValueError("artifact_targets.path must be a non-empty string")
        if Path(self.path).is_absolute():
            raise ValueError("artifact_targets.path must be a relative glob pattern")
        if self.command and not all(isinstance(p, str) and p for p in self.command):
            raise ValueError(
                "artifact_targets.command must be a non-empty list of non-empty strings"
            )
        if ".." in Path(self.path).parts:
            raise ValueError(
                "artifact_targets.path must not escape the repo root (no '..' components)"
            )
        for inp in self.inputs:
            if not isinstance(inp, str) or not inp:
                raise ValueError("artifact_targets.inputs entries must be non-empty strings")
            if Path(inp).is_absolute():
                raise ValueError("artifact_targets.inputs entries must be relative glob patterns")
            if ".." in Path(inp).parts:
                raise ValueError(
                    "artifact_targets.inputs entries must not escape the repo root (no '..' components)"
                )


@dataclass(frozen=True)
class FieldTargetEntry:
    """A single write destination inside a ``FieldTarget``.

    Either a JSON ``field`` or a prose ``anchor`` block, never both.
    """

    path: str
    field: str | None = None
    anchor: str | None = None

    def validate(self) -> None:
        """Validate the target entry."""
        if not self.path:
            raise ValueError("field_targets.targets.path must be a non-empty string")
        if Path(self.path).is_absolute():
            raise ValueError("field_targets.targets.path must be a relative path")
        if ".." in Path(self.path).parts:
            raise ValueError(
                "field_targets.targets.path must not escape the repo root (no '..' components)"
            )
        if bool(self.field) == bool(self.anchor):
            raise ValueError(
                "field_targets.targets entries must set exactly one of 'field' or 'anchor'"
            )


@dataclass(frozen=True)
class FieldTarget:
    """A field-level manifest sync mapping: one source field, one or more target fields.

    Unlike :class:`ArtifactTarget`, there is no lockfile — ``source`` is itself
    a git-tracked file, so ``rrt fields --check`` always compares the live
    source field against each live target field directly.
    """

    source: str
    source_field: str
    targets: list[FieldTargetEntry] = field(default_factory=list)

    def validate(self) -> None:
        """Validate field target configuration."""
        if not self.source:
            raise ValueError("field_targets.source must be a non-empty string")
        if Path(self.source).is_absolute():
            raise ValueError("field_targets.source must be a relative path")
        if ".." in Path(self.source).parts:
            raise ValueError(
                "field_targets.source must not escape the repo root (no '..' components)"
            )
        if not self.source_field:
            raise ValueError("field_targets.source_field must be a non-empty string")
        if not self.targets:
            raise ValueError("field_targets entries must define at least one target")
        for target in self.targets:
            target.validate()


@dataclass(frozen=True)
class ContentRule:
    """A search rule for content that must not become public unnoticed.

    Attributes:
        name: Unique name within the publish target; exceptions refer to it.
        pattern: Regular expression, searched in one line at a time.
    """

    name: str
    pattern: str

    def compiled(self) -> re.Pattern[str]:
        """Return the compiled pattern.

        Raises:
            ValueError: When the pattern is not a valid regular expression.
        """
        try:
            return re.compile(self.pattern)
        except (re.error, OverflowError, RecursionError) as exc:
            raise ValueError(f"rule {self.name!r} has an invalid pattern: {exc}") from exc


@dataclass(frozen=True)
class ContentException:
    """An accepted finding of a content rule.

    It is bound to the matched line, not to the file, so it stays valid while other
    lines change and ends as soon as this line does.

    Attributes:
        rule: Name of the content rule.
        path: Exact path of the finding, as the review prints it.
        finding: Fingerprint of the finding, as the review prints it.
        reason: Why the finding may become public.
    """

    rule: str
    path: str
    finding: str
    reason: str

    def validate(self) -> None:
        """Validate the fingerprint; a shortened one would silently match nothing."""
        if not _FINDING_RE.fullmatch(self.finding):
            raise ValueError(
                f"'finding' of the exception for {self.path!r} must be the 16 hex digits "
                "that the review prints"
            )


@dataclass(frozen=True)
class PublishTarget:
    """A named publish-snapshot destination and the approval it needs.

    Attributes:
        remote: Remote name or URL.
        branch: Branch on the mirror.
        message: Message of the snapshot commit.
        exclude: Globs of tracked paths that stay private.
        include: Globs of the only paths that may become public; ``None`` allows all. Here
            ``*`` stays inside one folder. An excluded path stays private in any case.
        history: ``replace`` force-pushes a single commit, ``keep`` adds one commit to
            the mirror and names the source commit in it.
        require_approval: Whether a person has to approve what becomes public.
        require_approval_for_changes: Whether that includes every changed file, also one
            without a finding.
        approval_sources: Accepted sources, see :data:`VALID_APPROVAL_SOURCES`.
        approval_environment: GitHub environment whose approval counts.
        review_template: Repo-relative path of a custom review page.
        content_rules: Search rules for the published content.
        exceptions: Findings that are accepted.
        rules_file: Repo-relative path of a private TOML file that holds ``include``,
            ``exclude``, ``content_rules`` and ``exceptions`` instead. It is read only for a
            review or a publish, by ``load_publish_rules``.
    """

    remote: str
    branch: str = "main"
    message: str = "Initial commit"
    exclude: tuple[str, ...] = ()
    require_approval: bool = False
    approval_sources: tuple[str, ...] = DEFAULT_APPROVAL_SOURCES
    approval_environment: str = DEFAULT_APPROVAL_ENVIRONMENT
    review_template: str | None = None
    content_rules: tuple[ContentRule, ...] = ()
    exceptions: tuple[ContentException, ...] = ()
    include: tuple[str, ...] | None = None
    history: str = "replace"
    require_approval_for_changes: bool = False
    rules_file: str | None = None

    def validate(self) -> None:
        """Validate publish target configuration."""
        if not self.remote:
            raise ValueError("publish_targets entries must have a non-empty 'remote'")
        if not self.branch:
            raise ValueError("publish_targets entries must have a non-empty 'branch'")
        if self.history not in VALID_PUBLISH_HISTORIES:
            allowed = ", ".join(VALID_PUBLISH_HISTORIES)
            raise ValueError(f"unknown history {self.history!r} (allowed: {allowed})")
        if self.require_approval_for_changes and not self.require_approval:
            raise ValueError("require_approval_for_changes needs require_approval = true")
        if self.rules_file is not None:
            # Without the gate, an rrt that does not know the key would publish every file.
            if not self.require_approval:
                raise ValueError("rules_file needs require_approval = true")
            rules = PurePosixPath(self.rules_file)
            if rules.is_absolute() or ".." in rules.parts or not rules.parts:
                raise ValueError("rules_file must be a path inside the repository")
        self._validate_include()
        self._validate_sources()
        self._validate_rules()
        if self.review_template is not None:
            template = PurePosixPath(self.review_template)
            if template.is_absolute() or ".." in template.parts:
                raise ValueError("review_template must be a path inside the repository")

    def _validate_include(self) -> None:
        """Refuse an include list that is empty or holds a pattern that can never match."""
        if self.include is None:
            return
        if not self.include:
            raise ValueError("include must name at least one pattern; leave it out to allow all")
        for pattern in self.include:
            if pattern.startswith(("/", "./", "!")) or ".." in pattern.split("/"):
                raise ValueError(f"include pattern {pattern!r} must be relative to the repository")
            compile_path_glob(pattern)

    def _validate_sources(self) -> None:
        """Refuse a source list that is empty, repeats itself or names something unknown."""
        if not self.approval_sources:
            raise ValueError("approval_sources must name at least one source")
        for source in self.approval_sources:
            if source not in VALID_APPROVAL_SOURCES:
                allowed = ", ".join(VALID_APPROVAL_SOURCES)
                raise ValueError(f"unknown approval source {source!r} (allowed: {allowed})")
        if len(set(self.approval_sources)) != len(self.approval_sources):
            raise ValueError("approval_sources has duplicates")

    def _validate_rules(self) -> None:
        """Refuse invalid patterns, repeated rule names and exceptions without a rule."""
        names: set[str] = set()
        for rule in self.content_rules:
            if rule.name in names:
                raise ValueError(f"content_rules: the name {rule.name!r} is used twice")
            names.add(rule.name)
            rule.compiled()
        for exception in self.exceptions:
            if exception.rule not in names:
                raise ValueError(f"exception for unknown rule {exception.rule!r}")
            exception.validate()


@dataclass(frozen=True)
class ReleaseConfig:
    """Release settings under ``[tool.rrt.release]``, per version group.

    Read by ``rrt release verify`` and ``rrt release preflight``. Unlike
    ``[tool.rrt.upstream]``, which names a foreign package that rrt mirrors, it names
    the package this repository publishes.

    Attributes:
        registry: Registry the group publishes to; ``None`` infers it from the
            primary version target.
        package: Name on that registry; ``None`` infers it the same way.
        watch_workflows: Workflow file names whose latest runs must be healthy.
    """

    registry: str | None = None
    package: str | None = None
    watch_workflows: tuple[str, ...] = ()


@dataclass(frozen=True)
class McpConfig:
    """MCP Registry settings under ``[tool.rrt.mcp]``, shared by all version groups.

    Attributes:
        publish_prereleases: Whether alpha, beta and rc versions go to the MCP
            Registry. The registry marks the highest SemVer as its latest version, so
            a published pre-release becomes the version that clients get.
    """

    publish_prereleases: bool = False


@dataclass(frozen=True)
class VersionGroup:
    """A coordinated release unit inside a repository."""

    name: str
    release_branch: str
    changelog_file: Path
    lock_command: list[str]
    generated_files: list[Path]
    version_targets: list[VersionTarget]
    generated_assets: list[GeneratedAsset] = field(default_factory=list)
    version_source: Path | None = None
    pin_targets: list[PinTarget] = field(default_factory=list)
    changelog_workflow: str = DEFAULT_CHANGELOG_WORKFLOW
    tag_prefix: str = DEFAULT_TAG_PREFIX
    changelog_paths: list[str] = field(default_factory=list)
    prerelease_base: str = DEFAULT_PRERELEASE_BASE
    # None means "infer the scheme from the primary target".
    version_scheme: str | None = None
    # None means "pep440 when version_scheme says so, else as the command reads it".
    tag_spelling: str | None = None
    upstream_package: str | None = None
    upstream_provider: str = "pypi"
    upstream_commit_message: str = "Mirror: {version}"
    release: ReleaseConfig = field(default_factory=ReleaseConfig)

    @property
    def effective_tag_spelling(self) -> str | None:
        """How tags of this group are spelled; ``None`` when nothing says so."""
        if self.tag_spelling is None and self.version_scheme == "pep440":
            return "pep440"
        return self.tag_spelling

    def primary_target(self) -> VersionTarget:
        """Return the target used as the canonical version source."""
        if self.version_source is None:
            return self.version_targets[0]

        for target in self.version_targets:
            if target.path == self.version_source:
                return target

        raise ValueError(
            f"Group {self.name!r} version_source {self.version_source} does not match any target",
        )


@dataclass(frozen=True)
class EolOverride:
    """A per-cycle EOL date override for a specific language."""

    language: str
    cycle: str
    eol: str  # YYYY-MM-DD


@dataclass(frozen=True)
class EolConfig:
    """EOL lifecycle tracking configuration under [tool.rrt.eol]."""

    languages: tuple[str, ...] = ("python",)
    warn_days: int = 180
    error_days: int = 0
    fetch_live: bool = False
    allow_eol: bool = False
    overrides: tuple[EolOverride, ...] = ()


@dataclass(frozen=True)
class CommandGroupEntry:
    """A CLI command group for docs reference page generation."""

    slug: str  # URL-safe identifier, e.g. "version-release"
    display: str  # Human display name, e.g. "Version & Release"
    commands: tuple[str, ...]  # argparse command names in this group


@dataclass(frozen=True)
class TopicPageEntry:
    """A source-owned topic page for docs publishing."""

    slug: str  # Key into SOURCE_OWNED_TOPIC_DOCS, e.g. "branch"
    output: str  # Relative output path, e.g. "docs/commands/branch.md"


@dataclass(frozen=True)
class SharedBlock:
    """A single anchor-injected shared block stamped across doc target files."""

    anchor_id: str
    content: str  # inline Markdown/HTML content from pyproject.toml or .rrt.toml
    position: str = "prepend"
    before_blank_lines: int = 0
    after_blank_lines: int = 1
    targets: tuple[str, ...] = ()  # glob patterns relative to the project root

    def validate(self) -> None:
        """Validate the shared block configuration."""
        if not self.anchor_id or not self.anchor_id.strip():
            raise ValueError("shared_blocks anchor_id must be a non-empty string")
        if self.content is None:
            raise ValueError(f"shared_blocks entry {self.anchor_id!r} must define 'content'")
        if self.position not in {"prepend", "append"}:
            raise ValueError(
                f"shared_blocks entry {self.anchor_id!r} position must be 'prepend' or 'append'",
            )
        if self.before_blank_lines < 0:
            raise ValueError(
                f"shared_blocks entry {self.anchor_id!r} before_blank_lines must be >= 0",
            )
        if self.after_blank_lines < 0:
            raise ValueError(
                f"shared_blocks entry {self.anchor_id!r} after_blank_lines must be >= 0",
            )
        if not self.targets:
            raise ValueError(
                f"shared_blocks entry {self.anchor_id!r} must define at least one target glob",
            )


VALID_MAP_ON_CONFLICT = frozenset({"merge", "skip", "error"})
VALID_MAP_PROMPTS = frozenset({"self-check", "auto-update"})


@dataclass(frozen=True)
class MapConfig:
    """Per-directory purpose-doc generator under [tool.rrt.docs.map].

    Attributes:
        root: Directory searched for target directories, relative to the repo root.
        file_name: Name of the purpose file written in each target directory.
        on_conflict: ``merge``, ``skip`` or ``error``; what to do with an existing file.
        tree_max_depth: Depth of the generated tree; ``0`` omits the tree entries.
        prompts: Optional prompt blocks appended to each generated block.
        purpose: Purpose text per repo-relative directory.
        include: Glob patterns a target directory must match; empty means all.
        exclude: Glob patterns that remove a directory from the targets.
        lock_file: Deprecated and ignored. Still parsed and validated so existing
            configs load. ``rrt docs map`` warns when the file is still present.
    """

    root: str = "src"
    file_name: str = "README.md"
    on_conflict: str = "merge"
    tree_max_depth: int = 2
    prompts: tuple[str, ...] = ()
    purpose: dict[str, str] = field(default_factory=dict)
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    lock_file: str = DOCS_MAP_LOCK_DEFAULT

    def validate(self) -> None:
        """Validate enumerated fields."""
        if self.on_conflict not in VALID_MAP_ON_CONFLICT:
            allowed = ", ".join(sorted(VALID_MAP_ON_CONFLICT))
            raise ValueError(
                f"docs.map.on_conflict must be one of {allowed}, got {self.on_conflict!r}",
            )
        unknown = [p for p in self.prompts if p not in VALID_MAP_PROMPTS]
        if unknown:
            allowed = ", ".join(sorted(VALID_MAP_PROMPTS))
            raise ValueError(
                f"docs.map.prompts contains unsupported entries: {unknown}. Allowed: {allowed}",
            )
        if self.tree_max_depth < 0:
            raise ValueError(
                f"docs.map.tree_max_depth must be >= 0, got {self.tree_max_depth}",
            )
        if not self.lock_file.strip():
            raise ValueError("docs.map.lock_file must be a non-empty string")


DEFAULT_REQUIRED_SECTIONS: tuple[str, ...] = (
    "Overview",
    "Examples",
    "Caveats",
    "Related docs",
)


@dataclass(frozen=True)
class DocsSkeletonConfig:
    """Published-docstring shape contract under [tool.rrt.docs.skeleton].

    Absent config means the skeleton is not enforced at all, so a downstream
    project never inherits a gate it did not opt into. These defaults are
    repo-release-tools' own contract, which is why a bare table enables it.
    """

    root: str = "src"
    required_sections: tuple[str, ...] = DEFAULT_REQUIRED_SECTIONS
    opening_section: str = "Overview"
    closing_sections: tuple[str, ...] = ("Caveats", "Related docs")
    max_heading_depth: int = 3
    canonical_docstring: bool = True
    exempt_slugs: tuple[str, ...] = ()
    # Register thresholds, calibrated against this repo's own corpus: the
    # measured per-section distribution runs median 11.8 / p95 20.5, then jumps
    # to a single 26.0 outlier. 22.0 sits in that gap.
    max_words_per_sentence: float = 22.0
    max_em_dashes_per_100_words: float = 3.5
    min_sentences_for_register: int = 4

    def validate(self) -> None:
        """Validate section membership, depth, and register thresholds."""
        if not self.root.strip():
            raise ValueError("docs.skeleton.root must be a non-empty string")
        if not self.required_sections:
            raise ValueError(
                "docs.skeleton.required_sections must not be empty; omit the "
                "[tool.rrt.docs.skeleton] table entirely to disable the check",
            )
        duplicates = sorted(
            {s for s in self.required_sections if self.required_sections.count(s) > 1}
        )
        if duplicates:
            raise ValueError(
                f"docs.skeleton.required_sections contains duplicates: {duplicates}",
            )
        if self.opening_section not in self.required_sections:
            raise ValueError(
                f"docs.skeleton.opening_section {self.opening_section!r} must be one of "
                f"required_sections {list(self.required_sections)}",
            )
        unknown_closing = [s for s in self.closing_sections if s not in self.required_sections]
        if unknown_closing:
            raise ValueError(
                f"docs.skeleton.closing_sections entries must be in required_sections: "
                f"{unknown_closing}",
            )
        if not 2 <= self.max_heading_depth <= 6:
            raise ValueError(
                f"docs.skeleton.max_heading_depth must be between 2 and 6, "
                f"got {self.max_heading_depth}",
            )
        if self.max_words_per_sentence <= 0:
            raise ValueError(
                f"docs.skeleton.max_words_per_sentence must be > 0, "
                f"got {self.max_words_per_sentence}",
            )
        if self.max_em_dashes_per_100_words < 0:
            raise ValueError(
                f"docs.skeleton.max_em_dashes_per_100_words must be >= 0, "
                f"got {self.max_em_dashes_per_100_words}",
            )
        if self.min_sentences_for_register < 1:
            raise ValueError(
                f"docs.skeleton.min_sentences_for_register must be >= 1, "
                f"got {self.min_sentences_for_register}",
            )


@dataclass(frozen=True)
class DocsConfig:
    """Documentation tree configuration under [tool.rrt.docs]."""

    mirror_src_tree: bool = False
    docs_dir: str = "docs"
    src_dir: str = "."
    stubs: tuple[str, ...] = ()
    # Multi-language doc extraction settings
    extraction_mode: str = "explicit"  # "explicit" | "implicit" | "both"
    languages: tuple[str, ...] = ("python",)
    lock_file: str = DOCS_LOCK_DEFAULT
    formats: tuple[str, ...] = ("md",)
    source_repo_url: str | None = None
    source_ref: str | None = None
    source_url_template: str | None = None
    shared_blocks: tuple[SharedBlock, ...] = ()
    # Root-absolute site prefix (e.g. an Astro/Starlight `base:` path such as
    # "/repo-release-tools"). Used to compute root-absolute asset links that
    # are independent of a given page's location in the site tree.
    base_url: str = ""
    # Platform badge / source-anchor settings
    platform: str | None = None  # auto-detected from source_repo_url when None
    badge_style: str = "svg"  # "svg" | "shields" | "text"
    badge_assets_dir: str = "docs/public/assets/badges"
    badge_variant: str = "color"  # "color" | "dark" | "light"
    source_link_badge: bool = False  # prefix per-file source links with a badge
    # suggest settings
    suggest_roots: tuple[str, ...] = ()
    suggest_exempt: tuple[str, ...] = ()
    suggest_min_chars: int | None = None
    # Publisher overrides — when non-empty these replace the built-in RRT defaults
    command_groups: tuple[CommandGroupEntry, ...] = ()
    topic_pages: tuple[TopicPageEntry, ...] = ()
    title_overrides: dict[str, str] = field(default_factory=dict)
    # Per-directory purpose-doc generator (rrt docs map)
    map: MapConfig | None = None
    # Published-docstring shape contract (rrt docs publish / check)
    skeleton: DocsSkeletonConfig | None = None

    def validate(self) -> None:
        """Validate badge_style and badge_variant values."""
        if self.badge_style not in VALID_BADGE_STYLES:
            allowed = ", ".join(sorted(VALID_BADGE_STYLES))
            raise ValueError(
                f"docs badge_style must be one of {allowed}, got {self.badge_style!r}",
            )
        if self.badge_variant not in VALID_BADGE_VARIANTS:
            allowed = ", ".join(sorted(VALID_BADGE_VARIANTS))
            raise ValueError(
                f"docs badge_variant must be one of {allowed}, got {self.badge_variant!r}",
            )


def _validate_relative_folder_path(path: str, *, label: str) -> None:
    """Validate that *path* is a repository-relative folder contract path."""
    if not path or not path.strip():
        raise ValueError(f"{label} must be a non-empty string")

    normalized = Path(path)
    if normalized.is_absolute():
        raise ValueError(f"{label} must be a relative path, got {path!r}")
    if any(part == ".." for part in normalized.parts):
        raise ValueError(f"{label} must not escape the repository root, got {path!r}")


@dataclass(frozen=True)
class FolderScaffoldFile:
    """A file emitted by a folder scaffold template."""

    path: str
    content: str = ""
    executable: bool = False

    def validate(self) -> None:
        """Validate the scaffold file entry."""
        _validate_relative_folder_path(self.path, label="folder scaffold file path")
        if not isinstance(self.content, str):
            raise ValueError(f"folder scaffold file {self.path!r} content must be a string")


@dataclass(frozen=True)
class FolderContentCheck:
    """A content assertion against one file matched by a folder template/rule."""

    path: str
    must_match: str | None = None
    must_not_match: str | None = None
    message: str = ""

    def validate(self) -> None:
        """Validate the content check shape."""
        _validate_relative_folder_path(self.path, label="folder content check path")
        if self.must_match is None and self.must_not_match is None:
            raise ValueError(
                f"folder content check {self.path!r} needs must_match or must_not_match",
            )
        for check_label, expr in (
            ("must_match", self.must_match),
            ("must_not_match", self.must_not_match),
        ):
            if expr is None:
                continue
            try:
                re.compile(expr)
            except re.error as exc:
                raise ValueError(
                    f"folder content check {self.path!r} {check_label} is not a valid regex: {exc}",
                ) from exc


@dataclass(frozen=True)
class FolderTemplate:
    """A reusable folder supervision and scaffold template."""

    name: str
    description: str = ""
    strictness: str = "strict"
    exact: bool = False
    required_files: tuple[str, ...] = ()
    required_dirs: tuple[str, ...] = ()
    allowed_files: tuple[str, ...] = ()
    allowed_dirs: tuple[str, ...] = ()
    allow_patterns: tuple[str, ...] = ()
    scaffold_dirs: tuple[str, ...] = ()
    scaffold_files: tuple[FolderScaffoldFile, ...] = ()
    content: tuple[FolderContentCheck, ...] = ()

    def validate(self) -> None:
        """Validate the folder template."""
        if not self.name or not self.name.strip():
            raise ValueError("folder template name must be a non-empty string")
        if self.strictness not in VALID_TEMPLATE_STRICTNESS:
            allowed = ", ".join(sorted(VALID_TEMPLATE_STRICTNESS))
            raise ValueError(
                f"folder template {self.name!r} strictness must be one of {allowed}, got {self.strictness!r}",
            )

        for label, entries in (
            ("required_files", self.required_files),
            ("required_dirs", self.required_dirs),
            ("allowed_files", self.allowed_files),
            ("allowed_dirs", self.allowed_dirs),
            ("scaffold_dirs", self.scaffold_dirs),
        ):
            for entry in entries:
                _validate_relative_folder_path(
                    entry,
                    label=f"folder template {self.name!r} {label}",
                )

        for scaffold_file in self.scaffold_files:
            scaffold_file.validate()

        for content_check in self.content:
            content_check.validate()


@dataclass(frozen=True)
class FolderRule:
    """A path-scoped folder supervision rule."""

    name: str
    selector: str = "."
    mode: str | None = None
    templates: tuple[str, ...] = ()
    exact: bool | None = None
    required_files: tuple[str, ...] = ()
    required_dirs: tuple[str, ...] = ()
    allowed_files: tuple[str, ...] = ()
    allowed_dirs: tuple[str, ...] = ()
    allow_patterns: tuple[str, ...] = ()
    scaffold_dirs: tuple[str, ...] = ()
    scaffold_files: tuple[FolderScaffoldFile, ...] = ()
    content: tuple[FolderContentCheck, ...] = ()

    def validate(self) -> None:
        """Validate the rule shape."""
        if not self.name or not self.name.strip():
            raise ValueError("folder rule name must be a non-empty string")
        if not self.selector or not self.selector.strip():
            raise ValueError(f"folder rule {self.name!r} selector must be a non-empty string")
        if self.mode is not None and self.mode not in VALID_FOLDER_MODES:
            allowed = ", ".join(sorted(VALID_FOLDER_MODES))
            raise ValueError(
                f"folder rule {self.name!r} mode must be one of {allowed}, got {self.mode!r}",
            )

        for label, entries in (
            ("required_files", self.required_files),
            ("required_dirs", self.required_dirs),
            ("allowed_files", self.allowed_files),
            ("allowed_dirs", self.allowed_dirs),
            ("scaffold_dirs", self.scaffold_dirs),
        ):
            for entry in entries:
                _validate_relative_folder_path(entry, label=f"folder rule {self.name!r} {label}")

        for scaffold_file in self.scaffold_files:
            scaffold_file.validate()

        for content_check in self.content:
            content_check.validate()


@dataclass(frozen=True)
class FolderPolicyConfig:
    """Folder supervision policy under ``[tool.rrt.folders]``."""

    mode: str = "strict"
    templates: tuple[FolderTemplate, ...] = ()
    rules: tuple[FolderRule, ...] = ()

    def validate(self) -> None:
        """Validate the folder policy."""
        if self.mode not in VALID_FOLDER_MODES:
            allowed = ", ".join(sorted(VALID_FOLDER_MODES))
            raise ValueError(f"tool.rrt.folders.mode must be one of {allowed}, got {self.mode!r}")

        seen_template_names: set[str] = set()
        for template in self.templates:
            template.validate()
            if template.name in seen_template_names:
                raise ValueError(f"Duplicate folder template name {template.name!r}")
            seen_template_names.add(template.name)

        seen_rule_names: set[str] = set()
        for rule in self.rules:
            rule.validate()
            if rule.name in seen_rule_names:
                raise ValueError(f"Duplicate folder rule name {rule.name!r}")
            seen_rule_names.add(rule.name)


VALID_ARCH_ROLES = frozenset({"door", "unit", "foundation"})
VALID_ARCH_LAYERS_SYNC = frozenset({"importlinter", "none"})
#: Rank of each role in ``layers``: a lower rank must never sit below a higher one.
ARCH_ROLE_RANK: dict[str, int] = {"door": 0, "unit": 1, "foundation": 2}
_ARCH_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(frozen=True)
class ArchUnit:
    """One unit under ``[[tool.rrt.architecture.units]]``.

    A unit is either a package (``package``, default ``name``) or a single
    module (``module``, the file ``<module>.py``), never both.
    """

    name: str
    role: str = "unit"
    package: str | None = None
    module: str | None = None
    prefix: str | None = None
    required_files: tuple[str, ...] = ()

    @property
    def is_module(self) -> bool:
        """Return whether this unit is a single module rather than a package."""
        return self.module is not None

    @property
    def import_name(self) -> str:
        """Return the unit's importable name directly under the root package."""
        if self.module is not None:
            return self.module
        return self.package or self.name

    @property
    def entry_name(self) -> str:
        """Return the unit's file-system entry name directly under the root."""
        if self.module is not None:
            return f"{self.module}.py"
        return self.import_name

    @property
    def template_prefix(self) -> str:
        """Return the ``unit_prefix`` template variable (default: the import name)."""
        return self.prefix or self.import_name


@dataclass(frozen=True)
class ArchLayerEntry:
    """One name inside a parsed layer; ``optional`` marks ``(name)``."""

    name: str
    optional: bool = False


@dataclass(frozen=True)
class ArchLayer:
    """One parsed layer string in import-linter 2.x grammar.

    ``separator`` is ``"|"`` (independent siblings), ``":"`` (siblings that
    may import each other), or ``""`` for a single-name layer.
    """

    entries: tuple[ArchLayerEntry, ...]
    separator: str = ""

    @property
    def names(self) -> tuple[str, ...]:
        """Return the layer's names in declaration order."""
        return tuple(entry.name for entry in self.entries)

    @property
    def independent(self) -> bool:
        """Return whether siblings in this layer must not import each other."""
        return self.separator == "|"


def parse_arch_layer(spec: str) -> ArchLayer:
    """Parse one ``layers`` string (``"a"``, ``"a | b"``, ``"a : b"``, ``"(a)"``)."""
    text = spec.strip()
    if not text:
        raise ValueError("layer must be a non-empty string")
    has_pipe = "|" in text
    has_colon = ":" in text
    if has_pipe and has_colon:
        raise ValueError(f"layer {spec!r} mixes '|' and ':' separators")
    separator = "|" if has_pipe else ":" if has_colon else ""
    parts = text.split(separator) if separator else [text]
    entries: list[ArchLayerEntry] = []
    for raw_part in parts:
        part = raw_part.strip()
        optional = part.startswith("(") and part.endswith(")")
        name = part[1:-1].strip() if optional else part
        if not _ARCH_IDENTIFIER_RE.fullmatch(name):
            raise ValueError(f"layer {spec!r} has an invalid name {part!r}")
        entries.append(ArchLayerEntry(name=name, optional=optional))
    return ArchLayer(entries=tuple(entries), separator=separator)


@dataclass(frozen=True)
class ArchitectureConfig:
    """Declared architecture skeleton under ``[tool.rrt.architecture]``.

    ``layers`` names *units* (``units[].name``), high to low. Imports and the
    import-linter sync translate each name to the unit's import name.
    """

    root: str
    top_level_files: tuple[str, ...] = ()
    layers: tuple[str, ...] = ()
    layers_sync: str = "none"
    required_files: dict[str, tuple[str, ...]] = field(default_factory=dict)
    units: tuple[ArchUnit, ...] = ()

    def parsed_layers(self) -> tuple[ArchLayer, ...]:
        """Return ``layers`` parsed, high to low."""
        return tuple(parse_arch_layer(spec) for spec in self.layers)

    def unit_named(self, name: str) -> ArchUnit | None:
        """Return the unit called *name*, or ``None``."""
        for unit in self.units:
            if unit.name == name:
                return unit
        return None

    def required_files_for(self, unit: ArchUnit) -> tuple[str, ...]:
        """Return role-default plus unit-specific required files (packages only)."""
        if unit.is_module:
            return ()
        merged: list[str] = []
        for entry in (*self.required_files.get(unit.role, ()), *unit.required_files):
            if entry not in merged:
                merged.append(entry)
        return tuple(merged)

    def validate(self) -> None:
        """Validate the declaration; tree-dependent problems are findings, not errors."""
        prefix = "tool.rrt.architecture"
        root_path = Path(self.root)
        if not self.root.strip() or root_path.is_absolute() or ".." in root_path.parts:
            raise ValueError(f"{prefix}.root must be a relative path inside the repository")
        if self.layers_sync not in VALID_ARCH_LAYERS_SYNC:
            allowed = ", ".join(sorted(VALID_ARCH_LAYERS_SYNC))
            raise ValueError(f"{prefix}.layers_sync must be one of {allowed}")
        for role in self.required_files:
            if role not in VALID_ARCH_ROLES:
                allowed = ", ".join(sorted(VALID_ARCH_ROLES))
                raise ValueError(
                    f"{prefix}.required_files has unknown role {role!r}; allowed: {allowed}"
                )

        seen_names: set[str] = set()
        seen_entries: set[str] = set()
        for unit in self.units:
            label = f"{prefix}.units[{unit.name!r}]"
            if not _ARCH_IDENTIFIER_RE.fullmatch(unit.name):
                raise ValueError(f"{label}.name must be an identifier")
            if unit.name in seen_names:
                raise ValueError(f"{prefix}.units has duplicate name {unit.name!r}")
            seen_names.add(unit.name)
            if unit.package is not None and unit.module is not None:
                raise ValueError(f"{label} sets both package and module")
            if not _ARCH_IDENTIFIER_RE.fullmatch(unit.import_name):
                raise ValueError(f"{label} package/module must be an identifier")
            if unit.role not in VALID_ARCH_ROLES:
                allowed = ", ".join(sorted(VALID_ARCH_ROLES))
                raise ValueError(f"{label}.role must be one of {allowed}")
            if unit.is_module and unit.required_files:
                raise ValueError(f"{label}.required_files applies to package units only")
            if unit.import_name in seen_entries:
                kind = "module" if unit.is_module else "package"
                raise ValueError(f"{prefix}.units has duplicate {kind} {unit.import_name!r}")
            seen_entries.add(unit.import_name)

        try:
            layers = self.parsed_layers()
        except ValueError as exc:
            raise ValueError(f"{prefix}.layers: {exc}") from exc
        placed: dict[str, int] = {}
        for index, layer in enumerate(layers):
            for name in layer.names:
                if self.unit_named(name) is None:
                    raise ValueError(f"{prefix}.layers names {name!r}, which is no declared unit")
                if name in placed:
                    raise ValueError(f"{prefix}.layers places {name!r} more than once")
                placed[name] = index
        roles = {unit.name: unit.role for unit in self.units}
        for upper_name, upper_index in placed.items():
            for lower_name, lower_index in placed.items():
                upper_role, lower_role = roles[upper_name], roles[lower_name]
                if (
                    upper_index < lower_index
                    and ARCH_ROLE_RANK[upper_role] > ARCH_ROLE_RANK[lower_role]
                ):
                    raise ValueError(
                        f"{prefix}.layers places {upper_role} {upper_name!r} above "
                        f"{lower_role} {lower_name!r}"
                    )


@dataclass(frozen=True)
class ConsumedArtifact:
    """A single declared-consumed-artifact entry under [[tool.rrt.artifact_protection.consumed]].

    ``(job, ref)`` — never ``job`` alone — is matched by exact string equality
    against a scanned :class:`~repo_release_tools.tools.ci_artifact_refs.ArtifactFetch`
    elsewhere, plus ``artifacts`` membership when the fetch's ``path`` is known
    (job names may legitimately contain colons, e.g.
    ``build:report_html:bundle``) — neither field is ever split, normalized, or
    otherwise transformed.
    """

    job: str
    ref: str
    artifacts: tuple[str, ...] = ()
    consumed_by: tuple[str, ...] = ()
    reason: str = ""

    def validate(self) -> None:
        """Validate the consumed-artifact entry."""
        if not self.job or not self.job.strip():
            raise ValueError("artifact_protection consumed entry job must be a non-empty string")
        if not self.ref or not self.ref.strip():
            raise ValueError(
                f"artifact_protection consumed entry {self.job!r} ref must be a non-empty string",
            )
        if not self.artifacts:
            raise ValueError(
                f"artifact_protection consumed entry {self.job!r} must declare at least one artifact",
            )
        if not self.consumed_by:
            raise ValueError(
                f"artifact_protection consumed entry {self.job!r} "
                "must declare at least one consumed_by entry",
            )


@dataclass(frozen=True)
class ArtifactProtection:
    """Artifact protection policy under [tool.rrt.artifact_protection].

    ``protected_refs`` is RESERVED and NOT YET ENFORCED — no check currently
    reads it; it records intent only. ``consumed`` holds explicit declarations
    of artifacts consumed by something else so a storage cleanup does not
    silently delete an artifact another job depends on; that direction is the
    one actually checked, by :func:`repo_release_tools.commands.doctor._check_artifact_protection`.
    """

    protected_refs: tuple[str, ...] = ()
    consumed: tuple[ConsumedArtifact, ...] = ()

    def validate(self) -> None:
        """Validate the artifact protection policy."""
        for entry in self.consumed:
            entry.validate()


@dataclass(frozen=True)
class GitConfig:
    """Git workflow settings under ``[tool.rrt.git]``.

    ``generated`` lists git glob pathspecs (root-anchored; ``*`` stops at
    ``/``, ``**`` crosses directories) for files that tooling or hooks
    regenerate. ``rrt git check-dirty-tree --ignore-generated``,
    ``rrt git land --restore-generated`` and ``rrt git commits-since
    --exclude-generated`` all read it. It is unrelated to a version group's
    ``generated_files`` (lockfiles staged after a bump).
    """

    generated: tuple[str, ...] = ()


@dataclass(frozen=True)
class TreeConfig:
    """Tree-board settings under ``[tool.rrt.tree]``.

    ``gates`` lists git glob pathspecs, anchored at the repository root, for
    areas outside the architecture root whose new files are exempt from
    declaration (for example ``tests/**``). It is unrelated to the
    ``[[tool.rrt.gates]]`` check lines. ``board_strict`` makes the board fail on
    violations without passing ``--strict``.

    Attributes:
        gates: Gate glob patterns, de-duplicated in order.
        board_strict: Whether the board treats violations as failures.
    """

    gates: tuple[str, ...] = ()
    board_strict: bool = False


@dataclass(frozen=True)
class GateSpec:
    """One ``[[tool.rrt.gates]]`` entry run by ``rrt gate run``.

    A string ``run`` executes through ``bash -o pipefail -c``; a list ``run``
    executes as argv with no shell. ``expect`` is the exit code the line is
    designed to produce, so a deliberately-red check can pass.
    """

    name: str
    run: str | tuple[str, ...]
    expect: int = 0
    timeout: float | None = None
    description: str = ""

    def validate(self) -> None:
        """Validate one gate entry."""
        if not self.name.strip():
            raise ValueError("gate name must be a non-empty string")
        if not self.run:
            raise ValueError(f"gate {self.name!r} run must not be empty")
        if not 0 <= self.expect <= 255:
            raise ValueError(f"gate {self.name!r} expect must be between 0 and 255")
        if self.timeout is not None and self.timeout <= 0:
            raise ValueError(f"gate {self.name!r} timeout must be positive")


VALID_PIN_TARGET_MISSING = frozenset({"warn", "error"})


@dataclass(frozen=True)
class RrtConfig:
    """Loaded rrt configuration."""

    root: Path
    config_file: Path
    version_groups: list[VersionGroup]
    default_group_name: str | None = None
    autodetected: bool = False
    # Why autodetection left a file out; shown in the autodetection notice.
    autodetect_notes: tuple[str, ...] = ()
    extra_branch_types: tuple[str, ...] = ()
    global_pin_targets: list[PinTarget] = field(default_factory=list)
    publish_targets: dict[str, PublishTarget] = field(default_factory=dict)
    primary_remote: str = "origin"
    eol: EolConfig | None = None
    docs: DocsConfig | None = None
    folders: FolderPolicyConfig | None = None
    architecture: ArchitectureConfig | None = None
    artifact_protection: ArtifactProtection | None = None
    git: GitConfig = field(default_factory=GitConfig)
    mcp: McpConfig = field(default_factory=McpConfig)
    tree: TreeConfig = field(default_factory=TreeConfig)
    gates: tuple[GateSpec, ...] = ()
    artifact_targets: list[ArtifactTarget] = field(default_factory=list)
    field_targets: list[FieldTarget] = field(default_factory=list)
    pin_target_missing: str = "error"
    pin_policy: str = DEFAULT_PIN_POLICY
    extra_commit_types: tuple[str, ...] = ()
    extra_section_map: dict[str, str] = field(default_factory=dict)
    types: TypeRegistry = field(default_factory=TypeRegistry)

    def resolve_pin_policy(self, pin: PinTarget) -> str:
        """Return *pin*'s own policy, or the global ``pin_policy`` when it has none."""
        return pin.policy or self.pin_policy

    def resolve_pin(self, pin: PinTarget) -> PinTarget:
        """Return *pin* with its effective policy (:meth:`resolve_pin_policy`) filled in."""
        return replace(pin, policy=self.resolve_pin_policy(pin))

    def resolve_group(self, name: str | None = None) -> VersionGroup:
        """Resolve a version group by name or default selection rules."""
        if name is not None:
            for group in self.version_groups:
                if group.name == name:
                    return group
            available = ", ".join(group.name for group in self.version_groups)
            raise ValueError(f"Unknown version group {name!r}. Available groups: {available}")

        if self.default_group_name is not None:
            return self.resolve_group(self.default_group_name)

        if len(self.version_groups) == 1:
            return self.version_groups[0]

        available = ", ".join(group.name for group in self.version_groups)
        raise ValueError(
            "Multiple version groups configured. Select one explicitly with --group "
            f"(available: {available}).",
        )

    @property
    def release_branch(self) -> str:
        """Backward-compatible access to the default group's release branch."""
        return self.resolve_group().release_branch

    @property
    def changelog_file(self) -> Path:
        """Backward-compatible access to the default group's changelog file."""
        return self.resolve_group().changelog_file

    @property
    def tag_prefix(self) -> str:
        """Backward-compatible access to the default group's tag prefix."""
        return self.resolve_group().tag_prefix

    @property
    def changelog_paths(self) -> list[str]:
        """Backward-compatible access to the default group's changelog pathspecs."""
        return self.resolve_group().changelog_paths

    @property
    def lock_command(self) -> list[str]:
        """Backward-compatible access to the default group's lock command."""
        return self.resolve_group().lock_command

    @property
    def generated_files(self) -> list[Path]:
        """Backward-compatible access to the default group's generated files."""
        return self.resolve_group().generated_files

    @property
    def generated_assets(self) -> list[GeneratedAsset]:
        """Backward-compatible access to the default group's generated assets."""
        return self.resolve_group().generated_assets

    @property
    def version_targets(self) -> list[VersionTarget]:
        """Backward-compatible access to the default group's version targets."""
        return self.resolve_group().version_targets

    @property
    def changelog_workflow(self) -> str:
        """Backward-compatible access to the default group's changelog workflow."""
        return self.resolve_group().changelog_workflow

    @property
    def prerelease_base(self) -> str:
        """Backward-compatible access to the default group's pre-release base."""
        return self.resolve_group().prerelease_base

    @property
    def version_scheme(self) -> str | None:
        """Backward-compatible access to the default group's version scheme (None = inferred)."""
        return self.resolve_group().version_scheme


class MissingRrtConfigError(ValueError):
    """Raised when a supported config file exists but does not contain rrt config."""


def is_missing_tool_rrt_error(exc: Exception) -> bool:
    """Return whether *exc* means supported config files exist without rrt config."""
    if isinstance(exc, MissingRrtConfigError):
        return True

    message = str(exc)
    return message.startswith("Missing rrt configuration in supported config files:")

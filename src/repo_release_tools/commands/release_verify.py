"""`rrt release verify`: check that a released version is on its registry.

## Overview

An upload job can turn green although the upload failed. `rrt release verify`
asks the registry itself. It never publishes, tags or deletes anything.

The version defaults to the current version of the version group. The registry
and the package name are resolved in this order:

1. the `--registry` and `--package` flags
2. `[tool.rrt.release]`, or the `release` table of the version group
3. the primary version target: `pyproject.toml` gives PyPI, `package.json` gives
   npm and `Cargo.toml` gives crates.io

`[tool.rrt.upstream]` is never read, because it names a foreign package.

| Result | Exit code | Meaning |
|---|---|---|
| `found` | 0 | The registry lists the version |
| `not-found` | 1 | The registry answered and does not list it |
| `mismatch` | 1 | With `--dist`: a file on the index has other content |
| `error` | 1 | The configuration or a flag is wrong; nothing was asked |
| `unreachable` | 3 | The registry gave no usable answer |

## Examples

```bash
# Is the current version published?
rrt release verify

# Last job of a release workflow: wait up to five minutes
rrt release verify --version 1.4.0 --wait 300

# Is every built file on PyPI, with the same SHA-256?
rrt release verify --dist dist --wait 300

# Look at TestPyPI and print one JSON object
rrt release verify --index-url testpypi --json
```

```toml
[tool.rrt.release]
registry = "pypi"
package = "my-package"
```

## Caveats

- The comparison follows the registry's spelling, so `1.4.0-rc.1` matches
  `1.4.0rc1` on PyPI. Build metadata must match too.
- A PyPI release without any file counts as not published.
- `--version v1.4.0` is refused, because it is a tag and not a version.
- `--wait` retries a missing version and an unreachable registry alike. The last
  state decides the exit code. Progress goes to stderr.
- A package kept off the public registry is never inferred. That means npm
  `private`, Cargo `publish = false` and a `Private ::` classifier.
- `--dist` compares wheels and `*.tar.gz` files directly in the directory. It works
  for PyPI and TestPyPI only.
- A file that is missing on the index gives `not-found`, so `--wait` retries it. A
  file that is only on the index is listed and does not fail.
- A yanked release still counts as found, because an exact pin installs it.

## Related docs

- [rrt release](/repo-release-tools/commands/version-release/)
- [Internal contracts](/repo-release-tools/reference/internal-contracts/)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Literal

from repo_release_tools.commands._common import describe_config_load_error
from repo_release_tools.config import (
    RrtConfig,
    VersionGroup,
    find_repo_root,
    load_or_autodetect_config,
)
from repo_release_tools.sync.matching import find_version
from repo_release_tools.sync.providers import PROVIDERS, PYPI_INDEXES, lookup_versions
from repo_release_tools.ui import VerbosePrinter
from repo_release_tools.version.targets import read_version_string

VERIFY_EPILOG = (
    "  $ rrt release verify\n"
    "  $ rrt release verify --version 1.4.0 --wait 300\n"
    "  $ rrt release verify --dist dist\n"
    "  $ rrt release verify --index-url testpypi --json"
)

REGISTRY_LABELS = {
    "pypi": "PyPI",
    "testpypi": "TestPyPI",
    "npm": "npm",
    "nuget": "NuGet",
    "crates": "crates.io",
    "packagist": "Packagist",
}

FIRST_RETRY_SECONDS = 5
MAX_RETRY_SECONDS = 30

EXIT_CODES = {"found": 0, "not-found": 1, "mismatch": 1, "error": 1, "unreachable": 3}

VerifyStatus = Literal["found", "not-found", "mismatch", "unreachable", "error"]
FileStatus = Literal["same", "differs", "missing", "only-on-index"]

_DIST_SUFFIXES = (".whl", ".tar.gz")


@dataclass(frozen=True)
class FileComparison:
    """One file of a release.

    Attributes:
        name: File name.
        status: ``same``, ``differs``, ``missing`` on the index, or ``only-on-index``.
        local: SHA-256 of the local file.
        published: SHA-256 that the index states.
    """

    name: str
    status: FileStatus
    local: str | None = None
    published: str | None = None


@dataclass(frozen=True)
class RegistryTarget:
    """The package a version group publishes: *package* on *registry*."""

    registry: str
    package: str


@dataclass(frozen=True)
class ReleaseVerifyResult:
    """Outcome of one verification; the ``--json`` object and the MCP result.

    Attributes:
        status: ``found``, ``not-found``, ``mismatch``, ``unreachable`` or ``error``.
        message: One sentence for people.
        group: Version group, once resolved.
        version: Version that was looked up.
        registry: Registry key, such as ``pypi``.
        package: Package name on that registry.
        index_url: ``pypi`` or ``testpypi`` for PyPI, else ``None``.
        published_as: The registry's spelling of the version when it was found.
        listed_without_files: Whether PyPI lists the version but holds no file of it.
        files: Local files compared with the index, when a directory was given.
    """

    status: VerifyStatus
    message: str
    group: str | None = None
    version: str | None = None
    registry: str | None = None
    package: str | None = None
    index_url: str | None = None
    published_as: str | None = None
    listed_without_files: bool = False
    files: tuple[FileComparison, ...] = ()


def load_release_config() -> RrtConfig:
    """Load the config of the repository around the working directory.

    Raises:
        ValueError: With the guidance text of the shared config-error helper.
    """
    root = find_repo_root(Path.cwd())
    try:
        return load_or_autodetect_config(root)
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        raise ValueError(describe_config_load_error(exc, root).text) from exc


def read_release_version(group: VersionGroup) -> str:
    """Return the current version text of *group*.

    Raises:
        ValueError: When its primary target is missing or holds no version.
    """
    try:
        return read_version_string(group.primary_target())
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"cannot read the current version of {group.name!r}: {exc}") from exc


def check_bare_version(version: str, group: VersionGroup) -> str:
    """Return *version* stripped, refusing a tag name.

    Raises:
        ValueError: For an empty value, or for the group's tag prefix (or ``v``)
            followed by a digit.
    """
    text = version.strip()
    if not text:
        raise ValueError("version must not be empty")
    for prefix in (group.tag_prefix.replace("{group}", group.name), "v"):
        bare = text.removeprefix(prefix)
        if bare != text and bare[:1].isdigit():
            raise ValueError(f"{text!r} looks like a tag; pass the bare version {bare!r}")
    return text


def _is_private(table: dict[str, object]) -> bool:
    """Return whether a manifest table keeps its package off the public registry.

    npm uses ``private``, Cargo a ``publish`` that is ``false`` or a list without
    ``crates-io``, and Python a ``Private ::`` classifier, which PyPI rejects.
    """
    publish = table.get("publish", True)
    classifiers = table.get("classifiers")
    return (
        table.get("private") is True
        or publish is False
        or (isinstance(publish, list) and "crates-io" not in publish)
        or (
            isinstance(classifiers, list)
            and any(str(item).startswith("Private ::") for item in classifiers)
        )
    )


def _manifest_name(path: Path, section: str) -> str | None:
    """Return ``name`` of a dotted *section* in a TOML or JSON manifest, if usable.

    An unreadable manifest, an empty name and a package that its manifest keeps off
    the public registry (:func:`_is_private`) give ``None``.
    """
    try:
        text = path.read_text(encoding="utf-8")
        table: object = json.loads(text) if path.suffix == ".json" else tomllib.loads(text)
    except (OSError, ValueError):
        return None
    for part in filter(None, section.split(".")):
        table = table.get(part) if isinstance(table, dict) else None
    if not isinstance(table, dict) or _is_private(table):
        return None
    name = table.get("name")
    return name if isinstance(name, str) and name.strip() else None


def _infer_registry_target(group: VersionGroup) -> RegistryTarget | None:
    """Return what the primary version target of *group* says about publishing."""
    target = group.primary_target()
    if target.kind == "pep621":
        registry, section = "pypi", "project"
    elif target.kind == "package_json":
        registry, section = "npm", ""
    elif target.section == "tool.poetry":
        registry, section = "pypi", "tool.poetry"
    elif target.kind == "cargo_toml" or (
        target.section == "package" and target.path.name == "Cargo.toml"
    ):
        registry, section = "crates", "package"
    else:
        return None
    name = _manifest_name(target.path, section)
    return RegistryTarget(registry, name) if name is not None else None


def resolve_registry_target(
    group: VersionGroup, *, registry: str | None = None, package: str | None = None
) -> RegistryTarget:
    """Return the registry and package of *group*: flags, then config, then inference.

    An inferred name is only used on the registry it was inferred for, because the
    same name elsewhere can belong to somebody else.

    Raises:
        ValueError: Naming the config key to set when nothing resolves, or for an
            unknown *registry* or an empty *package*.
    """
    inferred = _infer_registry_target(group)
    chosen = registry or group.release.registry or (inferred.registry if inferred else None)
    if chosen is None:
        raise ValueError(
            f"no registry known for version group {group.name!r}; set "
            "[tool.rrt.release].registry and [tool.rrt.release].package"
        )
    if chosen not in PROVIDERS:
        allowed = ", ".join(sorted(PROVIDERS))
        raise ValueError(f"unknown registry {chosen!r}; use one of {allowed}")
    name = package if package is not None else group.release.package
    if name is None and inferred is not None and inferred.registry == chosen:
        name = inferred.package
    if name is None:
        raise ValueError(
            f"no {REGISTRY_LABELS[chosen]} package known for version group {group.name!r}; set "
            "[tool.rrt.release].package"
        )
    if not name.strip():
        raise ValueError("package must not be empty")
    return RegistryTarget(chosen, name.strip())


def _check_index(target: RegistryTarget, index_url: str | None) -> str | None:
    """Return the PyPI index to ask, or ``None`` for another registry."""
    if index_url is not None and index_url not in PYPI_INDEXES:
        raise ValueError(f"unknown index {index_url!r}; use one of {', '.join(PYPI_INDEXES)}")
    if target.registry == "pypi":
        return index_url or "pypi"
    if index_url is not None:
        raise ValueError(f"index_url only applies to pypi, not to {target.registry}")
    return None


def hash_dist(folder: Path) -> dict[str, str]:
    """Return the SHA-256 of every wheel and sdist directly in *folder*, by file name.

    Raises:
        ValueError: When *folder* holds none or cannot be read.
    """
    try:
        hashes: dict[str, str] = {}
        for path in sorted(folder.iterdir()):
            if path.name.endswith(_DIST_SUFFIXES) and path.is_file():
                with path.open("rb") as stream:
                    hashes[path.name] = hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError as exc:
        raise ValueError(f"cannot read the built files: {exc}") from exc
    if not hashes:
        raise ValueError(f"{folder} holds no wheel or sdist")
    return hashes


def _compare_files(
    local: Mapping[str, str], published: Mapping[str, str]
) -> tuple[FileComparison, ...]:
    """Return one entry per file name, sorted."""

    def compare(name: str) -> FileComparison:
        here, there = local.get(name), published.get(name)
        status: FileStatus = "same" if here == there else "differs"
        if here is None:
            status = "only-on-index"
        elif there is None:
            status = "missing"
        return FileComparison(name, status, here, there)

    return tuple(compare(name) for name in sorted({*local, *published}))


def _judge_files(
    found: ReleaseVerifyResult, label: str, files: tuple[FileComparison, ...]
) -> ReleaseVerifyResult:
    """Return *found* with *files*, no longer as found when one differs or is missing."""

    def named(status: FileStatus) -> str:
        return ", ".join(file.name for file in files if file.status == status)

    if names := named("differs"):
        message = f"{found.package} {found.version} on {label} has other content: {names}"
        return replace(found, status="mismatch", message=message, files=files)
    if names := named("missing"):
        message = f"{found.package} {found.version} on {label} lacks: {names}"
        return replace(found, status="not-found", message=message, files=files)
    count = sum(file.status == "same" for file in files)
    message = f"{found.message}, and {count} local file{'s' if count != 1 else ''} match"
    if names := named("only-on-index"):
        message += f"; only on the index: {names}"
    return replace(found, message=message, files=files)


def _look_up_once(
    asked: ReleaseVerifyResult, target: RegistryTarget, local: Mapping[str, str] | None
) -> ReleaseVerifyResult:
    """Ask the registry once and return *asked* with its status and message filled in."""
    version = asked.version or ""
    label = REGISTRY_LABELS[asked.index_url or target.registry]
    subject = f"{target.package} {version}"
    found = lookup_versions(target.package, target.registry, index=asked.index_url or "pypi")
    if found.status == "unreachable":
        message = f"{label} gave no answer about {subject}: {found.detail}"
        return replace(asked, status="unreachable", message=message)
    if found.status == "package-missing":
        message = f"{subject} is not on {label}: it has no package {target.package}"
        return replace(asked, status="not-found", message=message)
    match = find_version(version, found.versions, target.registry)
    if match is None and find_version(version, found.without_files, target.registry):
        message = f"{subject} is listed on {label} without any file"
        return replace(asked, status="not-found", message=message, listed_without_files=True)
    if match is None:
        return replace(asked, status="not-found", message=f"{subject} is not on {label}")
    spelled = "" if match == version else f" as {match}"
    message = f"{subject} is on {label}{spelled}"
    result = replace(asked, status="found", message=message, published_as=match)
    if local is None:
        return result
    return _judge_files(result, label, _compare_files(local, found.hashes.get(match, {})))


def verify_release(
    config: RrtConfig,
    *,
    version: str | None = None,
    group: str | None = None,
    registry: str | None = None,
    package: str | None = None,
    index_url: str | None = None,
    dist: Path | None = None,
    wait: int = 0,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
    on_retry: Callable[[str], None] = lambda message: None,
) -> ReleaseVerifyResult:
    """Look a version up on its registry; shared by the CLI and ``rrt_release_verify``.

    With *wait*, a missing version or file and an unreachable registry are asked again. The
    pause doubles from 5 to at most 30 seconds, and the last try is at the deadline.

    Args:
        config: Loaded rrt configuration.
        version: Version to look for; the group's current version when ``None``.
        group: Version group name; the default group when ``None``.
        registry: Registry key that overrides the configured one.
        package: Package name that overrides the configured one.
        index_url: ``pypi`` or ``testpypi``; only for PyPI.
        dist: Directory whose wheels and sdists must be on the index unchanged; only for PyPI.
        wait: Seconds to keep asking; ``0`` asks once.
        clock: Monotonic clock in seconds.
        sleep: Function that pauses for the given seconds.
        on_retry: Called with a progress message before each pause.

    Returns:
        The last state. Wrong input gives ``error`` without asking the registry.
    """
    clock = clock or time.monotonic
    sleep = sleep or time.sleep
    try:
        resolved = config.resolve_group(group)
        wanted = (
            check_bare_version(version, resolved)
            if version is not None
            else read_release_version(resolved)
        )
        target = resolve_registry_target(resolved, registry=registry, package=package)
        index = _check_index(target, index_url)
        if dist is not None and index is None:
            raise ValueError(f"files can only be compared on pypi, not on {target.registry}")
        local = hash_dist(dist) if dist is not None else None
    except ValueError as exc:
        return ReleaseVerifyResult(status="error", message=str(exc), group=group, version=version)

    asked = ReleaseVerifyResult(
        status="error",
        message="",
        group=resolved.name,
        version=wanted,
        registry=target.registry,
        package=target.package,
        index_url=index,
    )
    deadline = clock() + wait
    pause = FIRST_RETRY_SECONDS
    while True:
        result = _look_up_once(asked, target, local)
        remaining = deadline - clock()
        if result.status in ("found", "mismatch") or remaining <= 0:
            return result
        nap = min(pause, remaining)
        on_retry(f"{result.message}; retrying in {nap:.0f}s")
        sleep(nap)
        pause = min(pause * 2, MAX_RETRY_SECONDS)


@dataclass(frozen=True)
class ReleaseVerifyOptions:
    """Typed view of ``argparse.Namespace`` for ``rrt release verify``."""

    version: str | None
    group: str | None
    registry: str | None
    package: str | None
    index_url: str | None
    dist: str | None
    wait: int
    json: bool
    verbose: int

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> ReleaseVerifyOptions:
        """Build the options from a parsed namespace; every flag has a default."""
        return cls(
            version=args.version,
            group=args.group,
            registry=args.registry,
            package=args.package,
            index_url=args.index_url,
            dist=args.dist,
            wait=args.wait,
            json=args.json,
            verbose=args.verbose,
        )


def cmd_release_verify(args: argparse.Namespace) -> int:
    """Check that the version is on its registry; see the module docstring for exit codes."""
    opts = ReleaseVerifyOptions.from_args(args)
    p = VerbosePrinter(verbose=opts.verbose)
    try:
        config = load_release_config()
    except ValueError as exc:
        result = ReleaseVerifyResult(status="error", message=str(exc))
    else:
        result = verify_release(
            config,
            version=opts.version,
            group=opts.group,
            registry=opts.registry,
            package=opts.package,
            index_url=opts.index_url,
            dist=Path(opts.dist) if opts.dist is not None else None,
            wait=opts.wait,
            on_retry=lambda message: p.action(message, stream=sys.stderr),
        )
    if opts.json:
        sys.stdout.write(json.dumps(asdict(result), indent=2) + "\n")
    elif result.status == "found":
        p.ok(result.message)
    else:
        p.line(result.message, ok=False, stream=sys.stderr)
    return EXIT_CODES[result.status]


def _seconds(text: str) -> int:
    """Parse a non-negative whole number of seconds for argparse."""
    value = int(text)
    if value < 0:
        raise argparse.ArgumentTypeError("must not be negative")
    return value


def register_subcommand(
    release_subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    """Register `verify` under the existing release subparser group."""
    parser = release_subparsers.add_parser(
        "verify",
        help="Check that a released version is on its registry.",
        description=(
            "Ask the package registry whether a version is published. Read-only. "
            "Exits 0 when the version is there, 1 when it is not or the input is wrong, "
            "and 3 when the registry gives no usable answer. With --dist it also compares "
            "the SHA-256 of the built files with PyPI."
        ),
        epilog=VERIFY_EPILOG,
    )
    parser.add_argument(
        "--version",
        default=None,
        metavar="VERSION",
        help="Version to look for, without tag prefix (default: the group's current version).",
    )
    parser.add_argument(
        "--group",
        default=None,
        metavar="NAME",
        help="Version group name (default: the default group).",
    )
    parser.add_argument(
        "--registry",
        default=None,
        choices=sorted(PROVIDERS),
        help="Registry to ask (default: [tool.rrt.release] or the primary version target).",
    )
    parser.add_argument(
        "--package",
        default=None,
        metavar="PACKAGE",
        help="Package name (default: [tool.rrt.release] or the primary version target).",
    )
    parser.add_argument(
        "--index-url",
        default=None,
        choices=sorted(PYPI_INDEXES),
        help="PyPI index to ask (default: pypi).",
    )
    parser.add_argument(
        "--dist",
        default=None,
        metavar="DIR",
        help="Also compare the wheels and sdists in DIR with the index by SHA-256 (PyPI only).",
    )
    parser.add_argument(
        "--wait",
        type=_seconds,
        default=0,
        metavar="SECONDS",
        help="Keep asking for up to SECONDS until the version appears (default: ask once).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print the result as one JSON object.",
    )
    parser.set_defaults(handler=cmd_release_verify)

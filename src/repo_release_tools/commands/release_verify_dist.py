"""`rrt release verify-dist`: compare built files with the release they belong to.

## Overview

A build can pack another version than the tag says. `rrt release verify-dist` reads
the version inside each built file and compares it with the release plan. It is
offline and read-only, and it never unpacks an archive to disk.

| File | Version is read from | Expected spelling |
|---|---|---|
| `*.whl` | `METADATA` | PEP 440 |
| `*.tar.gz` | `PKG-INFO` | PEP 440 |
| `*.mcpb` | `manifest.json` | SemVer |
| `--image-config` | label `org.opencontainers.image.version` | SemVer |

The command exits 1 when a version differs, when a file cannot be read, or when
there is nothing to check. Any other file, such as an npm tarball, is listed as not
checked. The file name is never trusted.

## Examples

```bash
# Compare dist/ with the current version
rrt release verify-dist

# Release workflow: compare with the tag
rrt release verify-dist dist --tag "$GITHUB_REF_NAME"

# Fail when the wheel or the sdist was not built at all
rrt release verify-dist --require wheel --require sdist

# Check the label of a built image
docker inspect my-image:ci > image.json
rrt release verify-dist --tag "$GITHUB_REF_NAME" --image-config image.json
```

## Caveats

- Only the files directly in the directory are read, not those in subdirectories.
- Two spellings of one version are equal, so `1.2.0rc1` passes for `1.2.0-rc.1`.
- A missing file is no error unless `--require` names its kind.
- Every `*.tar.gz` counts as a Python sdist. One without `PKG-INFO` is an error.
- With `--image-config` and no directory argument, a missing `dist` is fine.
- The package name is not compared, only the version.

## Related docs

- [rrt release](/repo-release-tools/commands/version-release/)
- [Internal contracts](/repo-release-tools/reference/internal-contracts/)
"""

from __future__ import annotations

import argparse
import gzip
import json
import sys
import tarfile
import zipfile
import zlib
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from email.parser import HeaderParser
from pathlib import Path
from typing import IO, Any, Literal, Protocol, cast

from repo_release_tools.commands.release_plan import build_release_plan
from repo_release_tools.commands.release_verify import load_release_config
from repo_release_tools.config import RrtConfig
from repo_release_tools.sync.matching import same_in_any_spelling
from repo_release_tools.ui import VerbosePrinter
from repo_release_tools.version.render import render_oci_tag, render_pep440, render_semver

VERIFY_DIST_EPILOG = (
    "  $ rrt release verify-dist\n"
    '  $ rrt release verify-dist dist --tag "$GITHUB_REF_NAME"\n'
    "  $ rrt release verify-dist --require wheel --require sdist\n"
    "  $ rrt release verify-dist --image-config image.json --json"
)

DEFAULT_DIST = "dist"
IMAGE_VERSION_LABEL = "org.opencontainers.image.version"

REQUIRABLE_KINDS = ("wheel", "sdist", "mcpb")
"""Kinds of files that ``--require`` accepts."""

MAX_METADATA_BYTES = 8 * 1024 * 1024
MAX_SDIST_BYTES = 1024 * 1024 * 1024
_ZIP_METHODS = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)

ArtifactKind = Literal["wheel", "sdist", "mcpb", "image", "other"]
ArtifactStatus = Literal["ok", "mismatch", "unreadable", "not-checked"]


class ArtifactError(Exception):
    """A built file holds no version that can be read."""


@dataclass(frozen=True)
class DistArtifact:
    """One built file.

    Attributes:
        path: The file as it was found below the given directory.
        kind: ``wheel``, ``sdist``, ``mcpb``, ``image`` or ``other``.
        status: ``ok``, ``mismatch``, ``unreadable`` or ``not-checked``.
        message: One sentence for people.
        found: Version inside the file, when it could be read.
        expected: Version the release plan asks for, in the spelling of the file.
    """

    path: str
    kind: ArtifactKind
    status: ArtifactStatus
    message: str
    found: str | None = None
    expected: str | None = None


@dataclass(frozen=True)
class VerifyDistResult:
    """Outcome of one comparison; the ``--json`` object and the MCP result.

    Attributes:
        ok: Whether at least one file was checked and every checked one agrees.
        directory: Directory that was read, or ``None`` when only an image was checked.
        group: Version group, once resolved.
        version: Version the files should hold.
        tag: Release tag.
        artifacts: Every file, in name order, followed by the images.
        error: Why nothing was compared.
    """

    ok: bool
    directory: str | None = None
    group: str | None = None
    version: str | None = None
    tag: str | None = None
    artifacts: tuple[DistArtifact, ...] = ()
    error: str | None = None


class _Readable(Protocol):
    """The one method of a binary stream that the readers need."""

    def read(self, size: int, /) -> bytes:
        """Return up to *size* bytes."""


class _BoundedReader:
    """A binary stream that refuses to deliver more than *limit* bytes in total."""

    def __init__(self, stream: _Readable, limit: int) -> None:
        """Wrap *stream*."""
        self._stream = stream
        self._left = limit

    def read(self, size: int) -> bytes:
        """Return up to *size* bytes.

        Raises:
            ArtifactError: Once the total exceeds the limit.
        """
        data = self._stream.read(size)
        self._left -= len(data)
        if self._left < 0:
            raise ArtifactError("the unpacked archive is too large")
        return data


def _read_bounded(stream: _Readable, name: str) -> str:
    """Return *stream* as UTF-8 text, refusing more than :data:`MAX_METADATA_BYTES`."""
    data = stream.read(MAX_METADATA_BYTES + 1)
    if len(data) > MAX_METADATA_BYTES:
        raise ArtifactError(f"{name} is too large")
    return data.decode("utf-8")


def _read_zip_member(path: Path, wanted: Callable[[str], bool], label: str) -> str:
    """Return the text of the one member of the ZIP file *path* that *wanted* accepts.

    Only the usual compression methods are read, because the others cannot be
    unpacked in bounded steps.
    """
    with zipfile.ZipFile(path) as archive:
        members = [info for info in archive.infolist() if wanted(info.filename)]
        if len(members) != 1:
            raise ArtifactError(f"found {len(members)} {label} files instead of one")
        if members[0].compress_type not in _ZIP_METHODS:
            raise ArtifactError(f"{label} uses an unsupported compression method")
        with archive.open(members[0]) as stream:
            return _read_bounded(stream, label)


def _metadata_version(text: str, label: str) -> str:
    """Return the ``Version`` header of Python package metadata."""
    versions = HeaderParser().parsestr(text).get_all("Version", [])
    if len(versions) != 1 or not str(versions[0]).strip():
        raise ArtifactError(f"{label} does not name one version")
    return str(versions[0]).strip()


def _wheel_version(path: Path) -> str:
    """Return the version in the ``METADATA`` of a wheel."""

    def is_metadata(name: str) -> bool:
        folder, _, file = name.partition("/")
        return folder.endswith(".dist-info") and file == "METADATA"

    return _metadata_version(_read_zip_member(path, is_metadata, "METADATA"), "METADATA")


def _sdist_version(path: Path) -> str:
    """Return the version in the top-level ``PKG-INFO`` of an sdist.

    The archive is read as a stream of limited length. ``PKG-INFO`` in a deeper
    folder, such as ``*.egg-info``, does not count.
    """
    with gzip.open(path) as unpacked:
        bounded = _BoundedReader(unpacked, MAX_SDIST_BYTES)
        # The stream mode of tarfile only calls read().
        with tarfile.open(fileobj=cast("IO[bytes]", bounded), mode="r|") as archive:
            for member in archive:
                # tarfile would keep every header in memory. The stubs lack `members`.
                cast("Any", archive).members.clear()
                parts = member.name.removeprefix("./").split("/")
                if len(parts) != 2 or parts[1] != "PKG-INFO" or not member.isreg():
                    continue
                stream = archive.extractfile(member)
                assert stream is not None
                return _metadata_version(_read_bounded(stream, "PKG-INFO"), "PKG-INFO")
    raise ArtifactError("found no PKG-INFO in the top folder")


def _mcpb_version(path: Path) -> str:
    """Return the version in the ``manifest.json`` of an ``.mcpb`` bundle."""
    text = _read_zip_member(path, "manifest.json".__eq__, "manifest.json")
    document: object = json.loads(text)
    version = document.get("version") if isinstance(document, dict) else None
    if not isinstance(version, str) or not version:
        raise ArtifactError("manifest.json has no version")
    return version


def _image_label(document: object) -> str:
    """Return the version label of one image config.

    ``docker inspect`` writes ``Config``, an exported image config ``config``.
    """
    config: object = None
    if isinstance(document, dict):
        config = document.get("Config") or document.get("config")
    labels = config.get("Labels") if isinstance(config, dict) else None
    version = labels.get(IMAGE_VERSION_LABEL) if isinstance(labels, dict) else None
    if not isinstance(version, str) or not version:
        raise ArtifactError(f"the image has no label {IMAGE_VERSION_LABEL}")
    return version


_READERS: dict[str, tuple[ArtifactKind, Callable[[Path], str]]] = {
    ".whl": ("wheel", _wheel_version),
    ".tar.gz": ("sdist", _sdist_version),
    ".mcpb": ("mcpb", _mcpb_version),
}

_RENDERERS: dict[ArtifactKind, Callable[[str], str]] = {
    "wheel": render_pep440,
    "sdist": render_pep440,
    "mcpb": render_semver,
    "image": render_semver,
}

_READ_ERRORS = (
    ArtifactError,
    EOFError,
    NotImplementedError,
    OSError,
    RecursionError,
    RuntimeError,
    ValueError,
    tarfile.TarError,
    zipfile.BadZipFile,
    zlib.error,
)


def _check(name: str, kind: ArtifactKind, read: Callable[[], str], version: str) -> DistArtifact:
    """Read one version and compare it with the planned *version*."""
    render = _RENDERERS[kind]
    try:
        expected = render(version)
        found = read()
    except _READ_ERRORS as exc:
        reason = str(exc) or type(exc).__name__
        return DistArtifact(name, kind, "unreadable", f"cannot read a version: {reason}")
    agrees = same_in_any_spelling(found, expected) or (
        kind == "image" and found == render_oci_tag(version)
    )
    if not agrees:
        message = f"holds {found}, the release is {expected}"
        return DistArtifact(name, kind, "mismatch", message, found, expected)
    return DistArtifact(name, kind, "ok", f"holds {found}", found, expected)


def _check_directory(
    folder: Path, shown: str, version: str, limit: Path | None
) -> list[DistArtifact]:
    """Check every file directly in *folder*, in name order.

    Args:
        folder: Directory to read.
        shown: The directory as the caller named it.
        version: Planned version.
        limit: Directory that a link must not leave, or ``None``.
    """
    artifacts: list[DistArtifact] = []
    for path in sorted(folder.iterdir()):
        if path.is_dir():
            continue
        name = (Path(shown) / path.name).as_posix()
        reader = next((_READERS[end] for end in _READERS if path.name.endswith(end)), None)
        if reader is None:
            artifacts.append(DistArtifact(name, "other", "not-checked", "not checked"))
            continue
        kind, read = reader

        def read_inside(path: Path = path, read: Callable[[Path], str] = read) -> str:
            if not _resolve_inside(path, limit).is_file():
                raise ArtifactError("it is no regular file")
            return read(path)

        artifacts.append(_check(name, kind, read_inside, version))
    return artifacts


def _check_images(path: Path, shown: str, version: str) -> list[DistArtifact]:
    """Check each image in the JSON file *path*, one object or the list of ``docker inspect``."""
    name = Path(shown).as_posix()
    try:
        with path.open("rb") as stream:
            document: object = json.loads(_read_bounded(stream, "the image config"))
        images = document if isinstance(document, list) else [document]
        if not images:
            raise ArtifactError("the image config lists no image")
    except _READ_ERRORS as exc:
        return [DistArtifact(name, "image", "unreadable", f"cannot read a version: {exc}")]
    return [
        _check(name, "image", lambda image=image: _image_label(image), version) for image in images
    ]


def _resolve_inside(path: Path, limit: Path | None) -> Path:
    """Return *path* with its links resolved.

    Raises:
        ArtifactError: When it leaves *limit*.
    """
    resolved = path.resolve()
    if limit is not None and not resolved.is_relative_to(limit.resolve()):
        raise ArtifactError(f"{path.name} is outside the repository")
    return resolved


def verify_dist(
    config: RrtConfig,
    *,
    base: Path,
    directory: str | None = None,
    image_config: str | None = None,
    tag: str | None = None,
    group: str | None = None,
    require: Sequence[str] = (),
    confine: bool = False,
) -> VerifyDistResult:
    """Compare built files with the release plan; shared by the CLI and ``rrt_verify_dist``.

    Args:
        config: Loaded rrt configuration.
        base: Directory that relative paths start from.
        directory: Directory with the built files; ``dist`` when ``None``.
        image_config: JSON file with the config of a built image.
        tag: Release tag; the tag of the group's current version when ``None``.
        group: Version group name; the default group when ``None``.
        require: Kinds from :data:`REQUIRABLE_KINDS` that the directory has to hold.
        confine: Refuse every path outside *base*, also through a link.

    Returns:
        One entry per file. Wrong input gives ``ok=False`` with an ``error``.
    """
    plan = build_release_plan(config, tag=tag, group=group)
    shown = directory if directory is not None else DEFAULT_DIST

    def result(
        artifacts: list[DistArtifact], error: str | None = None, *, ok: bool = False
    ) -> VerifyDistResult:
        return VerifyDistResult(
            ok=ok,
            directory=read_directory,
            group=plan.group,
            version=plan.version,
            tag=plan.tag,
            artifacts=tuple(artifacts),
            error=error,
        )

    read_directory: str | None = shown
    if plan.error is not None:
        return result([], plan.error)
    version = plan.version or ""
    limit = base if confine else None
    artifacts: list[DistArtifact] = []
    try:
        folder = _resolve_inside(base / shown, limit)
        if folder.is_dir():
            artifacts += _check_directory(folder, shown, version, limit)
        elif directory is None and image_config is not None:
            read_directory = None
        else:
            return result([], f"{shown} is not a directory")
        if image_config is not None:
            image_path = _resolve_inside(base / image_config, limit)
            artifacts += _check_images(image_path, image_config, version)
    except (ArtifactError, OSError, ValueError) as exc:
        return result(artifacts, str(exc))
    checked = [item for item in artifacts if item.status != "not-checked"]
    if not checked:
        return result(artifacts, f"{shown} holds no wheel, sdist or .mcpb bundle")
    present = {item.kind for item in artifacts}
    absent = [kind for kind in dict.fromkeys(require) if kind not in present]
    if absent:
        return result(artifacts, f"{shown} holds no {' and no '.join(absent)}")
    return result(artifacts, ok=all(item.status == "ok" for item in checked))


@dataclass(frozen=True)
class VerifyDistOptions:
    """Typed view of ``argparse.Namespace`` for ``rrt release verify-dist``."""

    directory: str | None
    tag: str | None
    group: str | None
    image_config: str | None
    require: tuple[str, ...]
    json: bool
    verbose: int

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> VerifyDistOptions:
        """Build the options from a parsed namespace; every flag has a default."""
        return cls(
            directory=args.directory,
            tag=args.tag,
            group=args.group,
            image_config=args.image_config,
            require=tuple(args.require or ()),
            json=args.json,
            verbose=args.verbose,
        )


def _render(result: VerifyDistResult, p: VerbosePrinter) -> None:
    """Print one line per file; failures are summed up on stderr."""
    p.section(f"Built files for {result.tag}")
    for item in result.artifacts:
        text = f"{item.path}: {item.message}"
        match item.status:
            case "ok":
                p.ok(text)
            case "not-checked":
                p.obsolete(text)
            case _:
                p.line(text, ok=False)
    p.blank_line()
    failed = sum(item.status in ("mismatch", "unreadable") for item in result.artifacts)
    if result.error is not None:
        p.line(result.error, ok=False, stream=sys.stderr)
    elif failed:
        noun = "file does" if failed == 1 else "files do"
        p.line(f"{failed} {noun} not match {result.tag}.", ok=False, stream=sys.stderr)
    else:
        p.ok(f"Every checked file holds {result.version}.")


def cmd_release_verify_dist(args: argparse.Namespace) -> int:
    """Compare the built files; exit 1 for a mismatch, an unreadable file or none at all."""
    opts = VerifyDistOptions.from_args(args)
    p = VerbosePrinter(verbose=opts.verbose)
    try:
        config = load_release_config()
    except ValueError as exc:
        result = VerifyDistResult(ok=False, group=opts.group, tag=opts.tag, error=str(exc))
    else:
        result = verify_dist(
            config,
            base=Path.cwd(),
            directory=opts.directory,
            image_config=opts.image_config,
            tag=opts.tag,
            group=opts.group,
            require=opts.require,
        )
    if opts.json:
        sys.stdout.write(json.dumps(asdict(result), indent=2) + "\n")
    elif result.error is not None and not result.artifacts:
        p.line(result.error, ok=False, stream=sys.stderr)
    else:
        _render(result, p)
    return 0 if result.ok else 1


def register_subcommand(
    release_subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    """Register `verify-dist` under the existing release subparser group."""
    parser = release_subparsers.add_parser(
        "verify-dist",
        help="Compare built files with the release they belong to.",
        description=(
            "Read the version inside wheels, sdists, .mcpb bundles and an image config, and "
            "compare it with the release plan. Offline and read-only. Exits 1 for another "
            "version, an unreadable file, or when there is nothing to check."
        ),
        epilog=VERIFY_DIST_EPILOG,
    )
    parser.add_argument(
        "directory",
        nargs="?",
        default=None,
        metavar="DIR",
        help="Directory with the built files (default: dist).",
    )
    parser.add_argument(
        "--tag",
        default=None,
        metavar="TAG",
        help="Release tag with its prefix (default: the tag of the current version).",
    )
    parser.add_argument(
        "--group",
        default=None,
        metavar="NAME",
        help="Version group name (default: the default group).",
    )
    parser.add_argument(
        "--require",
        action="append",
        default=None,
        choices=REQUIRABLE_KINDS,
        help="Fail unless DIR holds a file of this kind. Repeatable.",
    )
    parser.add_argument(
        "--image-config",
        default=None,
        metavar="FILE",
        help="JSON file with the output of `docker inspect` to check too.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print the result as one JSON object.",
    )
    parser.set_defaults(handler=cmd_release_verify_dist)

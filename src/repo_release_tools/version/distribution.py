"""Compare the files that ship one release with each other.

A release names its version in several files: the package manifests, ``server.json``
for the MCP Registry and the manifest of an ``.mcpb`` bundle. The registry also
requires that a label of the container image repeats the name in ``server.json``.
:func:`check_distribution` finds the places that disagree, for one version group.
``rrt release check``, ``rrt doctor`` and their MCP tools report its result.

The canonical version is the one that the group's primary target holds. A build with
``rrt ci-version apply`` is the exception. It gives the targets with a ``ci_format``
a dev version and leaves the others alone. The others then hold the canonical version.
"""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass
from pathlib import Path

from repo_release_tools.config import VersionGroup, VersionTarget
from repo_release_tools.sync.matching import (
    is_dev_build,
    is_dev_build_of,
    same_dev_base,
    same_in_any_spelling,
)
from repo_release_tools.version.targets import parse_version_string, server_json_problems

SERVER_NAME_LABEL = "io.modelcontextprotocol.server.name"
"""Image label that has to repeat the ``name`` of the MCP Registry's ``server.json``."""

CheckEntry = tuple[str, bool, str]
"""One finding: message, whether it is acceptable, and severity."""

_CONTINUATION_RE = re.compile(r"\\[ \t]*\n")
_COMMENT_LINE_RE = re.compile(r"(?m)^[ \t]*#.*\n?")
_FROM_RE = re.compile(r"(?im)^[ \t]*FROM[ \t]+(?:--\S+[ \t]+)*(\S+)(?:[ \t]+AS[ \t]+(\S+))?.*$")
_LABEL_RE = re.compile(r"(?im)^[ \t]*LABEL[ \t]+(.+)$")


@dataclass(frozen=True, slots=True)
class TargetReading:
    """A version target together with the content of its file and its version."""

    target: VersionTarget
    text: str
    version: str


def read_targets(group: VersionGroup) -> list[TargetReading]:
    """Return every version target of *group* that can be read; the others are left out."""
    readings: list[TargetReading] = []
    for target in group.version_targets:
        try:
            text = target.path.read_text(encoding="utf-8")
            readings.append(TargetReading(target, text, parse_version_string(target, text)))
        except (OSError, RuntimeError, ValueError):
            continue
    return readings


def has_counterpart(group: VersionGroup) -> bool:
    """Return whether *group* names its version in more than one place."""
    return len(group.version_targets) > 1 or any(
        target.kind == "mcp_server_json" for target in group.version_targets
    )


def canonical_reading(group: VersionGroup, readings: list[TargetReading]) -> TargetReading | None:
    """Return the reading that holds the canonical version, or None without any reading.

    That is the primary target, or the first readable one when the primary is not. If
    it is a CI dev build, the first target without ``ci_format`` takes its place.

    Raises:
        ValueError: When the group's ``version_source`` names none of its targets.
    """
    primary = group.primary_target()
    reading = next((item for item in readings if item.target == primary), None)
    if reading is None:
        return readings[0] if readings else None
    if reading.target.ci_format is None or not is_dev_build(reading.version):
        return reading
    return next((item for item in readings if item.target.ci_format is None), reading)


def _is_ci_build(reading: TargetReading, canonical: TargetReading) -> bool:
    """Return whether *reading* may hold its version as a CI build of the canonical one.

    Only a target with ``ci_format`` may. If every target has one, the same run wrote
    them all and they have to be equal, so a CI build of a dev version needs a
    canonical target that CI leaves alone.
    """
    if reading.target.ci_format is None:
        return False
    return is_dev_build_of(reading.version, canonical.version) or (
        canonical.target.ci_format is None and same_dev_base(reading.version, canonical.version)
    )


def check_distribution(group: VersionGroup, root: Path) -> list[CheckEntry]:
    """Return ``(message, ok, severity)`` for what the files of *group* say about its release.

    Every problem gives one entry. If the versions agree, a first entry of severity
    ``ok`` names the one they agree on. A group with a single plain target has
    nothing to compare and gives no entry. Neither does a target that cannot be read,
    because the reachability check of the caller reports it.
    """
    readings = read_targets(group)
    try:
        canonical = canonical_reading(group, readings)
    except ValueError as exc:
        return [(f"version targets not compared: {exc}", True, "warning")]
    if canonical is None:
        return []

    problems: list[str] = []
    labels: list[CheckEntry] = []
    source = canonical.target.path.relative_to(root)
    for reading in readings:
        name = str(reading.target.path.relative_to(root))
        expected = canonical.version
        if not same_in_any_spelling(reading.version.removeprefix("v"), expected.removeprefix("v")):
            if _is_ci_build(reading, canonical):
                expected = reading.version
            else:
                problems.append(
                    f"{name} holds {reading.version!r}, expected {expected!r} as in {source}"
                )
        if reading.target.kind == "mcp_server_json":
            problems += server_json_problems(reading.text, name, expected)
            labels += _check_server_label(reading, name, root)

    entries: list[CheckEntry] = [(problem, False, "error") for problem in problems]
    if not entries and len(readings) > 1:
        entries.append(
            (f"{len(readings)} version targets agree on {canonical.version}", True, "ok")
        )
    elif not entries and canonical.target.kind == "mcp_server_json":
        entries.append((f"{source} fields match {canonical.version}", True, "ok"))
    return entries + labels


def _shipped_instructions(text: str) -> str:
    """Return the part of a Dockerfile that ends up in the final image.

    That is the last stage, after the earlier stages that it builds on.
    """
    starts = list(_FROM_RE.finditer(text))
    if not starts:
        return text
    stages: dict[str, str] = {}
    content = ""
    for start, following in zip(starts, [*starts[1:], None], strict=True):
        end = following.start() if following else len(text)
        content = stages.get(start[1].lower(), "") + text[start.end() : end]
        if start[2]:
            stages[start[2].lower()] = content
    return content


def read_dockerfile_label(text: str, label: str) -> str | None:
    """Return the last value that the final image of a Dockerfile gives *label*, or None.

    Reads ``LABEL key=value ...`` with or without quotes and line continuations, and
    the older ``LABEL key value``. An instruction with broken quotes is skipped.
    """
    joined = _CONTINUATION_RE.sub(" ", _COMMENT_LINE_RE.sub("", text.replace("\r\n", "\n")))
    value: str | None = None
    for match in _LABEL_RE.finditer(_shipped_instructions(joined)):
        try:
            words = shlex.split(match[1])
        except ValueError:
            continue
        if len(words) > 1 and words[0] == label:
            value = " ".join(words[1:])
        for word in words:
            key, separator, content = word.partition("=")
            if separator and key == label:
                value = content
    return value


def _check_server_label(reading: TargetReading, name: str, root: Path) -> list[CheckEntry]:
    """Compare the ``name`` in a server.json with the label in the Dockerfile next to it.

    Only a Dockerfile in the same directory counts, because the one at the root of a
    monorepo can build something else. The registry asks for the label on image
    packages only, so without one a missing label is no finding.
    """
    document = json.loads(reading.text)
    server_name = document.get("name")
    dockerfile = reading.target.path.parent / "Dockerfile"
    if not isinstance(server_name, str) or not dockerfile.is_file():
        return []
    where = dockerfile.relative_to(root)
    found = read_dockerfile_label(
        dockerfile.read_text(encoding="utf-8", errors="replace"), SERVER_NAME_LABEL
    )
    if found is None:
        if not _ships_image(document):
            return []
        hint = f'add LABEL {SERVER_NAME_LABEL}="{server_name}"'
        return [(f"{where} has no label {SERVER_NAME_LABEL}; {hint}", True, "warning")]
    if "$" in found:
        message = f"{where} label {SERVER_NAME_LABEL} is a variable and was not compared"
        return [(message, True, "ok")]
    if found != server_name:
        message = f"{where} label {SERVER_NAME_LABEL} is {found!r}, but {name} has {server_name!r}"
        return [(message, False, "error")]
    return []


def _ships_image(document: dict[str, object]) -> bool:
    """Return whether a server.json lists a container image."""
    packages = document.get("packages")
    return isinstance(packages, list) and any(
        isinstance(package, dict) and package.get("registryType") == "oci" for package in packages
    )

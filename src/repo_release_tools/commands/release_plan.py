"""`rrt release plan`: list what a release tag publishes before it is pushed.

## Overview

One tag starts several uploads. `rrt release plan` works out all of them from the
tag and the configuration. A release workflow reads the plan, so no job decides on
its own. The command is offline and read-only.

The tag gives the version, and the version gives the channel:

| Channel | Example | Package | Image tags | MCP Registry | GitHub release |
|---|---|---|---|---|---|
| `final` | `1.2.0` | yes | `1.2.0`, `1.2`, `latest` | yes | release |
| `post` | `1.2.0.post1` | yes | `1.2.0.post1`, `1.2`, `latest` | yes | release |
| `prerelease` | `1.2.0-rc.1` | yes | `1.2.0-rc.1` | only on request | pre-release |
| `dev` | `1.2.0.dev3` | no | none | no | none |

An item appears only when the repository has it:

- `package`: a registry from `[tool.rrt.release]` or the primary version target
- `image`: an `oci` package in a `server.json` version target
- `mcp-registry`: a `server.json` version target
- `mcpb`: a `server.json` or an `mcpb_manifest` version target
- `github-release`: always

Each version is spelled as its destination needs it. A version of an unknown form
has no channel. The plan then has an error and publishes nothing.

## Examples

```bash
# What would the current version publish?
rrt release plan

# Preview a tag as one JSON object
rrt release plan --tag v1.2.0-rc.1 --json

# Release workflow: refuse a wrong tag and set the step outputs
rrt release plan --tag "$GITHUB_REF_NAME" --strict --github-output
```

```toml
[tool.rrt.mcp]
publish_prereleases = true
```

## Step outputs

`--github-output` appends to the file in `GITHUB_OUTPUT`:

| Output | Value |
|---|---|
| `release-plan` | The JSON object on one line |
| `version`, `channel` | Version without tag prefix, and its channel |
| `publish` | `true` unless the plan failed or the version is a dev build |
| `is-prerelease` | `true` for a pre-release or a dev build |
| `oci-tags` | Full image references, one per line |
| `move-latest` | `true` when `latest` is one of them |
| `mcp-registry-publish` | `true` when the version goes to the MCP Registry |
| `mcpb-version` | Version of the `.mcpb` bundle, or empty |

A failed plan sets `publish`, `move-latest` and `mcp-registry-publish` to `false`.

## Caveats

- Without `--strict`, a tag may differ from the version files, so you can preview a
  release. `source_version` shows what the files hold.
- The plan does not know older releases. A late fix release such as `1.9.1` moves
  `latest` too.
- The MCP Registry marks the highest version as latest, a pre-release included. That
  is why pre-releases stay out by default.
- Some registries cannot hold every version. npm has no post releases and PyPI has no
  `nightly` label. Such a version is an error.
- `pins` lists the pins that `rrt bump` would still move. It is empty after a bump. A
  pin whose file cannot be read is left out; `rrt release check` finds it.

## Related docs

- [rrt release](/repo-release-tools/commands/version-release/)
- [GitHub Action](/repo-release-tools/action/)
- [Internal contracts](/repo-release-tools/reference/internal-contracts/)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import sys
from collections.abc import Iterable, Mapping
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Literal, cast

from repo_release_tools.commands.release_verify import (
    REGISTRY_LABELS,
    RegistryTarget,
    load_release_config,
    read_release_version,
    resolve_registry_target,
)
from repo_release_tools.config import RrtConfig, VersionGroup
from repo_release_tools.sync.matching import same_version
from repo_release_tools.ui import VerbosePrinter
from repo_release_tools.version import pep440
from repo_release_tools.version.channel import Channel, classify
from repo_release_tools.version.render import render_pep440, render_semver, render_tag_version
from repo_release_tools.version.semver import Version
from repo_release_tools.version.targets import (
    find_pins,
    partition_pins,
    replace_mcp_server_json_version,
)

PLAN_EPILOG = (
    "  $ rrt release plan\n"
    "  $ rrt release plan --tag v1.2.0-rc.1 --json\n"
    '  $ rrt release plan --tag "$GITHUB_REF_NAME" --strict --github-output'
)

ItemKind = Literal["package", "image", "mcp-registry", "mcpb", "github-release"]

_CHANNEL_REASONS: dict[Channel, str] = {
    "final": "final release",
    "post": "post release",
    "prerelease": "pre-release",
    "dev": "dev builds are never published",
}


@dataclass(frozen=True)
class PlanItem:
    """One thing a tag can publish.

    Attributes:
        kind: ``package``, ``image``, ``mcp-registry``, ``mcpb`` or ``github-release``.
        destination: ``<registry>:<package>``, the image name, the MCP server name, or
            the tag of the GitHub release.
        version: The version in the spelling of the destination.
        publish: Whether the tag publishes it.
        reason: Why, or why not.
    """

    kind: ItemKind
    destination: str
    version: str
    publish: bool
    reason: str


@dataclass(frozen=True)
class PlanPin:
    """A pinned version that a bump to the planned version would still move."""

    path: str
    pinned: str
    version: str


@dataclass(frozen=True)
class ServerJsonPackage:
    """One ``packages`` entry of the rendered ``server.json``."""

    registry_type: str | None
    identifier: str | None
    version: str | None


@dataclass(frozen=True)
class ServerJsonPlan:
    """The version fields of ``server.json`` as the MCP Registry receives them."""

    version: str
    packages: tuple[ServerJsonPackage, ...] = ()


@dataclass(frozen=True)
class ReleasePlan:
    """What one tag publishes; the ``--json`` object and the MCP result.

    Attributes:
        ok: ``False`` when *error* is set; such a plan publishes nothing.
        group: Version group, once resolved.
        version: Version the tag names, without tag prefix.
        tag: Release tag.
        source_version: Version that the primary target holds now.
        channel: ``final``, ``post``, ``prerelease`` or ``dev``.
        is_prerelease: Whether the version is a pre-release or a dev build.
        publish: Whether the tag publishes anything.
        items: Everything the repository can publish, published or not.
        oci_tags: Full image references to push.
        move_latest: Whether ``latest`` is one of them.
        mcp_registry_publish: Whether the version goes to the MCP Registry.
        mcpb_version: Version of the ``.mcpb`` bundle, when the repository builds one.
        server_json: Rendered fields of the first ``server.json`` target.
        notes_path: Changelog that holds the release notes, when it exists.
        pins: Pins that a bump would still move.
        error: Why there is no plan.
    """

    ok: bool
    group: str | None = None
    version: str | None = None
    tag: str | None = None
    source_version: str | None = None
    channel: Channel | None = None
    is_prerelease: bool = False
    publish: bool = False
    items: tuple[PlanItem, ...] = ()
    oci_tags: tuple[str, ...] = ()
    move_latest: bool = False
    mcp_registry_publish: bool = False
    mcpb_version: str | None = None
    server_json: ServerJsonPlan | None = None
    notes_path: str | None = None
    pins: tuple[PlanPin, ...] = ()
    error: str | None = None


def refuse_plan(plan: ReleasePlan, error: str) -> ReleasePlan:
    """Return a failed plan that keeps what identifies *plan* and publishes nothing."""
    return ReleasePlan(
        ok=False,
        group=plan.group,
        version=plan.version,
        tag=plan.tag,
        source_version=plan.source_version,
        channel=plan.channel,
        is_prerelease=plan.is_prerelease,
        error=error,
    )


def _version_of_tag(tag: str, prefix: str) -> str:
    """Return *tag* without *prefix*.

    Raises:
        ValueError: When the tag does not start with the prefix.
    """
    if not tag.startswith(prefix):
        raise ValueError(f"tag {tag!r} does not start with the tag prefix {prefix!r}")
    return tag.removeprefix(prefix)


def _package_target(group: VersionGroup) -> RegistryTarget | None:
    """Return the package that *group* publishes, or ``None`` when nothing names one.

    Raises:
        ValueError: When ``[tool.rrt.release]`` is only half configured.
    """
    try:
        return resolve_registry_target(group)
    except ValueError:
        if group.release.registry is None and group.release.package is None:
            return None
        raise


def render_registry_version(version: str, registry: str) -> str:
    """Return *version* as *registry* spells it.

    Raises:
        RuntimeError: When the registry can never hold it.
    """
    if registry == "pypi":
        if pep440.has_local_segment(version):
            raise RuntimeError(f"PyPI refuses the build metadata of {version!r}")
        return render_pep440(version)
    rendered = render_semver(version)
    if registry in ("npm", "crates"):
        try:
            Version.parse(rendered, spelling="semver")
        except ValueError:
            raise RuntimeError(
                f"{REGISTRY_LABELS[registry]} cannot hold {version!r}, "
                "because it has no SemVer spelling"
            ) from None
    return rendered


def _text(value: object) -> str | None:
    """Return *value* when it is a string."""
    return value if isinstance(value, str) else None


def _load_server_json(path: Path, version: str) -> tuple[str, ServerJsonPlan]:
    """Return the server name of *path* and its fields rendered for *version*.

    Raises:
        OSError: When the file cannot be read.
        RuntimeError: When a field cannot be moved to *version*.
        ValueError: When the file is no JSON.
    """
    rendered = replace_mcp_server_json_version(path.read_text(encoding="utf-8"), version)
    document = cast("dict[str, object]", json.loads(rendered))
    entries = document.get("packages")
    packages = tuple(
        ServerJsonPackage(
            registry_type=_text(entry.get("registryType")),
            identifier=_text(entry.get("identifier")),
            version=_text(entry.get("version")),
        )
        for entry in (entries if isinstance(entries, list) else [])
        if isinstance(entry, dict)
    )
    name = _text(document.get("name")) or path.name
    return name, ServerJsonPlan(cast("str", document["version"]), packages)


def _image_tags(reference: str, version: str, channel: Channel) -> list[str]:
    """Return every reference to push for the image *reference*, the exact one first.

    A final or post release adds ``X.Y``, with the ``v`` that the exact tag may have,
    and ``latest``. A dev build pushes nothing.
    """
    if channel == "dev":
        return []
    if channel == "prerelease":
        return [reference]
    name, _, tag = reference.rpartition(":")
    prefix = "v" if tag.startswith("v") else ""
    major, minor = re.findall(r"\d+", version)[:2]
    return list(dict.fromkeys([reference, f"{name}:{prefix}{major}.{minor}", f"{name}:latest"]))


def _pins_to_move(config: RrtConfig, group: VersionGroup, version: str) -> tuple[PlanPin, ...]:
    """Return the pins that the pin policy moves to *version* and that are not there yet."""
    to_update, _ = partition_pins(group.pin_targets + config.global_pin_targets, version, config)
    found: list[PlanPin] = []
    for pin in to_update:
        # The list only informs, so an unreadable file must not stop a release.
        with suppress(OSError, UnicodeDecodeError):
            found += [
                PlanPin(pin.path.relative_to(config.root).as_posix(), match.version, version)
                for match in find_pins(pin.path.read_text(encoding="utf-8"), pin.pattern)
                if not same_version(match.version, version, "")
            ]
    return tuple(dict.fromkeys(found))


def _fill_plan(
    config: RrtConfig, group: VersionGroup, plan: ReleasePlan, *, mcp_prereleases: bool
) -> ReleasePlan:
    """Return *plan*, whose version and channel are known, with everything it publishes.

    Raises:
        OSError: When a file cannot be read.
        RuntimeError: When a destination cannot hold the version.
        ValueError: When ``[tool.rrt.release]`` or a ``server.json`` is unusable.
    """
    version, tag = cast("str", plan.version), cast("str", plan.tag)
    channel = cast("Channel", plan.channel)
    publish = channel != "dev"
    reason = _CHANNEL_REASONS[channel]
    items: list[PlanItem] = []

    package = _package_target(group)
    if package is not None:
        spelled = render_registry_version(version, package.registry)
        destination = f"{package.registry}:{package.package}"
        items.append(PlanItem("package", destination, spelled, publish, reason))

    kinds = {target.kind for target in group.version_targets}
    servers = [
        _load_server_json(target.path, version)
        for target in group.version_targets
        if target.kind == "mcp_server_json"
    ]
    oci_tags: list[str] = []
    for _, server in servers:
        for entry in server.packages:
            if entry.registry_type != "oci":
                continue
            reference = cast("str", entry.identifier)
            if any(character.isspace() for character in reference):
                raise ValueError(f"image {reference!r} contains whitespace")
            image, _, image_tag = reference.rpartition(":")
            items.append(PlanItem("image", image, image_tag, publish, reason))
            oci_tags += _image_tags(reference, version, channel)

    withheld = channel == "prerelease" and not mcp_prereleases
    for name, server in servers:
        why = "[tool.rrt.mcp].publish_prereleases is off" if withheld else reason
        items.append(PlanItem("mcp-registry", name, server.version, publish and not withheld, why))
    mcpb_version = render_semver(version) if kinds & {"mcp_server_json", "mcpb_manifest"} else None
    if mcpb_version is not None:
        items.append(PlanItem("mcpb", tag, mcpb_version, publish, reason))
    items.append(PlanItem("github-release", tag, version, publish, reason))

    notes = group.changelog_file
    return replace(
        plan,
        ok=True,
        publish=publish,
        items=tuple(items),
        oci_tags=tuple(dict.fromkeys(oci_tags)),
        move_latest=bool(oci_tags) and channel in ("final", "post"),
        mcp_registry_publish=any(i.publish for i in items if i.kind == "mcp-registry"),
        mcpb_version=mcpb_version,
        server_json=servers[0][1] if servers else None,
        notes_path=notes.relative_to(config.root).as_posix() if notes.exists() else None,
        pins=_pins_to_move(config, group, version),
    )


def build_release_plan(
    config: RrtConfig,
    *,
    tag: str | None = None,
    group: str | None = None,
    mcp_prereleases: bool | None = None,
    strict: bool = False,
) -> ReleasePlan:
    """Work out what a tag publishes; shared by the CLI, the Action and ``rrt_release_plan``.

    Args:
        config: Loaded rrt configuration.
        tag: Release tag; the tag of the group's current version when ``None``.
        group: Version group name; the default group when ``None``.
        mcp_prereleases: Whether a pre-release goes to the MCP Registry;
            ``[tool.rrt.mcp].publish_prereleases`` when ``None``.
        strict: Refuse a tag that names another version than the version files.

    Returns:
        The plan. Wrong input gives ``ok=False`` with an ``error`` and nothing to publish.
    """
    plan = ReleasePlan(ok=False, group=group, tag=tag)
    try:
        resolved = config.resolve_group(group)
        plan = replace(plan, group=resolved.name)
        source = read_release_version(resolved)
        plan = replace(plan, source_version=source)
        prefix = resolved.tag_prefix.replace("{group}", resolved.name)
        version = source if tag is None else _version_of_tag(tag, prefix)
        if tag is None:
            tag = prefix + render_tag_version(source, resolved.effective_tag_spelling)
        channel = classify(version)
        plan = replace(
            plan,
            version=version,
            tag=tag,
            channel=channel,
            is_prerelease=channel in ("prerelease", "dev"),
        )
        if channel is None:
            raise ValueError(
                f"{version!r} is no final, post, pre-release or dev version that rrt knows"
            )
        if strict and not same_version(source, version, ""):
            raise ValueError(
                f"tag {plan.tag} does not match the version files, which hold {source}"
            )
        allowed = config.mcp.publish_prereleases if mcp_prereleases is None else mcp_prereleases
        return _fill_plan(config, resolved, plan, mcp_prereleases=allowed)
    except (OSError, RuntimeError, ValueError) as exc:
        return refuse_plan(plan, str(exc))


def github_outputs(plan: ReleasePlan) -> dict[str, str]:
    """Return the step outputs of *plan*; see the module docstring for their meaning."""

    def flag(value: bool) -> str:
        return "true" if value else "false"

    return {
        "release-plan": json.dumps(asdict(plan)),
        "version": plan.version or "",
        "channel": plan.channel or "",
        "publish": flag(plan.publish),
        "is-prerelease": flag(plan.is_prerelease),
        "oci-tags": "\n".join(plan.oci_tags),
        "move-latest": flag(plan.move_latest),
        "mcp-registry-publish": flag(plan.mcp_registry_publish),
        "mcpb-version": plan.mcpb_version or "",
    }


def format_github_outputs(outputs: Mapping[str, str]) -> str:
    """Return *outputs* in the syntax of the ``GITHUB_OUTPUT`` file.

    A value with a line break goes between random delimiters, so that its text can
    neither end the value early nor set another output.
    """
    lines: list[str] = []
    for name, value in outputs.items():
        if "\n" in value or "\r" in value:
            delimiter = f"rrt_{secrets.token_hex(16)}"
            lines += [f"{name}<<{delimiter}", value, delimiter]
        else:
            lines.append(f"{name}={value}")
    return "\n".join(lines) + "\n"


def write_github_outputs(plan: ReleasePlan, environ: Mapping[str, str]) -> ReleasePlan:
    """Append the outputs of *plan* to ``GITHUB_OUTPUT``; a failed write fails the plan.

    A plan that has failed already keeps its own error.
    """
    target = environ.get("GITHUB_OUTPUT")
    if not target:
        error = "--github-output needs the GITHUB_OUTPUT environment variable"
        return refuse_plan(plan, plan.error or error)
    try:
        with Path(target).open("a", encoding="utf-8") as stream:
            stream.write(format_github_outputs(github_outputs(plan)))
    except (OSError, UnicodeEncodeError) as exc:
        return refuse_plan(plan, plan.error or f"cannot write GITHUB_OUTPUT: {exc}")
    return plan


@dataclass(frozen=True)
class ReleasePlanOptions:
    """Typed view of ``argparse.Namespace`` for ``rrt release plan``."""

    tag: str | None
    group: str | None
    mcp_prereleases: bool | None
    strict: bool
    json: bool
    github_output: bool
    verbose: int

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> ReleasePlanOptions:
        """Build the options from a parsed namespace; every flag has a default."""
        return cls(
            tag=args.tag,
            group=args.group,
            mcp_prereleases=args.mcp_prereleases,
            strict=args.strict,
            json=args.json,
            github_output=args.github_output,
            verbose=args.verbose,
        )


def _render_list(p: VerbosePrinter, title: str, lines: Iterable[str]) -> None:
    """Print *title* and its indented *lines*; an empty list prints nothing."""
    entries = list(lines)
    if entries:
        p.blank_line()
        p.line(title)
        for entry in entries:
            p.action(entry)


def _render(plan: ReleasePlan, p: VerbosePrinter) -> None:
    """Print the items, the image tags and the pins of a valid plan."""
    p.section(f"Release plan {plan.tag} ({plan.channel})")
    if not same_version(cast("str", plan.source_version), cast("str", plan.version), ""):
        p.warn(f"Preview only: the version files hold {plan.source_version}.")
    for item in plan.items:
        text = f"{item.kind:<16}{item.destination} {item.version}"
        if item.publish:
            p.ok(text)
        else:
            p.obsolete(f"{text}: not published, {item.reason}")
    _render_list(p, "Image tags:", plan.oci_tags)
    _render_list(
        p, "Pins to move:", (f"{pin.path}: {pin.pinned} to {pin.version}" for pin in plan.pins)
    )


def cmd_release_plan(args: argparse.Namespace) -> int:
    """Print the plan; exit 1 when the input is wrong or the outputs cannot be written."""
    opts = ReleasePlanOptions.from_args(args)
    p = VerbosePrinter(verbose=opts.verbose)
    try:
        config = load_release_config()
    except ValueError as exc:
        plan = ReleasePlan(ok=False, group=opts.group, tag=opts.tag, error=str(exc))
    else:
        plan = build_release_plan(
            config,
            tag=opts.tag,
            group=opts.group,
            mcp_prereleases=opts.mcp_prereleases,
            strict=opts.strict,
        )
    if opts.github_output:
        plan = write_github_outputs(plan, os.environ)
    if opts.json:
        sys.stdout.write(json.dumps(asdict(plan), indent=2) + "\n")
    elif plan.error is not None:
        p.line(plan.error, ok=False, stream=sys.stderr)
    else:
        _render(plan, p)
    return 0 if plan.ok else 1


def register_subcommand(
    release_subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    """Register `plan` under the existing release subparser group."""
    parser = release_subparsers.add_parser(
        "plan",
        help="List what a release tag publishes.",
        description=(
            "Work out from a tag which package, image tags, MCP Registry entry, bundle and "
            "GitHub release it publishes. Offline and read-only. Exits 1 when the tag, the "
            "group or a version file is wrong."
        ),
        epilog=PLAN_EPILOG,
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
        "--mcp-prereleases",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Send pre-releases to the MCP Registry (default: [tool.rrt.mcp], else no).",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Fail when the tag names another version than the version files.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print the plan as one JSON object.",
    )
    parser.add_argument(
        "--github-output",
        action="store_true",
        help="Append the plan to the file in GITHUB_OUTPUT as step outputs.",
    )
    parser.set_defaults(handler=cmd_release_plan)

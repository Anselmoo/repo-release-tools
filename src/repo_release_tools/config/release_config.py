"""Parsing of ``[tool.rrt.release]``: where a release is published and what drafts it."""

from __future__ import annotations

from typing import cast

from .git_config import _pattern_tuple, _required_string
from .model import VALID_UPSTREAM_PROVIDERS, ReleaseConfig

_LABEL = "tool.rrt.release"


def _load_release_config(raw: object, *, defaults: ReleaseConfig | None = None) -> ReleaseConfig:
    """Parse an optional ``release`` table.

    Args:
        raw: The table of ``[tool.rrt]`` or of one version group; ``None`` when absent.
        defaults: Values for keys the table leaves out, for a version group those of
            the global table.

    Raises:
        ValueError: For a wrong type, an unknown registry or an unknown key.
    """
    base = defaults if defaults is not None else ReleaseConfig()
    if raw is None:
        return base
    if not isinstance(raw, dict):
        raise ValueError(f"{_LABEL} must be a table")
    table = cast("dict[str, object]", raw)
    unknown = sorted(set(table) - {"registry", "package", "watch_workflows"})
    if unknown:
        raise ValueError(f"{_LABEL} has unknown keys: {', '.join(unknown)}")
    registry = table.get("registry", base.registry)
    if registry is not None and str(registry) not in VALID_UPSTREAM_PROVIDERS:
        allowed = ", ".join(sorted(VALID_UPSTREAM_PROVIDERS))
        raise ValueError(f"{_LABEL}.registry must be one of {allowed}, got {registry!r}")
    package = base.package
    if "package" in table:
        package = _required_string(table["package"], label=f"{_LABEL}.package")
    workflows = base.watch_workflows
    if "watch_workflows" in table:
        workflows = _pattern_tuple(table["watch_workflows"], label=f"{_LABEL}.watch_workflows")
    return ReleaseConfig(
        registry=cast("str | None", registry), package=package, watch_workflows=workflows
    )

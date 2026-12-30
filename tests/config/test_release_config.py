"""Tests for the ``[tool.rrt.release]`` table."""

from __future__ import annotations

import json
import tomllib
from dataclasses import fields
from pathlib import Path

import pytest

from repo_release_tools.config import load_config
from repo_release_tools.config.model import McpConfig, ReleaseConfig
from repo_release_tools.config.reference import render_reference_toml
from repo_release_tools.sync.providers import PROVIDERS

_SCHEMA_PATH = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "repo_release_tools"
    / "_data"
    / "rrt-config.schema.json"
)

_TARGET = '[[tool.rrt.version_targets]]\npath = "pyproject.toml"\nkind = "pep621"\n'


def _write(root: Path, body: str) -> Path:
    (root / ".rrt.toml").write_text(body, encoding="utf-8")
    return root


def test_release_defaults(tmp_path: Path) -> None:
    group = load_config(_write(tmp_path, "[tool.rrt]\n" + _TARGET)).resolve_group()
    assert group.release == ReleaseConfig(registry=None, package=None, watch_workflows=())


def test_release_flat_table(tmp_path: Path) -> None:
    body = (
        "[tool.rrt]\n"
        + _TARGET
        + "[tool.rrt.release]\n"
        + 'registry = "npm"\npackage = " @a/b "\nwatch_workflows = ["a.yml", "a.yml", "b.yml"]\n'
    )
    group = load_config(_write(tmp_path, body)).resolve_group()
    assert group.release == ReleaseConfig("npm", "@a/b", ("a.yml", "b.yml"))


_GROUPS = """
[[tool.rrt.version_groups]]
name = "a"
[[tool.rrt.version_groups.version_targets]]
path = "a/pyproject.toml"
kind = "pep621"
[tool.rrt.version_groups.release]
package = "pkg-a"
watch_workflows = []

[[tool.rrt.version_groups]]
name = "b"
[[tool.rrt.version_groups.version_targets]]
path = "b/package.json"
kind = "package_json"
[tool.rrt.version_groups.release]
registry = "npm"

[[tool.rrt.version_groups]]
name = "c"
[[tool.rrt.version_groups.version_targets]]
path = "c/pyproject.toml"
kind = "pep621"
"""


def test_release_group_overrides_each_global_key(tmp_path: Path) -> None:
    head = '[tool.rrt.release]\nregistry = "pypi"\nwatch_workflows = ["r.yml"]\n'
    config = load_config(_write(tmp_path, head + _GROUPS))
    assert config.resolve_group("a").release == ReleaseConfig("pypi", "pkg-a", ())
    assert config.resolve_group("b").release == ReleaseConfig("npm", None, ("r.yml",))
    assert config.resolve_group("c").release == ReleaseConfig("pypi", None, ("r.yml",))


def test_global_package_is_refused_with_several_groups(tmp_path: Path) -> None:
    """One package name for several groups would verify the wrong package."""
    head = '[tool.rrt.release]\npackage = "pkg"\n'
    with pytest.raises(ValueError, match="release.package must be set per version group"):
        load_config(_write(tmp_path, head + _GROUPS))


def test_global_package_is_fine_with_one_group(tmp_path: Path) -> None:
    head = '[tool.rrt.release]\npackage = "pkg"\n'
    one_group = '[[tool.rrt.version_groups]]\nname = "a"\n' + _TARGET.replace(
        "rrt.version_targets", "rrt.version_groups.version_targets"
    )
    config = load_config(_write(tmp_path, head + one_group))
    assert config.resolve_group("a").release.package == "pkg"


@pytest.mark.parametrize(
    ("table", "message"),
    [
        ("release = 1", "tool.rrt.release must be a table"),
        ('release = { registry = "maven" }', "release.registry must be one of crates, npm"),
        ("release = { registry = 1 }", "release.registry must be one of"),
        ('release = { registry = ["pypi"] }', "release.registry must be one of"),
        ("release = { package = 1 }", "release.package must be a non-empty string"),
        ('release = { package = " " }', "release.package must be a non-empty string"),
        ('release = { watch_workflows = "a.yml" }', "watch_workflows must be a list"),
        ('release = { watch_workflow = ["a.yml"] }', "release has unknown keys: watch_workflow"),
    ],
)
def test_release_rejects_bad_values(tmp_path: Path, table: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        load_config(_write(tmp_path, f"[tool.rrt]\n{table}\n{_TARGET}"))


def test_schema_describes_release() -> None:
    schema = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
    release = schema["properties"]["release"]
    assert release["additionalProperties"] is False
    assert set(release["properties"]) == {field.name for field in fields(ReleaseConfig)}
    assert set(release["properties"]["registry"]["enum"]) == PROVIDERS
    group = schema["properties"]["version_groups"]["items"]["properties"]
    assert group["release"] == {"$ref": "#/properties/release"}
    parsed = tomllib.loads(render_reference_toml(schema))["tool"]["rrt"]
    assert set(parsed["release"]) == set(release["properties"])


@pytest.mark.parametrize(
    ("table", "expected"),
    [("", False), ("[tool.rrt.mcp]\n", False)]
    + [(f"[tool.rrt.mcp]\npublish_prereleases = {str(v).lower()}\n", v) for v in (True, False)],
)
def test_mcp_table(tmp_path: Path, table: str, expected: bool) -> None:
    config = load_config(_write(tmp_path, table + _TARGET))
    assert config.mcp == McpConfig(publish_prereleases=expected)


@pytest.mark.parametrize(
    ("table", "message"),
    [
        ("mcp = 1", "tool.rrt.mcp must be a table"),
        ("mcp = { publish_prereleases = 1 }", "publish_prereleases must be a boolean"),
        ("mcp = { publish_prerelease = true }", "mcp has unknown keys: publish_prerelease"),
    ],
)
def test_mcp_rejects_bad_values(tmp_path: Path, table: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        load_config(_write(tmp_path, f"[tool.rrt]\n{table}\n{_TARGET}"))


def test_schema_describes_mcp() -> None:
    schema = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))["properties"]["mcp"]
    assert schema["additionalProperties"] is False
    assert set(schema["properties"]) == {field.name for field in fields(McpConfig)}
    default = schema["properties"]["publish_prereleases"]["default"]
    assert default is McpConfig().publish_prereleases

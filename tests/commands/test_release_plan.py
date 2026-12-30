"""Tests for ``rrt release plan``: channel routing, spelling and step outputs."""

from __future__ import annotations

import json
import re
from dataclasses import asdict
from pathlib import Path

import pytest

from repo_release_tools import cli
from repo_release_tools.commands.release_plan import (
    PlanPin,
    ReleasePlan,
    build_release_plan,
    format_github_outputs,
    github_outputs,
)
from repo_release_tools.config import RrtConfig, load_config, load_or_autodetect_config

_ROOT = Path(__file__).resolve().parents[2]
_PEP621 = '[[tool.rrt.version_targets]]\npath = "pyproject.toml"\nkind = "pep621"\n'
_SERVER = '[[tool.rrt.version_targets]]\npath = "server.json"\nkind = "mcp_server_json"\n'
_MCPB = '[[tool.rrt.version_targets]]\npath = "manifest.json"\nkind = "mcpb_manifest"\n'
_IMAGE = "localhost:5000/acme/demo"


def _repo(
    root: Path,
    *,
    version: str = "1.0.0",
    targets: str = _PEP621 + _SERVER,
    head: str = "",
    tables: str = "",
    image: str = f"{_IMAGE}:1.0.0",
    packages: object = None,
) -> RrtConfig:
    """Write a repository that publishes a package, an image and an MCP server."""
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "demo"\nversion = "{version}"\n', encoding="utf-8"
    )
    default = [
        {"registryType": "pypi", "identifier": "demo", "version": "1.0.0"},
        {"registryType": "oci", "identifier": image},
        "not a table",
    ]
    server = {
        "name": "io.github.acme/demo",
        "version": "1.0.0",
        "packages": default if packages is None else packages,
    }
    (root / "server.json").write_text(json.dumps(server), encoding="utf-8")
    (root / "manifest.json").write_text('{"version": "1.0.0"}', encoding="utf-8")
    (root / ".rrt.toml").write_text(f"[tool.rrt]\n{head}{targets}{tables}", encoding="utf-8")
    return load_config(root)


def _run(argv: list[str]) -> int:
    args = cli.build_parser().parse_args(["release", "plan", *argv])
    return args.handler(args)


def _routes(plan: ReleasePlan) -> dict[str, tuple[str, str, bool]]:
    return {item.kind: (item.destination, item.version, item.publish) for item in plan.items}


def _nothing_is_published(plan: ReleasePlan) -> bool:
    return not (
        plan.publish
        or plan.oci_tags
        or plan.move_latest
        or plan.mcp_registry_publish
        or any(item.publish for item in plan.items)
    )


# -- routing ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tag", "channel", "package", "semver", "tags", "registry"),
    [
        ("v1.1.0", "final", "1.1.0", "1.1.0", ["1.1.0", "1.1", "latest"], True),
        (
            "v1.1.0.post1",
            "post",
            "1.1.0.post1",
            "1.1.0.post1",
            ["1.1.0.post1", "1.1", "latest"],
            True,
        ),
        ("v1.1.0-rc.1", "prerelease", "1.1.0rc1", "1.1.0-rc.1", ["1.1.0-rc.1"], False),
        ("v1.1.0rc1", "prerelease", "1.1.0rc1", "1.1.0-rc.1", ["1.1.0-rc.1"], False),
        ("v1.1.0.dev3", "dev", "1.1.0.dev3", "1.1.0-0.dev.3", [], False),
    ],
)
def test_each_channel_routes_every_destination(
    tmp_path: Path,
    tag: str,
    channel: str,
    package: str,
    semver: str,
    tags: list[str],
    registry: bool,
) -> None:
    plan = build_release_plan(_repo(tmp_path), tag=tag)
    published = channel != "dev"
    assert (plan.ok, plan.error, plan.channel, plan.publish) == (True, None, channel, published)
    assert (plan.tag, plan.version, plan.source_version) == (tag, tag[1:], "1.0.0")
    assert plan.is_prerelease is (channel in ("prerelease", "dev"))
    assert _routes(plan) == {
        "package": ("pypi:demo", package, published),
        "image": (_IMAGE, semver, published),
        "mcp-registry": ("io.github.acme/demo", semver, registry),
        "mcpb": (tag, semver, published),
        "github-release": (tag, tag[1:], published),
    }
    assert plan.oci_tags == tuple(f"{_IMAGE}:{name}" for name in tags)
    assert plan.move_latest is ("latest" in tags)
    assert plan.mcp_registry_publish is registry
    assert plan.mcpb_version == semver
    assert all(item.reason for item in plan.items)
    assert _nothing_is_published(plan) is (channel == "dev")


def test_the_rendered_server_json_is_part_of_the_plan(tmp_path: Path) -> None:
    server = build_release_plan(_repo(tmp_path), tag="v1.1.0-rc.1").server_json
    assert server is not None
    assert server.version == "1.1.0-rc.1"
    assert [(p.registry_type, p.identifier, p.version) for p in server.packages] == [
        ("pypi", "demo", "1.1.0rc1"),
        ("oci", f"{_IMAGE}:1.1.0-rc.1", None),
    ]


@pytest.mark.parametrize(
    ("config", "asked", "expected"),
    [
        ("", None, False),
        ("", True, True),
        ("[tool.rrt.mcp]\npublish_prereleases = true\n", None, True),
        ("[tool.rrt.mcp]\npublish_prereleases = true\n", False, False),
    ],
)
def test_prereleases_reach_the_mcp_registry_only_on_request(
    tmp_path: Path, config: str, asked: bool | None, expected: bool
) -> None:
    repo = _repo(tmp_path, tables=config)
    plan = build_release_plan(repo, tag="v1.1.0-rc.1", mcp_prereleases=asked)
    assert plan.mcp_registry_publish is expected
    [item] = [item for item in plan.items if item.kind == "mcp-registry"]
    assert item.publish is expected
    assert ("publish_prereleases" in item.reason) is not expected


def test_a_request_never_publishes_a_dev_build(tmp_path: Path) -> None:
    plan = build_release_plan(_repo(tmp_path), tag="v1.1.0.dev1", mcp_prereleases=True)
    assert plan.ok
    assert _nothing_is_published(plan)


# -- only what the repository has ---------------------------------------------


def test_a_plain_package_has_no_mcp_items(tmp_path: Path) -> None:
    plan = build_release_plan(_repo(tmp_path, targets=_PEP621))
    assert list(_routes(plan)) == ["package", "github-release"]
    assert (plan.oci_tags, plan.move_latest, plan.mcp_registry_publish) == ((), False, False)
    assert (plan.mcpb_version, plan.server_json) == (None, None)


def test_an_mcpb_manifest_alone_gives_a_bundle(tmp_path: Path) -> None:
    plan = build_release_plan(_repo(tmp_path, targets=_MCPB), tag="v1.1.0rc1")
    assert list(_routes(plan)) == ["mcpb", "github-release"]
    assert plan.mcpb_version == "1.1.0-rc.1"


def test_a_server_without_name_or_packages(tmp_path: Path) -> None:
    config = _repo(tmp_path, targets=_SERVER, packages=1)
    (tmp_path / "server.json").write_text('{"version": "1.0.0", "packages": 1}', encoding="utf-8")
    plan = build_release_plan(config)
    assert _routes(plan)["mcp-registry"] == ("server.json", "1.0.0", True)
    assert plan.server_json is not None and plan.server_json.packages == ()
    assert (plan.oci_tags, plan.move_latest) == ((), False)


def test_the_v_of_an_image_tag_stays(tmp_path: Path) -> None:
    plan = build_release_plan(_repo(tmp_path, image="ghcr.io/a/b:v1.0.0"), tag="v1.1.0+build.5")
    names = ("v1.1.0-build.5", "v1.1", "latest")
    # PyPI refuses build metadata, so the image alone is planned here.
    assert plan.error == "PyPI refuses the build metadata of '1.1.0+build.5'"
    plan = build_release_plan(
        _repo(
            tmp_path,
            image="ghcr.io/a/b:v1.0.0",
            targets=_SERVER,
            packages=[{"registryType": "oci", "identifier": "ghcr.io/a/b:v1.0.0"}],
        ),
        tag="v1.1.0+build.5",
    )
    assert plan.oci_tags == tuple(f"ghcr.io/a/b:{name}" for name in names)


@pytest.mark.parametrize(
    ("tag", "tags"),
    [
        ("v2026.05.15", ["2026.05.15", "2026.05", "latest"]),
        ("v2026.05", ["2026.05", "latest"]),
        ("v2026.05+b1", ["2026.05+b1", "2026.05", "latest"]),
        ("v2026.05.15-rc.1", ["2026.05.15-rc.1"]),
    ],
)
def test_calendar_versions(tmp_path: Path, tag: str, tags: list[str]) -> None:
    packages = [{"registryType": "oci", "identifier": "ghcr.io/a/b:1.0.0"}]
    plan = build_release_plan(_repo(tmp_path, targets=_SERVER, packages=packages), tag=tag)
    assert plan.oci_tags == tuple(f"ghcr.io/a/b:{name.replace('+', '-')}" for name in tags)


@pytest.mark.parametrize(
    ("registry", "tag", "expected"),
    [
        ("npm", "v1.1.0rc1", "1.1.0-rc.1"),
        ("npm", "v1.1.0-nightly", "1.1.0-nightly"),
        ("crates", "v1.1.0+build.5", "1.1.0+build.5"),
        ("nuget", "v1.1.0.post1", "1.1.0.post1"),
        ("npm", "v1.1.0.post1", "npm cannot hold '1.1.0.post1'"),
        ("crates", "v2026.05.15", "crates.io cannot hold '2026.05.15'"),
        ("pypi", "v1.1.0-nightly", "no PEP 440 spelling"),
    ],
)
def test_each_registry_spells_the_version_or_refuses_it(
    tmp_path: Path, registry: str, tag: str, expected: str
) -> None:
    table = f'[tool.rrt.release]\nregistry = "{registry}"\npackage = "p"\n'
    plan = build_release_plan(_repo(tmp_path, targets=_PEP621, tables=table), tag=tag)
    if plan.ok:
        assert _routes(plan)["package"] == (f"{registry}:p", expected, True)
    else:
        assert expected in (plan.error or "")
        assert _nothing_is_published(plan)


def test_notes_path_needs_the_changelog(tmp_path: Path) -> None:
    config = _repo(tmp_path)
    assert build_release_plan(config).notes_path is None
    (tmp_path / "CHANGELOG.md").write_text("# Changelog\n", encoding="utf-8")
    assert build_release_plan(config).notes_path == "CHANGELOG.md"


def test_pins_follow_the_pin_policy(tmp_path: Path) -> None:
    def pin(path: str) -> str:
        return (
            f"[[tool.rrt.pin_targets]]\npath = \"{path}\"\npattern = '(@v)(\\d+\\.\\d+\\.\\d+)()'\n"
        )

    config = _repo(tmp_path, tables=pin("README.md") + pin("gone.md"))
    (tmp_path / "README.md").write_text("a@v0.9.0 b@v0.9.0 c@v1.0.0\n", encoding="utf-8")
    assert build_release_plan(config).pins == (PlanPin("README.md", "0.9.0", "1.0.0"),)
    assert build_release_plan(config, tag="v1.1.0").pins == (
        PlanPin("README.md", "0.9.0", "1.1.0"),
        PlanPin("README.md", "1.0.0", "1.1.0"),
    )
    assert build_release_plan(config, tag="v1.1.0-rc.1").pins == ()


# -- wrong input --------------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"tag": "1.1.0"}, "tag '1.1.0' does not start with the tag prefix 'v'"),
        ({"tag": ""}, "does not start with the tag prefix"),
        ({"tag": "vnext"}, "'next' is no final, post, pre-release or dev version"),
        ({"tag": "v1.1"}, "'1.1' is no final"),
        ({"tag": "vv1.1.0"}, "'v1.1.0' is no final"),
        ({"group": "nope"}, "Unknown version group 'nope'"),
        ({"tag": "v1.1.0", "strict": True}, "tag v1.1.0 does not match the version files"),
        ({"tag": "v1.0.0rc1", "strict": True}, "which hold 1.0.0"),
    ],
)
def test_wrong_input_publishes_nothing(
    tmp_path: Path, kwargs: dict[str, object], message: str
) -> None:
    plan = build_release_plan(_repo(tmp_path), **kwargs)  # ty: ignore[invalid-argument-type]
    assert not plan.ok
    assert message in (plan.error or "")
    assert plan.items == ()
    assert _nothing_is_published(plan)


@pytest.mark.parametrize("tag", [None, "v1.0.0rc1", "v1.0.0-rc.1"])
def test_strict_compares_versions_not_spellings(tmp_path: Path, tag: str | None) -> None:
    plan = build_release_plan(_repo(tmp_path, version="1.0.0rc1"), tag=tag, strict=True)
    assert (plan.ok, plan.channel) == (True, "prerelease")


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"version": ""}, "cannot read the current version"),
        ({"version": "1.2"}, "'1.2' is no final"),
        ({"image": f"{_IMAGE}:latest"}, "cannot move the OCI identifier"),
        ({"image": _IMAGE}, "found no tag"),
        ({"tables": '[tool.rrt.release]\nregistry = "npm"\n'}, "no npm package known"),
    ],
)
def test_an_unusable_repository_is_an_error(
    tmp_path: Path, changes: dict[str, str], message: str
) -> None:
    plan = build_release_plan(_repo(tmp_path, **changes))
    assert not plan.ok
    assert message in (plan.error or "")


@pytest.mark.parametrize("content", [None, "{"])
def test_an_unreadable_server_json_is_an_error(tmp_path: Path, content: str | None) -> None:
    config = _repo(tmp_path)
    path = tmp_path / "server.json"
    path.unlink()
    if content is not None:
        path.write_text(content, encoding="utf-8")
    plan = build_release_plan(config)
    assert not plan.ok
    assert plan.error


def test_the_group_gives_the_tag_prefix(tmp_path: Path) -> None:
    group = _PEP621.replace("rrt.version_targets", "rrt.version_groups.version_targets")
    config = _repo(
        tmp_path,
        head='tag_prefix = "{group}-v"\n',
        targets="".join(
            f'[[tool.rrt.version_groups]]\nname = "{name}"\n{group}' for name in ("a", "b")
        ),
    )
    assert "Select one explicitly" in (build_release_plan(config).error or "")
    assert build_release_plan(config, group="b").tag == "b-v1.0.0"
    assert build_release_plan(config, group="b", tag="b-v1.1.0").version == "1.1.0"
    assert not build_release_plan(config, group="b", tag="a-v1.1.0").ok


# -- step outputs -------------------------------------------------------------


def _read_outputs(text: str) -> dict[str, str]:
    """Parse a ``GITHUB_OUTPUT`` file as the runner does."""
    outputs: dict[str, str] = {}
    lines = iter(text.splitlines())
    for line in lines:
        if match := re.fullmatch(r"([\w-]+)<<(rrt_[0-9a-f]{32})", line):
            value = []
            while (part := next(lines)) != match[2]:
                value.append(part)
            outputs[match[1]] = "\n".join(value)
        else:
            name, _, outputs[name] = line.partition("=")
    return outputs


@pytest.mark.parametrize(
    ("tag", "expected"),
    [
        ("v1.1.0", ("1.1.0", "final", "true", "false", "true", "true", "1.1.0")),
        (
            "v1.1.0-rc.1",
            ("1.1.0-rc.1", "prerelease", "true", "true", "false", "false", "1.1.0-rc.1"),
        ),
        ("v1.1.0.dev1", ("1.1.0.dev1", "dev", "false", "true", "false", "false", "1.1.0-0.dev.1")),
        ("vnext", ("next", "", "false", "false", "false", "false", "")),
    ],
)
def test_github_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tag: str,
    expected: tuple[str, ...],
) -> None:
    config = _repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "output"
    target.write_text("before=1\n", encoding="utf-8")
    monkeypatch.setenv("GITHUB_OUTPUT", str(target))
    plan = build_release_plan(config, tag=tag)
    assert _run([f"--tag={tag}", "--github-output", "--json"]) == (0 if plan.ok else 1)
    outputs = _read_outputs(target.read_text(encoding="utf-8"))
    assert outputs.pop("before") == "1"
    assert outputs == github_outputs(plan)
    assert json.loads(outputs["release-plan"]) == json.loads(capsys.readouterr().out)
    assert outputs["oci-tags"].splitlines() == list(plan.oci_tags)
    names = ("version", "channel", "publish", "is-prerelease", "move-latest")
    names += ("mcp-registry-publish", "mcpb-version")
    assert tuple(outputs[name] for name in names) == expected


@pytest.mark.parametrize("value", ["a\npublish=true", "a\rpublish=true"])
def test_a_line_break_cannot_set_another_output(value: str) -> None:
    text = format_github_outputs({"version": value, "publish": "false"})
    first, *_, last = text.splitlines()
    assert re.fullmatch(r"version<<rrt_[0-9a-f]{32}", first)
    assert last == "publish=false"
    assert text != format_github_outputs({"version": value, "publish": "false"})


@pytest.mark.parametrize("target", [None, "", "missing/output"])
def test_outputs_that_cannot_be_written_fail_the_plan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    target: str | None,
) -> None:
    _repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    if target is not None:
        monkeypatch.setenv("GITHUB_OUTPUT", target)
    assert _run(["--github-output", "--json"]) == 1
    plan = json.loads(capsys.readouterr().out)
    assert "GITHUB_OUTPUT" in plan["error"]
    assert (plan["ok"], plan["publish"], plan["items"]) == (False, False, [])
    assert _run(["--github-output", "--json", "--tag=vnext"]) == 1
    assert "'next' is no final" in json.loads(capsys.readouterr().out)["error"]


# -- command ------------------------------------------------------------------


def test_text_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo(
        tmp_path,
        tables=(
            '[[tool.rrt.pin_targets]]\npath = "README.md"\npolicy = "all"\n'
            "pattern = '(@v)(\\d+\\.\\d+\\.\\d+)()'\n"
        ),
    )
    (tmp_path / "README.md").write_text("a@v0.9.0\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert _run(["--tag", "v1.1.0-rc.1"]) == 0
    out = capsys.readouterr().out
    assert "Release plan v1.1.0-rc.1 (prerelease)" in out
    assert "the version files hold 1.0.0" in out
    assert "pypi:demo 1.1.0rc1" in out
    assert "not published, [tool.rrt.mcp].publish_prereleases is off" in out
    assert f"{_IMAGE}:1.1.0-rc.1" in out
    assert "README.md: 0.9.0 to 1.1.0-rc.1" in out
    assert _run([]) == 0
    assert "Preview only" not in capsys.readouterr().out


def test_flags_reach_the_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    for flag, value in (("--mcp-prereleases", True), ("--no-mcp-prereleases", False)):
        assert _run(["--group=default", "--tag=v1.1.0rc1", flag, "--json"]) == 0
        plan = build_release_plan(config, tag="v1.1.0rc1", mcp_prereleases=value)
        assert json.loads(capsys.readouterr().out) == json.loads(json.dumps(asdict(plan)))
    assert _run(["--tag=v1.1.0", "--strict"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "does not match the version files" in captured.err


def test_a_missing_config_is_one_json_object(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    assert _run(["--json", "--tag=v1.0.0"]) == 1
    plan = json.loads(capsys.readouterr().out)
    assert (plan["ok"], plan["tag"]) == (False, "v1.0.0")
    assert plan["error"]


def test_the_plan_of_this_repository() -> None:
    """The bundle is built by CI, so the plan names it without an mcpb_manifest target."""
    plan = build_release_plan(load_or_autodetect_config(_ROOT), tag="v99.1.0")
    assert plan.error is None
    assert set(_routes(plan)) == {"package", "image", "mcp-registry", "mcpb", "github-release"}
    image = "ghcr.io/anselmoo/repo-release-tools"
    assert plan.oci_tags == tuple(f"{image}:{tag}" for tag in ("99.1.0", "99.1", "latest"))
    assert plan.notes_path == "CHANGELOG.md"
    assert plan.mcpb_version == "99.1.0"


def test_a_pin_file_that_cannot_be_read_does_not_stop_a_release(tmp_path: Path) -> None:
    (tmp_path / "bad.md").write_bytes(b"\xffdemo@v0.9.0")
    (tmp_path / "good.md").write_text("demo@v0.9.0\n", encoding="utf-8")
    tables = "".join(
        f"[[tool.rrt.pin_targets]]\npath = '{path}'\npattern = '(@v)(\\d+\\.\\d+\\.\\d+)()'\n"
        for path in ("bad.md", "good.md")
    )
    plan = build_release_plan(_repo(tmp_path, tables=tables))
    assert plan.error is None
    assert plan.publish
    assert plan.pins == (PlanPin("good.md", "0.9.0", "1.0.0"),)


def test_an_image_name_with_whitespace_is_refused(tmp_path: Path) -> None:
    """A line break would add a second reference to the image tags."""
    plan = build_release_plan(_repo(tmp_path, image="ghcr.io/a/b\nghcr.io/evil/c:1.0.0"))
    assert _nothing_is_published(plan)
    assert plan.error is not None
    assert "whitespace" in plan.error


def test_json_survives_text_that_utf8_cannot_encode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    assert _run(["--json", "--github-output", "--tag=v1.0.0\udcff"]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False


@pytest.mark.parametrize(
    ("head", "tag"),
    [
        ('tag_spelling = "pep440"\n', "v0.2.0a2"),
        ('version_scheme = "pep440"\n', "v0.2.0a2"),
        ('tag_spelling = "semver"\n', "v0.2.0-alpha.2"),
    ],
)
def test_proposed_tag_follows_the_tag_spelling(tmp_path: Path, head: str, tag: str) -> None:
    config = _repo(tmp_path, version="0.2.0a2", targets=_PEP621, head=head)
    assert build_release_plan(config).tag == tag
    # A tag that was given is reported as it is.
    assert build_release_plan(config, tag="v0.2.0-alpha.2").tag == "v0.2.0-alpha.2"


def test_tag_spelling_is_validated(tmp_path: Path) -> None:
    for value in ('"dots"', "3"):
        with pytest.raises(ValueError, match="tag_spelling must be"):
            _repo(tmp_path, head=f"tag_spelling = {value}\n")

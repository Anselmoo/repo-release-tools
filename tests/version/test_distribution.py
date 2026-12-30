"""Tests for the checks that compare a group's shipped artifacts with each other."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from repo_release_tools.config import VersionGroup, VersionTarget
from repo_release_tools.sync.matching import is_dev_build_of, same_in_any_spelling
from repo_release_tools.version.distribution import check_distribution, server_json_problems
from repo_release_tools.version.targets import replace_mcp_server_json_version

LABEL = "io.modelcontextprotocol.server.name"
NAME = "io.github.acme/demo"


def _target(root: Path, name: str, version: str, ci_format: str | None = None) -> VersionTarget:
    """Write *version* to ``<name>.json`` and return the target for it."""
    path = root / f"{name}.json"
    path.write_text(json.dumps({"version": version}), encoding="utf-8")
    return VersionTarget(path=path, kind="package_json", ci_format=ci_format)


def _server(
    root: Path,
    version: str = "1.2.0",
    *,
    pypi: str = "1.2.0",
    identifier: str | None = "ghcr.io/acme/demo:1.2.0",
    name: object = NAME,
    ci_format: str | None = None,
) -> VersionTarget:
    """Write a ``server.json`` and return the target for it."""
    packages: list[dict[str, Any]] = [
        {"registryType": "pypi", "identifier": "demo", "version": pypi}
    ]
    if identifier is not None:
        packages.append({"registryType": "oci", "identifier": identifier})
    path = root / "server.json"
    path.write_text(
        json.dumps({"name": name, "version": version, "packages": packages}), encoding="utf-8"
    )
    return VersionTarget(path=path, kind="mcp_server_json", ci_format=ci_format)


def _group(root: Path, *targets: VersionTarget, version_source: Path | None = None) -> VersionGroup:
    return VersionGroup(
        name="default",
        release_branch="release/v{version}",
        changelog_file=root / "CHANGELOG.md",
        lock_command=[],
        generated_files=[],
        version_targets=list(targets),
        version_source=version_source,
    )


# ── version spellings ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("left", "right", "same"),
    [
        ("1.2.0", "1.2.0", True),
        ("1.2.0rc1", "1.2.0-rc.1", True),
        ("1.2.0.dev4", "1.2.0-0.dev.4", True),
        ("1.2.0.dev4", "1.2.0-dev.4", True),
        # What `rrt bump dev` writes after rc1: PEP 440 names rc2, SemVer rc.1.dev.
        ("1.2.0rc2.dev0", "1.2.0-rc.1.dev.0", True),
        ("1.2", "1.2.0", True),
        ("2026.05.15", "2026.5.15", True),
        ("1.2.0-nightly", "1.2.0-nightly", True),
        ("1.2.0", "1.2.1", False),
        ("1.2.0", "1.2.0-rc.1", False),
        ("1.2.0rc1", "1.2.0rc2", False),
        ("1.2.0", "1.2.0+build.5", False),
        ("not-a-version", "1.2.0", False),
    ],
)
def test_same_in_any_spelling(left: str, right: str, same: bool) -> None:
    """Every spelling pair is compared symmetrically."""
    assert same_in_any_spelling(left, right) is same
    assert same_in_any_spelling(right, left) is same


@pytest.mark.parametrize(
    ("version", "base", "expected"),
    [
        ("1.2.0.dev12301", "1.2.0", True),
        ("1.2.0-dev.12301", "1.2.0", True),
        ("1.2.0-0.dev.12301", "1.2.0", True),
        ("1.2.0rc1.dev42", "1.2.0-rc.1", True),
        ("1.2.0-rc.1.dev.42", "1.2.0rc1", True),
        ("2026.05.15.dev3", "2026.05.15", True),
        ("2026.05.15.1.dev3", "2026.05.15.1", True),
        ("1.2.0", "1.2.0", False),
        ("1.2.0rc1", "1.2.0", False),
        ("1.3.0.dev1", "1.2.0", False),
        ("1.2.0.dev1", "1.2.0.dev2", False),
        ("2026.05.15.1", "2026.05.15.1", False),
    ],
)
def test_is_dev_build_of(version: str, base: str, expected: bool) -> None:
    """Only the dev suffix may separate a build from its base."""
    assert is_dev_build_of(version, base) is expected


# ── target agreement ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("primary", "primary_ci", "other", "other_ci", "ok"),
    [
        # primary final: every other target has to hold it
        ("1.2.0", None, "1.2.0", None, True),
        ("1.2.0", None, "1.1.0", None, False),
        ("1.2.0", "pep440", "1.1.0", None, False),
        ("1.2.0", "pep440", "1.2.0.dev4", None, False),
        # a dev suffix is fine on a ci_format target only
        ("1.2.0", None, "1.2.0-dev.4", "semver_pre", True),
        ("1.2.0", None, "1.2.0-dev.4", None, False),
        ("1.2.0", None, "1.3.0-dev.4", "semver_pre", False),
        # primary is a CI dev build: the target without ci_format is canonical
        ("1.2.0.dev4", "pep440", "1.2.0", None, True),
        ("1.3.0.dev4", "pep440", "1.2.0", None, False),
        ("1.2.0.dev4", "pep440", "1.2.0-dev.4", None, True),
        # a repository on a dev version of its own, with another CI build on top
        ("1.2.0.dev123", "pep440", "1.2.0-dev.1", None, True),
        # only ci_format targets: they are compared with each other
        ("1.2.0.dev4", "pep440", "1.2.0-dev.4", "semver_pre", True),
        ("1.2.0.dev4", "pep440", "1.2.0-dev.5", "semver_pre", False),
        ("1.2.0.dev4", "pep440", "1.2.0", "semver_pre", False),
        # a dev primary without ci_format is an ordinary version
        ("1.2.0.dev4", None, "1.2.0", None, False),
    ],
)
def test_targets_of_a_group_agree(
    tmp_path: Path,
    primary: str,
    primary_ci: str | None,
    other: str,
    other_ci: str | None,
    ok: bool,
) -> None:
    """Decision table of primary version, dev build and ``ci_format``."""
    group = _group(
        tmp_path,
        _target(tmp_path, "a", primary, primary_ci),
        _target(tmp_path, "b", other, other_ci),
    )
    entries = check_distribution(group, tmp_path)
    assert [entry[1] for entry in entries] == [ok]
    assert entries[0][2] == ("ok" if ok else "error")


def test_ci_dev_primary_needs_the_other_targets_to_agree(tmp_path: Path) -> None:
    """With a CI dev build as primary, the targets without ``ci_format`` have one version."""
    group = _group(
        tmp_path,
        _target(tmp_path, "a", "1.2.0.dev4", "pep440"),
        _target(tmp_path, "b", "1.2.0"),
        _target(tmp_path, "c", "1.1.0"),
    )
    assert check_distribution(group, tmp_path) == [
        ("c.json holds '1.1.0', expected '1.2.0' as in b.json", False, "error")
    ]


def test_every_disagreeing_target_gives_one_message(tmp_path: Path) -> None:
    """The version source is canonical, wherever it stands in the list."""
    targets = [
        _target(tmp_path, "a", "1.0.0"),
        _target(tmp_path, "b", "1.2.0"),
        _target(tmp_path, "c", "1.1.0"),
    ]
    group = _group(tmp_path, *targets, version_source=targets[1].path)
    assert check_distribution(group, tmp_path) == [
        ("a.json holds '1.0.0', expected '1.2.0' as in b.json", False, "error"),
        ("c.json holds '1.1.0', expected '1.2.0' as in b.json", False, "error"),
    ]


def test_nothing_to_compare_gives_no_message(tmp_path: Path) -> None:
    """One plain target has no counterpart."""
    assert check_distribution(_group(tmp_path, _target(tmp_path, "a", "1.2.0")), tmp_path) == []


def test_unreadable_targets_are_left_out(tmp_path: Path) -> None:
    """A target that cannot be read is reported elsewhere; the rest is still compared."""
    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")
    binary = tmp_path / "binary.json"
    binary.write_bytes(b"\xff\xfe")
    unreadable = [
        VersionTarget(path=broken, kind="package_json"),
        VersionTarget(path=binary, kind="package_json"),
        VersionTarget(path=tmp_path / "missing.json", kind="package_json"),
    ]
    assert check_distribution(_group(tmp_path, *unreadable), tmp_path) == []
    group = _group(
        tmp_path, *unreadable, _target(tmp_path, "a", "1.2.0"), _target(tmp_path, "b", "1.1.0")
    )
    assert check_distribution(group, tmp_path) == [
        ("b.json holds '1.1.0', expected '1.2.0' as in a.json", False, "error")
    ]


def test_bad_version_source_is_a_warning(tmp_path: Path) -> None:
    """A version source that names no target leaves nothing to compare with."""
    group = _group(
        tmp_path, _target(tmp_path, "a", "1.2.0"), version_source=tmp_path / "other.json"
    )
    [(message, ok, severity)] = check_distribution(group, tmp_path)
    assert (ok, severity) == (True, "warning")
    assert message.startswith("version targets not compared: ")


# ── server.json fields ───────────────────────────────────────────────────────


def test_server_json_fields_have_the_spelling_of_their_consumer(tmp_path: Path) -> None:
    """The SemVer spelling is wrong for PyPI, although it names the same version."""
    server = _server(
        tmp_path, "1.2.0-rc.1", pypi="1.2.0-rc.1", identifier="ghcr.io/acme/demo:v1.2.0-rc.1"
    )
    group = _group(tmp_path, _target(tmp_path, "a", "1.2.0rc1"), server)
    assert check_distribution(group, tmp_path) == [
        ("server.json packages[0].version is '1.2.0-rc.1', expected '1.2.0rc1'", False, "error")
    ]


def test_server_json_top_level_spelling(tmp_path: Path) -> None:
    """The top-level field is SemVer; agreement alone does not make it right."""
    group = _group(
        tmp_path,
        _target(tmp_path, "a", "1.2.0rc1"),
        _server(tmp_path, "1.2.0rc1", pypi="1.2.0rc1", identifier=None),
    )
    assert check_distribution(group, tmp_path) == [
        ("server.json version is '1.2.0rc1', expected '1.2.0-rc.1'", False, "error")
    ]


def test_server_json_that_is_behind_names_each_field_once(tmp_path: Path) -> None:
    """The top-level version is reported by the agreement check only."""
    server = _server(tmp_path, "1.1.0", pypi="1.1.0", identifier="ghcr.io/acme/demo:1.1.0")
    group = _group(tmp_path, _target(tmp_path, "a", "1.2.0"), server)
    assert [message for message, _, _ in check_distribution(group, tmp_path)] == [
        "server.json holds '1.1.0', expected '1.2.0' as in a.json",
        "server.json packages[0].version is '1.1.0', expected '1.2.0'",
        "server.json packages[1].identifier is 'ghcr.io/acme/demo:1.1.0', "
        "expected 'ghcr.io/acme/demo:1.2.0'",
    ]


@pytest.mark.parametrize(
    "identifier",
    ["ghcr.io/acme/demo:latest", "ghcr.io/acme/demo", "ghcr.io/acme/demo:1.0.0"],
)
def test_server_json_with_an_immovable_image_tag(tmp_path: Path, identifier: str) -> None:
    """An image that no release can move is one error with the way out."""
    [(message, ok, severity)] = check_distribution(
        _group(tmp_path, _server(tmp_path, identifier=identifier)), tmp_path
    )
    assert (ok, severity) == (False, "error")
    assert message.startswith(
        f"server.json packages[1].identifier: cannot move the OCI identifier '{identifier}'"
    )


def test_server_json_with_an_image_package_without_identifier(tmp_path: Path) -> None:
    """A missing field is reported like a wrong one."""
    target = _server(tmp_path, identifier=None)
    document = json.loads(target.path.read_text(encoding="utf-8"))
    document["packages"] = [{"registryType": "oci"}]
    target.path.write_text(json.dumps(document), encoding="utf-8")
    [(message, ok, severity)] = check_distribution(_group(tmp_path, target), tmp_path)
    assert (ok, severity) == (False, "error")
    assert message.startswith("server.json packages[0].identifier: cannot move")


def test_server_json_version_that_pypi_cannot_hold(tmp_path: Path) -> None:
    """A version without a PEP 440 spelling is an error, not a crash."""
    server = _server(tmp_path, "1.2.0-nightly", pypi="1.2.0-nightly", identifier=None)
    [(message, ok, _)] = check_distribution(_group(tmp_path, server), tmp_path)
    assert not ok
    assert message.startswith("server.json packages[0].version: Version '1.2.0-nightly' has no PEP")


def test_server_json_as_a_ci_target_follows_its_own_dev_build(tmp_path: Path) -> None:
    """``ci-version apply`` on server.json moves all of its fields to the dev version."""
    base = _server(tmp_path, ci_format="semver_pre")
    base.path.write_text(
        replace_mcp_server_json_version(base.path.read_text(encoding="utf-8"), "1.2.0-dev.4"),
        encoding="utf-8",
    )
    group = _group(tmp_path, _target(tmp_path, "a", "1.2.0"), base)
    assert check_distribution(group, tmp_path) == [("2 version targets agree on 1.2.0", True, "ok")]


def test_server_json_alone(tmp_path: Path) -> None:
    """Without a second target only its own fields are compared."""
    assert check_distribution(_group(tmp_path, _server(tmp_path)), tmp_path) == [
        ("server.json fields match 1.2.0", True, "ok")
    ]


@pytest.mark.parametrize("version", ["1.2.0", "1.2.0-rc.1", "1.2.0rc3", "1.2.0.dev4", "2026.05.15"])
def test_rendered_server_json_has_no_problems(version: str) -> None:
    """Check and writer share one definition of each field."""
    text = json.dumps(
        {
            "version": "1.0.0",
            "packages": [
                {"registryType": "pypi", "version": "1.0.0"},
                {"registryType": "npm", "version": "1.0.0"},
                {"registryType": "oci", "identifier": "localhost:5000/demo:v1.0.0"},
                "not an object",
            ],
        }
    )
    assert server_json_problems(text, "server.json", "1.0.0") == []
    # The top-level field is left to the comparison of the targets.
    assert len(server_json_problems(text, "server.json", version)) == 3
    rendered = replace_mcp_server_json_version(text, version)
    assert server_json_problems(rendered, "server.json", version) == []


# ── Dockerfile label ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "dockerfile",
    [
        f'FROM x\nLABEL {LABEL}="{NAME}"\n',
        f"FROM x\nlabel {LABEL}={NAME}\n",
        f"FROM x\nLABEL {LABEL} {NAME}\n",
        f"FROM x\nLABEL \"{LABEL}\"='{NAME}'\n",
        f"FROM x\nLABEL a=b \\\n  # a comment\n  \\\n  {LABEL}={NAME} \\\n  c=d\nRUN x\n",
        f"FROM x\nLABEL {LABEL}=old\nFROM y\nLABEL {LABEL}={NAME}\n",
        f'FROM x\r\nLABEL {LABEL}="{NAME}"\r\n',
        f"LABEL broken='\nLABEL {LABEL}={NAME}\n",
        f"FROM x AS base\nLABEL {LABEL}={NAME}\nFROM y\nFROM --platform=linux/amd64 Base\nRUN x\n",
    ],
)
def test_dockerfile_label_matches(tmp_path: Path, dockerfile: str) -> None:
    """Every way to write a LABEL is read; the last one wins."""
    (tmp_path / "Dockerfile").write_bytes(dockerfile.encode())
    entries = check_distribution(_group(tmp_path, _server(tmp_path)), tmp_path)
    assert [severity for _, _, severity in entries] == ["ok"]


def test_dockerfile_label_mismatch_is_an_error(tmp_path: Path) -> None:
    """The registry refuses an image whose label names another server."""
    (tmp_path / "Dockerfile").write_text(f"LABEL {LABEL}=other/name\n", encoding="utf-8")
    assert check_distribution(_group(tmp_path, _server(tmp_path)), tmp_path) == [
        ("server.json fields match 1.2.0", True, "ok"),
        (f"Dockerfile label {LABEL} is 'other/name', but server.json has '{NAME}'", False, "error"),
    ]


def test_dockerfile_without_label_is_a_warning(tmp_path: Path) -> None:
    """An image package needs the label, but the image may come from another file."""
    (tmp_path / "Dockerfile").write_text("FROM x\nLABEL\nLABEL a\n", encoding="utf-8")
    [agreed, (message, ok, severity)] = check_distribution(
        _group(tmp_path, _server(tmp_path)), tmp_path
    )
    assert agreed[2] == "ok"
    assert (ok, severity) == (True, "warning")
    assert message == f'Dockerfile has no label {LABEL}; add LABEL {LABEL}="{NAME}"'


def test_dockerfile_without_label_is_fine_without_an_image_package(tmp_path: Path) -> None:
    """A server that ships no image does not need the label."""
    (tmp_path / "Dockerfile").write_text("FROM x\n", encoding="utf-8")
    group = _group(tmp_path, _server(tmp_path, identifier=None))
    assert [entry[2] for entry in check_distribution(group, tmp_path)] == ["ok"]


def test_dockerfile_label_from_a_variable_is_not_compared(tmp_path: Path) -> None:
    """A build argument has no value until the build."""
    (tmp_path / "Dockerfile").write_text(f"ARG NAME\nLABEL {LABEL}=${{NAME}}\n", encoding="utf-8")
    entries = check_distribution(_group(tmp_path, _server(tmp_path)), tmp_path)
    assert [entry[1:] for entry in entries] == [(True, "ok"), (True, "ok")]
    assert "not compared" in entries[1][0]


@pytest.mark.parametrize("name", [None, 3])
def test_server_json_without_a_name_has_no_label_check(tmp_path: Path, name: object) -> None:
    """Without a name there is nothing to compare the label with."""
    (tmp_path / "Dockerfile").write_text(f"LABEL {LABEL}=other\n", encoding="utf-8")
    entries = check_distribution(_group(tmp_path, _server(tmp_path, name=name)), tmp_path)
    assert [entry[2] for entry in entries] == ["ok"]


def test_dockerfile_of_another_directory_does_not_count(tmp_path: Path) -> None:
    """In a monorepo the root Dockerfile belongs to something else."""
    (tmp_path / "Dockerfile").write_text(f"LABEL {LABEL}=other\n", encoding="utf-8")
    package = tmp_path / "packages" / "demo"
    package.mkdir(parents=True)
    group = _group(tmp_path, _server(package))
    assert check_distribution(group, tmp_path) == [
        ("packages/demo/server.json fields match 1.2.0", True, "ok")
    ]


def test_dockerfile_label_of_a_stage_that_is_not_shipped_does_not_count(tmp_path: Path) -> None:
    """The final image has only the labels of its own stage and of those it builds on."""
    (tmp_path / "Dockerfile").write_text(
        f"FROM x AS builder\nLABEL {LABEL}={NAME}\nFROM y\nCOPY --from=builder a b\n",
        encoding="utf-8",
    )
    entries = check_distribution(_group(tmp_path, _server(tmp_path)), tmp_path)
    assert "has no label" in entries[1][0]


def test_a_leading_v_is_no_disagreement(tmp_path: Path) -> None:
    """Go constants often hold ``v1.2.0``."""
    group = _group(
        tmp_path, _target(tmp_path, "a.txt", "1.2.0"), _target(tmp_path, "b.txt", "v1.2.0")
    )
    assert check_distribution(group, tmp_path) == [("2 version targets agree on 1.2.0", True, "ok")]

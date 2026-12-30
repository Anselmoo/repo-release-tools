"""``rrt release check``, ``rrt doctor`` and their MCP tools on drifting artifacts."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from repo_release_tools import cli
from repo_release_tools.commands import doctor, release_cmd
from repo_release_tools.config import load_or_autodetect_config
from repo_release_tools.mcp.tools.config_tools import register as register_config
from repo_release_tools.mcp.tools.release_tools import register as register_release
from repo_release_tools.state import build_health_lock, health_lock_is_current, write_lock
from repo_release_tools.version.targets import replace_mcp_server_json_version

SCHEMA = "https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json"


class _Tools:
    """Collect the functions that a ``register`` call hands to ``mcp.tool``."""

    def __init__(self) -> None:
        self.tools: dict[str, Any] = {}

    def tool(self, *_args: object, **_kwargs: object) -> Any:
        def keep(function: Any) -> Any:
            self.tools[function.__name__] = function
            return function

        return keep


class _Context:
    def __init__(self, root: Path) -> None:
        self.lifespan_context = {"root": root, "config": load_or_autodetect_config(root)}


def _mcp(root: Path, name: str) -> Any:
    """Call the MCP tool *name* on the repository *root*."""
    mcp = _Tools()
    register_config(mcp)  # ty: ignore[invalid-argument-type]
    register_release(mcp)  # ty: ignore[invalid-argument-type]
    return mcp.tools[name](_Context(root))


def write_server(root: Path, version: str = "1.2.0", *, tag: str | None = None) -> None:
    """Write an MCP Registry server.json with a PyPI and an image package."""
    (root / "server.json").write_text(
        json.dumps(
            {
                "$schema": SCHEMA,
                "name": "io.github.acme/demo",
                "version": version,
                "packages": [
                    {"registryType": "pypi", "identifier": "demo", "version": version},
                    {"registryType": "oci", "identifier": f"ghcr.io/acme/demo:{tag or version}"},
                ],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


EXPLICIT = """\
[project]
name = "demo"
version = "1.2.0"

[tool.rrt]
lock_command = []
generated_files = []

[[tool.rrt.version_targets]]
path = "pyproject.toml"
kind = "pep621"
ci_format = "pep440"
"""
SERVER_TARGET = '\n[[tool.rrt.version_targets]]\npath = "server.json"\nkind = "mcp_server_json"\n'


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Return a repository with an explicit pyproject.toml and server.json target."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "pyproject.toml").write_text(EXPLICIT + SERVER_TARGET, encoding="utf-8")
    (tmp_path / "CHANGELOG.md").write_text("# Changelog\n\n## [Unreleased]\n", encoding="utf-8")
    write_server(tmp_path)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def run(*argv: str) -> int:
    """Parse *argv* as the CLI does, run its handler and return the exit code."""
    args = cli.build_parser().parse_args(list(argv))
    return args.handler(args)


def test_release_check_passes_on_agreeing_targets(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run("release", "check") == 0
    assert "2 version targets agree on 1.2.0" in capsys.readouterr().out


def test_drift_fails_release_check_doctor_and_mcp(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An explicit configuration is compared as well (F30)."""
    write_server(repo, "1.1.0")
    assert run("release", "check") == 1
    assert "server.json holds '1.1.0'" in capsys.readouterr().out
    assert run("doctor") == 1
    assert "server.json holds '1.1.0'" in capsys.readouterr().out
    assert _mcp(repo, "rrt_release_check").all_ok is False
    assert _mcp(repo, "rrt_doctor").distribution.severity == "error"


@pytest.mark.parametrize("version", ["1.2.0", "1.1.0"])
def test_cli_and_mcp_return_the_same_entries(repo: Path, version: str) -> None:
    """Both surfaces use one function per group."""
    write_server(repo, version)
    config = load_or_autodetect_config(repo)
    [group] = _mcp(repo, "rrt_release_check").groups
    assert [
        (e.message, e.ok, e.severity) for e in group.entries
    ] == release_cmd.check_release_group(config.version_groups[0], config, repo)


def test_release_check_passes_after_ci_version_apply(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A CI dev build of the primary target is no drift (F5)."""
    readme = repo / "README.md"
    readme.write_text("uses: acme/demo@v1.2.0\n", encoding="utf-8")
    with (repo / "pyproject.toml").open("a", encoding="utf-8") as handle:
        handle.write('\n[[tool.rrt.pin_targets]]\npath = "README.md"\n')
        handle.write("pattern = '(acme/demo@v)(\\d+\\.\\d+\\.\\d+)()'\n")
    assert run("ci-version", "apply", "1.2.0.dev12301") == 0
    capsys.readouterr()
    assert run("release", "check") == 0
    out = capsys.readouterr().out
    assert "2 version targets agree on 1.2.0" in out
    assert "drift" not in out
    assert run("doctor") == 0


# ── doctor ───────────────────────────────────────────────────────────────────


def test_doctor_has_no_distribution_check_without_a_counterpart(repo: Path) -> None:
    """One plain target leaves the report as it was (F4)."""
    (repo / "pyproject.toml").write_text(EXPLICIT, encoding="utf-8")
    config = load_or_autodetect_config(repo)
    assert doctor.check_distribution_health(repo, config) is None
    assert _mcp(repo, "rrt_doctor").distribution is None


def test_doctor_reports_targets_it_could_not_compare(repo: Path) -> None:
    """An unreadable target must not look like agreement."""
    (repo / "server.json").unlink()
    assert doctor.check_distribution_health(repo, load_or_autodetect_config(repo)) == (
        "1 of 2 version targets could not be read and was not compared; run 'rrt release check'",
        True,
        "warning",
    )


def test_doctor_names_the_group_in_a_monorepo(repo: Path) -> None:
    """Groups are compared on their own, never with each other."""
    (repo / "a.json").write_text('{"version": "1.0.0"}', encoding="utf-8")
    (repo / "b.json").write_text('{"version": "2.0.0"}', encoding="utf-8")
    (repo / "c.json").write_text('{"version": "2.1.0"}', encoding="utf-8")
    (repo / "pyproject.toml").write_text(
        "[tool.rrt]\n"
        '[[tool.rrt.version_groups]]\nname = "one"\n'
        '[[tool.rrt.version_groups.version_targets]]\npath = "a.json"\nkind = "package_json"\n'
        '[[tool.rrt.version_groups]]\nname = "two"\n'
        '[[tool.rrt.version_groups.version_targets]]\npath = "b.json"\nkind = "package_json"\n'
        '[[tool.rrt.version_groups.version_targets]]\npath = "c.json"\nkind = "package_json"\n',
        encoding="utf-8",
    )
    assert doctor.check_distribution_health(repo, load_or_autodetect_config(repo)) == (
        "[two] c.json holds '2.1.0', expected '2.0.0' as in b.json",
        False,
        "error",
    )


OLD_CHECKS = ("pre_commit", "lefthook", "husky", "workflows", "artifact_protection")


@pytest.mark.parametrize(("version", "code"), [("1.2.0", 0), ("1.1.0", 1)])
def test_health_lock_of_an_older_release(repo: Path, version: str, code: int) -> None:
    """A committed lock without the new check fails only when there is a problem (F4)."""
    lock = [{"name": name, "status": "warning", "message": ""} for name in OLD_CHECKS]
    write_lock(repo / ".rrt" / "health.lock.toml", build_health_lock(lock))
    write_server(repo, version)
    assert run("doctor", "--check", "--strict") == code


@pytest.mark.parametrize(
    ("status", "current"), [("ok", True), ("obsolete", True), ("warning", False), ("error", False)]
)
def test_health_lock_accepts_a_new_check_without_a_problem(
    tmp_path: Path, status: str, current: bool
) -> None:
    lock = tmp_path / "health.lock.toml"
    write_lock(lock, build_health_lock([{"name": "a", "status": "ok"}]))
    checks = [{"name": "a", "status": "ok"}, {"name": "b", "status": status}]
    assert health_lock_is_current(lock, checks)[0] is current


# ── autodetection ────────────────────────────────────────────────────────────


@pytest.fixture
def plain(repo: Path) -> Path:
    """Return the repository without any [tool.rrt] section and with a clean commit."""
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "1.2.0"\n', encoding="utf-8"
    )
    return repo


def _commit(root: Path) -> None:
    git = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "chore: state"], check=True)


def _rc_bump(root: Path, number: int, capsys: pytest.CaptureFixture[str]) -> None:
    """Bump to ``1.2.1-rc.<number>`` and check every field of server.json."""
    code = run("bump", "rc", "--no-commit", "--no-changelog", "--no-update")
    assert code == 0, capsys.readouterr().err
    document = json.loads((root / "server.json").read_text(encoding="utf-8"))
    assert document["version"] == f"1.2.1-rc.{number}"
    assert document["packages"][0]["version"] == f"1.2.1rc{number}"
    assert document["packages"][1]["identifier"].endswith(f":1.2.1-rc.{number}")
    assert run("release", "check") == 0
    _commit(root)


def test_two_rc_bumps_in_a_row(plain: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """An autodetected repository goes from final to rc.1 to rc.2 (F3)."""
    (plain / "package.json").write_text('{"name": "demo", "version": "1.2.0"}\n', encoding="utf-8")
    _commit(plain)
    _rc_bump(plain, 1, capsys)
    _rc_bump(plain, 2, capsys)


def test_rc_bump_from_the_pep440_spelling(plain: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """``1.2.1rc1`` in pyproject.toml agrees with ``1.2.1-rc.1`` in server.json (F3)."""
    (plain / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "1.2.1rc1"\n', encoding="utf-8"
    )
    text = (plain / "server.json").read_text(encoding="utf-8")
    (plain / "server.json").write_text(
        replace_mcp_server_json_version(text, "1.2.1rc1"), encoding="utf-8"
    )
    _commit(plain)
    _rc_bump(plain, 2, capsys)


def test_autodetect_keeps_the_settings_of_the_manifest(plain: Path) -> None:
    """server.json is added last and never becomes the version source."""
    config = load_or_autodetect_config(plain)
    group = config.resolve_group()
    assert [target.path.name for target in group.version_targets] == [
        "pyproject.toml",
        "server.json",
    ]
    assert group.primary_target().path.name == "pyproject.toml"
    assert config.autodetected
    (plain / "server.json").unlink()
    without = load_or_autodetect_config(plain)
    assert config.config_file == without.config_file
    assert group.lock_command == without.resolve_group().lock_command
    assert group.generated_files == without.resolve_group().generated_files


def test_ci_version_on_an_autodetected_repository(
    plain: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """After the CI version is applied, server.json is left out and nothing fails (F3, F5)."""
    assert run("ci-version", "apply", "1.2.0.dev4") == 0
    capsys.readouterr()
    assert run("release", "check") == 0
    assert run("ci-version", "compute", "--ref", "refs/heads/feature") == 0


@pytest.mark.parametrize(
    ("version", "tag", "reason"),
    [
        ("0.9.0", None, "holds '0.9.0'"),
        ("1.2.0", "latest", "cannot move the OCI identifier"),
        ("1.2.0", "1.0.0", "cannot move the OCI identifier"),
    ],
)
def test_autodetect_leaves_a_server_json_out_that_it_cannot_bump(
    plain: Path,
    capsys: pytest.CaptureFixture[str],
    version: str,
    tag: str | None,
    reason: str,
) -> None:
    """The bump works as before, and the notice says why server.json is not part of it (F3)."""
    write_server(plain, version, tag=tag)
    before = (plain / "server.json").read_bytes()
    _commit(plain)
    assert run("release", "check") == 0
    err = capsys.readouterr().err
    assert "server.json was left out: " in err
    assert reason in err
    assert run("bump", "patch", "--no-commit", "--no-changelog", "--no-update") == 0
    assert (plain / "server.json").read_bytes() == before
    assert 'version = "1.2.1"' in (plain / "pyproject.toml").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "document",
    [
        '{"version": "1.2.0", "port": 80}',
        '{"$schema": "https://example.com/modelcontextprotocol.io", "version": "1.2.0"}',
        '{"$schema": "https://modelcontextprotocol.io.example.com/x", "version": "1.2.0"}',
        '{"$schema": "https://[", "version": "1.2.0"}',
        '{"$schema": 1, "version": "1.2.0"}',
        json.dumps({"$schema": SCHEMA}),
        json.dumps({"$schema": SCHEMA, "version": 1}),
        "[]",
        "{",
    ],
)
def test_autodetect_ignores_other_server_json_files(plain: Path, document: str) -> None:
    """A server.json is a common name; only the MCP Registry document counts."""
    (plain / "server.json").write_text(document, encoding="utf-8")
    config = load_or_autodetect_config(plain)
    assert len(config.resolve_group().version_targets) == 1
    assert config.autodetect_notes == ()


def test_autodetect_ignores_a_binary_server_json(plain: Path) -> None:
    (plain / "server.json").write_bytes(b"\xff\xfe")
    assert len(load_or_autodetect_config(plain).resolve_group().version_targets) == 1


def test_autodetect_needs_another_manifest(plain: Path) -> None:
    """server.json alone does not turn a directory into a release repository."""
    (plain / "pyproject.toml").unlink()
    with pytest.raises(FileNotFoundError):
        load_or_autodetect_config(plain)


def test_autodetect_with_an_unreadable_manifest(plain: Path) -> None:
    """A package.json without a version gives nothing to compare server.json with."""
    (plain / "pyproject.toml").unlink()
    (plain / "package.json").write_text('{"name": "demo"}', encoding="utf-8")
    config = load_or_autodetect_config(plain)
    assert [target.path.name for target in config.resolve_group().version_targets] == [
        "package.json"
    ]
    [note] = config.autodetect_notes
    assert note == "server.json was left out: the version in package.json could not be read"

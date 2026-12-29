"""Tests for ``rrt release preflight``. Git, GitHub and the registry are faked."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from repo_release_tools import cli
from repo_release_tools.commands import release_preflight
from repo_release_tools.commands.release_preflight import run_preflight, workflow_health
from repo_release_tools.config import RrtConfig, load_or_autodetect_config
from repo_release_tools.sync._http import FetchError
from repo_release_tools.sync.providers import RegistryLookup

_PEP621 = '[[tool.rrt.version_targets]]\npath = "pyproject.toml"\nkind = "pep621"\n'
_WATCH = '[tool.rrt.release]\nwatch_workflows = ["draft.yml"]\n'
_TOKEN = "ghp_SECRET"
_ENV = {"GITHUB_TOKEN": _TOKEN}


def _repo(root: Path, *, version: str = "1.4.0", extra: str = _WATCH, head: str = "") -> RrtConfig:
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "demo"\nversion = "{version}"\n', encoding="utf-8"
    )
    (root / ".rrt.toml").write_text(f"[tool.rrt]\n{head}{_PEP621}{extra}", encoding="utf-8")
    return load_or_autodetect_config(root)


class World:
    """Everything outside the repository that the preflight asks."""

    def __init__(self) -> None:
        self.url: str | None = f"https://user:{_TOKEN}@github.com/o/r.git"
        self.remote_branches: set[str] | RuntimeError = set()
        self.drafts: list[str] | FetchError = ["v1.4.0"]
        self.default_branch: str | FetchError = "main"
        self.runs: dict[str, list[str] | FetchError] = {"draft.yml": ["success"]}
        self.registry = RegistryLookup("ok", ("1.3.0",))
        self.calls: list[tuple[str, ...]] = []


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    state = World()

    def give[T](value: T | Exception) -> T:
        if isinstance(value, Exception):
            raise value
        return value

    class FakeClient:
        def __init__(self, owner: str, repo: str, token: str) -> None:
            state.calls.append(("client", owner, repo, token))

        def draft_tags(self) -> list[str]:
            return give(state.drafts)

        def default_branch(self) -> str:
            state.calls.append(("default_branch",))
            return give(state.default_branch)

        def run_conclusions(self, workflow: str, branch: str) -> list[str]:
            state.calls.append(("runs", workflow, branch))
            return give(state.runs[workflow])

    def remote_url(root: Path, name: str) -> str | None:
        state.calls.append(("remote_url", name))
        return state.url

    def remote_branch_exists(root: Path, remote: str, branch: str) -> bool:
        state.calls.append(("ls-remote", remote, branch))
        return branch in give(state.remote_branches)

    monkeypatch.setattr(release_preflight, "GitHubClient", FakeClient)
    monkeypatch.setattr(release_preflight.git, "remote_url", remote_url)
    monkeypatch.setattr(release_preflight.git, "remote_branch_exists", remote_branch_exists)
    monkeypatch.setattr(
        "repo_release_tools.commands.release_verify.lookup_versions",
        lambda package, provider, *, index: state.registry,
    )
    return state


def _status(config: RrtConfig, **kwargs: object) -> dict[str, tuple[str, str]]:
    kwargs.setdefault("environ", _ENV)
    result = run_preflight(config, **kwargs)  # ty: ignore[invalid-argument-type]
    assert result.error is None
    assert _TOKEN not in str(result)
    assert result.ok is all(check.status != "fail" for check in result.checks)
    return {check.name: (check.status, check.message) for check in result.checks}


def test_everything_is_fine(tmp_path: Path, world: World) -> None:
    result = run_preflight(_repo(tmp_path), environ=_ENV)
    assert result.ok
    assert (result.group, result.version) == ("default", "1.4.0")
    assert [(c.name, c.status) for c in result.checks] == [
        ("version", "ok"),
        ("branch", "ok"),
        ("workflow", "ok"),
        ("registry", "ok"),
    ]
    assert ("client", "o", "r", _TOKEN) in world.calls
    assert ("ls-remote", "origin", "release/v1.4.0") in world.calls


# -- version (P1) -------------------------------------------------------------


@pytest.mark.parametrize(
    ("current", "asked", "drafts", "status", "message"),
    [
        ("1.4.0", None, ["v1.4.0"], "ok", "pyproject.toml has 1.4.0, as draft release v1.4.0"),
        ("1.4.0rc1", None, ["v1.4.0-rc.1"], "ok", "pyproject.toml has 1.4.0rc1"),
        ("1.4.0", "1.4.0", ["v1.4.0"], "ok", "pyproject.toml has 1.4.0"),
        ("1.3.2", None, ["v1.4.0", "v1.3.2"], "fail", "has 1.3.2, draft release says 1.4.0"),
        ("1.3.2", "1.4.0", ["v1.4.0"], "fail", "pyproject.toml has 1.3.2, not 1.4.0"),
        ("1.3.2", "1.4.0", [], "fail", "pyproject.toml has 1.3.2, not 1.4.0"),
        ("1.4.0", None, [], "skipped", "push access"),
        ("1.4.0", None, ["other-v1.4.0", "vnext"], "skipped", "no draft release tag starts"),
        ("1.4.0", None, FetchError("HTTP 403"), "skipped", "HTTP 403"),
        ("1.4.0", None, FetchError("HTTP 404", missing=True), "skipped", "HTTP 404"),
    ],
)
def test_version_check(
    tmp_path: Path,
    world: World,
    current: str,
    asked: str | None,
    drafts: list[str] | FetchError,
    status: str,
    message: str,
) -> None:
    world.drafts = drafts
    found = _status(_repo(tmp_path, version=current), version=asked)["version"]
    assert found[0] == status
    assert message in found[1]


# -- GitHub access ------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "environ", "message"),
    [
        ("https://github.com/o/r", {}, "GITHUB_TOKEN or GH_TOKEN"),
        ("https://github.com/o/r", {"GH_TOKEN": ""}, "GITHUB_TOKEN or GH_TOKEN"),
        (f"https://u:{_TOKEN}@gitlab.com/o/r", _ENV, "'origin' is not a github.com repository"),
        (None, _ENV, "no remote 'origin'"),
    ],
)
def test_without_github_access_the_checks_are_skipped(
    tmp_path: Path, world: World, url: str | None, environ: dict[str, str], message: str
) -> None:
    world.url = url
    found = _status(_repo(tmp_path), environ=environ)
    for name in ("version", "workflow"):
        assert found[name][0] == "skipped"
        assert message in found[name][1]
    assert found["branch"][0] == found["registry"][0] == "ok"
    assert not [call for call in world.calls if call[0] == "client"]


def test_the_primary_remote_is_used(tmp_path: Path, world: World) -> None:
    _status(_repo(tmp_path, head='primary_remote = "up"\n'))
    assert ("remote_url", "up") in world.calls
    assert ("ls-remote", "up", "release/v1.4.0") in world.calls


# -- branch (P2) --------------------------------------------------------------


@pytest.mark.parametrize(
    ("branches", "status", "message"),
    [
        ({"release/v1.4.0"}, "fail", "release/v1.4.0 already exists on origin"),
        ({"release/v1.4.0-x"}, "ok", "release/v1.4.0 is free on origin"),
        (RuntimeError("git ls-remote failed (exit 128)"), "skipped", "exit 128"),
    ],
)
def test_branch_check(
    tmp_path: Path, world: World, branches: set[str] | RuntimeError, status: str, message: str
) -> None:
    world.remote_branches = branches
    found = _status(_repo(tmp_path))["branch"]
    assert found[0] == status
    assert message in found[1]


@pytest.mark.parametrize("template", ["release/{nope}", "release/{0}", "release/{", "{version.x}"])
def test_branch_template_that_cannot_be_rendered(
    tmp_path: Path, world: World, template: str
) -> None:
    config = _repo(tmp_path, head=f'release_branch = "{template}"\n')
    assert _status(config)["branch"] == (
        "fail",
        f"release_branch {template!r} cannot be rendered",
    )


@pytest.mark.parametrize("taken", ["release/v1.4.0rc1", "release/v1.4.0-rc.1"])
@pytest.mark.parametrize("asked", [None, "1.4.0rc1", "1.4.0-rc.1"])
def test_branch_is_taken_in_every_spelling_of_the_version(
    tmp_path: Path, world: World, taken: str, asked: str | None
) -> None:
    world.remote_branches = {taken}
    found = _status(_repo(tmp_path, version="1.4.0rc1"), version=asked)["branch"]
    assert found == ("fail", f"{taken} already exists on origin")


def test_branch_check_works_without_a_pep440_spelling(tmp_path: Path, world: World) -> None:
    (tmp_path / "package.json").write_text(
        '{"name": "demo", "version": "1.4.0-nightly"}', encoding="utf-8"
    )
    (tmp_path / ".rrt.toml").write_text(
        '[tool.rrt]\n[[tool.rrt.version_targets]]\npath = "package.json"\nkind = "package_json"\n',
        encoding="utf-8",
    )
    found = _status(load_or_autodetect_config(tmp_path))["branch"]
    assert found == ("ok", "release/v1.4.0-nightly is free on origin")


# -- workflow (P3) ------------------------------------------------------------


@pytest.mark.parametrize(
    ("conclusions", "status", "message"),
    [
        ([], "skipped", "no completed run"),
        (["success"], "ok", "healthy"),
        (["success", "failure", "failure"], "ok", "healthy"),
        (["skipped", "neutral", "skipped"], "ok", "healthy"),
        (["skipped", "success", "failure"], "ok", "healthy"),
        (["failure", "success"], "warn", "the last run did not succeed (failure)"),
        (["failure"] * 5, "warn", "the last 5 runs did not succeed (failure)"),
        (["skipped", "failure", "neutral", "timed_out", "success"], "warn", "the last 2 runs"),
        (["timed_out"], "warn", "(timed_out)"),
        (["startup_failure"], "warn", "(startup_failure)"),
        (["action_required"], "warn", "(action_required)"),
        (["cancelled", "stale", "failure"], "warn", "the last run did not succeed (cancelled)"),
        (["stale", "success"], "skipped", "unclear conclusion 'stale'"),
        (["unknown"], "skipped", "unclear conclusion 'unknown'"),
    ],
)
def test_workflow_health(conclusions: list[str], status: str, message: str) -> None:
    found = workflow_health(conclusions)
    assert found[0] == status
    assert message in found[1]


def test_every_watched_workflow_is_one_check(tmp_path: Path, world: World) -> None:
    world.runs = {
        "a.yml": ["failure"],
        "b.yml": FetchError("HTTP 404", missing=True),
        "c.yml": FetchError("HTTP 500"),
        "d.yml": ["success"],
    }
    extra = '[tool.rrt.release]\nwatch_workflows = ["a.yml", "b.yml", "c.yml", "d.yml"]\n'
    result = run_preflight(_repo(tmp_path, extra=extra), environ=_ENV)
    checks = [(c.status, c.message) for c in result.checks if c.name == "workflow"]
    assert checks == [
        ("warn", "a.yml: the last run did not succeed (failure)"),
        ("skipped", "b.yml: GitHub knows no such workflow file"),
        ("skipped", "c.yml: GitHub gave no answer: HTTP 500"),
        ("ok", "d.yml: healthy on main"),
    ]
    assert result.ok
    assert world.calls.count(("default_branch",)) == 1


def test_unknown_default_branch_skips_the_workflows(tmp_path: Path, world: World) -> None:
    world.default_branch = FetchError("HTTP 500")
    found = _status(_repo(tmp_path))["workflow"]
    assert found == ("skipped", "GitHub gave no answer: HTTP 500")


def test_nothing_to_watch_is_skipped(tmp_path: Path, world: World) -> None:
    found = _status(_repo(tmp_path, extra=""))["workflow"]
    assert found == ("skipped", "[tool.rrt.release].watch_workflows is not set")


# -- registry -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("answer", "status", "message"),
    [
        (RegistryLookup("ok", ("1.4.0",)), "fail", "demo 1.4.0 is on PyPI"),
        (RegistryLookup("ok", ("1.3.0",)), "ok", "demo 1.4.0 is not on PyPI"),
        (RegistryLookup("package-missing", (), "HTTP 404"), "ok", "no package demo"),
        (RegistryLookup("unreachable", (), "offline"), "skipped", "offline"),
        (
            RegistryLookup("ok", ("1.3.0",), without_files=("1.4.0",)),
            "warn",
            "deleted file names cannot be uploaded again",
        ),
    ],
)
def test_registry_check(
    tmp_path: Path, world: World, answer: RegistryLookup, status: str, message: str
) -> None:
    world.registry = answer
    found = _status(_repo(tmp_path))["registry"]
    assert found[0] == status
    assert message in found[1]


def test_registry_without_a_package_is_skipped(tmp_path: Path, world: World) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "1.4.0"\n', encoding="utf-8")
    (tmp_path / ".rrt.toml").write_text(f"[tool.rrt]\n{_PEP621}", encoding="utf-8")
    found = _status(load_or_autodetect_config(tmp_path))["registry"]
    assert found[0] == "skipped"
    assert "[tool.rrt.release].package" in found[1]


# -- input errors and command line --------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"group": "nope"}, "Unknown version group"),
        ({"version": "v1.4.0"}, "looks like a tag"),
    ],
)
def test_input_errors_run_no_check(
    tmp_path: Path, world: World, kwargs: dict[str, str], message: str
) -> None:
    result = run_preflight(_repo(tmp_path), environ=_ENV, **kwargs)
    assert not result.ok
    assert result.checks == ()
    assert message in (result.error or "")
    assert world.calls == []


def _run(argv: list[str]) -> int:
    args = cli.build_parser().parse_args(argv)
    return args.handler(args)


@pytest.mark.parametrize("token", [None, _TOKEN])
def test_cli_exit_codes(
    tmp_path: Path,
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    token: str | None,
) -> None:
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    if token:
        monkeypatch.setenv("GITHUB_TOKEN", token)
    world.runs["draft.yml"] = ["failure"]
    _repo(tmp_path)
    monkeypatch.chdir(tmp_path)

    assert _run(["release", "preflight"]) == 0
    out, err = capsys.readouterr()
    assert "Release 1.4.0" in out
    assert "No check failed" in out
    assert ("2 skipped" in out) is (token is None)
    assert err == ""

    world.remote_branches = {"release/v1.4.0"}
    argv = ["release", "preflight", "--version", "1.4.0", "--group", "default"]
    assert _run(argv) == 1
    out, err = capsys.readouterr()
    assert "already exists" in out
    assert "1 check failed" in err

    assert _run([*argv, "--json"]) == 1
    out, err = capsys.readouterr()
    data = json.loads(out)
    assert set(data) == {"ok", "group", "version", "checks", "error"}
    assert set(data["checks"][0]) == {"name", "status", "message"}
    assert err == ""


def test_cli_reports_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    assert _run(["release", "preflight"]) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert err
    assert _run(["release", "preflight", "--json"]) == 1
    out, err = capsys.readouterr()
    assert json.loads(out)["ok"] is False
    assert err == ""

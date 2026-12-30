"""Tests for ``rrt release verify``. The registry lookup is always faked."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from repo_release_tools import cli
from repo_release_tools.commands import release_verify
from repo_release_tools.commands.release_verify import (
    RegistryTarget,
    resolve_registry_target,
    verify_release,
)
from repo_release_tools.config import RrtConfig, load_or_autodetect_config
from repo_release_tools.sync.providers import RegistryLookup

_PEP621 = '[[tool.rrt.version_targets]]\npath = "pyproject.toml"\nkind = "pep621"\n'

Lookup = Callable[..., RegistryLookup]


def _repo(root: Path, *, version: str = "1.4.0rc1", extra: str = "", head: str = "") -> RrtConfig:
    """Write a one-group repository and return its config."""
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "demo"\nversion = "{version}"\n', encoding="utf-8"
    )
    (root / ".rrt.toml").write_text(f"[tool.rrt]\n{head}{_PEP621}{extra}", encoding="utf-8")
    return load_or_autodetect_config(root)


def _answers(
    monkeypatch: pytest.MonkeyPatch, *answers: RegistryLookup
) -> list[tuple[str, str, str]]:
    """Serve *answers* in order, repeating the last one; return the recorded calls."""
    calls: list[tuple[str, str, str]] = []
    queue = list(answers)

    def fake(package: str, provider: str, *, index: str = "pypi") -> RegistryLookup:
        calls.append((package, provider, index))
        return queue.pop(0) if len(queue) > 1 else queue[0]

    monkeypatch.setattr(release_verify, "lookup_versions", fake)
    return calls


FOUND = RegistryLookup("ok", ("1.3.0", "1.4.0rc1"))
MISSING = RegistryLookup("ok", ("1.3.0",))
NO_PACKAGE = RegistryLookup("package-missing", (), "HTTP 404")
DOWN = RegistryLookup("unreachable", (), "HTTP 503")


def _run(argv: list[str]) -> int:
    """Parse *argv* with the real CLI parser and call the selected handler."""
    args = cli.build_parser().parse_args(argv)
    return args.handler(args)


# -- one lookup ---------------------------------------------------------------


def test_found_uses_the_current_version_and_the_inferred_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _answers(monkeypatch, FOUND)
    result = verify_release(_repo(tmp_path))
    assert result.status == "found"
    assert (result.group, result.registry, result.package) == ("default", "pypi", "demo")
    assert (result.version, result.published_as, result.index_url) == (
        "1.4.0rc1",
        "1.4.0rc1",
        "pypi",
    )
    assert result.message == "demo 1.4.0rc1 is on PyPI"
    assert calls == [("demo", "pypi", "pypi")]


def test_found_in_the_registry_spelling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _answers(monkeypatch, FOUND)
    result = verify_release(_repo(tmp_path), version="1.4.0-rc.1", index_url="testpypi")
    assert (result.status, result.published_as) == ("found", "1.4.0rc1")
    assert result.message == "demo 1.4.0-rc.1 is on TestPyPI as 1.4.0rc1"


def test_another_registry_has_no_index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _answers(monkeypatch, RegistryLookup("ok", ("1.4.0-rc.1",)))
    result = verify_release(_repo(tmp_path), registry="npm", package="@s/demo")
    assert (result.registry, result.index_url) == ("npm", None)
    assert result.message == "@s/demo 1.4.0rc1 is on npm as 1.4.0-rc.1"


@pytest.mark.parametrize(
    ("answer", "status", "message"),
    [
        (MISSING, "not-found", "demo 1.4.0rc1 is not on PyPI"),
        (NO_PACKAGE, "not-found", "demo 1.4.0rc1 is not on PyPI: it has no package demo"),
        (DOWN, "unreachable", "PyPI gave no answer about demo 1.4.0rc1: HTTP 503"),
        (
            RegistryLookup("ok", ("1.3.0",), without_files=("1.4.0rc1",)),
            "not-found",
            "demo 1.4.0rc1 is listed on PyPI without any file",
        ),
    ],
)
def test_not_found_and_unreachable_differ(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answer: RegistryLookup,
    status: str,
    message: str,
) -> None:
    _answers(monkeypatch, answer)
    result = verify_release(_repo(tmp_path))
    assert (result.status, result.message, result.published_as) == (status, message, None)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"group": "nope"}, "Unknown version group 'nope'"),
        ({"version": "v1.4.0"}, "'v1.4.0' looks like a tag; pass the bare version '1.4.0'"),
        ({"version": "demo-1.4.0"}, "pass the bare version '1.4.0'"),
        ({"version": " "}, "version must not be empty"),
        ({"registry": "maven"}, "unknown registry 'maven'"),
        ({"index_url": "https://x"}, "unknown index 'https://x'"),
        ({"registry": "npm", "package": "x", "index_url": "testpypi"}, "only applies to pypi"),
        ({"registry": "npm"}, "[tool.rrt.release].package"),
        ({"package": " "}, "package must not be empty"),
    ],
)
def test_input_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kwargs: dict[str, Any], message: str
) -> None:
    calls = _answers(monkeypatch, FOUND)
    config = _repo(tmp_path, head='tag_prefix = "demo-"\n')
    result = verify_release(config, **kwargs)
    assert result.status == "error"
    assert message in result.message
    assert calls == []


def test_vendor_versions_that_only_start_like_a_prefix_are_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _answers(monkeypatch, RegistryLookup("ok", ("vnext",)))
    config = _repo(tmp_path, head='tag_prefix = ""\n')
    assert verify_release(config, version="vnext").status == "found"


@pytest.mark.parametrize("text", ["", '[project]\nname = "demo"\n'])
def test_unreadable_current_version_is_an_error(tmp_path: Path, text: str) -> None:
    config = _repo(tmp_path)
    (tmp_path / "pyproject.toml").write_text(text, encoding="utf-8")
    result = verify_release(config)
    assert result.status == "error"
    assert "current version" in result.message


def test_missing_version_file_is_an_error(tmp_path: Path) -> None:
    config = _repo(tmp_path)
    (tmp_path / "pyproject.toml").unlink()
    assert verify_release(config).status == "error"


# -- registry and package resolution ------------------------------------------


def _target(root: Path, name: str, text: str, target: str) -> RrtConfig:
    """Write one manifest in a subdirectory, so config discovery never reads it."""
    (root / "pkg").mkdir()
    (root / "pkg" / name).write_text(text, encoding="utf-8")
    (root / ".rrt.toml").write_text(
        f'[tool.rrt]\n[[tool.rrt.version_targets]]\npath = "pkg/{name}"\n{target}\n',
        encoding="utf-8",
    )
    return load_or_autodetect_config(root)


@pytest.mark.parametrize(
    ("name", "text", "target", "expected"),
    [
        ("pyproject.toml", '[project]\nname = "a"', 'kind = "pep621"', ("pypi", "a")),
        (
            "pyproject.toml",
            '[tool.poetry]\nname = "a"',
            'section = "tool.poetry"\nfield = "version"',
            ("pypi", "a"),
        ),
        ("package.json", '{"name": "@s/a"}', 'kind = "package_json"', ("npm", "@s/a")),
        (
            "Cargo.toml",
            '[package]\nname = "a"',
            'section = "package"\nfield = "version"',
            ("crates", "a"),
        ),
        ("Cargo.toml", '[package]\nname = "a"', 'kind = "cargo_toml"', ("crates", "a")),
        (
            "Cargo.toml",
            '[package]\nname = "a"\npublish = ["crates-io"]',
            'kind = "cargo_toml"',
            ("crates", "a"),
        ),
        (
            "pyproject.toml",
            '[project]\nname = "a"\nclassifiers = ["Typing :: Typed"]',
            'kind = "pep621"',
            ("pypi", "a"),
        ),
    ],
)
def test_registry_is_inferred_from_the_primary_target(
    tmp_path: Path, name: str, text: str, target: str, expected: tuple[str, str]
) -> None:
    group = _target(tmp_path, name, text, target).resolve_group()
    assert resolve_registry_target(group) == RegistryTarget(*expected)


@pytest.mark.parametrize(
    ("name", "text", "target"),
    [
        ("pyproject.toml", "[project]", 'kind = "pep621"'),
        ("pyproject.toml", "project = 1", 'kind = "pep621"'),
        ("pyproject.toml", "[project", 'kind = "pep621"'),
        ("pyproject.toml", '[project]\nname = " "', 'kind = "pep621"'),
        ("package.json", '{"name": "a", "private": true}', 'kind = "package_json"'),
        ("Cargo.toml", '[package]\nname = "a"\npublish = false', 'kind = "cargo_toml"'),
        ("Cargo.toml", '[package]\nname = "a"\npublish = []', 'kind = "cargo_toml"'),
        ("Cargo.toml", '[package]\nname = "a"\npublish = ["corp"]', 'kind = "cargo_toml"'),
        (
            "pyproject.toml",
            '[project]\nname = "a"\nclassifiers = ["Private :: Do Not Upload"]',
            'kind = "pep621"',
        ),
        ("package.json", "{", 'kind = "package_json"'),
        ("package.json", "[]", 'kind = "package_json"'),
        (
            "Cargo.toml",
            '[workspace.package]\nversion = "1.0.0"',
            'section = "workspace.package"\nfield = "version"',
        ),
        ("x.toml", '[package]\nname = "a"', 'section = "package"\nfield = "version"'),
        ("a.py", '__version__ = "1.0.0"', 'kind = "python_version"'),
    ],
)
def test_nothing_to_infer_names_the_config_key(
    tmp_path: Path, name: str, text: str, target: str
) -> None:
    group = _target(tmp_path, name, text, target).resolve_group()
    with pytest.raises(ValueError, match=r"\[tool.rrt.release\]"):
        resolve_registry_target(group)


def test_missing_manifest_cannot_be_inferred(tmp_path: Path) -> None:
    config = _repo(tmp_path)
    (tmp_path / "pyproject.toml").unlink()
    with pytest.raises(ValueError, match="registry"):
        resolve_registry_target(config.resolve_group())


def test_flags_beat_config_beat_inference(tmp_path: Path) -> None:
    extra = '[tool.rrt.release]\nregistry = "npm"\npackage = "conf"\n'
    group = _repo(tmp_path, extra=extra).resolve_group()
    assert resolve_registry_target(group) == RegistryTarget("npm", "conf")
    assert resolve_registry_target(group, package="flag") == RegistryTarget("npm", "flag")
    assert resolve_registry_target(group, registry="nuget") == RegistryTarget("nuget", "conf")
    plain = _repo(tmp_path).resolve_group()
    assert resolve_registry_target(plain, package="flag") == RegistryTarget("pypi", "flag")
    assert resolve_registry_target(plain, registry="pypi") == RegistryTarget("pypi", "demo")


def test_upstream_is_never_the_published_package(tmp_path: Path) -> None:
    extra = '[tool.rrt.upstream]\npackage = "foreign"\nprovider = "npm"\n'
    group = _repo(tmp_path, extra=extra).resolve_group()
    assert resolve_registry_target(group) == RegistryTarget("pypi", "demo")


# -- waiting ------------------------------------------------------------------


class Clock:
    """A monotonic clock that only ``sleep`` advances."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.naps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.naps.append(seconds)
        self.now += seconds


def _wait(config: RrtConfig, wait: int) -> tuple[str, list[float], list[str]]:
    clock = Clock()
    notes: list[str] = []
    result = verify_release(
        config, wait=wait, clock=clock, sleep=clock.sleep, on_retry=notes.append
    )
    return result.status, clock.naps, notes


def test_wait_retries_missing_and_unreachable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _answers(monkeypatch, NO_PACKAGE, DOWN, MISSING, FOUND)
    status, naps, notes = _wait(_repo(tmp_path), 300)
    assert (status, naps, len(calls)) == ("found", [5, 10, 20], 4)
    assert notes[1] == "PyPI gave no answer about demo 1.4.0rc1: HTTP 503; retrying in 10s"


def test_wait_interval_is_capped_and_ends_at_the_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _answers(monkeypatch, MISSING)
    status, naps, _ = _wait(_repo(tmp_path), 100)
    assert (status, naps) == ("not-found", [5, 10, 20, 30, 30, 5])
    assert len(calls) == len(naps) + 1


@pytest.mark.parametrize(("last", "status"), [(DOWN, "unreachable"), (MISSING, "not-found")])
def test_wait_reports_the_last_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, last: RegistryLookup, status: str
) -> None:
    _answers(monkeypatch, DOWN if last is MISSING else MISSING, last)
    assert _wait(_repo(tmp_path), 1)[:2] == (status, [1])


@pytest.mark.parametrize(("wait", "naps"), [(0, []), (1, [1]), (5, [5]), (6, [5, 1])])
def test_wait_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wait: int, naps: list[float]
) -> None:
    _answers(monkeypatch, MISSING)
    assert _wait(_repo(tmp_path), wait)[1] == naps


# -- command line -------------------------------------------------------------


@pytest.mark.parametrize(("answer", "code"), [(FOUND, 0), (MISSING, 1), (NO_PACKAGE, 1), (DOWN, 3)])
def test_exit_codes_and_streams(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    answer: RegistryLookup,
    code: int,
) -> None:
    _answers(monkeypatch, answer)
    _repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    assert _run(["release", "verify"]) == code
    out, err = capsys.readouterr()
    assert ("demo 1.4.0rc1" in out) is (code == 0)
    assert ("demo 1.4.0rc1" in err) is (code != 0)

    assert _run(["release", "verify", "--json"]) == code
    out, err = capsys.readouterr()
    assert set(json.loads(out)) == {
        "status",
        "message",
        "group",
        "version",
        "registry",
        "package",
        "index_url",
        "published_as",
        "listed_without_files",
        "files",
    }
    assert err == ""


def test_cli_passes_every_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = _answers(monkeypatch, MISSING, FOUND)
    naps: list[float] = []
    monkeypatch.setattr(release_verify.time, "sleep", naps.append)
    _repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    argv = ["release", "verify", "--version", "1.4.0-rc.1", "--group", "default"]
    argv += ["--registry", "pypi", "--package", "other", "--index-url", "testpypi"]
    assert _run([*argv, "--wait", "60", "--json"]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["published_as"] == "1.4.0rc1"
    assert "retrying in 5s" in err
    assert (calls, naps) == ([("other", "pypi", "testpypi")] * 2, [5])


@pytest.mark.parametrize("value", ["-1", "x", "1.5"])
def test_cli_rejects_a_bad_wait(value: str) -> None:
    with pytest.raises(SystemExit) as caught:
        _run(["release", "verify", "--wait", value])
    assert caught.value.code == 2


@pytest.mark.parametrize("body", [None, "[tool.rrt]\nrelease = 1\n" + _PEP621])
def test_cli_reports_a_config_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    body: str | None,
) -> None:
    if body is not None:
        (tmp_path / ".rrt.toml").write_text(body, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert _run(["release", "verify"]) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert err
    assert _run(["release", "verify", "--json"]) == 1
    out, err = capsys.readouterr()
    assert json.loads(out)["status"] == "error"
    assert err == ""


# -- release workflow ---------------------------------------------------------


def test_cicd_verifies_pypi_after_the_upload() -> None:
    """The job runs the checkout's own command and never interpolates the tag name."""
    workflow = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "cicd.yml"
    text = workflow.read_text(encoding="utf-8")
    job = text.split("\n  verify-pypi:\n", 1)[1].split("\n\n  publish-mcp-registry:", 1)[0]
    assert "needs: publish-pypi\n" in job
    assert "startsWith(github.ref, 'refs/tags/v')" in job
    command = job.split("run: ", 1)[1].splitlines()[0]
    assert "${{" not in command
    assert command.endswith('rrt release verify --version "${GITHUB_REF_NAME#v}" --wait 300')
    argv = ["release", "verify", "--version", "1.0.0", "--wait", "300"]
    assert cli.build_parser().parse_args(argv).wait == 300


# -- files --------------------------------------------------------------------

WHEEL, SDIST = "demo-1.4.0rc1-py3-none-any.whl", "demo-1.4.0rc1.tar.gz"


def _dist(root: Path, *names: str) -> dict[str, str]:
    """Write built files and return their SHA-256 by name."""
    (root / "dist").mkdir()
    (root / "dist" / "notes.txt").write_text("not a distribution")
    for name in names:
        (root / "dist" / name).write_text(name)
    return {name: hashlib.sha256(name.encode()).hexdigest() for name in names}


def _with_hashes(hashes: dict[str, str]) -> RegistryLookup:
    return RegistryLookup("ok", ("1.4.0rc1",), hashes={"1.4.0rc1": hashes})


def test_local_files_match_the_index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hashes = _dist(tmp_path, WHEEL, SDIST)
    _answers(monkeypatch, _with_hashes({**hashes, "other.whl": "ab"}))
    result = verify_release(_repo(tmp_path), dist=tmp_path / "dist")
    assert result.status == "found"
    assert (
        result.message
        == "demo 1.4.0rc1 is on PyPI, and 2 local files match; only on the index: other.whl"
    )
    assert [(file.name, file.status) for file in result.files] == [
        (WHEEL, "same"),
        (SDIST, "same"),
        ("other.whl", "only-on-index"),
    ]


def test_a_missing_file_is_waited_for_and_another_content_is_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hashes = _dist(tmp_path, WHEEL, SDIST)
    config, naps = _repo(tmp_path), list[float]()

    def verify(*answers: RegistryLookup) -> release_verify.ReleaseVerifyResult:
        _answers(monkeypatch, *answers)
        naps.clear()
        return verify_release(
            config, dist=tmp_path / "dist", wait=60, clock=lambda: 0.0, sleep=naps.append
        )

    partial = _with_hashes({WHEEL: hashes[WHEEL]})
    assert (verify(partial, _with_hashes(hashes)).status, naps) == ("found", [5])
    wrong = verify(_with_hashes({**hashes, SDIST: "ab"}))
    assert (wrong.status, naps) == ("mismatch", [])
    assert wrong.message == f"demo 1.4.0rc1 on PyPI has other content: {SDIST}"
    _answers(monkeypatch, partial)
    missing = verify_release(config, dist=tmp_path / "dist")
    assert missing.status == "not-found"
    assert missing.message == f"demo 1.4.0rc1 on PyPI lacks: {SDIST}"


def test_files_that_cannot_be_compared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _answers(monkeypatch, FOUND)
    config = _repo(tmp_path)
    assert "cannot read" in verify_release(config, dist=tmp_path / "dist").message
    _dist(tmp_path)
    assert "holds no wheel or sdist" in verify_release(config, dist=tmp_path / "dist").message
    other = verify_release(config, dist=tmp_path / "dist", registry="npm", package="demo")
    assert (other.status, "only be compared on pypi" in other.message) == ("error", True)
    assert calls == []


def test_dist_from_the_command_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _dist(tmp_path, WHEEL)
    _repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    _answers(monkeypatch, _with_hashes({WHEEL: ""}))
    assert _run(["release", "verify", "--dist", "dist", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["files"][0]["status"] == "differs"


def test_files_only_on_the_index_are_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hashes = _dist(tmp_path, WHEEL)
    _repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    _answers(monkeypatch, _with_hashes({**hashes, SDIST: "ab"}))
    assert _run(["release", "verify", "--dist", "dist"]) == 0
    assert f"only on the index: {SDIST}" in " ".join(capsys.readouterr().out.split())

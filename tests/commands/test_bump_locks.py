"""Tests for keeping the ``.rrt/`` locks current across a bump (issue #221).

Every test drives the real ``rrt`` parser over a real git repository. The
fixture fingerprints three files that a bump rewrites: a pinned ``SKILL.md``
(drift lock), a pinned docstring (docs lock) and a generated asset (artifacts
lock).
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from repo_fixtures import init_git_repo, make_repo

from repo_release_tools import cli
from repo_release_tools.commands._bump_locks import BumpLocks
from repo_release_tools.config import load_or_autodetect_config
from repo_release_tools.state import (
    artifacts_lock_path,
    docs_lock_path,
    drift_lock_path,
)

SKILL = ".github/skills/x/SKILL.md"
DOCS, DRIFT, ARTIFACTS = (
    ".rrt/docs.lock.toml",
    ".rrt/drift.lock.toml",
    ".rrt/artifacts.lock.toml",
)
ALL_LOCKS = (DOCS, DRIFT, ARTIFACTS)

GENERATE = {
    DOCS: ["docs", "generate", "--format", "toml"],
    DRIFT: ["drift", "generate"],
    ARTIFACTS: ["artifacts", "--snapshot"],
}
CHECK = {
    DOCS: ["docs", "check"],
    DRIFT: ["drift", "check"],
    ARTIFACTS: ["artifacts", "--check", "--strict"],
}
FIX = {
    DOCS: "rrt docs generate --format toml",
    DRIFT: "rrt drift generate",
    ARTIFACTS: "rrt artifacts --snapshot",
}

ASSET_SCRIPT = (
    "from pathlib import Path\n"
    "Path('out.txt').write_text(Path('pyproject.toml').read_text(encoding='utf-8'),"
    " encoding='utf-8')\n"
)


def _pyproject(*, target_extra: str = "", docs_extra: str = "") -> str:
    """Return a config whose bump rewrites one file per lock."""
    return f"""[project]
name = "x"
version = "1.0.0"

[tool.rrt]
release_branch = "release/v{{version}}"
changelog_file = "CHANGELOG.md"

[[tool.rrt.version_targets]]
path = "pyproject.toml"
kind = "pep621"

[[tool.rrt.pin_targets]]
path = "{SKILL}"
pattern = '(tool@v)(\\d+\\.\\d+\\.\\d+)()'

[[tool.rrt.pin_targets]]
path = "src/mod.py"
pattern = '(tool@v)(\\d+\\.\\d+\\.\\d+)()'

[[tool.rrt.generated_assets]]
path = "out.txt"
command = ['{sys.executable}', "gen.py"]

[[tool.rrt.artifact_targets]]
path = "out.txt"
{target_extra}

[tool.rrt.docs]
extraction_mode = "implicit"
src_dir = "src"
{docs_extra}
"""


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout


def _rrt(monkeypatch: pytest.MonkeyPatch, root: Path, *argv: str) -> int:
    """Run the real CLI handler for *argv* inside *root*."""
    monkeypatch.chdir(root)
    args = cli.build_parser().parse_args(list(argv))
    return args.handler(args)


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Return a committed repository at 1.0.0 whose three locks are current."""
    return _build(tmp_path, monkeypatch, _pyproject())


def _build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pyproject: str,
    *,
    locks: tuple[str, ...] = ALL_LOCKS,
    gitignore: str = "",
) -> Path:
    make_repo(
        tmp_path,
        {
            "pyproject.toml": pyproject,
            "CHANGELOG.md": "# Changelog\n\n## [Unreleased]\n\n### Added\n- thing\n",
            SKILL: "uses: tool@v1.0.0\n",
            "src/mod.py": '"""Install tool@v1.0.0."""\n',
            "gen.py": ASSET_SCRIPT,
            "out.txt": pyproject,
            ".gitignore": gitignore,
        },
    )
    init_git_repo(tmp_path, branch="main")
    for lock in locks:
        assert _rrt(monkeypatch, tmp_path, *GENERATE[lock]) == 0
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "chore: seed")
    return tmp_path


def _commit_all(root: Path) -> None:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "chore: change")


def _lock_bytes(root: Path) -> dict[str, bytes]:
    return {lock: (root / lock).read_bytes() for lock in ALL_LOCKS if (root / lock).exists()}


def test_bump_keeps_every_lock_current_inside_the_commit(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    before = _lock_bytes(repo)

    assert _rrt(monkeypatch, repo, "bump", "patch") == 0

    out = capsys.readouterr().out
    committed = _git(repo, "show", "--name-only", "--pretty=format:", "HEAD").split()
    for lock in ALL_LOCKS:
        assert f"{lock} refreshed" in out
        assert lock in committed
        assert (repo / lock).read_bytes() != before[lock]
        assert _rrt(monkeypatch, repo, *CHECK[lock]) == 0
    assert _git(repo, "status", "--porcelain") == ""


def test_refreshed_docs_lock_is_what_docs_generate_writes(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Apart from timestamps a later ``rrt docs generate`` changes nothing."""
    _rrt(monkeypatch, repo, "bump", "patch")

    def stable() -> list[str]:
        lines = (repo / DOCS).read_text(encoding="utf-8").splitlines()
        return [line for line in lines if "_at = " not in line]

    refreshed = stable()
    _rrt(monkeypatch, repo, *GENERATE[DOCS])
    assert stable() == refreshed


def test_no_commit_leaves_refreshed_locks_staged(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _rrt(monkeypatch, repo, "bump", "patch", "--no-commit") == 0
    staged = _git(repo, "diff", "--cached", "--name-only").split()
    assert set(ALL_LOCKS) <= set(staged)
    assert _git(repo, "diff", "--name-only") == ""


@pytest.mark.parametrize("stale", ALL_LOCKS)
@pytest.mark.parametrize("dry_run", [False, True])
def test_lock_stale_before_the_bump_is_left_alone_with_its_fix(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stale: str,
    dry_run: bool,
) -> None:
    unrelated = {
        DOCS: ("src/other.py", '"""Other."""\n'),
        DRIFT: (".github/copilot-instructions.md", "hi\n"),
        ARTIFACTS: ("out.txt", "edited\n"),
    }
    path, text = unrelated[stale]
    (repo / path).write_text(text, encoding="utf-8")
    _commit_all(repo)
    before = _lock_bytes(repo)
    capsys.readouterr()

    assert _rrt(monkeypatch, repo, "bump", "patch", *(["--dry-run"] if dry_run else [])) == 0

    out = capsys.readouterr().out
    assert (repo / stale).read_bytes() == before[stale]
    assert f"{stale} was already stale before this bump" in out
    assert f"Fix: `{FIX[stale]}`" in out
    assert out.count("already stale") == 1


def test_stale_lock_healed_by_the_bump_gets_no_warning(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The bump writes exactly the content the lock already records."""
    skill = repo / SKILL
    skill.write_text("uses: tool@v1.0.1\n", encoding="utf-8")
    _rrt(monkeypatch, repo, *GENERATE[DRIFT])
    skill.write_text("uses: tool@v1.0.0\n", encoding="utf-8")
    _commit_all(repo)
    before = _lock_bytes(repo)
    capsys.readouterr()

    assert _rrt(monkeypatch, repo, "bump", "patch") == 0

    out = capsys.readouterr().out
    assert f"{DRIFT} is current" in out
    assert "already stale" not in out
    assert (repo / DRIFT).read_bytes() == before[DRIFT]


def test_missing_locks_are_not_created_and_nothing_is_printed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _build(tmp_path, monkeypatch, _pyproject(), locks=())
    assert _rrt(monkeypatch, repo, "bump", "patch") == 0
    assert not (repo / ".rrt").exists()
    assert ".rrt" not in capsys.readouterr().out


def test_artifacts_lock_without_targets_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pyproject = _pyproject().replace('[[tool.rrt.artifact_targets]]\npath = "out.txt"\n', "")
    repo = _build(tmp_path, monkeypatch, pyproject, locks=())
    artifacts_lock_path(repo).parent.mkdir()
    artifacts_lock_path(repo).write_text("not toml [", encoding="utf-8")
    locks = BumpLocks.measure(load_or_autodetect_config(repo), repo)
    group = load_or_autodetect_config(repo).resolve_group()
    assert locks.refresh(group, [], changelog=True, dry_run=False) == []


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(b"<<<<<<< HEAD\n", id="conflict_markers"),
        pytest.param(b"\xff\xfe", id="not_utf8"),
        pytest.param(b"sources = 3\n", id="wrong_shape"),
    ],
)
@pytest.mark.parametrize("dry_run", [False, True])
def test_unreadable_lock_warns_and_does_not_abort(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    content: bytes,
    dry_run: bool,
) -> None:
    (repo / DRIFT).write_bytes(content)
    _commit_all(repo)
    capsys.readouterr()

    assert _rrt(monkeypatch, repo, "bump", "patch", *(["--dry-run"] if dry_run else [])) == 0

    out = capsys.readouterr().out
    assert f"{DRIFT} was not refreshed" in out
    assert "`rrt drift check`" in out
    assert (repo / DRIFT).read_bytes() == content


def test_lock_path_that_is_a_directory_warns(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / DRIFT).unlink()
    (repo / DRIFT).mkdir()
    (repo / DRIFT / "keep").write_text("", encoding="utf-8")
    _commit_all(repo)
    assert _rrt(monkeypatch, repo, "bump", "patch") == 0
    assert f"{DRIFT} was not refreshed" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("lock", "source"),
    [(DRIFT, ".github/copilot-instructions.md"), (DOCS, "src/bad.py")],
)
def test_unreadable_source_before_the_bump_warns(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    lock: str,
    source: str,
) -> None:
    (repo / source).write_bytes(b"\xff\xfe")
    _commit_all(repo)
    assert _rrt(monkeypatch, repo, "bump", "patch") == 0
    assert f"{lock} was not refreshed" in capsys.readouterr().out


def test_source_that_becomes_unreadable_during_the_bump_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _build(tmp_path, monkeypatch, _pyproject())
    script = ASSET_SCRIPT + f"Path('{SKILL}').write_bytes(b'\\xff')\n"
    (repo / "gen.py").write_text(script, encoding="utf-8")
    _commit_all(repo)
    before = _lock_bytes(repo)
    assert _rrt(monkeypatch, repo, "bump", "patch") == 0
    assert f"{DRIFT} was not refreshed" in capsys.readouterr().out
    assert (repo / DRIFT).read_bytes() == before[DRIFT]


def test_failing_lock_write_warns_and_does_not_abort(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def refuse(*_args: object) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr("repo_release_tools.commands._bump_locks.write_lock", refuse)
    before = _lock_bytes(repo)
    assert _rrt(monkeypatch, repo, "bump", "patch") == 0
    out = capsys.readouterr().out
    assert f"{DRIFT} was not refreshed" in out
    assert "Permission denied" in out
    assert (repo / DRIFT).read_bytes() == before[DRIFT]


def test_no_update_skips_the_locks(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    before = _lock_bytes(repo)
    assert _rrt(monkeypatch, repo, "bump", "patch", "--no-update") == 0
    assert _lock_bytes(repo) == before
    assert ".rrt locks" not in capsys.readouterr().out


def test_dry_run_previews_and_writes_nothing(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    before = _lock_bytes(repo)
    capsys.readouterr()
    assert _rrt(monkeypatch, repo, "bump", "patch", "--dry-run") == 0
    out = capsys.readouterr().out
    for lock, source in ((DOCS, "src/mod.py"), (DRIFT, SKILL), (ARTIFACTS, "out.txt")):
        assert f"Would update {lock}: refresh if a fingerprint changes ({source})" in out
    assert _lock_bytes(repo) == before
    assert _git(repo, "status", "--porcelain") == ""


@pytest.mark.parametrize("extra", [[], ["--no-changelog"]])
def test_dry_run_counts_the_changelog_only_when_it_is_updated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra: list[str],
) -> None:
    pyproject = _pyproject().replace(
        'artifact_targets]]\npath = "out.txt"', 'artifact_targets]]\npath = "CHANGELOG.md"'
    )
    repo = _build(tmp_path, monkeypatch, pyproject, locks=(ARTIFACTS,))
    capsys.readouterr()
    assert _rrt(monkeypatch, repo, "bump", "patch", "--dry-run", *extra) == 0
    out = capsys.readouterr().out
    assert ("refresh if a fingerprint changes (CHANGELOG.md)" in out) is not bool(extra)
    assert (f"{ARTIFACTS} stays as it is" in out) is bool(extra)


@pytest.mark.parametrize(
    ("command", "fix"),
    [
        pytest.param(
            f"command = ['{sys.executable}', 'gen.py']",
            "run `rrt artifacts --regenerate`",
            id="with_command",
        ),
        pytest.param(
            "", "rebuild the outputs, then run `rrt artifacts --snapshot`", id="without_command"
        ),
    ],
)
@pytest.mark.parametrize("dry_run", [False, True])
def test_artifacts_lock_is_not_resnapshotted_when_inputs_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    fix: str,
    dry_run: bool,
) -> None:
    pyproject = _pyproject(target_extra=f'inputs = ["src/*.py"]\n{command}')
    repo = _build(tmp_path, monkeypatch, pyproject)
    before = _lock_bytes(repo)
    capsys.readouterr()

    assert _rrt(monkeypatch, repo, "bump", "patch", *(["--dry-run"] if dry_run else [])) == 0

    out = capsys.readouterr().out
    assert "changes the inputs of out.txt" in out
    assert fix in out
    assert (repo / ARTIFACTS).read_bytes() == before[ARTIFACTS]


def test_artifacts_lock_is_resnapshotted_when_inputs_stay_the_same(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _build(tmp_path, monkeypatch, _pyproject(target_extra='inputs = ["gen.py"]'))
    assert _rrt(monkeypatch, repo, "bump", "patch") == 0
    assert _rrt(monkeypatch, repo, *CHECK[ARTIFACTS]) == 0


def test_ignored_lock_is_refreshed_but_not_staged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``git add`` refuses ignored paths, which would abort the bump."""
    repo = _build(tmp_path, monkeypatch, _pyproject(), gitignore=".rrt/\n")
    assert _rrt(monkeypatch, repo, "bump", "patch") == 0
    assert _rrt(monkeypatch, repo, *CHECK[DRIFT]) == 0
    assert ".rrt" not in _git(repo, "ls-files")


def test_docs_lock_outside_the_repository_is_refreshed_but_not_staged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    outside = tmp_path / "outside.toml"
    root = tmp_path / "repo"
    root.mkdir()
    repo = _build(
        root, monkeypatch, _pyproject(docs_extra=f"lock_file = '{outside}'"), locks=(DOCS,)
    )
    before = outside.read_bytes()
    assert _rrt(monkeypatch, repo, "bump", "patch") == 0
    assert outside.read_bytes() != before
    assert f"{outside.as_posix()} refreshed" in capsys.readouterr().out


def test_docs_lock_is_refreshed_without_a_docs_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default docs settings apply, as they do for ``rrt docs check``."""
    pyproject = _pyproject().split("[tool.rrt.docs]")[0]
    repo = _build(tmp_path, monkeypatch, pyproject)
    assert _rrt(monkeypatch, repo, "bump", "patch") == 0
    assert _rrt(monkeypatch, repo, *CHECK[DOCS]) == 0


BATCH = f"""
[[tool.rrt.version_groups]]
name = "a"
release_branch = "release/a/v{{version}}"
changelog_file = "CHANGELOG.md"

  [[tool.rrt.version_groups.version_targets]]
  path = "a.json"
  kind = "package_json"

  [[tool.rrt.version_groups.pin_targets]]
  path = "{SKILL}"
  pattern = '(tool@v)(\\d+\\.\\d+\\.\\d+)()'

[[tool.rrt.version_groups]]
name = "b"
release_branch = "release/b/v{{version}}"
changelog_file = "CHANGELOG.md"

  [[tool.rrt.version_groups.version_targets]]
  path = "b.json"
  kind = "package_json"

  [[tool.rrt.version_groups.pin_targets]]
  path = "{SKILL}"
  pattern = '(other@v)(\\d+\\.\\d+\\.\\d+)()'
"""


def _batch_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    make_repo(
        tmp_path,
        {
            "pyproject.toml": BATCH,
            "a.json": '{"version": "1.0.0"}\n',
            "b.json": '{"version": "2.0.0"}\n',
            SKILL: "tool@v1.0.0 other@v2.0.0\n",
        },
    )
    init_git_repo(tmp_path, branch="main")
    _rrt(monkeypatch, tmp_path, *GENERATE[DRIFT])
    _commit_all(tmp_path)
    return tmp_path


def test_batch_refreshes_the_lock_in_every_group_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _batch_repo(tmp_path, monkeypatch)
    argv = ["bump", "patch", "--group", "a,b", "--no-changelog"]
    assert _rrt(monkeypatch, repo, *argv, "--base-branch", "main") == 0
    for branch in ("release/a/v1.0.1", "release/b/v2.0.1"):
        _git(repo, "checkout", "-q", branch)
        assert DRIFT in _git(repo, "show", "--name-only", "--pretty=format:", "HEAD").split()
        assert _rrt(monkeypatch, repo, *CHECK[DRIFT]) == 0


def test_batch_measures_after_the_base_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The start branch is current, the base is stale: no group may refresh."""
    repo = _batch_repo(tmp_path, monkeypatch)
    _git(repo, "branch", "start")
    (repo / ".github/copilot-instructions.md").write_text("new\n", encoding="utf-8")
    _commit_all(repo)
    _git(repo, "checkout", "-q", "start")
    before = _lock_bytes(repo)
    argv = ["bump", "patch", "--group", "a,b", "--no-changelog"]

    assert _rrt(monkeypatch, repo, *argv, "--base-branch", "main") == 0

    assert capsys.readouterr().out.count("already stale before this bump") == 2
    assert _lock_bytes(repo) == before


def test_single_bump_measures_after_the_base_checkout(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _git(repo, "branch", "start")
    (repo / ".github/copilot-instructions.md").write_text("new\n", encoding="utf-8")
    _commit_all(repo)
    _git(repo, "checkout", "-q", "start")
    assert _rrt(monkeypatch, repo, "bump", "patch", "--base-branch", "main") == 0
    assert f"{DRIFT} was already stale" in capsys.readouterr().out


@pytest.mark.parametrize("dry_run", [False, True])
def test_mcp_bump_refreshes_and_lists_the_locks(repo: Path, dry_run: bool) -> None:
    pytest.importorskip("fastmcp")
    from repo_release_tools.mcp.tools import version_tools

    tools: dict[str, Any] = {}

    class _Mcp:
        def tool(self, **_kwargs: Any) -> Any:
            return lambda fn: tools.setdefault(fn.__name__, fn)

    mcp: Any = _Mcp()
    version_tools.register(mcp)
    ctx = AsyncMock()
    ctx.lifespan_context = {"root": repo, "config": load_or_autodetect_config(repo)}
    before = _lock_bytes(repo)

    result = asyncio.run(tools["rrt_bump"](ctx, level="patch", dry_run=dry_run))

    assert result[0].error is None
    assert set(ALL_LOCKS) <= set(result[0].changed_paths)
    if dry_run:
        assert _lock_bytes(repo) == before
    else:
        committed = _git(repo, "show", "--name-only", "--pretty=format:", "HEAD").split()
        assert set(ALL_LOCKS) <= set(committed)


def test_lock_constants_match_state(tmp_path: Path) -> None:
    paths = (docs_lock_path(tmp_path), drift_lock_path(tmp_path), artifacts_lock_path(tmp_path))
    assert tuple(path.relative_to(tmp_path).as_posix() for path in paths) == ALL_LOCKS

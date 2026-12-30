from __future__ import annotations

import argparse
import pathlib

import pytest
from publish_fixtures import PublishRepo, isolate, run_git

from repo_release_tools.commands import git_backport
from repo_release_tools.config.model import PublishTarget, RrtConfig
from repo_release_tools.publish import service


def test_register_adds_git_backport_from_target_parser() -> None:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    git_sub = subparsers.add_parser("git")
    inner = git_sub.add_subparsers(dest="git_command", parser_class=type(git_sub))
    git_backport.register_backport(inner)

    args = parser.parse_args(["git", "backport-from-target", "demo", "--remote", "mirror"])

    assert args.command == "git"
    assert args.git_command == "backport-from-target"
    assert args.target == "demo"
    assert args.remote == "mirror"
    assert args.handler.__name__ == "cmd_backport_from_target"


def test_backport_requires_git_repository(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(git_backport.git, "is_git_repository", lambda root: False)
    args = argparse.Namespace(target="demo", remote=None, branch=None, base_ref=None, dry_run=False)
    assert git_backport.cmd_backport_from_target(args) == 1
    assert "is not inside a Git work tree" in capsys.readouterr().err


def test_backport_config_load_error_returns_1(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failed config load is classified and reported, not left to raise."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(git_backport.git, "is_git_repository", lambda root: True)
    monkeypatch.setattr(
        git_backport,
        "load_or_autodetect_config",
        lambda root: (_ for _ in ()).throw(FileNotFoundError("no config")),
    )
    args = argparse.Namespace(target="demo", remote=None, branch=None, base_ref=None, dry_run=False)
    assert git_backport.cmd_backport_from_target(args) == 1
    assert capsys.readouterr().err


def test_backport_rejects_unknown_config_target(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = RrtConfig(root=tmp_path, config_file=tmp_path / "pyproject.toml", version_groups=[])
    monkeypatch.setattr(git_backport, "load_or_autodetect_config", lambda root: config)
    monkeypatch.setattr(git_backport.git, "is_git_repository", lambda root: True)
    args = argparse.Namespace(
        target="missing", remote=None, branch=None, base_ref=None, dry_run=False
    )
    monkeypatch.chdir(tmp_path)
    assert git_backport.cmd_backport_from_target(args) == 1
    err = capsys.readouterr().err
    assert "No publish target named 'missing'" in err


def _config_with_demo_target(tmp_path: pathlib.Path) -> RrtConfig:
    return RrtConfig(
        root=tmp_path,
        config_file=tmp_path / "pyproject.toml",
        version_groups=[],
        publish_targets={"demo": PublishTarget(remote="mirror", branch="main")},
    )


def test_backport_rejects_base_ref_starting_with_dash(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config_with_demo_target(tmp_path)
    monkeypatch.setattr(git_backport, "load_or_autodetect_config", lambda root: config)
    monkeypatch.setattr(git_backport.git, "is_git_repository", lambda root: True)
    monkeypatch.setattr(git_backport.git, "current_branch", lambda root: "main")
    monkeypatch.setattr(git_backport.git, "run", lambda cmd, cwd, *, dry_run, label: "")

    args = argparse.Namespace(
        target="demo", remote=None, branch=None, base_ref="--force", dry_run=False
    )
    monkeypatch.chdir(tmp_path)
    assert git_backport.cmd_backport_from_target(args) == 1
    assert "must not start with '-'" in capsys.readouterr().err


def _args(**changes: object) -> argparse.Namespace:
    values = {"remote": None, "branch": None, "base_ref": None, "dry_run": False, **changes}
    return argparse.Namespace(target="mirror", **values)


@pytest.fixture
def repo(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> PublishRepo:
    isolate(tmp_path, monkeypatch)
    repo = PublishRepo(tmp_path)
    monkeypatch.chdir(repo.root)
    return repo


def _publish(repo: PublishRepo) -> str | None:
    return service.publish(repo.root, service.resolve_request(repo.root, target="mirror"))


def _clone(repo: PublishRepo) -> pathlib.Path:
    clone = repo.root.parent / "clone"
    run_git(repo.root.parent, "clone", "-q", str(repo.mirror), str(clone))
    run_git(clone, "config", "user.name", "Mia")
    run_git(clone, "config", "user.email", "mia@example.com")
    return clone


def _mirror_commit(clone: pathlib.Path, name: str, text: str, subject: str) -> str:
    (clone / name).write_text(text)
    run_git(clone, "add", "-A")
    run_git(clone, "commit", "-q", "-m", subject)
    run_git(clone, "push", "-q", "origin", "HEAD:main")
    return run_git(clone, "rev-parse", "HEAD")


def _pending(capsys: pytest.CaptureFixture[str], **changes: object) -> str:
    capsys.readouterr()
    assert git_backport.cmd_backport_from_target(_args(**changes)) == 0
    return capsys.readouterr().out


def test_the_snapshot_commit_itself_is_never_proposed(
    repo: PublishRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _publish(repo)
    out = _pending(capsys)
    assert "nothing to backport" in out
    assert "Snapshots, not listed for backport (1)" in out
    assert "cherry-pick" not in out


def test_commits_after_an_orphan_snapshot_are_listed_oldest_first(
    repo: PublishRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    _publish(repo)
    clone = _clone(repo)
    first = _mirror_commit(clone, "a.txt", "a\n", "fix a")
    second = _mirror_commit(clone, "b.txt", "b\n", "fix b")
    out = _pending(capsys)
    assert "Pending commits (2)" in out
    assert "git checkout -b backport/mirror main" in out
    pick = next(line for line in out.splitlines() if "cherry-pick" in line).split()
    assert first.startswith(pick[-2])
    assert second.startswith(pick[-1])
    assert "-x" in pick
    # The printed command works, and what it picked is not proposed again.
    repo.git("cherry-pick", "-x", *pick[-2:])
    assert "nothing to backport" in _pending(capsys)


def test_with_kept_history_only_new_work_is_listed(
    repo: PublishRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    repo.configure('history = "keep"')
    repo.commit()
    _publish(repo)
    clone = _clone(repo)
    fix = _mirror_commit(clone, "sub/open.txt", "fixed on the mirror\n", "fix open")
    # Picked with a conflict, so only the note of `cherry-pick -x` names the commit.
    repo.commit({"sub/open.txt": "fixed another way\n"})
    repo.git("commit", "-q", "--amend", "-m", f"fix open\n\n(cherry picked from commit {fix})")
    _publish(repo)
    out = _pending(capsys)
    assert "nothing to backport" in out
    assert "Snapshots, not listed for backport (2)" in out


def test_backport_reports_a_base_that_does_not_exist(
    repo: PublishRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    _publish(repo)
    assert git_backport.cmd_backport_from_target(_args(base_ref="nowhere")) == 1
    assert "nowhere" in capsys.readouterr().err


def test_backport_uses_the_given_remote_branch_and_base(
    repo: PublishRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    other = PublishRepo.bare(repo.root.parent / "other.git")
    repo.git("branch", "older")
    repo.commit({"new.txt": "new\n"})
    repo.git("push", "-q", str(other), "HEAD:refs/heads/next")
    out = _pending(capsys, remote=str(other), branch="next", base_ref="older")
    assert "Pending commits (1)" in out
    assert "git checkout -b backport/mirror older" in out


def test_backport_dry_run_skips_fetch_and_listing(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config_with_demo_target(tmp_path)
    monkeypatch.setattr(git_backport, "load_or_autodetect_config", lambda root: config)
    monkeypatch.setattr(git_backport.git, "is_git_repository", lambda root: True)
    monkeypatch.setattr(git_backport.git, "current_branch", lambda root: "main")

    run_calls: list[tuple[list[str], bool]] = []
    monkeypatch.setattr(
        git_backport.git,
        "run",
        lambda cmd, cwd, *, dry_run, label: run_calls.append((cmd, dry_run)) or "",
    )

    def _unexpected_capture(cmd: list[str], cwd: pathlib.Path) -> str:
        raise AssertionError("capture should not be called in dry-run mode")

    monkeypatch.setattr(git_backport.git, "capture", _unexpected_capture)

    args = argparse.Namespace(target="demo", remote=None, branch=None, base_ref=None, dry_run=True)
    monkeypatch.chdir(tmp_path)
    assert git_backport.cmd_backport_from_target(args) == 0
    assert run_calls == [(["git", "fetch", "mirror", "main"], True)]
    assert "[DRY RUN]" in capsys.readouterr().out

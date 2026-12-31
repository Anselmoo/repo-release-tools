"""``rrt_publish_review`` and ``rrt_publish_snapshot`` against real temporary repositories."""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastmcp", reason="[mcp] extra not installed")

from fastmcp import Client
from publish_fixtures import PublishRepo, isolate, run_git

from repo_release_tools.mcp.models import PublishReviewResult, PublishSnapshotResult
from repo_release_tools.mcp.server import create_server
from repo_release_tools.publish import service
from repo_release_tools.publish.approval import write_note
from repo_release_tools.publish.models import Approval
from repo_release_tools.workflow import git

pytestmark = pytest.mark.mcp

GATE = "require_approval = true"
RULE = """
[[tool.rrt.publish_targets.mirror.content_rules]]
name = "host"
pattern = 'internal\\.example\\.com'
"""
PUBLISH = {"dry_run": False, "confirm": True}


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    isolate(tmp_path, monkeypatch)


class Caller:
    """Call the tools of a real server and keep the warnings it sends."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._monkeypatch = monkeypatch
        self.warnings: list[str] = []

    def _call(self, root: Path, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self._monkeypatch.chdir(root)

        async def log(message: Any) -> None:
            if message.level == "warning":
                self.warnings.append(str(message.data))

        async def call() -> dict[str, Any]:
            async with Client(create_server(), log_handler=log) as client:
                result = await client.call_tool(tool, arguments)
                assert result.structured_content is not None
                return result.structured_content

        return asyncio.run(call())

    def publish(self, repo: PublishRepo, **arguments: Any) -> PublishSnapshotResult:
        """Call ``rrt_publish_snapshot``."""
        data = self._call(repo.root, "rrt_publish_snapshot", arguments)
        return PublishSnapshotResult.model_validate(data)

    def review(self, repo: PublishRepo, **arguments: Any) -> PublishReviewResult:
        """Call ``rrt_publish_review`` for the target ``mirror``."""
        data = self._call(repo.root, "rrt_publish_review", {"target": "mirror", **arguments})
        return PublishReviewResult.model_validate(data)


@pytest.fixture
def call(monkeypatch: pytest.MonkeyPatch) -> Caller:
    """Return a caller for the tools."""
    return Caller(monkeypatch)


def _approve(repo: PublishRepo, digest: str | None) -> None:
    """Record the note that a person would have written in a terminal."""
    commit = repo.git("rev-parse", "HEAD")
    write_note(repo.root, Approval(str(digest), commit, "mirror", "Ann", "note"))


# --- the gate ----------------------------------------------------------------


def test_review_and_publish_share_the_gate_and_cannot_approve(tmp_path: Path, call: Caller) -> None:
    repo = PublishRepo(tmp_path, gate=GATE, more=RULE)
    repo.commit({"docs/x.md": "internal.example.com\n"})
    review = call.review(repo)
    assert review.new == ["docs/x.md", "pyproject.toml", "sub/open.txt"]
    assert [(f.rule, f.path, f.line) for f in review.findings] == [("host", "docs/x.md", 1)]
    assert "internal.example.com" not in review.model_dump_json()
    assert (review.needs_approval, review.approved, review.error) == (True, False, None)
    assert "no approval recorded" in review.reasons[0]

    refused = call.publish(repo, target="mirror", **PUBLISH)
    assert refused.published is False
    assert "not approved" in str(refused.error)
    assert refused.review == review
    assert repo.published() == []

    _approve(repo, review.digest)
    assert call.review(repo).approved is True
    preview = call.publish(repo, target="mirror")
    assert (preview.published, preview.error) == (False, None)
    stale = call.publish(repo, target="mirror", expect_digest="0" * 64, **PUBLISH)
    assert "not approved" in str(stale.error)
    done = call.publish(repo, target="mirror", expect_digest=review.digest, **PUBLISH)
    assert (done.published, done.error, done.branch) == (True, None, "main")
    assert done.remote == str(repo.mirror)
    assert repo.published() == review.new


def test_a_reviewed_tree_is_published_as_it_is(tmp_path: Path, call: Caller) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    tree = repo.git("rev-parse", "HEAD:internal")
    refused = call.publish(repo, target="mirror", tree=tree, **PUBLISH)
    assert "not approved" in str(refused.error)
    _approve(repo, call.review(repo, tree=tree).digest)
    done = call.publish(repo, target="mirror", tree=tree, **PUBLISH)
    assert (done.published, done.error, done.excluded_paths) == (True, None, ())
    assert run_git(repo.mirror, "rev-parse", "main^{tree}") == tree


@pytest.mark.parametrize("arguments", [{}, {"target": "mirror"}])
def test_a_remote_cannot_replace_a_gated_target(
    tmp_path: Path, call: Caller, arguments: dict[str, str]
) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    result = call.publish(repo, remote=str(repo.mirror), **arguments, **PUBLISH)
    assert result.published is False
    assert "needs an approval" in str(result.error)
    assert repo.published() == []


def test_a_misspelled_gate_is_an_error(tmp_path: Path, call: Caller) -> None:
    repo = PublishRepo(tmp_path, gate="require_aproval = true")
    assert "unknown key" in str(call.publish(repo, remote=str(repo.mirror), **PUBLISH).error)
    assert "unknown key" in str(call.review(repo).error)
    assert repo.published() == []


def test_an_unreadable_mirror_is_an_error(tmp_path: Path, call: Caller) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    repo.mirror.rename(tmp_path / "gone")
    assert "Cannot read the mirror" in str(call.review(repo).error)
    assert "Cannot read the mirror" in str(call.publish(repo, target="mirror", **PUBLISH).error)


def test_review_is_marked_read_only() -> None:
    tool = asyncio.run(create_server().get_tool("rrt_publish_review"))
    assert tool is not None and tool.annotations is not None
    assert tool.annotations.model_dump(by_alias=True)["readOnlyHint"] is True


def test_names_that_are_not_utf8_survive_the_way_as_json(tmp_path: Path, call: Caller) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    (repo.root / "bad\udcff\u202e.txt").write_text("x")
    repo.commit()
    new = call.review(repo).new
    assert "bad\\udcff\\u202e.txt" in new
    assert json.dumps(new)


# --- without a gate -----------------------------------------------------------


def test_publish_by_remote_or_by_target(tmp_path: Path, call: Caller) -> None:
    repo = PublishRepo(tmp_path)
    before = repo.state()
    result = call.publish(repo, remote=str(repo.mirror), exclude=["internal/*"], **PUBLISH)
    assert (result.published, result.dry_run, result.error) == (True, False, None)
    assert result.excluded_paths == ("internal/geheim-ä.txt", "internal/plain.txt")
    assert result.review is None
    assert repo.published() == ["pyproject.toml", "sub/open.txt"]
    assert run_git(repo.mirror, "log", "--format=%s", "main") == "Initial commit"
    assert any("overwrites remote history" in text for text in call.warnings)

    named = call.publish(repo, target="mirror", branch="dev", message="Hello", **PUBLISH)
    assert named.published is True
    assert repo.published("dev") == ["pyproject.toml", "sub/open.txt"]
    assert run_git(repo.mirror, "log", "--format=%s", "dev") == "Hello"
    assert repo.state() == before


@pytest.mark.parametrize(
    "arguments", [{}, {"dry_run": True}, {"dry_run": False}, {"confirm": True}]
)
def test_one_signal_alone_only_previews(
    tmp_path: Path, call: Caller, monkeypatch: pytest.MonkeyPatch, arguments: dict[str, bool]
) -> None:
    repo = PublishRepo(tmp_path)
    monkeypatch.setattr(service, "publish", lambda *_: pytest.fail("must not publish"))
    result = call.publish(repo, remote=str(repo.mirror), **arguments)
    assert (result.published, result.dry_run, result.error) == (False, True, None)
    assert repo.published() == []


def test_the_primary_remote_is_refused_unless_another_one_is_primary(
    tmp_path: Path, call: Caller
) -> None:
    repo = PublishRepo(tmp_path)
    repo.git("remote", "add", "origin", str(repo.mirror))
    remotes = ("origin", str(repo.mirror))
    for remote in remotes:
        assert "same URL as origin" in str(call.publish(repo, remote=remote).error)
    config = (repo.root / "pyproject.toml").read_text()
    primary = '[tool.rrt]\nprimary_remote = "gitlab"\n\n[[tool.rrt.version_targets]]'
    repo.commit({"pyproject.toml": config.replace("[[tool.rrt.version_targets]]", primary)})
    for remote in remotes:
        assert call.publish(repo, remote=remote).error is None


def test_what_cannot_be_checked_is_refused(
    tmp_path: Path, call: Caller, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = PublishRepo(tmp_path)
    repo.write({"sub/open.txt": "draft\n"})
    assert "uncommitted changes" in str(call.publish(repo, target="mirror", **PUBLISH).error)
    assert call.publish(repo, target="mirror").error is None
    assert any("A real run would refuse" in text for text in call.warnings)
    repo.commit()
    (repo.root / ".git" / "rebase-merge").mkdir()
    assert "rebase is in progress" in str(call.publish(repo, target="mirror").error)
    (repo.root / ".git" / "rebase-merge").rmdir()
    monkeypatch.setattr(git, "tracked_paths", lambda root: None)
    assert "Cannot list" in str(call.publish(repo, target="mirror").error)
    assert repo.published() == []


def test_a_failed_push_is_reported_without_credentials(tmp_path: Path, call: Caller) -> None:
    repo = PublishRepo(tmp_path)
    before = repo.state()
    url = f"file://bob:s3cret@localhost{tmp_path}/missing.git"
    result = call.publish(repo, remote=url, **PUBLISH)
    assert result.published is False
    assert "git push failed" in str(result.error)
    assert "s3cret" not in result.model_dump_json()
    assert repo.state() == before


def test_outside_a_repository(tmp_path: Path, call: Caller) -> None:
    repo = PublishRepo(tmp_path)
    shutil.rmtree(repo.root / ".git")
    assert "not inside a Git work tree" in str(call.publish(repo, target="mirror").error)
    assert "not inside a Git work tree" in str(call.review(repo).error)


# --- kept history, trees and commits -------------------------------------------


def test_a_kept_history_grows_and_names_mirror_only_commits(tmp_path: Path, call: Caller) -> None:
    repo = PublishRepo(tmp_path, gate='history = "keep"')
    assert call.publish(repo, target="mirror", **PUBLISH).published is True
    assert call.warnings == []
    again = call.publish(repo, target="mirror", **PUBLISH)
    assert (again.published, again.up_to_date, again.error) == (False, True, None)
    clone = tmp_path / "clone"
    run_git(tmp_path, "clone", "-q", str(repo.mirror), str(clone))
    who = ("-c", "user.name=B", "-c", "user.email=b@example.com")
    run_git(clone, *who, "commit", "-q", "--allow-empty", "-m", "made on the mirror")
    run_git(clone, "push", "-q", "origin", "main")
    preview = call.publish(repo, target="mirror")
    assert [entry.split(" ", 1)[1] for entry in preview.mirror_only_commits] == [
        "made on the mirror"
    ]


def test_review_of_a_tree_and_of_a_commit(tmp_path: Path, call: Caller) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    commit = repo.commit({"new.txt": "x"})
    one = call.review(repo, commit=commit)
    assert (one.kind, one.commit, one.new) == ("commit", commit, ["new.txt"])
    assert one.open_files == ["new.txt"]
    tree = call.review(repo, tree="HEAD:sub")
    assert (tree.kind, tree.new) == ("tree", ["open.txt"])
    assert "not both" in str(call.review(repo, tree="HEAD", commit="HEAD").error)

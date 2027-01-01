"""``rrt git publish-review`` and ``publish-snapshot`` against real temporary repositories."""

from __future__ import annotations

import io
import json
import re
import stat
import subprocess
import tomllib
from collections.abc import Callable
from dataclasses import replace
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, NamedTuple
from urllib.request import Request

import pytest
from publish_fixtures import CONFIRM, PublishRepo, isolate, run_git

from repo_release_tools import cli
from repo_release_tools.commands import _publish_render, publish_review
from repo_release_tools.config import load_config
from repo_release_tools.publish import approval, service, snapshot
from repo_release_tools.publish.models import Finding, PublishReviewError
from repo_release_tools.sync import github
from repo_release_tools.workflow import git

GATE = "require_approval = true"
RULE = """
[[tool.rrt.publish_targets.mirror.content_rules]]
name = "host"
pattern = 'internal\\.example\\.com'
"""
SECRET = "see internal.example.com\n"


class Result(NamedTuple):
    """Exit code and output of one command."""

    code: int
    out: str
    err: str


Run = Callable[..., Result]


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    isolate(tmp_path, monkeypatch)


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Run:
    """Run ``rrt git <arguments>`` in a directory through the real parser and handler."""

    def _run(cwd: Path, *argv: str) -> Result:
        monkeypatch.chdir(cwd)
        args = cli.build_parser().parse_args(["git", *argv])
        capsys.readouterr()
        code = args.handler(args)
        return Result(code, *capsys.readouterr())

    return _run


class Tty(io.StringIO):
    """A text stream that claims to be a terminal."""

    def isatty(self) -> bool:
        """Return true."""
        return True


def _review(run: Run, repo: PublishRepo, *argv: str) -> dict[str, Any]:
    return json.loads(run(repo.root, "publish-review", "mirror", "--json", *argv).out)


def _approve(run: Run, repo: PublishRepo, *argv: str, answer: str | None = None) -> tuple[int, str]:
    """Approve HEAD as a person at a terminal would. Return exit code and what was shown."""
    if answer is None:
        subject = argv[: argv.index("--file")] if "--file" in argv else argv
        answer = _review(run, repo, *subject)["digest"][:8]
    shown = Tty()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("sys.stdin", Tty(f"{answer}\n"))
        patch.setattr("sys.stdout", shown)
        code = run(repo.root, "publish-review", "mirror", "--approve", "HEAD", *argv).code
    return code, shown.getvalue()


def _publish(run: Run, repo: PublishRepo, *argv: str) -> Result:
    return run(repo.root, "publish-snapshot", "mirror", CONFIRM, *argv)


def _published_once(run: Run, repo: PublishRepo) -> None:
    """Approve and publish the first snapshot."""
    assert _approve(run, repo)[0] == 0
    assert _publish(run, repo).code == 0


# --- acceptance criteria of issue #332 ---------------------------------------


def test_ac1_publish_without_a_needed_approval_names_files_and_findings(
    tmp_path: Path, run: Run
) -> None:
    repo = PublishRepo(tmp_path, gate=GATE, more=RULE)
    repo.commit({"docs/new.md": f"one\n{SECRET}"})
    result = _publish(run, repo)
    assert result.code == 1
    assert "not approved" in result.err
    assert "rrt git publish-review mirror" in result.err
    for text in ("docs/new.md", "sub/open.txt", "host: docs/new.md:2", "no approval recorded"):
        assert text in result.out
    assert "internal.example.com" not in result.out + result.err
    assert repo.published() == []


def test_ac2_a_clean_change_of_a_public_file_passes_without_approval(
    tmp_path: Path, run: Run
) -> None:
    repo = PublishRepo(tmp_path, gate=GATE, more=RULE)
    _published_once(run, repo)
    repo.commit({"sub/open.txt": "changed\n"})
    result = _publish(run, repo)
    assert result.code == 0
    assert "No approval needed" in result.out
    assert run_git(repo.mirror, "show", "main:sub/open.txt") == "changed"
    assert run_git(repo.mirror, "rev-list", "--count", "main") == "1"

    repo.commit({"sub/open.txt": SECRET})
    refused = _publish(run, repo)
    assert refused.code == 1
    assert "host: sub/open.txt:1" in refused.out


def test_ac3_an_approval_counts_for_one_commit_and_one_target(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    other = PublishRepo.bare(tmp_path / "other.git")
    repo.configure(
        GATE,
        f'[tool.rrt.publish_targets.other]\nremote = "{other.as_posix()}"\n'
        'require_approval = true\nexclude = ["internal/*"]',
    )
    repo.commit()
    assert _approve(run, repo)[0] == 0
    assert run(repo.root, "publish-snapshot", "other", CONFIRM).code == 1
    assert run_git(other, "for-each-ref") == ""

    repo.git("commit", "-q", "--allow-empty", "-m", "same tree, other commit")
    assert _publish(run, repo).code == 1
    assert repo.published() == []


def test_ac4_an_unreadable_mirror_or_an_invalid_rule_stops(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    repo.mirror.rename(tmp_path / "gone.git")
    assert run(repo.root, "publish-review", "mirror").code == 3
    refused = _publish(run, repo)
    assert refused.code == 1
    assert "Cannot read the mirror" in refused.err
    assert run(repo.root, "publish-snapshot", "mirror", "--dry-run").code == 1

    (tmp_path / "gone.git").rename(repo.mirror)
    repo.configure(GATE, RULE.replace("internal", "("))
    repo.commit()
    for command in (("publish-review", "mirror"), ("publish-snapshot", "mirror", CONFIRM)):
        result = run(repo.root, *command)
        assert result.code == 1
        assert "invalid pattern" in result.err
    assert repo.published() == []


def test_ac5_the_first_publish_lists_every_file_as_new(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    data = _review(run, repo)
    assert data["new"] == ["pyproject.toml", "sub/open.txt"]
    assert data["needs_approval"] is True
    assert data["approved"] is False
    assert data["changed"] == data["removed"] == data["unchecked"] == data["findings"] == []


class _Links(HTMLParser):
    """Collect everything in a page that could load something."""

    def __init__(self) -> None:
        super().__init__()
        self.loading: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Record scripts, links and sources."""
        if tag in ("script", "link", "img", "iframe") or {"src", "href"} & {a for a, _ in attrs}:
            self.loading.append(tag)


def test_ac6_the_page_is_self_contained_and_a_template_can_replace_it(
    tmp_path: Path, run: Run
) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    page = Path(_review(run, repo)["page"])
    parser = _Links()
    parser.feed(page.read_text(encoding="utf-8"))
    assert parser.loading == []

    repo.configure(f'{GATE}\nreview_template = "internal/review.html"')
    repo.commit({"internal/review.html": "<h1>OURS</h1>$digest$decisions"})
    data = _review(run, repo)
    text = Path(data["page"]).read_text(encoding="utf-8")
    assert text.startswith(f"<h1>OURS</h1>{data['digest']}")
    assert "sub/open.txt" in text

    repo.commit({"internal/review.html": "$digest"})
    assert "$decisions" in run(repo.root, "publish-review", "mirror").err
    repo.commit({"internal/review.html": b"\xff"})
    assert "Cannot read the review template" in run(repo.root, "publish-review", "mirror").err


def test_ac7_file_content_is_escaped_on_the_page(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    repo.commit({"evil.md": "<script>alert(1)</script>\n"})
    text = Path(_review(run, repo)["page"]).read_text(encoding="utf-8")
    assert "<script" not in text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in text


def test_ac8_without_the_gate_a_publish_needs_no_approval(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path)
    result = _publish(run, repo)
    assert result.code == 0
    assert "approv" not in result.out.lower()
    assert repo.published() == ["pyproject.toml", "sub/open.txt"]
    log = run_git(repo.mirror, "log", "--format=%an|%s|%P", "main")
    assert log == "Tester|Initial commit|"
    assert repo.git("for-each-ref", "refs/rrt") == ""


# --- the gate end to end ------------------------------------------------------


def test_nothing_local_changes_when_a_snapshot_is_published(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    repo.write({"untracked.txt": "mine\n"})
    before = repo.state()
    _published_once(run, repo)
    assert repo.state() == before
    assert (repo.root / "internal" / "plain.txt").read_text() == "private\n"


@pytest.mark.parametrize("gate", ["", GATE])
def test_a_commit_hook_cannot_add_a_file(tmp_path: Path, run: Run, gate: str) -> None:
    repo = PublishRepo(tmp_path, gate=gate)
    hook = repo.root / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho x > smuggled.txt\ngit add smuggled.txt\n")
    hook.chmod(0o755)
    if gate:
        _published_once(run, repo)
    else:
        assert _publish(run, repo).code == 0
    assert repo.published() == ["pyproject.toml", "sub/open.txt"]
    assert not (repo.root / "smuggled.txt").exists()


@pytest.mark.parametrize("gate", ["", GATE])
def test_the_pre_push_hook_still_runs(tmp_path: Path, run: Run, gate: str) -> None:
    """git-lfs uploads its files there."""
    repo = PublishRepo(tmp_path, gate=gate)
    if gate:
        assert _approve(run, repo)[0] == 0
    hook = repo.root / ".git" / "hooks" / "pre-push"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho stopped by hook >&2\nexit 1\n")
    hook.chmod(0o755)
    result = _publish(run, repo)
    assert result.code == 1
    assert "stopped by hook" in result.err
    assert repo.published() == []


def _move_mirror(repo: PublishRepo) -> str:
    """Let someone else push to the mirror. Return the new commit."""
    commit = repo.git("commit-tree", "-m", "other", "HEAD:sub")
    repo.git("push", "-q", "--force", str(repo.mirror), f"{commit}:refs/heads/main")
    return commit


@pytest.mark.parametrize("first", [True, False])
def test_a_mirror_that_moves_before_the_push_is_not_overwritten(
    tmp_path: Path, run: Run, monkeypatch: pytest.MonkeyPatch, first: bool
) -> None:
    """The lease holds for an empty mirror as well as for a published one."""
    repo = PublishRepo(tmp_path, gate=GATE)
    if not first:
        _published_once(run, repo)
        repo.commit({"sub/open.txt": "changed\n"})
    else:
        assert _approve(run, repo)[0] == 0
    moved: list[str] = []
    push = snapshot.push_snapshot

    def late(*args: Any, **kwargs: Any) -> None:
        moved.append(_move_mirror(repo))
        push(*args, **kwargs)

    monkeypatch.setattr(service, "push_snapshot", late)
    result = _publish(run, repo)
    assert result.code == 1
    assert "The mirror changed since the review" in result.err
    assert run_git(repo.mirror, "rev-parse", "main") == moved[0]


def test_a_mirror_that_moves_after_the_approval_needs_a_new_one(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    assert _approve(run, repo)[0] == 0
    commit = _move_mirror(repo)
    result = _publish(run, repo)
    assert result.code == 1
    assert "for another target, commit or review result" in result.out
    assert run_git(repo.mirror, "rev-parse", "main") == commit


def test_a_changed_message_or_exclude_needs_a_new_approval(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    code, shown = _approve(run, repo, "--message", "Hello you", "--exclude", "x*")
    assert code == 0
    command = f"rrt git publish-snapshot mirror --message 'Hello you' --exclude 'x*' {CONFIRM}"
    assert command in shown
    assert _publish(run, repo).code == 1
    other = _publish(run, repo, "--message", "Hi", "--exclude", "x*")
    assert "rrt git publish-review mirror --message Hi --exclude 'x*'" in " ".join(
        other.err.split()
    )
    assert _publish(run, repo, "--message", "Hello you", "--exclude", "x*").code == 0
    assert run_git(repo.mirror, "log", "--format=%s", "main") == "Hello you"


@pytest.mark.parametrize("target", [None, "open", "alias"])
def test_a_gated_mirror_has_no_way_around(tmp_path: Path, run: Run, target: str | None) -> None:
    """Neither a bare remote nor another target reaches a mirror that needs an approval."""
    repo = PublishRepo(tmp_path)
    url = repo.mirror.as_posix()
    repo.git("remote", "add", "public", url)
    repo.configure(
        GATE,
        f'[tool.rrt.publish_targets.open]\nremote = "{tmp_path.as_posix()}/open.git"\n'
        '[tool.rrt.publish_targets.alias]\nremote = "public"',
    )
    repo.commit()
    PublishRepo.bare(tmp_path / "open.git")
    named = [target] if target else []
    remotes = [[]] if target == "alias" else [["--remote", url], ["--remote", "public"]]
    for remote in remotes:
        result = run(repo.root, "publish-snapshot", *named, *remote, CONFIRM)
        assert result.code == 1
        assert "mirror" in result.err and "needs an approval" in " ".join(result.err.split())
        assert ("Name a publish target" in result.err) is (target is None)
    assert repo.published() == []
    replaced = _publish(run, repo, "--remote", f"{tmp_path.as_posix()}/open.git")
    assert replaced.code == 1
    assert "cannot be replaced" in replaced.err
    assert run(repo.root, "publish-snapshot", "open", CONFIRM).code == 0
    for alias in ("public", url.replace("mirror.git", "MIRROR.git")):
        repo.git("remote", "set-url", "public", url if alias == "public" else alias)
        other = run(repo.root, "publish-snapshot", "alias", "--branch", "dev", CONFIRM)
        assert other.code == 1
        assert "same repository as 'mirror'" in " ".join(other.err.split())
    assert run_git(repo.mirror, "for-each-ref") == ""


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ("require_aproval = true", "unknown key.*require_aproval"),
        ("Require-Approval = true", "unknown key.*Require-Approval"),
        ('approval_source = ["note"]', "unknown key.*approval_source"),
        ('approval_sources = ["note"]\nexcludes = ["x"]', "unknown key.*excludes"),
        ('require_approval = "yes"', "must be true or false"),
    ],
)
def test_a_misspelled_gate_is_an_error(tmp_path: Path, run: Run, config: str, message: str) -> None:
    repo = PublishRepo(tmp_path, gate=config)
    for argv in (["mirror"], ["--remote", str(repo.mirror)]):
        result = run(repo.root, "publish-snapshot", *argv, CONFIRM)
        assert result.code == 1
        assert re.search(message, result.err)
    assert repo.published() == []


def test_a_mirror_equal_to_the_primary_push_url_is_refused(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    origin = PublishRepo.bare(tmp_path / "origin.git")
    repo.git("remote", "add", "origin", str(origin))
    repo.git("remote", "add", "public", str(repo.mirror))
    repo.git("remote", "set-url", "--push", "public", str(origin))
    repo.write(
        {
            "pyproject.toml": (repo.root / "pyproject.toml")
            .read_text()
            .replace(repo.mirror.as_posix(), "public")
        }
    )
    repo.commit()
    for command in ("publish-review", "publish-snapshot"):
        result = run(repo.root, command, "mirror")
        assert result.code == 1
        assert "same URL as origin" in result.err


# --- exceptions and unchecked files -------------------------------------------


def test_the_printed_exception_accepts_the_finding(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=GATE, more=RULE)
    _published_once(run, repo)
    repo.commit({"sub/open.txt": f"{SECRET}{SECRET}"})
    shown = run(repo.root, "publish-review", "mirror").out
    block = shown[shown.index("[[tool.rrt") :]
    assert block.count("[[tool.rrt") == 1
    repo.configure(GATE, RULE + block)
    repo.commit()
    data = _review(run, repo)
    assert data["needs_approval"] is False
    assert [(f["path"], f["line"]) for f in data["excepted"]] == [
        ("sub/open.txt", 1),
        ("sub/open.txt", 2),
    ]
    assert "say why" in data["excepted"][0]["reason"]
    assert "Excepted findings (2)" in _publish(run, repo).out


def test_exception_blocks_are_valid_toml_for_any_name() -> None:
    names = ['a"b\\c', "tab\there", "\u202egnp.exe", "\U000e0101", "ä.txt", "\x7f"]
    findings = [Finding("r", name, 1, "x", "0" * 16) for name in (*names, "bad\udcff")]
    text = _publish_render.exception_blocks("my target", findings)
    entries = tomllib.loads(text)["tool"]["rrt"]["publish_targets"]["my target"]["exceptions"]
    assert [entry["path"] for entry in entries] == names
    assert "\u202e" not in text


def test_a_changed_binary_needs_an_approval(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    repo.commit({"logo.bin": b"\0one"})
    _published_once(run, repo)
    repo.commit({"logo.bin": b"\0two"})
    data = _review(run, repo)
    assert (data["new"], data["changed"], data["unchecked"]) == ([], ["logo.bin"], ["logo.bin"])
    assert "Not checked (1)" in _publish(run, repo).out


# --- publish-review -------------------------------------------------------------


def test_review_output_never_shows_the_match_or_the_digest(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=GATE, more=RULE)
    commit = repo.commit({"docs/a\x1b[2J.md": SECRET})
    result = run(repo.root, "publish-review", "mirror")
    assert result.code == 1
    assert "internal.example.com" not in result.out
    assert "\x1b[2J" not in result.out
    data = _review(run, repo)
    assert data["digest"][:8] not in result.out
    assert f"publish-review mirror --approve {commit}" in result.out
    assert data["findings"][0].keys() == {"rule", "path", "line", "fingerprint"}
    assert "internal.example.com" in Path(data["page"]).read_text()


def test_the_page_lies_in_the_git_directory_for_the_owner_only(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    page = Path(_review(run, repo)["page"])
    assert page == repo.root / ".git" / "rrt" / "publish-review-mirror.html"
    assert stat.S_IMODE(page.stat().st_mode) == 0o600
    page.chmod(0o644)
    _review(run, repo)
    assert stat.S_IMODE(page.stat().st_mode) == 0o600
    assert [entry.name for entry in page.parent.iterdir()] == [page.name]


def test_output_must_not_become_part_of_a_snapshot(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    repo.commit({".gitignore": "build/\n"})
    refused = run(repo.root / "sub", "publish-review", "mirror", "--output", "page.html")
    assert refused.code == 1
    assert "not ignored" in refused.err
    outside = str(tmp_path / "new" / "page.html")
    for output in ("build/page.html", ".git/page.html", outside):
        assert _review(run, repo, "--output", output)["page"] == str((repo.root / output).resolve())
        assert (repo.root / output).is_file()
    unwritable = run(repo.root, "publish-review", "mirror", "--output", str(tmp_path))
    assert unwritable.code == 1
    assert "Cannot write the review page" in unwritable.err


def test_an_ungated_target_can_be_reviewed_but_not_approved(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path)
    result = run(repo.root, "publish-review", "mirror")
    assert result.code == 0
    assert "requires no approval" in result.out
    assert _review(run, repo)["needs_approval"] is False
    code, _ = _approve(run, repo)
    assert code == 1


def test_review_of_uncommitted_changes_covers_the_commit_only(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    repo.write({"sub/open.txt": "draft\n"})
    result = run(repo.root, "publish-review", "mirror")
    assert "covers the last commit only" in result.err
    page = repo.root / ".git" / "rrt" / "publish-review-mirror.html"
    assert "draft" not in page.read_text()


def test_unknown_target_and_missing_configuration(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    assert "No publish target named 'nope'" in run(repo.root, "publish-review", "nope").err
    outside = run(tmp_path, "publish-review", "mirror")
    assert (outside.code, "not inside a Git work tree" in outside.err) == (1, True)
    (repo.root / "pyproject.toml").unlink()
    missing = run(repo.root / "sub", "publish-review", "mirror")
    assert missing.code == 1
    assert missing.err


# --- approve ----------------------------------------------------------------------


def test_the_approval_is_recorded_with_name_and_shared_by_a_push(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    code, shown = _approve(run, repo)
    assert code == 0
    page = str(repo.root / ".git" / "rrt" / "publish-review-mirror.html")
    assert shown.index(page) < shown.index("sub/open.txt") < shown.index("To approve, type")
    assert "git push origin refs/notes/rrt/publish-approvals" in shown
    (noted,) = approval.read_notes(repo.root, repo.git("rev-parse", "HEAD"))
    assert (noted.approver, noted.source) == ("Tester <t@example.com>", "note")
    assert _review(run, repo)["approved"] is True
    again = run(repo.root, "publish-review", "mirror", "--approve", "HEAD")
    assert again.code == 0
    assert "Approved by Tester <t@example.com> (note)" in again.out


def test_a_wrong_answer_records_nothing(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    code, shown = _approve(run, repo, answer="00000000")
    assert code == 1
    assert "Not approved" in shown
    assert approval.read_notes(repo.root, repo.git("rev-parse", "HEAD")) == ()


def test_no_terminal_no_approval(tmp_path: Path, run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    monkeypatch.setattr("sys.stdin", io.StringIO("x\n"))
    result = run(repo.root, "publish-review", "mirror", "--approve", "HEAD")
    assert result.code == 1
    assert "person at a terminal" in result.err


def test_only_the_commit_that_would_be_published_can_be_approved(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    repo.commit({"sub/open.txt": "two\n"})
    for commit in ("HEAD~1", "no-such-ref", "-x"):
        result = run(repo.root, "publish-review", "mirror", f"--approve={commit}")
        assert result.code == 1
        assert "is not the commit that would be published" in result.err


def test_a_target_without_the_note_source_refuses_the_terminal(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=f'{GATE}\napproval_sources = ["gitlab"]')
    result = run(repo.root, "publish-review", "mirror", "--approve", "HEAD")
    assert result.code == 1
    assert "'note' is not in its approval_sources" in result.err


def test_an_approver_needs_a_name(tmp_path: Path) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    repo.git("config", "--unset", "user.name")
    assert publish_review._approver(repo.root) == ""


# --- approvals from CI ------------------------------------------------------------


def _gitlab(monkeypatch: pytest.MonkeyPatch, commit: str) -> None:
    for name, value in {
        "CI": "true",
        "GITLAB_CI": "true",
        "CI_COMMIT_SHA": commit,
        "CI_JOB_MANUAL": "true",
        "CI_COMMIT_REF_PROTECTED": "true",
        "GITLAB_USER_LOGIN": "ann",
    }.items():
        monkeypatch.setenv(name, value)


def test_a_manual_gitlab_job_approves_the_reviewed_digest_only(
    tmp_path: Path, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = PublishRepo(tmp_path, gate=f'{GATE}\napproval_sources = ["gitlab"]')
    digest = _review(run, repo)["digest"]
    _gitlab(monkeypatch, repo.git("rev-parse", "HEAD"))
    assert "no expected digest" in _publish(run, repo).out
    wrong = _publish(run, repo, "--expect-digest", "0" * 64)
    assert wrong.code == 1
    assert "differs from the reviewed one" in wrong.out
    assert repo.published() == []
    result = _publish(run, repo, "--expect-digest", digest)
    assert result.code == 0
    assert "Approved by ann (gitlab)" in result.out


def test_a_protected_github_environment_approves(
    tmp_path: Path, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = PublishRepo(tmp_path, gate=f'{GATE}\napproval_sources = ["note", "github"]')
    digest = _review(run, repo)["digest"]
    for name, value in {
        "GITHUB_ACTIONS": "true",
        "GITHUB_SHA": repo.git("rev-parse", "HEAD"),
        "GITHUB_RUN_ID": "7",
        "GITHUB_REPOSITORY": "acme/source",
        "GITHUB_TOKEN": "t",
    }.items():
        monkeypatch.setenv(name, value)
    entry = {
        "state": "approved",
        "environments": [{"name": "publish"}],
        "user": {"login": "ann", "type": "User"},
        "comment": "",
    }
    asked: list[str] = []

    def fetch_json(request: Request, **_: object) -> Any:
        asked.append(request.full_url)
        return [entry]

    monkeypatch.setattr(github, "fetch_json", fetch_json)
    assert _publish(run, repo).code == 1
    assert asked == []
    result = _publish(run, repo, "--expect-digest", digest)
    assert result.code == 0
    assert "Approved by ann (github)" in result.out
    assert "acme/source/actions/runs/7/approvals" in asked[0]


def test_an_expected_digest_must_match_even_when_nothing_is_to_decide(
    tmp_path: Path, run: Run
) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    _published_once(run, repo)
    repo.commit({"sub/open.txt": "changed\n"})
    assert _publish(run, repo, "--expect-digest", "0" * 64).code == 1
    assert _publish(run, repo, "--expect-digest", _review(run, repo)["digest"]).code == 0


def test_an_expected_digest_without_a_gate_is_refused(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path)
    result = _publish(run, repo, "--expect-digest", "0" * 64)
    assert result.code == 1
    assert "require_approval" in result.err
    assert repo.published() == []


# --- publish-snapshot, with and without a gate ------------------------------------


@pytest.mark.parametrize("start", [".", "sub"])
def test_excludes_hold_for_unusual_names_and_from_a_subdirectory(
    tmp_path: Path, run: Run, start: str
) -> None:
    repo = PublishRepo(tmp_path)
    result = run(repo.root / start, "publish-snapshot", "mirror", CONFIRM, "--exclude", "pypro*")
    assert result.code == 0
    assert repo.published() == ["sub/open.txt"]


@pytest.mark.parametrize("gate", ["", GATE])
def test_preview_pushes_nothing_and_says_what_a_push_would_do(
    tmp_path: Path, run: Run, gate: str
) -> None:
    repo = PublishRepo(tmp_path, gate=gate)
    before = repo.state()
    for argv in ([], ["--dry-run"], ["--dry-run", CONFIRM]):
        result = run(repo.root, "publish-snapshot", "mirror", *argv)
        assert result.code == 0
        assert "[DRY RUN]" in result.out
        assert "nothing was pushed" in result.out
        assert ("Refusing to push without" in result.out) is (CONFIRM not in argv)
        assert "Would leave out internal/plain.txt" in result.out
        lease = "--force-with-lease=refs/heads/main:" if gate else "--force"
        assert f"git push {lease} -- {repo.mirror}" in result.out
        assert ("Not approved" in result.out) is bool(gate)
    assert repo.published() == []
    assert repo.state() == before


def test_a_gated_preview_shows_the_approval(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    assert _approve(run, repo)[0] == 0
    result = run(repo.root, "publish-snapshot", "mirror", "--dry-run")
    assert result.code == 0
    assert "Approved by Tester" in result.out


@pytest.mark.parametrize("gate", ["", GATE])
def test_uncommitted_changes_are_refused_and_kept(tmp_path: Path, run: Run, gate: str) -> None:
    repo = PublishRepo(tmp_path, gate=gate)
    draft = repo.root / "sub" / "open.txt"
    draft.write_text("uncommitted\n")
    result = _publish(run, repo)
    assert result.code == 1
    assert "uncommitted changes" in result.err
    preview = run(repo.root, "publish-snapshot", "mirror", "--dry-run")
    assert preview.code == 0
    assert "A real run would refuse" in preview.out
    assert draft.read_text() == "uncommitted\n"
    assert repo.published() == []


def test_untracked_files_stay_private_and_do_not_block(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path)
    repo.write({"notes.txt": "untracked\n"})
    assert _publish(run, repo).code == 0
    assert "notes.txt" not in repo.published()
    assert (repo.root / "notes.txt").exists()


@pytest.mark.parametrize("argv", [[CONFIRM], ["--dry-run"]])
def test_an_unreadable_file_list_stops(
    tmp_path: Path, run: Run, monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    """Without the list the excludes cannot be applied, so nothing may be pushed."""
    repo = PublishRepo(tmp_path)
    monkeypatch.setattr(git, "tracked_paths", lambda root: None)
    result = run(repo.root, "publish-snapshot", "mirror", *argv)
    assert result.code == 1
    assert "Cannot list the tracked files" in result.err
    assert repo.published() == []


@pytest.mark.parametrize("gate", ["", GATE])
def test_a_remote_that_looks_like_an_option_runs_no_command(
    tmp_path: Path, run: Run, gate: str
) -> None:
    """``--receive-pack=<command>`` must reach git as a repository, not as an option."""
    repo = PublishRepo(tmp_path)
    marker = tmp_path / "ran"
    evil = f"--receive-pack=touch {marker}"
    config = (repo.root / "pyproject.toml").read_text().replace(repo.mirror.as_posix(), evil)
    repo.commit({"pyproject.toml": config.replace("exclude =", f"{gate}\nexclude =")})
    argvs = [["mirror"]] if gate else [["mirror"], [f"--remote={evil}"]]
    for argv in argvs:
        assert run(repo.root, "publish-snapshot", *argv, CONFIRM).code == 1
    assert not marker.exists()


def test_the_primary_remote_is_never_overwritten(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path)
    repo.git("remote", "add", "origin", str(repo.mirror))
    for argv in (["mirror"], ["--remote", "origin"], ["--remote", f"{repo.mirror}/"]):
        for extra in ([CONFIRM], ["--dry-run"]):
            result = run(repo.root, "publish-snapshot", *argv, *extra)
            assert result.code == 1
            assert "same URL as origin" in result.err
    assert repo.published() == []


def test_origin_may_be_the_mirror_when_another_remote_is_primary(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path)
    repo.git("remote", "add", "origin", str(repo.mirror))
    config = (repo.root / "pyproject.toml").read_text()
    primary = '[tool.rrt]\nprimary_remote = "gitlab"\n\n[[tool.rrt.version_targets]]'
    repo.commit({"pyproject.toml": config.replace("[[tool.rrt.version_targets]]", primary)})
    for remote in ("origin", str(repo.mirror)):
        assert run(repo.root, "publish-snapshot", "--remote", remote, CONFIRM).code == 0


@pytest.mark.parametrize("gate", ["", GATE])
def test_an_operation_in_progress_blocks(tmp_path: Path, run: Run, gate: str) -> None:
    repo = PublishRepo(tmp_path, gate=gate)
    (repo.root / ".git" / "rebase-merge").mkdir()
    for argv in ([CONFIRM], ["--dry-run"]):
        result = run(repo.root, "publish-snapshot", "mirror", *argv)
        assert result.code == 1
        assert "Cannot publish while a rebase is in progress" in result.err


def test_a_failed_push_leaves_nothing_behind_and_hides_credentials(
    tmp_path: Path, run: Run
) -> None:
    repo = PublishRepo(tmp_path)
    before = repo.state()
    url = f"file://bob:s3cret@localhost{tmp_path}/missing.git"
    result = run(repo.root, "publish-snapshot", "--remote", url, CONFIRM)
    assert result.code == 1
    assert "git push failed" in result.err
    assert "s3cret" not in result.out + result.err
    assert repo.state() == before


def test_every_push_url_of_an_ungated_remote_is_used(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path)
    second = PublishRepo.bare(tmp_path / "second.git")
    repo.git("remote", "add", "public", str(repo.mirror))
    for url in (repo.mirror, second):
        repo.git("remote", "set-url", "--add", "--push", "public", str(url))
    assert run(repo.root, "publish-snapshot", "--remote", "public", CONFIRM).code == 0
    assert run_git(second, "rev-parse", "main") == run_git(repo.mirror, "rev-parse", "main")


def test_a_detached_checkout_stays_detached(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path)
    repo.git("checkout", "-q", "--detach")
    before = repo.state()
    assert _publish(run, repo).code == 0
    assert repo.state() == before


def test_full_branch_names_work_and_tags_do_not(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path)
    assert _publish(run, repo, "--branch", "refs/heads/dev").code == 0
    assert repo.published("dev") == ["pyproject.toml", "sub/open.txt"]
    refused = _publish(run, repo, "--branch", "refs/tags/v1")
    assert refused.code == 1
    assert "is not a branch" in refused.err


def test_publishing_without_a_configuration(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path)
    for project in (None, '[project]\nname = "x"\n'):
        (repo.root / "pyproject.toml").unlink(missing_ok=True)
        repo.commit({"pyproject.toml": project} if project else {})
        result = run(repo.root, "publish-snapshot", "--remote", str(repo.mirror), CONFIRM)
        assert result.code == 0, result.err
    named = _publish(run, repo)
    assert named.code == 1
    assert named.err
    none = run(repo.root, "publish-snapshot", CONFIRM)
    assert "No --remote given and no config target resolved one" in none.err


def test_a_configuration_that_cannot_be_read_stops(tmp_path: Path, run: Run) -> None:
    """Whether it asks for an approval is unknown."""
    repo = PublishRepo(tmp_path)
    repo.commit({"pyproject.toml": "[tool.rrt"})
    result = run(repo.root, "publish-snapshot", "--remote", str(repo.mirror), CONFIRM)
    assert result.code == 1
    assert "Failed to load the publish targets" in result.err
    assert repo.published() == []


# --- service ----------------------------------------------------------------------


def test_the_service_refuses_a_gated_publish_without_its_own_decision(tmp_path: Path) -> None:
    """No caller can leave the review out or bring one for another target."""
    repo = PublishRepo(tmp_path, gate=GATE)
    other = PublishRepo.bare(tmp_path / "other.git")
    request = service.resolve_request(repo.root, target="mirror")
    with pytest.raises(PublishReviewError, match="not approved"):
        service.publish(repo.root, request)
    review = service.review_request(repo.root, request)
    denied = service.authorize(repo.root, request, review, environ={})
    with pytest.raises(PublishReviewError, match="not approved"):
        service.publish(repo.root, request, denied)
    (repo.root / "sub" / "open.txt").write_text("dirty")
    allowed = service.Decision(review, allowed=True)
    with pytest.raises(PublishReviewError, match="uncommitted"):
        service.publish(repo.root, request, allowed)
    repo.git("checkout", "-q", "sub/open.txt")
    repo.git("config", f"url.{other}.insteadOf", str(repo.mirror))
    with pytest.raises(PublishReviewError, match="another mirror"):
        service.publish(repo.root, request, allowed)
    with pytest.raises(PublishReviewError, match="needs a publish target"):
        service.review_request(repo.root, service.PublishRequest("x", "main", "m"))
    assert repo.published() == []


def test_a_missing_git_program_stops_the_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", "")
    with pytest.raises(PublishReviewError, match="git could not run"):
        snapshot.push_snapshot(tmp_path, "x", "c" * 40, "main", lease=None, pinned=False)


@pytest.mark.parametrize(
    ("text", "secrets", "expected"),
    [
        ("fatal: 'https://u:p@h/x.git/' gone", (), "fatal: 'https://h/x.git/' gone"),
        ("at https://u:p'w@h/x.git", ("https://u:p'w@h/x.git",), "at https://h/x.git"),
        ("ssh://git:p@h/x and https://h/y?token=1", (), "ssh://git@h/x and https://h/y"),
        ("no url", (), "no url"),
    ],
)
def test_redact(text: str, secrets: tuple[str, ...], expected: str) -> None:
    assert snapshot.redact(text, *secrets) == expected


# --- include list and kept history --------------------------------------------


def test_an_include_list_keeps_everything_else_private(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate='include = ["sub/", "*.toml", "internal/plain.txt"]')
    repo.commit({"notes.md": "new and nobody thought of it\n", "sub/deep/a.txt": "a\n"})
    preview = run(repo.root, "publish-snapshot", "mirror")
    assert "Would leave out notes.md" in preview.out
    assert _publish(run, repo).code == 0
    assert repo.published() == ["pyproject.toml", "sub/deep/a.txt", "sub/open.txt"]


def test_the_include_list_is_part_of_what_a_person_approves(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=f'{GATE}\ninclude = ["sub/"]')
    assert _review(run, repo)["new"] == ["sub/open.txt"]


KEEP = 'history = "keep"'


def test_kept_history_grows_by_one_commit_that_names_its_source(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=KEEP)
    first = repo.git("rev-parse", "HEAD")
    assert "without --yes. Showing" in run(repo.root, "publish-snapshot", "mirror").out
    assert repo.published() == []
    assert run(repo.root, "publish-snapshot", "mirror", "--yes").code == 0
    old = run_git(repo.mirror, "rev-parse", "main")
    second = repo.commit({"sub/open.txt": "changed\n"})
    preview = run(repo.root, "publish-snapshot", "mirror", "--dry-run", "--yes")
    assert "on top of the mirror" in preview.out
    assert "force" not in preview.out
    result = run(repo.root, "publish-snapshot", "mirror", "--yes")
    assert "on top of the history" in result.out
    assert run_git(repo.mirror, "rev-parse", "main^") == old
    trailers = run_git(
        repo.mirror, "log", "--format=%s %(trailers:key=Rrt-Source-Commit,valueonly)", "main"
    )
    assert trailers.split("\n\n") == [f"Update snapshot {second}", f"Update snapshot {first}"]

    repo.commit({"internal/plain.txt": "still private\n"})
    again = run(repo.root, "publish-snapshot", "mirror", "--yes")
    assert again.code == 0
    assert "holds this content already" in again.out
    assert run_git(repo.mirror, "rev-list", "--count", "main") == "2"


def test_yes_is_not_enough_to_overwrite_a_history(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path)
    result = run(repo.root, "publish-snapshot", "mirror", "--yes")
    assert "Refusing to push without --yes-i-know" in result.out
    assert repo.published() == []


@pytest.mark.parametrize("gate", [KEEP, f"{KEEP}\n{GATE}"])
def test_commits_made_on_the_mirror_are_named_before_they_are_undone(
    tmp_path: Path, run: Run, gate: str
) -> None:
    repo = PublishRepo(tmp_path, gate=gate)
    if "approval" in gate:
        _published_once(run, repo)
    else:
        assert _publish(run, repo).code == 0
    clone = tmp_path / "clone"
    run_git(tmp_path, "clone", "-q", str(repo.mirror), str(clone))
    (clone / "sub/open.txt").write_text("fixed on the mirror\n")
    identity = ("-c", "user.name=Mia", "-c", "user.email=mia@example.com")
    run_git(clone, *identity, "commit", "-qam", "fix a typo")
    run_git(clone, "push", "-q", "origin", "HEAD:main")
    result = run(repo.root, "publish-snapshot", "mirror")
    assert "1 commit(s) were made on the mirror" in result.out
    assert "fix a typo" in result.out
    assert "rrt git backport-from-target mirror" in result.out


def test_a_mirror_that_rrt_never_published_has_no_boundary(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=KEEP)
    repo.git("push", "-q", str(repo.mirror), "HEAD:refs/heads/main")
    result = run(repo.root, "publish-snapshot", "mirror")
    assert "made on the mirror" not in result.out


# --- approval per file --------------------------------------------------------


def test_files_are_approved_one_by_one_and_stay_approved(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=GATE, more=RULE)
    page = tmp_path / "page.html"
    code, shown = _approve(run, repo, "--file", "sub/open.txt")
    assert code == 1
    assert "You approve only these files (1)" in shown
    assert "1 still open" in shown
    assert "pyproject.toml" in shown.partition("still open")[2]

    refused = _publish(run, repo)
    assert refused.code == 1
    assert "Still open (1)" in refused.out

    # The approval outlives a commit that leaves the file alone.
    repo.commit({"internal/plain.txt": "other\n"})
    review = _review(run, repo, "--output", str(page))
    assert review["approved_files"] == ["sub/open.txt"]
    assert review["open_files"] == ["pyproject.toml"]
    assert "1 of 2 files approved" in page.read_text()

    code, shown = _approve(run, repo, "--file", "pyproject.toml")
    assert code == 0
    assert "publish-snapshot mirror" in shown
    review = _review(run, repo)
    assert (review["approved"], review["open_files"]) == (True, [])
    done = _publish(run, repo)
    assert done.code == 0
    assert "Approved file by file by" in done.out

    repo.commit({"sub/open.txt": SECRET, "more.txt": "x"})
    assert _review(run, repo)["open_files"] == ["more.txt", "sub/open.txt"]


def test_file_approval_needs_an_open_file_and_a_note(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    result = run(repo.root, "publish-review", "mirror", "--file", "x")
    assert (result.code, "--file needs --approve" in result.err) == (1, True)
    result = run(repo.root, "publish-review", "mirror", "--approve", "HEAD", "--file", "nope")
    assert (result.code, "Nothing to approve in: nope" in result.err) == (1, True)
    assert _approve(run, repo, "--file", "pyproject.toml", "--file", "sub/open.txt")[0] == 0
    repo.configure(GATE + '\napproval_sources = ["gitlab"]')
    repo.commit()
    assert _review(run, repo)["approved_files"] == []


def test_a_changed_file_waits_for_an_approval_when_the_target_asks_for_it(
    tmp_path: Path, run: Run
) -> None:
    repo = PublishRepo(tmp_path, gate=GATE + "\nrequire_approval_for_changes = true")
    _published_once(run, repo)
    repo.commit({"sub/open.txt": "changed\n"})
    page = tmp_path / "page.html"
    review = _review(run, repo, "--output", str(page))
    assert (review["needs_approval"], review["approved"]) == (True, False)
    assert review["open_files"] == ["sub/open.txt"]
    assert "Changed files (1)" in page.read_text().partition("<h2>")[2]
    refused = _publish(run, repo)
    assert refused.code == 1
    assert "Changed files (1)" in refused.out
    assert "sub/open.txt" in refused.out

    code, shown = _approve(run, repo, "--file", "sub/open.txt")
    assert code == 0
    assert "Changed files (1)" in shown
    # The approval outlives a commit that leaves the file alone.
    repo.commit({"internal/plain.txt": "other\n"})
    assert _publish(run, repo).code == 0
    assert run_git(repo.mirror, "show", "main:sub/open.txt") == "changed"


# --- a finished tree or a single commit ----------------------------------------


def test_review_of_a_finished_tree(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=GATE, more=RULE)
    _published_once(run, repo)
    source = repo.git("rev-parse", "HEAD")
    tree = repo.git("rev-parse", "HEAD:internal")
    review = _review(run, repo, "--tree", tree)
    assert (review["kind"], review["commit"]) == ("tree", source)
    assert review["new"] == ["geheim-ä.txt", "plain.txt"]
    assert review["removed"] == ["pyproject.toml", "sub/open.txt"]

    # A commit brings its message and identity along; the excludes do not apply.
    made = repo.git("commit-tree", "HEAD^{tree}", "-m", "at internal.example.com")
    found = _review(run, repo, "--tree", made)
    assert [(f["path"], f["line"]) for f in found["findings"]] == [("<message>", 1)]
    assert "internal/plain.txt" in found["new"]
    assert _review(run, repo, "--tree", made, "--message", "clean")["findings"] == []

    code, shown = _approve(run, repo, "--tree", tree)
    assert code == 0
    assert f"publish-snapshot mirror --tree {tree}" in shown
    assert _review(run, repo, "--tree", tree)["approved"] is True
    assert "--tree" in run(repo.root, "publish-review", "mirror", "--tree", made).out


def test_review_of_one_commit_does_not_read_the_mirror(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=GATE, more=RULE)
    first = repo.git("rev-parse", "HEAD")
    second = repo.commit({"new.txt": "x", "sub/open.txt": "changed\n"})
    repo.commit({"later.txt": "x"})
    repo.mirror.rename(tmp_path / "gone")
    review = _review(run, repo, "--commit", second)
    assert (review["kind"], review["commit"]) == ("commit", second)
    assert (review["new"], review["changed"]) == (["new.txt"], ["sub/open.txt"])
    assert len(_review(run, repo, "--commit", first)["new"]) == 4
    shown = run(repo.root, "publish-review", "mirror", "--commit", second)
    assert (shown.code, "its first parent" in shown.out) == (1, True)
    digest = review["digest"]
    wrong = run(repo.root, "publish-review", "mirror", "--commit", second, "--approve", "HEAD")
    assert "is not the commit" in wrong.err
    stale = run(repo.root, "publish-review", "mirror", "--commit", first, "--expect-digest", digest)
    assert (stale.code, "--expect-digest" in stale.out) == (1, True)


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (("--tree", "nope"), "is not a tree or commit"),
        (("--tree", "--bad"), ""),
        (("--tree", "4b825dc642cb6eb9a060e54bf8d69288fbee4904"), "holds no file"),
        (("--commit", "nope"), "is not a commit"),
        (("--commit", "HEAD", "--message", "x"), "has a message already"),
        (("--tree", "HEAD", "--exclude", "x"), "without excludes"),
    ],
)
def test_an_unusable_tree_or_commit_is_refused(
    tmp_path: Path, run: Run, arguments: tuple[str, ...], message: str
) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    repo.git("hash-object", "-w", "-t", "tree", "/dev/null")
    if not message:
        with pytest.raises(SystemExit):
            run(repo.root, "publish-review", "mirror", *arguments)
        return
    result = run(repo.root, "publish-review", "mirror", *arguments)
    assert (result.code, message in result.err) == (1, True), result.err


def test_the_first_commit_of_a_shallow_clone_has_an_unknown_parent(
    tmp_path: Path, run: Run
) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    repo.commit({"x": "x"})
    clone = tmp_path / "clone"
    run_git(tmp_path, "clone", "-q", "--depth=1", f"file://{repo.root}", str(clone))
    result = run(clone, "publish-review", "mirror", "--commit", "HEAD")
    assert (result.code, "clone is shallow" in result.err) == (1, True)


def _finished_tree(repo: PublishRepo, *, author: str = "Mirror Bot") -> str:
    """Return a commit by *author* that holds only ``built.txt``, on no branch of ``main``."""
    repo.write({"../built.txt": "built\n"})
    blob = repo.git("hash-object", "-w", str(repo.root.parent / "built.txt"))
    listing = f"100644 blob {blob}\tbuilt.txt\n"
    made = subprocess.run(
        ["git", "mktree"], cwd=repo.root, input=listing.encode(), capture_output=True, check=True
    )
    who = ("-c", f"user.name={author}", "-c", "user.email=bot@example.com")
    return repo.git(*who, "commit-tree", made.stdout.decode().strip(), "-m", "Finished build")


def _mirror_commit(repo: PublishRepo, form: str) -> str:
    return run_git(repo.mirror, "log", "-1", f"--format={form}", "main")


def test_a_reviewed_tree_is_published_as_it_is(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    made = _finished_tree(repo)
    before = repo.state()
    refused = _publish(run, repo, "--tree", made)
    assert refused.code == 1
    assert f"publish-review mirror --tree {made}" in refused.err
    assert repo.published() == []

    assert _approve(run, repo, "--tree", made)[0] == 0
    preview = run(repo.root, "publish-snapshot", "mirror", "--tree", made, "--dry-run")
    assert "Finished build" in preview.out
    assert "leave out" not in preview.out
    assert _publish(run, repo, "--tree", made).code == 0
    assert run_git(repo.mirror, "rev-parse", "main^{tree}") == repo.git(
        "rev-parse", f"{made}^{{tree}}"
    )
    # The reviewed message and identity become public, not those of the person who publishes.
    assert _mirror_commit(repo, "%s|%an|%ae|%cn|%ce|%P") == (
        "Finished build|Mirror Bot|bot@example.com|Mirror Bot|bot@example.com|"
    )
    assert repo.state() == before


def test_the_approval_of_a_tree_covers_no_other_tree_and_no_snapshot(
    tmp_path: Path, run: Run
) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    made = _finished_tree(repo)
    assert _approve(run, repo, "--tree", made)[0] == 0
    other = _finished_tree(repo, author="Somebody Else")
    assert _publish(run, repo, "--tree", other).code == 1
    assert _publish(run, repo, "--tree", "HEAD^{tree}").code == 1
    assert _publish(run, repo).code == 1
    assert repo.published() == []


def test_a_tree_is_not_published_under_uncommitted_rules(tmp_path: Path, run: Run) -> None:
    """The tree holds no uncommitted change, but the rules that let it pass could be one."""
    repo = PublishRepo(tmp_path, gate=GATE)
    tree = repo.git("rev-parse", "HEAD:internal")
    config = (repo.root / "pyproject.toml").read_text(encoding="utf-8")
    repo.write({"pyproject.toml": config + "\n# not committed\n"})
    assert "uncommitted changes" in run(repo.root, "publish-review", "mirror", "--tree", tree).err
    assert _approve(run, repo, "--tree", tree)[0] == 0
    result = _publish(run, repo, "--tree", tree)
    assert (result.code, repo.published()) == (1, [])
    assert "uncommitted changes" in result.err


def test_a_tree_joins_the_kept_history_and_names_its_source(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=GATE + '\nhistory = "keep"')
    _published_once(run, repo)
    first = run_git(repo.mirror, "rev-parse", "main")
    made = _finished_tree(repo)
    assert _approve(run, repo, "--tree", made)[0] == 0
    assert _publish(run, repo, "--tree", made).code == 0
    assert _mirror_commit(repo, "%P") == first
    source = repo.git("rev-parse", "HEAD")
    assert _mirror_commit(repo, "%(trailers:key=Rrt-Source-Commit,valueonly)") == source
    # The next publish does not take it for a commit that somebody made on the mirror.
    after = run(repo.root, "publish-snapshot", "mirror", "--dry-run")
    assert "made on the mirror" not in after.out
    again = _publish(run, repo, "--tree", made)
    assert (again.code, "holds this content already" in again.out) == (0, True)


def test_a_tree_is_only_published_when_it_was_reviewed(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path)
    for flags in ((CONFIRM,), ("--dry-run",)):
        result = run(repo.root, "publish-snapshot", "mirror", "--tree", "HEAD", *flags)
        assert (result.code, "require_approval = true" in result.err) == (1, True)
    result = run(repo.root, "publish-snapshot", "--remote", "x", "--tree", "HEAD", CONFIRM)
    assert (result.code, "require_approval = true" in result.err) == (1, True)
    assert repo.published() == []


def test_a_tree_or_commit_request_goes_past_no_check(tmp_path: Path) -> None:
    repo = PublishRepo(tmp_path)
    with pytest.raises(PublishReviewError, match="not both"):
        service.resolve_request(repo.root, target="mirror", tree="HEAD", commit="HEAD")
    request = service.resolve_request(repo.root, target="mirror", tree="HEAD")
    with pytest.raises(PublishReviewError, match="require_approval = true"):
        service.publish(repo.root, request)
    request = service.resolve_request(repo.root, target="mirror", commit="HEAD")
    with pytest.raises(PublishReviewError, match="only be reviewed"):
        service.publish(repo.root, request)


def test_a_commit_that_git_would_write_with_another_name_is_refused(tmp_path: Path) -> None:
    """Git removes some characters from a name, so the result is compared with the review."""
    repo = PublishRepo(tmp_path)
    tree = repo.git("rev-parse", "HEAD^{tree}")
    spec = snapshot.describe_tree(
        repo.root, target="m", push_url="x", branch="main", name=tree, message="", default="x"
    )
    spec = replace(spec, identity="author Bot, <b@example.com>\ncommitter Bot <b@example.com>")
    with pytest.raises(PublishReviewError, match="identity"):
        snapshot.commit_snapshot(repo.root, spec)


RULES_FILE = "private/rules.toml"
RULES = """exclude = ["internal/*"]

[[content_rules]]
name = "host"
pattern = 'internal\\.example\\.com'
"""


def _private_repo(tmp_path: Path, rules: str = RULES) -> PublishRepo:
    """Return a repository whose target takes its file list and rules from a private file."""
    repo = PublishRepo(tmp_path)
    config = repo.root / "pyproject.toml"
    old = 'exclude = ["internal/*"]\n'
    text = config.read_text(encoding="utf-8")
    assert old in text
    text = text.replace(old, f'{GATE}\nrules_file = "{RULES_FILE}"\n')
    repo.commit({"pyproject.toml": text, RULES_FILE: rules})
    return repo


def test_a_private_rules_file_applies_and_is_not_published(tmp_path: Path, run: Run) -> None:
    repo = _private_repo(tmp_path)
    repo.commit({"sub/open.txt": SECRET})
    data = _review(run, repo)
    assert [finding["rule"] for finding in data["findings"]] == ["host"]
    text = run(repo.root, "publish-review", "mirror").out
    assert "[[exceptions]]" in text
    assert "publish_targets.mirror.exceptions" not in text
    assert RULES_FILE in text
    assert _approve(run, repo)[0] == 0
    result = _publish(run, repo)
    assert result.code == 0, result.err
    assert repo.published() == ["pyproject.toml", "sub/open.txt"]


def test_a_changed_private_rule_ends_the_approval(tmp_path: Path, run: Run) -> None:
    repo = _private_repo(tmp_path)
    before = _review(run, repo)["digest"]
    repo.write({RULES_FILE: RULES.replace("example", "corp")})  # the commit stays the same
    after = _review(run, repo)
    request = service.resolve_request(repo.root, target="mirror")
    assert request.settings is not None
    assert "corp" in request.settings.content_rules[0].pattern
    assert after["digest"] != before


def test_only_a_committed_rules_file_counts(tmp_path: Path, run: Run) -> None:
    repo = _private_repo(tmp_path)
    repo.git("rm", "-q", "--cached", RULES_FILE)
    result = run(repo.root, "publish-review", "mirror")
    assert result.code == 1
    assert "is not tracked by git" in result.err
    (repo.root / RULES_FILE).unlink()
    for command in (("publish-review", "mirror"), ("publish-snapshot", "mirror", CONFIRM)):
        assert run(repo.root, *command).code == 1
    assert repo.published() == []


def test_a_rules_file_behind_a_symlink_is_refused(tmp_path: Path, run: Run) -> None:
    """The link would stay private, but the file it leads to would be published."""
    repo = _private_repo(tmp_path)
    repo.write({"other.toml": RULES})
    (repo.root / RULES_FILE).unlink()
    (repo.root / RULES_FILE).symlink_to("../other.toml")
    repo.commit()
    result = run(repo.root, "publish-review", "mirror")
    assert (result.code, "symbolic link" in result.err) == (1, True)


def test_a_tree_or_commit_with_the_rules_file_is_refused(tmp_path: Path, run: Run) -> None:
    repo = _private_repo(tmp_path)
    for option in ("--tree", "--commit"):
        result = run(repo.root, "publish-review", "mirror", option, "HEAD")
        assert (result.code, "would publish the rules file" in result.err) == (1, True)
    # A commit that does not touch the file makes nothing of it public.
    repo.commit({"sub/open.txt": "changed\n"})
    assert run(repo.root, "publish-review", "mirror", "--commit", "HEAD").code == 0
    tree = repo.git("rev-parse", "HEAD:sub")
    assert _approve(run, repo, "--tree", tree)[0] == 0


def test_other_commands_work_without_the_private_file(tmp_path: Path) -> None:
    repo = _private_repo(tmp_path)
    (repo.root / RULES_FILE).unlink()
    assert load_config(repo.root).publish_targets["mirror"].rules_file == RULES_FILE


def test_the_approval_of_a_commit_offers_no_publish(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    repo.commit({"sub/new.txt": "new\n"})
    code, out = _approve(run, repo, "--commit", "HEAD")[:2]
    assert (code, "Share the approval" in out, "publish-snapshot" in out) == (0, True, False)


def _raw_tree(repo: PublishRepo, *lines: str) -> str:
    """Write a tree object with exactly these ``ls-tree`` lines and return its id."""
    made = subprocess.run(
        ["git", "mktree", "--missing"],
        cwd=repo.root,
        input="".join(f"{line}\n" for line in lines).encode(),
        capture_output=True,
        check=True,
    )
    return made.stdout.decode().strip()


def test_a_tree_with_something_the_review_cannot_show_is_refused(tmp_path: Path, run: Run) -> None:
    """An empty folder has a name, but it holds no file that a review could list."""
    repo = PublishRepo(tmp_path, gate=GATE)
    empty = _raw_tree(repo)
    listed = repo.git("ls-tree", "HEAD:internal").splitlines()
    tree = _raw_tree(repo, *listed, f"040000 tree {empty}\tcustomer-name")
    result = run(repo.root, "publish-review", "mirror", "--tree", tree)
    assert (result.code, "cannot show" in result.err) == (1, True)


def test_a_tree_that_names_a_path_twice_is_refused(tmp_path: Path, run: Run) -> None:
    """The review would show one of the two files, and the mirror would get both."""
    repo = PublishRepo(tmp_path, gate=GATE)
    blobs = [repo.git("rev-parse", f"HEAD:{path}") for path in ("sub/open.txt", "pyproject.toml")]
    raw = b"".join(b"100644 a.txt\0" + bytes.fromhex(blob) for blob in blobs)
    made = subprocess.run(
        ["git", "hash-object", "-t", "tree", "-w", "--stdin", "--literally"],
        cwd=repo.root,
        input=raw,
        capture_output=True,
        check=True,
    )
    result = run(repo.root, "publish-review", "mirror", "--tree", made.stdout.decode().strip())
    assert (result.code, "cannot show" in result.err) == (1, True)


def test_a_tree_without_new_files_needs_an_approval_too(tmp_path: Path, run: Run) -> None:
    """Its message and identity are new, and the excludes did not apply to it."""
    repo = PublishRepo(tmp_path, gate=GATE)
    _published_once(run, repo)
    first = run_git(repo.mirror, "rev-parse", "main")
    repo.git("rm", "-rq", "internal")
    repo.commit()
    data = _review(run, repo, "--tree", "HEAD")
    assert (data["needs_approval"], data["open_files"]) == (True, ["<tree>"])
    assert _publish(run, repo, "--tree", "HEAD").code == 1
    assert run_git(repo.mirror, "rev-parse", "main") == first
    assert _approve(run, repo, "--tree", "HEAD", "--file", "<tree>")[0] == 0
    assert _publish(run, repo, "--tree", "HEAD").code == 0
    # The approval of the tree covers its message as well.
    repo.git("commit", "-q", "--allow-empty", "-m", "another message")
    assert _publish(run, repo, "--tree", "HEAD").code == 1


def test_a_tree_needs_no_identity_of_its_own(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    spec = snapshot.describe_tree(
        repo.root, target="m", push_url="x", branch="main", name="HEAD", message="", default="x"
    )
    repo.git("config", "user.useConfigOnly", "true")
    repo.git("config", "user.name", "")
    repo.git("config", "user.email", "")
    commit = snapshot.commit_snapshot(repo.root, spec)
    assert repo.git("show", "-s", "--format=author %an <%ae>", commit) in spec.identity


@pytest.mark.parametrize("command", ["publish-review", "publish-snapshot"])
def test_an_empty_tree_name_is_no_snapshot_of_head(tmp_path: Path, run: Run, command: str) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    result = run(repo.root, command, "mirror", "--tree", "")
    assert (result.code, "is empty" in result.err) == (1, True)


def test_the_rules_file_is_refused_under_another_path(tmp_path: Path, run: Run) -> None:
    repo = _private_repo(tmp_path)
    result = run(repo.root, "publish-review", "mirror", "--tree", "HEAD:private")
    assert (result.code, "would publish the rules file" in result.err) == (1, True)


@pytest.mark.parametrize("gate", ["", GATE])
def test_another_target_leaves_the_rules_file_out_too(tmp_path: Path, run: Run, gate: str) -> None:
    repo = _private_repo(tmp_path)
    other = PublishRepo.bare(tmp_path / "other.git")
    config = (repo.root / "pyproject.toml").read_text(encoding="utf-8")
    table = f'\n[tool.rrt.publish_targets.other]\nremote = "{other.as_posix()}"\n{gate}\n'
    repo.commit({"pyproject.toml": config + table})
    if gate:
        assert RULES_FILE not in run(repo.root, "publish-review", "other").out
    else:
        assert run(repo.root, "publish-snapshot", "other", CONFIRM).code == 0
        names = run_git(other, "ls-tree", "-r", "--name-only", "main").splitlines()
        assert "sub/open.txt" in names
        assert RULES_FILE not in names


@pytest.mark.parametrize("name", ["<tree>", "<message>", "<identity>"])
def test_a_file_cannot_pose_as_a_special_entry(tmp_path: Path, run: Run, name: str) -> None:
    """Its approval would count for the tree, the message or the identity."""
    repo = PublishRepo(tmp_path, gate=GATE)
    repo.commit({name: "x\n"})
    result = run(repo.root, "publish-review", "mirror", "--commit", "HEAD")
    assert (result.code, "reserved" in result.err) == (1, True)


def test_a_broken_rules_file_path_stops_the_other_targets_too(tmp_path: Path, run: Run) -> None:
    """The file is not excluded under its real name then."""
    repo = _private_repo(tmp_path)
    other = PublishRepo.bare(tmp_path / "other.git")
    config = (repo.root / "pyproject.toml").read_text(encoding="utf-8")
    config = config.replace(RULES_FILE, "Private/rules.toml")
    table = f'\n[tool.rrt.publish_targets.other]\nremote = "{other.as_posix()}"\n'
    repo.commit({"pyproject.toml": config + table})
    result = run(repo.root, "publish-snapshot", "other", CONFIRM)
    assert (result.code, "is not tracked by git" in result.err) == (1, True)
    assert run_git(other, "for-each-ref") == ""


def test_a_tree_with_only_changes_says_why_it_waits(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    _published_once(run, repo)
    repo.git("rm", "-rq", "internal")
    repo.commit()
    out = run(repo.root, "publish-review", "mirror", "--tree", "HEAD").out
    assert "finished tree always needs an approval" in out


def test_a_published_file_keeps_its_approval_when_changes_need_one(
    tmp_path: Path, run: Run
) -> None:
    """The finding stays open in an unchanged file, and so does its approval."""
    repo = PublishRepo(tmp_path, gate=f"{GATE}\nrequire_approval_for_changes = true", more=RULE)
    repo.commit({"sub/open.txt": SECRET})
    files = ("--file", "sub/open.txt", "--file", "pyproject.toml")
    assert _approve(run, repo, *files)[0] == 0
    assert _publish(run, repo).code == 0
    data = _review(run, repo)
    assert [finding["path"] for finding in data["findings"]] == ["sub/open.txt"]
    assert data["open_files"] == []


def test_the_page_shows_that_a_tree_waits_for_approval(tmp_path: Path, run: Run) -> None:
    repo = PublishRepo(tmp_path, gate=GATE)
    _published_once(run, repo)
    repo.git("rm", "-rq", "internal")
    repo.commit()
    page = tmp_path / "page.html"
    run(repo.root, "publish-review", "mirror", "--tree", "HEAD", "--output", str(page))
    text = page.read_text(encoding="utf-8")
    assert "Nothing to decide" not in text
    assert "&lt;tree&gt;" in text


@pytest.mark.parametrize("argv", [(), ("--tree", "HEAD")])
def test_the_preview_shows_the_message_without_the_trailer(
    tmp_path: Path, run: Run, argv: tuple[str, ...]
) -> None:
    repo = PublishRepo(tmp_path, gate=f'{GATE}\nhistory = "keep"')
    out = run(repo.root, "publish-snapshot", "mirror", "--dry-run", *argv).out
    assert ("change" if argv else "Update snapshot") in out
    assert "Rrt-Source-Commit" not in out


def test_an_error_in_a_rules_file_stops_only_its_own_target(tmp_path: Path, run: Run) -> None:
    repo = _private_repo(tmp_path, rules="exclude = [\n")
    other = PublishRepo.bare(tmp_path / "other.git")
    config = (repo.root / "pyproject.toml").read_text(encoding="utf-8")
    table = f'\n[tool.rrt.publish_targets.other]\nremote = "{other.as_posix()}"\n'
    repo.commit({"pyproject.toml": config + table})
    assert run(repo.root, "publish-review", "mirror").code == 1
    assert run(repo.root, "publish-snapshot", "other", CONFIRM).code == 0
    assert RULES_FILE not in run_git(other, "ls-tree", "-r", "--name-only", "main").splitlines()

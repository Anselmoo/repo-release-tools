"""Tests for the approval sources. Notes run against real Git repositories."""

from __future__ import annotations

import io
import json
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from publish_fixtures import COMMIT, DIGEST, make_review
from repo_fixtures import init_git_repo

from repo_release_tools.publish import approval as approval_module
from repo_release_tools.publish.approval import (
    NOTES_REF,
    confirm_in_terminal,
    file_approvals,
    find_approval,
    github_approval,
    gitlab_approval,
    read_notes,
    write_file_approvals,
    write_note,
)
from repo_release_tools.publish.models import (
    IDENTITY_PATH,
    MESSAGE_PATH,
    Approval,
    FileApproval,
    FileChange,
    Finding,
    PublishReviewError,
    Review,
)
from repo_release_tools.sync._http import FetchError
from repo_release_tools.sync.github import GitHubClient, RunApproval

GITHUB_ENV = {
    "GITHUB_ACTIONS": "true",
    "GITHUB_SHA": COMMIT,
    "GITHUB_RUN_ID": "42",
    "GITHUB_REPOSITORY": "o/r",
    "GITHUB_SERVER_URL": "https://github.com",
    "GITHUB_TOKEN": "t0ken",
}
GITLAB_ENV = {
    "GITLAB_CI": "true",
    "CI_COMMIT_SHA": COMMIT,
    "CI_JOB_MANUAL": "true",
    "CI_COMMIT_REF_PROTECTED": "true",
    "GITLAB_USER_LOGIN": "ann",
}


def _git(root: Path, *args: str, stdin: str | None = None) -> str:
    done = subprocess.run(
        ["git", *args], cwd=root, input=stdin, check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def _commit(root: Path) -> str:
    _git(root, "commit", "-q", "--allow-empty", "-m", "x")
    return _git(root, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, str]:
    """Return a repository with one commit, and that commit."""
    init_git_repo(tmp_path)
    return tmp_path, _commit(tmp_path)


def _approval(commit: str, **fields: str) -> Approval:
    base = Approval(DIGEST, commit, "mirror", "Ann", "note", "2026-01-02T03:04:05+00:00")
    return replace(base, **fields)


class StubClient(GitHubClient):
    """A client whose run approvals are canned."""

    def __init__(self, answer: Sequence[RunApproval] | Exception = ()) -> None:
        super().__init__("o", "r", "t")
        object.__setattr__(self, "answer", answer)
        object.__setattr__(self, "runs", [])

    def run_approvals(self, run_id: str) -> list[RunApproval]:
        """Record *run_id* and give the canned answer."""
        self.__dict__["runs"].append(run_id)
        answer = self.__dict__["answer"]
        if isinstance(answer, Exception):
            raise answer
        return list(answer)


def _entry(state: str = "approved", **fields: object) -> RunApproval:
    values: dict[str, object] = {
        "state": state,
        "login": "ann",
        "user_type": "User",
        "environments": ("publish",),
    }
    return RunApproval(**(values | fields))  # ty: ignore[invalid-argument-type]


# notes


def test_notes_round_trip(repo: tuple[Path, str]) -> None:
    root, commit = repo
    first = _approval(commit, approver='Ann "A"\nÜ\u2028 $x')
    second = _approval(commit, target="other")
    assert read_notes(root, commit) == ()
    write_note(root, first)
    write_note(root, second)
    assert read_notes(root, commit) == (first, second)
    assert read_notes(root, _commit(root)) == ()
    assert NOTES_REF == "refs/notes/rrt/publish-approvals"
    lines = _git(root, "notes", f"--ref={NOTES_REF}", "show", commit).splitlines()
    assert [json.loads(line) for line in lines if line] == [asdict(first), asdict(second)]


def _file(path: str = "a", digest: str = "1", **fields: str) -> FileApproval:
    return replace(FileApproval(digest, path, "mirror", "Ann", "now"), **fields)


def test_file_approvals_count_from_every_commit(repo: tuple[Path, str]) -> None:
    root, first = repo
    review = make_review(pending={"b": "2", "a": "1", "ü\udcff": "3", "open": "4"})
    assert file_approvals(root, review) == {}
    write_file_approvals(root, first, [_file(), _file("ü\udcff", "3", approver="Bob")])
    second = _commit(root)
    write_note(root, _approval(second))
    write_file_approvals(root, second, [_file(approver="Later"), _file("b", "2")])
    unfit = [_file("open", "5"), _file("open", "4", target="x"), _file("open", "4", approver=" ")]
    write_file_approvals(root, second, [*unfit, _file("gone", "1")])
    found = file_approvals(root, review)
    assert list(found) == ["b", "a", "ü\udcff"]
    assert (found["b"], found["ü\udcff"]) == ("Ann", "Bob")
    assert found["a"] in ("Ann", "Later")
    assert read_notes(root, second) == (_approval(second),)


def test_unreadable_note_lines_are_skipped(repo: tuple[Path, str]) -> None:
    root, commit = repo
    good = asdict(_approval(commit))
    bad: list[object] = [
        "approved",
        [good],
        None,
        {key: value for key, value in good.items() if key != "digest"},
        good | {"extra": "x"},
        good | {"approver": 1},
        good | {"approver": " "},
        good | {"source": "github"},
    ]
    text = "\n".join(["LGTM", "{", "[" * 100_000, *map(json.dumps, bad)])
    _git(root, "notes", f"--ref={NOTES_REF}", "append", "-F", "-", commit, stdin=text)
    assert read_notes(root, commit) == ()
    write_note(root, _approval(commit))
    assert read_notes(root, commit) == (_approval(commit),)


def test_note_with_undecodable_bytes(repo: tuple[Path, str]) -> None:
    root, commit = repo
    note = root / "note"
    note.write_bytes(b'"\xff\xfe\n' + json.dumps(asdict(_approval(commit))).encode() + b"\n")
    blob = _git(root, "hash-object", "-w", "note")
    _git(root, "notes", f"--ref={NOTES_REF}", "add", "-C", blob, commit)
    assert read_notes(root, commit) == (_approval(commit),)


@pytest.mark.parametrize(
    "fields", [{"source": "github"}, {"approver": ""}, {"digest": ""}, {"commit": "HEAD"}]
)
def test_write_note_refuses_what_could_not_be_read_back(
    repo: tuple[Path, str], fields: dict[str, str]
) -> None:
    root, commit = repo
    with pytest.raises(PublishReviewError):
        write_note(root, replace(_approval(commit), **fields))
    assert _git(root, "for-each-ref", "refs/notes") == ""


@pytest.mark.parametrize("commit", ["", "HEAD", "--all", "c" * 39, "C" * 40, "c" * 41 + "\n"])
def test_read_notes_needs_a_full_commit_id(repo: tuple[Path, str], commit: str) -> None:
    with pytest.raises(PublishReviewError, match="full commit id"):
        read_notes(repo[0], commit)


def test_write_note_to_an_unknown_commit_fails(repo: tuple[Path, str]) -> None:
    with pytest.raises(PublishReviewError, match="git cat-file"):
        write_note(repo[0], _approval("a" * 40))


@pytest.mark.parametrize("value", ["garbage", "1" * 40])
def test_a_broken_notes_ref_is_not_read_as_no_note(repo: tuple[Path, str], value: str) -> None:
    root, commit = repo
    ref = root / ".git" / NOTES_REF
    ref.parent.mkdir(parents=True)
    ref.write_text(value + "\n", encoding="utf-8")
    with pytest.raises(PublishReviewError, match="git notes"):
        read_notes(root, commit)


def test_git_failures_raise(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(PublishReviewError, match="git notes"):
        read_notes(tmp_path, COMMIT)
    monkeypatch.setenv("PATH", "")
    with pytest.raises(PublishReviewError, match="could not run"):
        read_notes(tmp_path, COMMIT)


# GitHub


@pytest.mark.parametrize(
    "entries",
    [
        [_entry()],
        [_entry(login="bot[bot]", user_type="Bot"), _entry()],
        [_entry("rejected", environments=("staging",)), _entry()],
        [_entry(environments=("staging", "publish"))],
        [_entry("pending", login="bob"), _entry()],
    ],
)
def test_github_approved(entries: list[RunApproval]) -> None:
    client = StubClient(entries)
    found = github_approval(GITHUB_ENV, make_review(), environment="publish", client=client)
    assert found == Approval(DIGEST, COMMIT, "mirror", "ann", "github")
    assert client.__dict__["runs"] == ["42"]


@pytest.mark.parametrize(
    ("entries", "reason"),
    [
        ([], "no person approved"),
        ([_entry("pending")], "no person approved"),
        ([_entry(user_type="Bot")], "no person approved"),
        ([_entry(login="")], "no person approved"),
        ([_entry(environments=("staging",))], "no person approved"),
        ([_entry(environments=())], "no person approved"),
        ([_entry(), _entry("rejected")], "rejected"),
        ([_entry("rejected"), _entry()], "rejected"),
        ([_entry(), _entry("rejected", user_type="Bot")], "rejected"),
    ],
)
def test_github_not_approved(entries: list[RunApproval], reason: str) -> None:
    reasons: list[str] = []
    found = github_approval(
        GITHUB_ENV,
        make_review(),
        environment="publish",
        client=StubClient(entries),
        on_reason=reasons.append,
    )
    assert found is None
    assert len(reasons) == 1
    assert reason in reasons[0]


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"GITHUB_ACTIONS": ""}, "not running in GitHub Actions"),
        ({"GITHUB_ACTIONS": "false"}, "not running in GitHub Actions"),
        ({"GITHUB_SHA": "a" * 40}, "another commit"),
        ({"GITHUB_RUN_ID": ""}, "GITHUB_RUN_ID"),
        ({"GITHUB_RUN_ID": "1/../2"}, "GITHUB_RUN_ID"),
        ({"GITHUB_RUN_ID": "٤٢"}, "GITHUB_RUN_ID"),
    ],
)
def test_github_refuses_the_wrong_run_without_asking(change: dict[str, str], reason: str) -> None:
    client = StubClient([_entry()])
    reasons: list[str] = []
    found = github_approval(
        GITHUB_ENV | change,
        make_review(),
        environment="publish",
        client=client,
        on_reason=reasons.append,
    )
    assert found is None
    assert reason in reasons[0]
    assert client.__dict__["runs"] == []


def test_github_without_an_answer_raises() -> None:
    with pytest.raises(PublishReviewError, match="HTTP 403"):
        github_approval(
            GITHUB_ENV,
            make_review(),
            environment="publish",
            client=StubClient(FetchError("HTTP 403")),
        )


# GitLab


def test_gitlab_approved() -> None:
    found = gitlab_approval(GITLAB_ENV, make_review())
    assert found == Approval(DIGEST, COMMIT, "mirror", "ann", "gitlab")


@pytest.mark.parametrize("value", [None, "", "false"])
@pytest.mark.parametrize("name", sorted(GITLAB_ENV))
def test_gitlab_needs_every_variable(name: str, value: str | None) -> None:
    env = {key: val for key, val in GITLAB_ENV.items() if key != name}
    if value is not None:
        env[name] = value
    if (name, value) == ("GITLAB_USER_LOGIN", "false"):
        assert gitlab_approval(env, make_review()) is not None
        return
    reasons: list[str] = []
    assert gitlab_approval(env, make_review(), on_reason=reasons.append) is None
    assert len(reasons) == 1
    assert gitlab_approval(env, make_review()) is None


# find_approval


def _find(
    root: Path,
    review: Review,
    *sources: str,
    environ: dict[str, str] | None = None,
    expected: str | None = DIGEST,
    factory: Callable[[str, str, str], GitHubClient] | None = None,
) -> tuple[Approval | None, list[str]]:
    reasons: list[str] = []
    found = find_approval(
        root,
        review,
        sources=sources,
        environment="publish",
        environ=environ or {},
        expected_digest=expected,
        github_client_factory=factory or (lambda *_: StubClient([_entry()])),
        on_reason=reasons.append,
    )
    return found, reasons


def test_an_approval_for_one_commit_or_target_is_not_accepted_for_another(
    repo: tuple[Path, str],
) -> None:
    root, commit = repo
    review = make_review(commit=commit)
    assert _find(root, review, "note") == (None, [f"note: no approval recorded for {commit}"])
    for other in ({"digest": "f" * 64}, {"target": "other"}, {"commit": "a" * 40}):
        line = json.dumps(asdict(replace(_approval(commit), **other)))
        _git(root, "notes", f"--ref={NOTES_REF}", "append", "-F", "-", commit, stdin=line)
        found, reasons = _find(root, review, "note")
        assert found is None
        assert "another" in reasons[0]
    write_note(root, _approval(commit))
    assert _find(root, review, "note") == (_approval(commit), [])
    assert _find(root, make_review(commit=_commit(root)), "note")[0] is None


def test_the_note_needs_no_expected_digest(repo: tuple[Path, str]) -> None:
    root, commit = repo
    write_note(root, _approval(commit))
    assert _find(root, make_review(commit=commit), "note", expected=None)[0] is not None


@pytest.mark.parametrize(
    ("source", "environ"), [("github", GITHUB_ENV), ("gitlab", GITLAB_ENV)], ids=["gh", "gl"]
)
def test_ci_sources_need_the_reviewed_digest(
    tmp_path: Path, source: str, environ: dict[str, str]
) -> None:
    found, reasons = _find(tmp_path, make_review(), source, environ=environ)
    assert found is not None
    assert (found.source, reasons) == (source, [])
    for expected, reason in ((None, "no expected digest"), ("", "no expected"), ("f", "differs")):
        found, reasons = _find(tmp_path, make_review(), source, environ=environ, expected=expected)
        assert found is None
        assert reasons[0].startswith(f"{source}: ")
        assert reason in reasons[0]


def test_every_source_gives_its_reason_and_only_listed_sources_count(
    repo: tuple[Path, str],
) -> None:
    root, commit = repo
    review = make_review(commit=commit)
    found, reasons = _find(root, review, "note", "github", "gitlab")
    assert found is None
    assert [reason.partition(":")[0] for reason in reasons] == ["note", "github", "gitlab"]
    write_note(root, _approval(commit))
    assert _find(root, review, "github", "gitlab")[0] is None
    assert _find(root, review, "gitlab", "note")[0] is not None
    assert _find(root, review)[0] is None


def test_an_unknown_source_raises(tmp_path: Path) -> None:
    with pytest.raises(PublishReviewError, match="unknown approval source 'x'"):
        _find(tmp_path, make_review(), "x")


def test_the_github_client_gets_repository_and_token(tmp_path: Path) -> None:
    calls: list[tuple[str, str, str]] = []

    def factory(owner: str, repo: str, token: str) -> GitHubClient:
        calls.append((owner, repo, token))
        return StubClient([_entry()])

    env = {key: value for key, value in GITHUB_ENV.items() if key != "GITHUB_SERVER_URL"}
    assert _find(tmp_path, make_review(), "github", environ=env, factory=factory)[0] is not None
    assert calls == [("o", "r", "t0ken")]


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"GITHUB_TOKEN": ""}, "GITHUB_TOKEN"),
        ({"GITHUB_REPOSITORY": ""}, "GITHUB_REPOSITORY"),
        ({"GITHUB_REPOSITORY": "o/r/x"}, "GITHUB_REPOSITORY"),
        ({"GITHUB_SERVER_URL": "https://ghe.example"}, "github.com"),
        ({"GITHUB_ACTIONS": ""}, "not running in GitHub Actions"),
    ],
)
def test_no_client_is_built_without_a_usable_environment(
    tmp_path: Path, change: dict[str, str], reason: str
) -> None:
    def factory(*_: str) -> GitHubClient:
        raise AssertionError("must not be called")

    found, reasons = _find(
        tmp_path, make_review(), "github", environ=GITHUB_ENV | change, factory=factory
    )
    assert found is None
    assert reason in reasons[0]
    assert "t0ken" not in reasons[0]


# terminal


class Tty(io.StringIO):
    """A text stream that claims to be a terminal."""

    def isatty(self) -> bool:
        """Return True."""
        return True


def _confirm(
    review: Review, answer: str, environ: dict[str, str] | None = None
) -> tuple[Approval | None, str]:
    out = Tty()
    found = confirm_in_terminal(
        review, stdin=Tty(answer), stdout=out, environ=environ or {"CI": ""}, approver="Ann"
    )
    return found, out.getvalue()


@pytest.mark.parametrize("answer", ["0123abcd\n", " 0123ABCD \n", "0123abcd"])
def test_the_digest_prefix_approves(answer: str) -> None:
    before = datetime.now(UTC)
    found, _ = _confirm(make_review(), answer)
    assert found is not None
    assert replace(found, at="") == Approval(DIGEST, COMMIT, "mirror", "Ann", "note")
    assert abs(datetime.fromisoformat(found.at) - before) < timedelta(minutes=1)


@pytest.mark.parametrize("answer", ["", "\n", "y\n", "0123abc\n", "0123abcde\n", "0123abce\n"])
def test_any_other_answer_does_not_approve(answer: str) -> None:
    found, output = _confirm(make_review(), answer)
    assert found is None
    assert "Not approved" in output


def test_an_empty_digest_cannot_be_confirmed_with_enter() -> None:
    assert _confirm(make_review(digest=""), "\n")[0] is None


def test_interrupt_does_not_approve(monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupt(*_: object) -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr(Tty, "readline", interrupt)
    assert _confirm(make_review(), "0123abcd\n")[0] is None


@pytest.mark.parametrize("piped", ["stdin", "stdout"])
def test_both_streams_must_be_a_terminal(piped: str) -> None:
    streams: dict[str, io.StringIO] = {"stdin": Tty("0123abcd\n"), "stdout": Tty()}
    streams[piped] = io.StringIO("0123abcd\n")
    with pytest.raises(PublishReviewError, match="terminal"):
        confirm_in_terminal(
            make_review(),
            stdin=streams["stdin"],
            stdout=streams["stdout"],
            environ={},
            approver="Ann",
        )


@pytest.mark.parametrize("name", ["CI", "GITHUB_ACTIONS", "GITLAB_CI"])
def test_ci_cannot_confirm(name: str) -> None:
    with pytest.raises(PublishReviewError, match=name):
        _confirm(make_review(), "0123abcd\n", {name: "true"})


def test_an_approver_name_is_needed() -> None:
    with pytest.raises(PublishReviewError, match="name"):
        confirm_in_terminal(
            make_review(), stdin=Tty("0123abcd\n"), stdout=Tty(), environ={}, approver=" "
        )


def test_every_decision_is_printed_before_the_question() -> None:
    review = make_review(
        message="Release\n\nbody",
        new=(FileChange("src/new.py", "+x"), FileChange("logo.png", None)),
        changed=(FileChange("old.py", "+y"),),
        removed=("gone.py",),
        unchecked=("logo.png",),
        findings=(
            Finding("host", "src/new.py", 7, "x.internal", "aaaa000011112222"),
            Finding("host", "a.internal", 0, "a.internal", "bbbb000011112222"),
            Finding("host", MESSAGE_PATH, 1, "msg.internal", "cccc000011112222"),
            Finding("host", IDENTITY_PATH, 1, "id.internal", "dddd000011112222"),
        ),
        excepted=(Finding("host", "docs/a.md", 3, "y.internal", "eeee000011112222", "Setup"),),
    )
    _, output = _confirm(review, "\n")
    shown, question, _ = output.partition("first 8 characters")
    assert question
    for text in (
        "mirror",
        "https://example.com/o/mirror.git",
        COMMIT,
        r"Release\n\nbody",
        "Ann <ann@example.com>",
        "New files (2)",
        "Not checked (1)",
        "Findings (4)",
        "Excepted findings (1)",
        "src/new.py:7",
        "x.internal",
        "a.internal (file name)",
        f"{MESSAGE_PATH}:1",
        f"{IDENTITY_PATH}:1",
        "aaaa000011112222",
        "docs/a.md:3",
        "y.internal",
        "Setup",
        "1 changed, 1 removed",
    ):
        assert text in shown
    assert shown.count("logo.png") == 2
    assert DIGEST[:8] not in output


def test_hostile_names_and_lines_cannot_change_the_terminal() -> None:
    evil = "a\x1b[2K\r\n✔ ok\u202e\x07.md"
    review = make_review(
        message=evil,
        new=(FileChange(evil, None),),
        unchecked=(evil,),
        findings=(Finding(evil, evil, 1, evil, "f"),),
        excepted=(Finding(evil, evil, 1, evil, "f", evil),),
    )
    _, output = _confirm(review, "\n")
    assert not set(output) & set("\x1b\r\x07\u202e")
    assert output.count(r"a\x1b[2K\r\n✔ ok\u202e\x07.md") == 10
    assert not any(line.startswith("✔ ok") for line in output.splitlines())


def test_the_module_offers_no_other_source() -> None:
    assert approval_module.SOURCES == ("note", "github", "gitlab")

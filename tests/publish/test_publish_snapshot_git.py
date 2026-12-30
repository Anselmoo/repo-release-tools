"""Tests for ``publish.snapshot`` against real Git repositories."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from repo_fixtures import init_git_repo

from repo_release_tools.publish import snapshot
from repo_release_tools.publish.models import (
    MirrorUnreadableError,
    PublishedState,
    PublishReviewError,
    SnapshotSpec,
    TreeEntry,
)
from repo_release_tools.publish.snapshot import (
    BlobReader,
    build_snapshot,
    commit_snapshot,
    pinned_url_environment,
    read_published,
    resolve_push_url,
    strip_credentials,
)

IDENTITY = "author Tester <t@example.com>\ncommitter Tester <t@example.com>"


def _git(root: Path, *args: str, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, **(env or {})},
    )
    return result.stdout.strip()


def _write(root: Path, files: dict[str, str | bytes]) -> None:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode() if isinstance(content, str) else content)


def _commit(root: Path, files: dict[str, str | bytes], message: str = "change") -> str:
    _write(root, files)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD")


@pytest.fixture(autouse=True)
def _own_git_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the user's identity, URL rewrites and signing out of these tests."""
    empty = tmp_path / "gitconfig"
    empty.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "0")
    for name in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("GIT_COMMITTER_EMAIL", raising=False)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "source"
    root.mkdir()
    init_git_repo(root, branch="main")
    _commit(root, {"README.md": "hello\n", "internal/notes.md": "private\n"}, "first")
    return root


@pytest.fixture
def mirror(tmp_path: Path) -> Path:
    bare = tmp_path / "mirror.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    return bare


def _spec(root: Path, *, exclude: tuple[str, ...] = (), **changes: str) -> SnapshotSpec:
    options: dict[str, Any] = {
        "target": "demo",
        "push_url": "/m.git",
        "branch": "main",
        "message": "Initial commit",
    }
    options.update(changes)
    return build_snapshot(root, **options, exclude=exclude)


# --- resolve_push_url ------------------------------------------------------


def test_push_url_wins_over_the_fetch_url(repo: Path) -> None:
    _git(repo, "remote", "add", "mirror", "https://example.com/fetch.git")
    assert resolve_push_url(repo, "mirror") == "https://example.com/fetch.git"
    _git(repo, "remote", "set-url", "--push", "mirror", "https://example.com/push.git")
    assert resolve_push_url(repo, "mirror") == "https://example.com/push.git"


def test_several_push_urls_are_refused_without_naming_credentials(repo: Path) -> None:
    _git(repo, "remote", "add", "mirror", "https://bob:s3cret@example.com/a.git")
    _git(repo, "remote", "set-url", "--add", "mirror", "https://example.com/b.git")
    with pytest.raises(PublishReviewError, match="2 push URLs") as error:
        resolve_push_url(repo, "mirror")
    assert "s3cret" not in str(error.value)


def test_a_raw_url_is_kept_and_an_empty_one_refused(repo: Path) -> None:
    assert resolve_push_url(repo, "../mirror.git") == "../mirror.git"
    for bad in ("", "  ", "--upload-pack=x"):
        with pytest.raises(PublishReviewError, match="remote"):
            resolve_push_url(repo, bad)


@pytest.mark.parametrize(
    ("rules", "raw", "expected"),
    [
        ([("insteadOf", "/b/", "gh:")], "gh:x.git", "/b/x.git"),
        ([("insteadOf", "/b/", "/a/"), ("pushInsteadOf", "/p/", "/a/")], "/a/x.git", "/p/x.git"),
        ([("insteadOf", "/b/", "/a/"), ("insteadOf", "/c/", "/a/x")], "/a/x.git", "/c/.git"),
        ([("insteadOf", "/b/", "/a/")], "/z/x.git", "/z/x.git"),
    ],
)
def test_raw_url_follows_the_rewrite_rules_of_git(
    repo: Path, rules: list[tuple[str, str, str]], raw: str, expected: str
) -> None:
    """The named remote is git's own answer, so both ways have to agree."""
    for kind, base, prefix in rules:
        _git(repo, "config", "--add", f"url.{base}.{kind}", prefix)
    _git(repo, "remote", "add", "named", raw)
    assert resolve_push_url(repo, raw) == expected
    assert resolve_push_url(repo, "named") == expected


def test_resolved_url_is_not_rewritten_a_second_time(
    repo: Path, mirror: Path, tmp_path: Path
) -> None:
    """A push URL that matches a fetch rule must still be read and pushed as it is."""
    other = tmp_path / "other.git"
    subprocess.run(["git", "init", "-q", "--bare", str(other)], check=True)
    _git(repo, "config", f"url.{other}.insteadOf", str(mirror).removesuffix(".git"))
    _git(repo, "remote", "add", "mirror", "/nowhere.git")
    _git(repo, "config", f"url.{mirror}.pushInsteadOf", "/nowhere.git")
    url = resolve_push_url(repo, "mirror")
    assert url == str(mirror)
    _git(repo, "push", "-q", url, "HEAD:refs/heads/main", env=pinned_url_environment(url))
    assert _git(mirror, "rev-parse", "main") == _git(repo, "rev-parse", "HEAD")
    assert _git(other, "for-each-ref") == ""
    assert read_published(repo, url, "main", "demo").commit == _git(repo, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    ("push_url", "rules"),
    [
        ("/a.git", [("pushInsteadOf", "/other.git", "/a.git")]),
        ("/b.git", [("insteadOf", "/a.git", "/b.git"), ("insteadOf", "/other.git", "/a.git")]),
    ],
)
def test_url_that_git_cannot_leave_alone_is_refused(
    repo: Path, push_url: str, rules: list[tuple[str, str, str]]
) -> None:
    """Of two rules with equal prefixes git takes the first, so pinning would not help."""
    _git(repo, "remote", "add", "mirror", "/fetch.git")
    _git(repo, "remote", "set-url", "--push", "mirror", push_url)
    for kind, base, prefix in rules:
        _git(repo, "config", f"url.{base}.{kind}", prefix)
    with pytest.raises(PublishReviewError, match="rewrites /a.git"):
        resolve_push_url(repo, "mirror")


def test_pinning_keeps_config_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    env = pinned_url_environment("u")
    assert env["GIT_CONFIG_COUNT"] == "4"
    assert {env["GIT_CONFIG_KEY_2"], env["GIT_CONFIG_KEY_3"]} == {
        "url.u.insteadOf",
        "url.u.pushInsteadOf",
    }
    monkeypatch.delenv("GIT_CONFIG_COUNT")
    assert pinned_url_environment("u")["GIT_CONFIG_COUNT"] == "2"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://user:token@host.example/o/r.git", "https://host.example/o/r.git"),
        ("https://token@host.example/o/r.git", "https://host.example/o/r.git"),
        ("https://u:p@ss@host.example/o/r.git", "https://host.example/o/r.git"),
        ("https://host.example/o/r.git?token=x#y", "https://host.example/o/r.git"),
        ("https://host.example/o/@scope/r.git", "https://host.example/o/@scope/r.git"),
        ("https://u:p@host.example", "https://host.example"),
        ("ssh://git:pw@host.example:22/o/r.git", "ssh://git@host.example:22/o/r.git"),
        ("ssh://git@host.example/o/r.git", "ssh://git@host.example/o/r.git"),
        ("ssh://host.example/o/r.git", "ssh://host.example/o/r.git"),
        ("git@host.example:o/r.git", "git@host.example:o/r.git"),
        ("/srv/mirror.git", "/srv/mirror.git"),
        ("", ""),
    ],
)
def test_strip_credentials(url: str, expected: str) -> None:
    assert strip_credentials(url) == expected
    assert strip_credentials(expected) == expected


# --- build_snapshot --------------------------------------------------------


def test_snapshot_is_the_head_commit_without_the_excluded_paths(repo: Path) -> None:
    _write(repo, {"README.md": "uncommitted\n", "untracked.txt": "x"})
    spec = _spec(repo, exclude=("internal/*",), push_url="https://u:p@example.com/m.git")
    assert spec == SnapshotSpec(
        target="demo",
        remote_url="https://example.com/m.git",
        branch="main",
        message="Initial commit",
        identity=IDENTITY,
        commit=_git(repo, "rev-parse", "HEAD"),
        tree=spec.tree,
        files={"README.md": TreeEntry("100644", _git(repo, "rev-parse", "HEAD:README.md"))},
    )
    assert _git(repo, "ls-tree", "-r", "--name-only", spec.tree) == "README.md"


def test_snapshot_leaves_index_worktree_and_refs_alone(repo: Path) -> None:
    _write(repo, {"staged.txt": "x"})
    _git(repo, "add", "staged.txt")
    before = (_git(repo, "status", "--porcelain"), _git(repo, "for-each-ref"))
    commit_snapshot(repo, _spec(repo, exclude=("internal/*",)))
    assert (_git(repo, "status", "--porcelain"), _git(repo, "for-each-ref")) == before


def test_snapshot_keeps_unusual_names(repo: Path) -> None:
    """Names are read NUL-separated, so quoting never changes what an exclude sees."""
    latin = os.fsdecode(b"caf\xe9.txt")
    names = ["größe.txt", 'quo"te.txt', "new\nline.txt", "tab\t.txt", ":(glob)x", latin]
    _commit(repo, dict.fromkeys(names, "x"))
    assert set(names) <= set(_spec(repo).files)
    kept = _spec(repo, exclude=("*.txt", ":(glob)x")).files
    assert set(kept) == {"README.md", "internal/notes.md"}


def test_snapshot_records_symlinks_modes_and_submodules(repo: Path, tmp_path: Path) -> None:
    _write(repo, {"run.sh": "#!/bin/sh\n"})
    (repo / "run.sh").chmod(0o755)
    (repo / "link").symlink_to("internal/notes.md")
    library = tmp_path / "library"
    library.mkdir()
    init_git_repo(library, branch="main")
    head = _commit(library, {"a": "a"})
    _git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(library), "lib")
    _commit(repo, {})
    files = _spec(repo).files
    assert files["run.sh"].mode == "100755"
    assert files["link"].mode == "120000"
    assert files["lib"] == TreeEntry("160000", head)
    assert "lib" not in _spec(repo, exclude=("lib",)).files


def test_snapshot_works_from_a_subdirectory(repo: Path) -> None:
    assert _spec(repo / "internal", exclude=("internal/*",)) == _spec(repo, exclude=("internal/*",))


def test_snapshot_shows_the_objects_a_push_sends(repo: Path) -> None:
    """``git replace`` changes what git shows, but a push sends the original object."""
    original = _git(repo, "rev-parse", "HEAD:README.md")
    _write(repo, {"harmless": "harmless\n"})
    _git(repo, "replace", original, _git(repo, "hash-object", "-w", "harmless"))
    with BlobReader(repo) as read:
        assert read(_spec(repo).files["README.md"].blob) == b"hello\n"


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"branch": "a..b"}, "'a..b' is not a valid branch name"),
        ({"message": " \n"}, "message is empty"),
    ],
)
def test_invalid_input_is_refused(repo: Path, changes: dict[str, Any], message: str) -> None:
    with pytest.raises(PublishReviewError, match=message):
        _spec(repo, **changes)


def test_a_snapshot_without_files_is_refused(repo: Path) -> None:
    with pytest.raises(PublishReviewError, match="nothing to publish"):
        _spec(repo, exclude=("*",))


def test_a_repository_without_commits_or_identity_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "fresh"
    root.mkdir()
    init_git_repo(root)
    with pytest.raises(PublishReviewError, match="git rev-parse failed"):
        _spec(root)
    _commit(root, {"a": "a"})
    _git(root, "config", "--unset", "user.email")
    _git(root, "config", "user.useConfigOnly", "true")
    with pytest.raises(PublishReviewError, match="git var failed"):
        _spec(root)


def test_a_directory_outside_git_or_a_missing_git_is_refused(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(PublishReviewError):
        _spec(tmp_path)
    monkeypatch.setenv("PATH", "")
    with pytest.raises(PublishReviewError, match="git could not run"):
        snapshot._git(repo, "status")


@pytest.mark.parametrize(
    ("patterns", "excluded"),
    [
        (("docs/internal/*",), ["docs/internal/plans/x.md", "docs/internal/y.md"]),
        ((), []),
    ],
)
def test_exclude_globs_reach_into_subfolders(
    patterns: tuple[str, ...], excluded: list[str]
) -> None:
    tracked = ["README.md", "docs/internal/plans/x.md", "docs/internal/y.md", "src/a.py"]
    assert snapshot.resolve_excluded_paths(tracked, patterns) == excluded


# --- commit_snapshot -------------------------------------------------------


def test_commit_has_the_reviewed_tree_message_identity_and_no_parent(repo: Path) -> None:
    spec = _spec(repo, exclude=("internal/*",), message="Grüße\n\n# kept")
    commit = commit_snapshot(repo, spec)
    assert _git(repo, "rev-parse", f"{commit}^{{tree}}") == spec.tree
    assert _git(repo, "log", "-1", "--format=%P|%B", commit) == "|Grüße\n\n# kept"
    assert _git(repo, "log", "-1", "--format=%an %ae %cn", commit) == "Tester t@example.com Tester"


def test_commit_runs_no_hook(repo: Path, tmp_path: Path) -> None:
    """A hook could change the content after the review."""
    marker = tmp_path / "hook-ran"
    for name in ("pre-commit", "commit-msg", "post-commit", "post-index-change"):
        hook = repo / ".git" / "hooks" / name
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f"#!/bin/sh\necho {name} >> '{marker}'\nexit 1\n")
        hook.chmod(0o755)
    spec = _spec(repo, exclude=("internal/*",))
    commit = commit_snapshot(repo, spec)
    assert _git(repo, "rev-parse", f"{commit}^{{tree}}") == spec.tree
    assert not marker.exists()


@pytest.mark.parametrize("variable", ["GIT_AUTHOR_NAME", "GIT_COMMITTER_EMAIL"])
def test_commit_refuses_another_identity(
    repo: Path, monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    spec = _spec(repo)
    monkeypatch.setenv(variable, "somebody-else")
    with pytest.raises(PublishReviewError, match=r"(?s)identity changed.*is now.*somebody-else"):
        commit_snapshot(repo, spec)


def test_commit_is_signed_only_when_configured(repo: Path, tmp_path: Path) -> None:
    gpg = tmp_path / "gpg"
    gpg.write_text(
        "#!/bin/sh\ncat >/dev/null\necho '[GNUPG:] SIG_CREATED ' >&2\necho FAKE-SIGNATURE\n"
    )
    gpg.chmod(0o755)
    _git(repo, "config", "gpg.program", str(gpg))
    spec = _spec(repo)
    assert "FAKE-SIGNATURE" not in _git(repo, "cat-file", "commit", commit_snapshot(repo, spec))
    _git(repo, "config", "commit.gpgsign", "true")
    assert "FAKE-SIGNATURE" in _git(repo, "cat-file", "commit", commit_snapshot(repo, spec))
    gpg.write_text("#!/bin/sh\nexit 1\n")
    with pytest.raises(PublishReviewError, match="git commit-tree failed"):
        commit_snapshot(repo, spec)


# --- read_published --------------------------------------------------------


def test_empty_mirror_has_no_published_files(repo: Path, mirror: Path) -> None:
    assert read_published(repo, str(mirror), "main", "demo") == PublishedState()


def test_published_files_come_from_the_exact_branch(repo: Path, mirror: Path) -> None:
    """``git ls-remote`` also lists a branch whose name ends in the whole ref."""
    decoy = "refs/heads/refs/heads/main"
    _git(repo, "push", "-q", str(mirror), f"HEAD:{decoy}", "HEAD:refs/tags/main")
    assert decoy in _git(repo, "ls-remote", "--heads", str(mirror), "refs/heads/main")
    assert read_published(repo, str(mirror), "main", "demo") == PublishedState()
    commit = commit_snapshot(repo, _spec(repo, exclude=("internal/*",)))
    _git(repo, "push", "-q", str(mirror), f"{commit}:refs/heads/other")
    _git(mirror, "update-ref", "refs/heads/main", commit)
    state = read_published(repo, str(mirror), "main", "demo")
    assert state.commit == commit
    assert set(state.files) == {"README.md"}


def test_published_objects_unknown_locally_are_fetched(
    repo: Path, mirror: Path, tmp_path: Path
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    init_git_repo(other, branch="main")
    for content in ("one\n", "two\n"):
        _commit(other, {"public.txt": content})
        _git(other, "tag", "-f", "v1")
        _git(other, "push", "-q", "--force", str(mirror), "HEAD:refs/heads/main", "v1")
        state = read_published(repo, str(mirror), "main", "my target: 1")
        with BlobReader(repo) as read:
            assert read(state.files["public.txt"].blob) == content.encode()
    assert _git(repo, "tag") == ""
    assert _git(repo, "for-each-ref", "--format=%(refname)", "refs/rrt/published").count("\n") == 0


def test_unreadable_mirror_is_never_an_empty_one(repo: Path, tmp_path: Path) -> None:
    url = f"file://bob:s3cret@{tmp_path}/missing.git"
    with pytest.raises(MirrorUnreadableError, match="git ls-remote failed") as error:
        read_published(repo, url, "main", "demo")
    assert "s3cret" not in str(error.value)


def test_mirror_with_missing_objects_is_unreadable(
    repo: Path, mirror: Path, tmp_path: Path
) -> None:
    """The branch is listed but cannot be fetched."""
    other = tmp_path / "other"
    other.mkdir()
    init_git_repo(other, branch="main")
    commit = _commit(other, {"public.txt": "x"})
    _git(other, "push", "-q", str(mirror), "HEAD:refs/heads/main")
    tree = _git(other, "rev-parse", "HEAD^{tree}")
    (mirror / "objects" / tree[:2] / tree[2:]).unlink()
    assert commit in _git(repo, "ls-remote", str(mirror))
    with pytest.raises(MirrorUnreadableError, match="git fetch failed"):
        read_published(repo, str(mirror), "main", "demo")


def test_fetched_state_that_cannot_be_listed_is_unreadable(
    repo: Path, mirror: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _git(repo, "push", "-q", str(mirror), "HEAD:refs/heads/main")

    def fail(root: Path, treeish: str) -> dict[str, TreeEntry]:
        raise PublishReviewError("broken tree")

    monkeypatch.setattr(snapshot, "_read_tree", fail)
    with pytest.raises(MirrorUnreadableError, match="broken tree"):
        read_published(repo, str(mirror), "main", "demo")


def test_branch_that_disappears_before_the_fetch_is_unreadable(
    repo: Path, mirror: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(snapshot, "_lists_ref", lambda listing, ref: True)
    with pytest.raises(MirrorUnreadableError, match="git fetch failed"):
        read_published(repo, str(mirror), "main", "demo")


def test_mirror_that_does_not_answer_is_unreadable(
    repo: Path, mirror: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(snapshot, "REMOTE_TIMEOUT", 0.0)
    with pytest.raises(MirrorUnreadableError, match="git ls-remote timed out"):
        read_published(repo, str(mirror), "main", "demo")


def test_mirror_without_a_git_program_is_unreadable(
    repo: Path, mirror: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", "")
    with pytest.raises(MirrorUnreadableError, match="git ls-remote could not run"):
        snapshot._ask_mirror(repo, str(mirror), "ls-remote")


# --- BlobReader ------------------------------------------------------------


def test_blob_reader_returns_many_blobs_exactly(repo: Path) -> None:
    contents = {f"f{i}": bytes([i]) * i + b"\n\0" * (i % 3) for i in range(200)}
    contents["big"] = b"x" * 300_000
    _commit(repo, dict(contents))
    files = _spec(repo).files
    with BlobReader(repo) as read:
        for name, content in contents.items():
            assert read(files[name].blob) == content


def test_blob_reader_refuses_missing_and_foreign_objects(repo: Path) -> None:
    with BlobReader(repo) as read:
        with pytest.raises(PublishReviewError, match="1111"):
            read("1" * 40)
        with pytest.raises(PublishReviewError, match="not a blob"):
            read(_git(repo, "rev-parse", "HEAD"))
        assert read(_git(repo, "rev-parse", "HEAD:README.md")) == b"hello\n"


def test_blob_reader_outside_a_repository_or_without_git(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(PublishReviewError), BlobReader(tmp_path) as read:
        read("1" * 40)
    monkeypatch.setenv("PATH", "")
    with pytest.raises(PublishReviewError, match="git could not run"):
        BlobReader(repo)


def test_blob_reader_refuses_when_git_stops(repo: Path) -> None:
    blob = _git(repo, "rev-parse", "HEAD:README.md")
    with BlobReader(repo) as read:
        read._process.kill()
        read._process.wait()
        with pytest.raises(PublishReviewError, match="git stopped"):
            read(blob)


def test_blob_reader_refuses_a_truncated_object(tmp_path: Path, repo: Path) -> None:
    """A short read must not look like a clean file."""
    program = tmp_path / "bin" / "git"
    program.parent.mkdir()
    program.write_text("#!/bin/sh\nread line\nprintf '%s blob 9\\nabc' \"$line\"\n")
    program.chmod(0o755)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("PATH", str(program.parent), prepend=os.pathsep)
        reader = BlobReader(repo)
    with reader as read, pytest.raises(PublishReviewError, match="incomplete"):
        read("1" * 40)


def test_the_trailer_is_found_behind_a_divider_line(repo: Path) -> None:
    from repo_release_tools.publish.snapshot import with_source_trailer

    message = with_source_trailer(repo, "Update\n\n---\nfooter", "a" * 40)
    commit = _git(repo, "commit-tree", "HEAD^{tree}", "-m", message)
    form = "--format=%(trailers:key=Rrt-Source-Commit,valueonly)"
    assert _git(repo, "log", "-1", form, commit).strip() == "a" * 40

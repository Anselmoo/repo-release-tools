"""Tests for ``publish.evaluate``: what needs an approval, and what it is bound to."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from dataclasses import replace
from typing import Any

import pytest

from repo_release_tools.config import ContentException, ContentRule, PublishTarget
from repo_release_tools.publish.evaluate import evaluate, fingerprint, policy_hash
from repo_release_tools.publish.models import (
    IDENTITY_PATH,
    MESSAGE_PATH,
    PublishedState,
    PublishReviewError,
    Review,
    SnapshotSpec,
    TreeEntry,
)

HOST = ContentRule("host", r"internal\.example")
LFS = (
    b"version https://git-lfs.github.com/spec/v1\n"
    b"oid sha256:4d7a214614ab2935c943f9e0ff69d22eadbb8f32b1258daaa5e2ca24d17e2393\nsize 12345\n"
)


class Store:
    """In-memory objects; reading a submodule entry would fail."""

    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}

    def tree(self, files: dict[str, bytes | str | TreeEntry]) -> dict[str, TreeEntry]:
        entries = {}
        for path, content in files.items():
            if isinstance(content, TreeEntry):
                entries[path] = content
                continue
            raw = content.encode() if isinstance(content, str) else content
            blob = hashlib.sha1(raw, usedforsecurity=False).hexdigest()
            self.blobs[blob] = raw
            entries[path] = TreeEntry("100644", blob)
        return entries

    def __call__(self, blob: str) -> bytes:
        return self.blobs[blob]


def _spec(files: dict[str, TreeEntry], **changes: str) -> SnapshotSpec:
    spec = SnapshotSpec(
        target="demo",
        remote_url="https://example.com/o/m.git",
        branch="main",
        message="Initial commit",
        identity="author A <a@example.com>\ncommitter A <a@example.com>",
        commit="c" * 40,
        tree="t" * 40,
        files=files,
    )
    return replace(spec, **changes)


def _review(
    files: dict[str, bytes | str | TreeEntry],
    published: dict[str, bytes | str | TreeEntry] | None = None,
    *,
    rules: tuple[ContentRule, ...] = (HOST,),
    exceptions: tuple[ContentException, ...] = (),
    policy: str = "policy",
    approve_changes: bool = False,
    **changes: str,
) -> Review:
    store = Store()
    state = (
        PublishedState()
        if published is None
        else PublishedState(commit="p" * 40, files=store.tree(published))
    )
    spec = _spec(store.tree(files), **changes)
    return evaluate(
        store,
        spec,
        state,
        rules=rules,
        exceptions=exceptions,
        policy_hash=policy,
        approve_changes=approve_changes,
    )


SUBMODULE = TreeEntry("160000", "1" * 40)
SUBMODULE_MOVED = TreeEntry("160000", "2" * 40)


@pytest.mark.parametrize(
    ("published", "current", "kind", "unchecked", "finding", "needed"),
    [
        (None, "clean", "new", False, False, True),
        (None, "internal.example", "new", False, True, True),
        (None, b"\0", "new", True, False, True),
        ("old", "clean", "changed", False, False, False),
        ("old", "internal.example", "changed", False, True, True),
        ("old", b"\0", "changed", True, False, True),
        ("old", b"\xff", "changed", True, False, True),
        ("old", LFS, "changed", True, False, True),
        (b"\0", "clean", "changed", False, False, False),
        ("clean", "clean", "same", False, False, False),
        ("internal.example", "internal.example", "same", False, True, True),
        (b"\0", b"\0", "same", False, False, False),
        (b"\xff", b"\xff", "same", False, False, False),
        (LFS, LFS, "same", False, False, False),
        (SUBMODULE, SUBMODULE, "same", False, False, False),
        (SUBMODULE, SUBMODULE_MOVED, "changed", True, False, True),
        (None, SUBMODULE, "new", True, False, True),
        ("old", SUBMODULE, "changed", True, False, True),
        (SUBMODULE, "clean", "changed", False, False, False),
        ("old", None, "removed", False, False, False),
        (b"\0", None, "removed", False, False, False),
    ],
)
def test_when_an_approval_is_needed(
    published: bytes | str | TreeEntry | None,
    current: bytes | str | TreeEntry | None,
    kind: str,
    unchecked: bool,
    finding: bool,
    needed: bool,
) -> None:
    """The decision table of issue #332, one row per state of one file."""
    review = _review(
        {} if current is None else {"f": current}, {} if published is None else {"f": published}
    )
    actual = {
        "new": tuple(change.path for change in review.new),
        "changed": tuple(change.path for change in review.changed),
        "removed": review.removed,
    }
    assert actual == {name: ("f",) if name == kind else () for name in actual}
    assert review.unchecked == (("f",) if unchecked else ())
    assert bool(review.findings) is finding
    assert review.needs_approval is needed


def test_empty_mirror_makes_every_file_new_in_path_order() -> None:
    review = _review({"b": "b", "a": "a", "c/d": "d"})
    assert [change.path for change in review.new] == ["a", "b", "c/d"]


# --- rules -----------------------------------------------------------------


def test_findings_name_the_place() -> None:
    line = "see internal.example twice: internal.example"
    review = _review(
        {"docs/a.md": f"one\r\n{line}\r\n", "internal.example.txt": "x"},
        message=f"First\n\n{line}",
        identity="author A <a@internal.example>\ncommitter B <b@example.com>",
    )
    assert [(f.path, f.line, f.text) for f in review.findings] == [
        (MESSAGE_PATH, 3, line),
        (IDENTITY_PATH, 1, "author A <a@internal.example>"),
        ("docs/a.md", 2, line),
        ("internal.example.txt", 0, "internal.example.txt"),
    ]
    assert {f.rule for f in review.findings} == {"host"}
    assert all(f.fingerprint == fingerprint("host", f.text) for f in review.findings)


@pytest.mark.parametrize(
    ("content", "lines"),
    [
        (b"key", [1]),
        (b"key\n", [1]),
        (b"\nkey\r\n\nkey", [2, 4]),
        (b"a\rkey\rb", [2]),
        (b"\xef\xbb\xbfkey\n", [1]),
        (b"a\x0ckey\n", []),
        (b"", []),
    ],
)
def test_anchored_rules_work_with_every_line_ending(content: bytes, lines: list[int]) -> None:
    review = _review({"f": content}, rules=(ContentRule("key", "^key$"),))
    assert [finding.line for finding in review.findings] == lines


def test_paths_of_unchecked_files_and_link_targets_are_checked() -> None:
    link = TreeEntry("120000", "l")
    store = Store()
    store.blobs["l"] = b"/srv/internal.example/x"
    files = store.tree({"internal.example.bin": b"\0", "internal.example.lib": SUBMODULE})
    review = evaluate(
        store,
        _spec({**files, "link": link}),
        PublishedState(commit="p" * 40, files=files),
        rules=(HOST,),
        exceptions=(),
        policy_hash="",
    )
    assert [(f.path, f.line) for f in review.findings] == [
        ("internal.example.bin", 0),
        ("internal.example.lib", 0),
        ("link", 1),
    ]


def test_rules_read_text_that_looks_like_an_lfs_pointer() -> None:
    """The pointer format must not hide content from the rules."""
    review = _review({"f": LFS + b"internal.example\n"}, {"f": LFS + b"internal.example\n"})
    assert [finding.line for finding in review.findings] == [4]


def test_an_invalid_rule_stops_the_evaluation() -> None:
    with pytest.raises(PublishReviewError, match="invalid pattern"):
        _review({"f": "x"}, rules=(ContentRule("broken", "("),))


# --- exceptions ------------------------------------------------------------


def _exception(**changes: str) -> ContentException:
    return replace(
        ContentException("host", "f", fingerprint("host", "x internal.example"), "Placeholder"),
        **changes,
    )


def test_an_exception_accepts_the_line_wherever_it_moves() -> None:
    old: dict[str, bytes | str | TreeEntry] = {"f": "x internal.example\n"}
    review = _review({"f": "new line\nx internal.example\n"}, old, exceptions=(_exception(),))
    assert review.findings == ()
    assert [(f.line, f.reason) for f in review.excepted] == [(2, "Placeholder")]
    assert not review.needs_approval


@pytest.mark.parametrize(
    ("content", "exception"),
    [
        ("x internal.example!", _exception()),
        ("x internal.example", _exception(path="g")),
        ("x internal.example", _exception(rule="other")),
        ("x internal.example", _exception(finding="0" * 16)),
    ],
)
def test_an_exception_for_something_else_does_not_count(
    content: str, exception: ContentException
) -> None:
    review = _review({"f": content}, {"f": content}, exceptions=(exception,))
    assert len(review.findings) == 1
    assert review.findings[0].reason is None
    assert review.excepted == ()


def test_fingerprint_is_stable_and_separates_rule_and_text() -> None:
    """Exceptions in repositories hold these values, so they must never change."""
    assert fingerprint("host", "x internal.example") == "febcfd7a6ec5ba3c"
    assert fingerprint("a", "bc") != fingerprint("ab", "c")
    assert len(fingerprint("host", "caf\udce9 \ud800")) == 16


# --- diffs -----------------------------------------------------------------


def _diff(current: bytes | str, published: bytes | str | TreeEntry | None) -> str | None:
    review = _review({"f": current}, {} if published is None else {"f": published})
    (change,) = review.new + review.changed
    return change.diff


def test_diffs() -> None:
    assert _diff("a\n", None) == "new file mode 100644\n--- /dev/null\n+++ b/f\n@@ -0,0 +1 @@\n+a"
    assert _diff("", None) == "new file mode 100644"
    assert _diff("a\nc\n", "a\nb\n") == "--- a/f\n+++ b/f\n@@ -1,2 +1,2 @@\n a\n-b\n+c"
    assert _diff("a", "a\n") == (
        "--- a/f\n+++ b/f\n@@ -1 +1 @@\n-a\n+a\n\\ No newline at end of file"
    )
    assert _diff(b"\0", "a\n") is None
    assert _diff(LFS, "a\n") is None


@pytest.mark.parametrize("old", [b"\0", SUBMODULE])
def test_diff_from_content_that_is_no_text(old: bytes | TreeEntry) -> None:
    diff = _diff("a\n", old)
    assert diff is not None
    assert "the published content is not text" in diff
    assert diff.endswith("@@ -0,0 +1 @@\n+a")


def test_mode_change_alone_is_a_change_with_a_diff() -> None:
    store = Store()
    files = store.tree({"f": "a\n"})
    executable = {"f": replace(files["f"], mode="100755")}
    review = evaluate(
        store,
        _spec(executable),
        PublishedState(commit="p", files=files),
        rules=(),
        exceptions=(),
        policy_hash="",
    )
    assert review.changed[0].diff == "old mode 100644\nnew mode 100755"


# --- inner parts -----------------------------------------------------------


def _zipped(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def test_an_archive_is_searched_and_still_counts_as_unchecked() -> None:
    wheel = _zipped({"internal.example/x": "", "a/METADATA": "one\nHome: internal.example"})
    review = _review({"a.whl": wheel}, {"a.whl": b"\0"})
    assert [(f.path, f.line, f.file) for f in review.findings] == [
        ("a.whl!/internal.example/x", 0, "a.whl"),
        ("a.whl!/a/METADATA", 2, "a.whl"),
    ]
    assert review.unchecked == ("a.whl",)
    assert list(review.pending) == ["a.whl"]
    accepted = _exception(
        path="a.whl!/a/METADATA", finding=fingerprint("host", "Home: internal.example")
    )
    left = _review({"a.whl": wheel}, {"a.whl": wheel}, exceptions=(accepted,))
    assert [f.path for f in left.findings] == ["a.whl!/internal.example/x"]


def test_a_notebook_match_counts_once() -> None:
    def notebook(*source: str) -> str:
        return json.dumps({"cells": [{"source": source}]}, indent=1)

    whole = _review({"n.ipynb": notebook('see "internal.example"\n', "ü internal.example")})
    assert [(f.path, f.line) for f in whole.findings] == [("n.ipynb", 5), ("n.ipynb", 6)]
    split = _review({"n.ipynb": notebook("see internal", ".example")})
    assert [(f.path, f.line, f.file) for f in split.findings] == [("n.ipynb!/cell 1", 1, "n.ipynb")]


# --- pending files -----------------------------------------------------------


def test_pending_names_every_decision_and_outlives_other_changes() -> None:
    files: dict[str, bytes | str | TreeEntry] = {
        "bad": "internal.example",
        "bin": b"\0",
        "new": "clean",
        "old": "changed",
    }
    published: dict[str, bytes | str | TreeEntry] = {"bad": "x", "bin": b"\0\0", "old": "x"}
    review = _review(files, published, message="at internal.example")
    assert list(review.pending) == [MESSAGE_PATH, "bad", "bin", "new"]
    assert (IDENTITY_PATH in _review({}, {}, identity="internal.example").pending) is True
    later = _review(files | {"old": "again"}, published, message="other", commit="e" * 40)
    assert later.pending == {k: v for k, v in review.pending.items() if k != MESSAGE_PATH}
    changes: list[dict[str, Any]] = [
        {"target": "x"},
        {"branch": "x"},
        {"remote_url": "https://example.com/x"},
    ]
    for change in changes:
        assert _review(files, published, **change).pending["new"] != review.pending["new"]
    assert _review(files | {"new": "2"}, published).pending["new"] != review.pending["new"]
    strict = _review(files, published, rules=(HOST, ContentRule("c", "clean")))
    assert strict.pending["new"] != review.pending["new"]


# --- digest ----------------------------------------------------------------


def test_digest_is_stable() -> None:
    """The format version has to change whenever this value does."""
    assert (
        _review({"f": "internal.example"}).digest
        == "52ccb98b2e36b1903a2317fbe57bf29af9868ee4668066b4886d0534f690799e"
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"target": "other"},
        {"kind": "tree"},
        {"remote_url": "https://example.com/o/other.git"},
        {"branch": "other"},
        {"message": "other"},
        {"commit": "d" * 40},
        {"policy": "other"},
    ],
)
def test_digest_covers_the_publish(changes: dict[str, Any]) -> None:
    files: dict[str, bytes | str | TreeEntry] = {"f": "x"}
    changed: dict[str, Any] = {"policy": "policy", **changes}
    assert _review(files).digest != _review(files, **changed).digest


def test_digest_covers_content_mirror_and_findings() -> None:
    digests = [
        _review({"f": "x"}).digest,
        _review({"f": "y"}).digest,
        _review({"g": "x"}).digest,
        _review({"f": "x"}, {}).digest,
        _review({"f": "x"}, {"f": "x"}).digest,
        _review({"f": "x"}, {"f": "y"}).digest,
        _review({"f": "x"}, rules=(ContentRule("x", "x"),)).digest,
        _review({"f": "x"}, rules=(ContentRule("y", "x"),)).digest,
        _review({"f": "x"}, identity="author x").digest,
        _review({"f": "x"}, identity="author x", rules=(ContentRule("x", "author x"),)).digest,
    ]
    same = {frozenset({0, 3})}
    for i, left in enumerate(digests):
        for j in range(i):
            assert (left == digests[j]) is (frozenset({i, j}) in same), (i, j)


def test_digest_ignores_how_the_same_mirror_is_addressed() -> None:
    """A person approves over SSH and CI publishes over HTTPS."""
    files: dict[str, bytes | str | TreeEntry] = {"f": "x"}
    urls = ("git@Example.com:o/m.git", "ssh://git@example.com/o/m", "https://example.com/o/m.git")
    assert len({_review(files, remote_url=url).digest for url in urls}) == 1


def test_digest_ignores_the_order_of_files_and_rules() -> None:
    other = ContentRule("x", "x")
    one = _review({"a": "x internal.example", "b": "x"}, rules=(HOST, other))
    two = _review({"b": "x", "a": "x internal.example"}, rules=(other, HOST))
    assert one.digest == two.digest


def test_digest_accepts_names_that_are_not_utf8() -> None:
    assert _review({"caf\udce9": "x"}).digest != _review({"caf\udcea": "x"}).digest


# --- policy hash -----------------------------------------------------------

_TARGET = PublishTarget(
    remote="m",
    require_approval=True,
    exclude=("a", "b"),
    approval_sources=("note", "github"),
    content_rules=(HOST, ContentRule("x", "x")),
    exceptions=(_exception(), _exception(path="g")),
)


@pytest.mark.parametrize(
    "changes",
    [
        {"exclude": ("a",)},
        {"include": ("a",)},
        {"history": "keep"},
        {"approval_sources": ("note",)},
        {"approval_environment": "other"},
        {"content_rules": (HOST,)},
        {"content_rules": (HOST, ContentRule("x", "y"))},
        {"exceptions": ()},
        {"exceptions": (_exception(), _exception(path="g", reason="other"))},
    ],
)
def test_policy_hash_covers_the_policy(changes: dict[str, Any]) -> None:
    changed = replace(_TARGET, **changes)
    assert policy_hash(changed) != policy_hash(_TARGET)


def test_policy_hash_ignores_order_and_counts_excludes_of_the_command_line() -> None:
    reordered = replace(
        _TARGET,
        exclude=_TARGET.exclude[::-1],
        approval_sources=_TARGET.approval_sources[::-1],
        content_rules=_TARGET.content_rules[::-1],
        exceptions=_TARGET.exceptions[::-1],
    )
    assert policy_hash(reordered) == policy_hash(_TARGET)
    assert policy_hash(_TARGET, extra_exclude=("a",)) == policy_hash(_TARGET)
    assert policy_hash(_TARGET, extra_exclude=("c",)) != policy_hash(_TARGET)


def test_a_commit_review_approves_a_changed_file_for_that_review_only() -> None:
    """Only the difference to the parent was shown, so the rest of the file is unseen."""
    files: dict[str, bytes | str | TreeEntry] = {"a": "secret\ninternal.example", "b": "\0"}
    parent: dict[str, bytes | str | TreeEntry] = {"a": "secret"}
    seen = _review(files, parent, kind="commit")
    assert list(seen.pending) == ["a", "b"]
    snapshot = _review(files, {})
    assert seen.pending["a"] != snapshot.pending["a"]
    # A new file was shown in full.
    assert seen.pending["b"] == snapshot.pending["b"]


def test_a_finding_in_the_file_name_hides_none_inside_the_file() -> None:
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as archive:
        archive.writestr("cfg.txt", "internal.example")
    review = _review({"internal.example.zip": packed.getvalue()})
    assert [(f.path, f.line) for f in review.findings] == [
        ("internal.example.zip", 0),
        ("internal.example.zip!/cfg.txt", 1),
    ]


def test_changed_files_need_an_approval_when_the_target_asks_for_it() -> None:
    files: dict[str, bytes | str | TreeEntry] = {"a.txt": "new", "same.txt": "same"}
    published: dict[str, bytes | str | TreeEntry] = {
        "a.txt": "old",
        "same.txt": "same",
        "gone.txt": "x",
    }
    assert not _review(files, published).needs_approval
    review = _review(files, published, approve_changes=True)
    assert review.needs_approval
    assert list(review.pending) == ["a.txt"]
    # Removing a file makes nothing public.
    assert not _review({"same.txt": "same"}, published, approve_changes=True).needs_approval


def test_the_approval_of_a_change_ends_when_the_published_version_moves() -> None:
    """A person saw only the difference to one published version."""
    seen = _review({"a": "new"}, {"a": "old"}, approve_changes=True).pending["a"]
    assert _review({"a": "new"}, {"a": "old"}, approve_changes=True, commit="d" * 40).pending == {
        "a": seen
    }
    assert _review({"a": "new"}, {"a": "other"}, approve_changes=True).pending["a"] != seen
    assert _review({"a": "new"}, {}, approve_changes=True).pending["a"] != seen


def test_the_policy_hash_changes_only_when_changes_need_an_approval() -> None:
    """Approvals recorded before the option existed stay valid without it."""
    target = PublishTarget("public", require_approval=True)
    strict = replace(target, require_approval_for_changes=True)
    assert policy_hash(target) == (
        "b94ae2b15406882dea46a44acc51fa0d3e4a84149b8f5494c61cfe6e6d5d6b4b"
    )
    assert policy_hash(strict) != policy_hash(target)

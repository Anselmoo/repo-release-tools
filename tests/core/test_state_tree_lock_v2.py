"""Tests for the deterministic, line-mergeable schema-2 tree lock."""

from __future__ import annotations

import hashlib
import os
import stat
import tomllib
from pathlib import Path

import pytest

from repo_release_tools import state
from repo_release_tools.state import (
    TREE_LOCK_SCHEMA,
    hash_content,
    merge_tree_lock_paths,
    read_lock,
    render_tree_lock,
    tree_lock_is_current,
    tree_lock_is_legacy,
    tree_lock_leaves,
    tree_lock_sort_key,
    tree_lock_summary,
    write_tree_lock,
)

LEGACY_META = {"entry_count": 3, "tree_hash": "sha256:x"}


def _write_legacy(lock_path: Path, snapshot: dict[str, object] | None = None) -> None:
    """Write a realistic on-disk legacy lock: ``[meta]`` without ``schema``."""
    snap = snapshot or LEGACY_META
    lock_path.write_text(
        "[meta]\n"
        'generated_at = "2026-01-01T00:00:00+00:00"\n'
        'rrt_version = "1.0.0"\n'
        "\n"
        "[snapshot]\n"
        f"entry_count = {snap['entry_count']}\n"
        f'tree_hash = "{snap["tree_hash"]}"\n'
        'updated_at = "2026-01-01T00:00:00+00:00"\n'
        "ignored_count = 4\n",
        encoding="utf-8",
    )


def test_schema_constant() -> None:
    assert TREE_LOCK_SCHEMA == 2


def test_render_tree_lock_hash_order_dedup_layout() -> None:
    first, second = sorted(["a/", "b"], key=tree_lock_sort_key)
    assert render_tree_lock(["b", "a/", "b"]) == (
        f'[meta]\nschema = 2\n\n[snapshot]\npaths = [\n    "{first}",\n    "{second}",\n]\n'
    )


def test_tree_lock_sort_key_is_sha256_then_path() -> None:
    assert tree_lock_sort_key("notes/0001.md") == (
        hashlib.sha256(b"notes/0001.md").hexdigest(),
        "notes/0001.md",
    )
    assert tree_lock_sort_key("ümlaut")[0] == hashlib.sha256("ümlaut".encode()).hexdigest()


def test_render_tree_lock_uses_hash_order() -> None:
    paths = ["notes/0001.md", "notes/0002.md", "notes/0003.md", "src/a.py"]
    expected = sorted(paths, key=tree_lock_sort_key)
    assert expected != sorted(paths)
    parsed = tomllib.loads(render_tree_lock(paths))
    assert parsed["snapshot"]["paths"] == expected


def test_render_tree_lock_is_independent_of_input_order() -> None:
    paths = ["b", "a/", "c.txt", "d/e"]
    assert render_tree_lock(paths) == render_tree_lock(reversed(paths))


def test_neighbouring_names_are_scattered() -> None:
    paths = [f"notes/{i:04d}.md" for i in range(200)]
    rendered = tomllib.loads(render_tree_lock(paths))["snapshot"]["paths"]
    adjacent = sum(1 for left, right in zip(rendered, rendered[1:]) if right == _next(left))
    assert adjacent < 20


def _next(path: str) -> str:
    """Return the alphabetical successor of a ``notes/NNNN.md`` sample path."""
    number = int(path.removeprefix("notes/").removesuffix(".md"))
    return f"notes/{number + 1:04d}.md"


def test_render_tree_lock_empty() -> None:
    text = render_tree_lock([])
    assert "paths = []" in text
    assert tomllib.loads(text) == {"meta": {"schema": 2}, "snapshot": {"paths": []}}


def test_render_tree_lock_escapes_and_round_trips() -> None:
    paths = ["a b/c.txt", 'q"uote', "back\\slash", "ümlaut.md"]
    parsed = tomllib.loads(render_tree_lock(paths))
    assert parsed["snapshot"]["paths"] == sorted(paths, key=tree_lock_sort_key)


def test_render_tree_lock_has_no_volatile_fields() -> None:
    text = render_tree_lock(["a"])
    for key in (
        "generated_at",
        "updated_at",
        "rrt_version",
        "ignored_count",
        "tree_hash",
        "entry_count",
    ):
        assert key not in text


def test_write_tree_lock_creates_parent_dirs(tmp_path: Path) -> None:
    lock = tmp_path / "nested" / ".rrt" / "tree.lock.toml"
    assert write_tree_lock(lock, ["a"]) is True
    assert lock.read_text(encoding="utf-8") == render_tree_lock(["a"])


def test_write_tree_lock_skips_identical(tmp_path: Path) -> None:
    lock = tmp_path / "tree.lock.toml"
    assert write_tree_lock(lock, ["a", "b/"]) is True
    before = lock.stat().st_mtime_ns
    assert write_tree_lock(lock, ["b/", "a"]) is False
    assert lock.stat().st_mtime_ns == before


def test_write_tree_lock_rewrites_on_change(tmp_path: Path) -> None:
    lock = tmp_path / "tree.lock.toml"
    write_tree_lock(lock, ["a"])
    assert write_tree_lock(lock, ["a", "b"]) is True
    assert tomllib.loads(lock.read_text(encoding="utf-8"))["snapshot"]["paths"] == sorted(
        ["a", "b"], key=tree_lock_sort_key
    )


def test_write_tree_lock_ignores_line_ending_only_difference(tmp_path: Path) -> None:
    lock = tmp_path / "tree.lock.toml"
    crlf = render_tree_lock(["a", "b"]).replace("\n", "\r\n").encode("utf-8")
    lock.write_bytes(crlf)
    assert write_tree_lock(lock, ["a", "b"]) is False
    assert lock.read_bytes() == crlf


def test_write_tree_lock_failed_replace_keeps_old_lock_and_removes_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = tmp_path / "tree.lock.toml"
    write_tree_lock(lock, ["a"])
    before = lock.read_bytes()

    def boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(state.os, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        write_tree_lock(lock, ["a", "b"])
    assert lock.read_bytes() == before
    assert [item.name for item in tmp_path.iterdir()] == ["tree.lock.toml"]


def test_write_tree_lock_failed_first_write_leaves_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = tmp_path / "tree.lock.toml"

    def boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(state.os, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        write_tree_lock(lock, ["a"])
    assert list(tmp_path.iterdir()) == []


def test_write_tree_lock_leaves_no_temp_files_after_success(tmp_path: Path) -> None:
    lock = tmp_path / "tree.lock.toml"
    write_tree_lock(lock, ["a"])
    write_tree_lock(lock, ["a", "b"])
    assert [item.name for item in tmp_path.iterdir()] == ["tree.lock.toml"]


def test_write_tree_lock_keeps_permissions_of_existing_lock(tmp_path: Path) -> None:
    lock = tmp_path / "tree.lock.toml"
    write_tree_lock(lock, ["a"])
    lock.chmod(0o640)
    write_tree_lock(lock, ["a", "b"])
    assert stat.S_IMODE(lock.stat().st_mode) == 0o640


def test_write_tree_lock_new_file_honours_umask(tmp_path: Path) -> None:
    old = os.umask(0o022)
    try:
        lock = tmp_path / "tree.lock.toml"
        write_tree_lock(lock, ["a"])
    finally:
        os.umask(old)
    assert stat.S_IMODE(lock.stat().st_mode) == 0o644


def test_write_tree_lock_repairs_a_lock_that_is_not_utf8(tmp_path: Path) -> None:
    lock = tmp_path / "tree.lock.toml"
    lock.write_bytes(b'[meta]\nschema = 2\n\n[snapshot]\npaths = ["caf\xe9"]\n')

    assert write_tree_lock(lock, ["a"]) is True

    assert lock.read_bytes() == render_tree_lock(["a"]).encode("utf-8")
    assert write_tree_lock(lock, ["a"]) is False


def test_write_tree_lock_rewrites_legacy_lock(tmp_path: Path) -> None:
    lock = tmp_path / "tree.lock.toml"
    _write_legacy(lock)
    assert write_tree_lock(lock, ["a"]) is True
    assert tomllib.loads(lock.read_text(encoding="utf-8"))["meta"]["schema"] == 2


def test_is_legacy() -> None:
    assert tree_lock_is_legacy({}) is True
    assert tree_lock_is_legacy({"meta": {}}) is True
    assert tree_lock_is_legacy({"meta": {"schema": 1}}) is True
    assert tree_lock_is_legacy({"meta": {"schema": 2}}) is False
    assert tree_lock_is_legacy({"meta": {"schema": 3}}) is False


def test_summary_schema2() -> None:
    ordered = sorted(["b", "a/"], key=tree_lock_sort_key)
    data = tomllib.loads(render_tree_lock(["b", "a/"]))
    assert tree_lock_summary(data) == {
        "schema": 2,
        "entry_count": 2,
        "tree_hash": hash_content("\n".join(ordered)),
        "paths": ordered,
    }


def test_summary_schema2_deduplicates_paths() -> None:
    ordered = sorted(["a/", "b"], key=tree_lock_sort_key)
    data = {"meta": {"schema": 2}, "snapshot": {"paths": [*ordered, ordered[0], ordered[1]]}}
    summary = tree_lock_summary(data)
    assert summary["paths"] == ordered
    assert summary["entry_count"] == 2
    assert summary["tree_hash"] == hash_content("\n".join(ordered))


def test_summary_legacy(tmp_path: Path) -> None:
    lock = tmp_path / "tree.lock.toml"
    _write_legacy(lock, {"entry_count": 7, "tree_hash": "sha256:abc"})
    data = read_lock(lock)
    assert tree_lock_is_legacy(data) is True
    assert tree_lock_summary(data) == {
        "schema": 1,
        "entry_count": 7,
        "tree_hash": "sha256:abc",
        "paths": None,
    }


def test_summary_empty() -> None:
    assert tree_lock_summary({}) == {
        "schema": 0,
        "entry_count": None,
        "tree_hash": None,
        "paths": None,
    }


def test_is_current_schema2_match(tmp_path: Path) -> None:
    lock = tmp_path / "tree.lock.toml"
    write_tree_lock(lock, ["a", "b"])
    assert tree_lock_is_current(lock, {"paths": ["b", "a"]}) == (True, [])


def test_is_current_schema2_reports_added_and_removed(tmp_path: Path) -> None:
    lock = tmp_path / "tree.lock.toml"
    write_tree_lock(lock, ["keep.py", "gone.py"])
    ok, msgs = tree_lock_is_current(lock, {"paths": ["keep.py", "new.py"]})
    assert not ok
    assert len(msgs) == 1
    assert msgs[0].splitlines() == [
        "Tree structure changed since snapshot:",
        "  + new.py",
        "  - gone.py",
    ]


def test_is_current_schema2_caps_listing(tmp_path: Path) -> None:
    lock = tmp_path / "tree.lock.toml"
    write_tree_lock(lock, [])
    added = [f"f{i:02d}.py" for i in range(30)]
    ok, msgs = tree_lock_is_current(lock, {"paths": added})
    assert not ok
    lines = msgs[0].splitlines()
    assert lines[0] == "Tree structure changed since snapshot:"
    assert lines[1:21] == [f"  + {p}" for p in added[:20]]
    assert lines[21] == "  … and 10 more"
    assert len(lines) == 22


def test_is_current_schema2_cap_spans_added_then_removed(tmp_path: Path) -> None:
    lock = tmp_path / "tree.lock.toml"
    old = [f"old{i:02d}" for i in range(5)]
    write_tree_lock(lock, old)
    new = [f"new{i:02d}" for i in range(18)]
    ok, msgs = tree_lock_is_current(lock, {"paths": new})
    assert not ok
    lines = msgs[0].splitlines()
    assert lines[1:19] == [f"  + {p}" for p in new]
    assert lines[19:21] == [f"  - {p}" for p in old[:2]]
    assert lines[21] == "  … and 3 more"


def test_is_current_schema2_without_paths_reports_missing(tmp_path: Path) -> None:
    lock = tmp_path / "tree.lock.toml"
    lock.write_text("[meta]\nschema = 2\n", encoding="utf-8")
    ok, msgs = tree_lock_is_current(lock, {"paths": []})
    assert not ok
    assert msgs == ["Tree snapshot not found in lockfile"]


def test_is_current_legacy_lock_uses_hash(tmp_path: Path) -> None:
    lock = tmp_path / "tree.lock.toml"
    _write_legacy(lock, {"entry_count": 2, "tree_hash": "sha256:x"})
    same = {"paths": ["a"], "entry_count": 2, "tree_hash": "sha256:x"}
    assert tree_lock_is_current(lock, same) == (True, [])
    other = {"paths": ["a"], "entry_count": 3, "tree_hash": "sha256:y"}
    ok, msgs = tree_lock_is_current(lock, other)
    assert not ok
    assert msgs[0].startswith("Tree structure changed since snapshot:")
    assert "entry count:" in msgs[0]


def test_render_tree_lock_escapes_control_characters_and_round_trips() -> None:
    paths = ["cr\rname", "tab\tname", "ctl\x01name", "del\x7fname", "nl\nname"]
    parsed = tomllib.loads(render_tree_lock(paths))
    assert parsed["snapshot"]["paths"] == sorted(paths, key=tree_lock_sort_key)


def test_leaves_drop_every_ancestor_directory() -> None:
    paths = ["a/", "a/b/", "a/b/c.py", "a/d.py", "e/", "f.py"]
    assert tree_lock_leaves(paths) == ["a/b/c.py", "a/d.py", "e/", "f.py"]


def test_leaves_keep_files_and_childless_directories() -> None:
    assert tree_lock_leaves(["x/", "y.py", "z/w/"]) == ["x/", "y.py", "z/w/"]


def test_leaves_deduplicate_and_sort() -> None:
    assert tree_lock_leaves(["b", "a", "b"]) == ["a", "b"]
    assert tree_lock_leaves([]) == []


def test_leaves_are_idempotent() -> None:
    paths = ["a/", "a/b/", "a/b/c.py", "e/"]
    once = tree_lock_leaves(paths)
    assert tree_lock_leaves(once) == once


def test_leaves_do_not_treat_a_name_prefix_as_an_ancestor() -> None:
    assert tree_lock_leaves(["ab/", "a/x"]) == ["a/x", "ab/"]
    assert tree_lock_leaves(["a.py", "a/x"]) == ["a.py", "a/x"]


def test_summary_counts_leaves_of_a_lock_that_lists_directories() -> None:
    data = {"meta": {"schema": 2}, "snapshot": {"paths": ["d/", "d/x", "d/y", "e/"]}}
    summary = tree_lock_summary(data)
    leaves = sorted(["d/x", "d/y", "e/"], key=tree_lock_sort_key)
    assert summary["paths"] == leaves
    assert summary["entry_count"] == 3
    assert summary["tree_hash"] == hash_content("\n".join(leaves))


def test_is_current_compares_leaf_sets_on_both_sides(tmp_path: Path) -> None:
    lock = tmp_path / "tree.lock.toml"
    lock.write_text('[meta]\nschema = 2\n\n[snapshot]\npaths = ["d/", "d/x"]\n', encoding="utf-8")
    assert tree_lock_is_current(lock, {"paths": ["d/x"]}) == (True, [])
    assert tree_lock_is_current(lock, {"paths": ["d/", "d/x"]}) == (True, [])


def test_merge_when_each_side_deletes_a_different_child() -> None:
    base = {"d/x", "d/y"}
    assert merge_tree_lock_paths(base, {"d/y"}, {"d/x"}) == []


def test_merge_when_one_side_removes_the_directory_and_the_other_adds_a_child() -> None:
    assert merge_tree_lock_paths({"d/x"}, set(), {"d/x", "d/y"}) == ["d/y"]


def test_merge_reduces_old_format_locks_that_list_directories() -> None:
    base = {"d/", "d/x", "d/y"}
    assert merge_tree_lock_paths(base, {"d/", "d/y"}, {"d/", "d/x"}) == []


def test_merge_drops_a_directory_that_gained_a_child_on_the_other_side() -> None:
    assert merge_tree_lock_paths(set(), {"a/"}, {"a/c/"}) == ["a/c/"]

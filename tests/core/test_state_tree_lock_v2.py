"""Tests for the deterministic, line-mergeable schema-2 tree lock."""

from __future__ import annotations

import tomllib
from pathlib import Path

from repo_release_tools.state import (
    TREE_LOCK_SCHEMA,
    hash_content,
    read_lock,
    render_tree_lock,
    tree_lock_is_current,
    tree_lock_is_legacy,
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


def test_render_tree_lock_sorted_dedup_layout() -> None:
    assert render_tree_lock(["b", "a/", "b"]) == (
        '[meta]\nschema = 2\n\n[snapshot]\npaths = [\n    "a/",\n    "b",\n]\n'
    )


def test_render_tree_lock_empty() -> None:
    text = render_tree_lock([])
    assert "paths = []" in text
    assert tomllib.loads(text) == {"meta": {"schema": 2}, "snapshot": {"paths": []}}


def test_render_tree_lock_escapes_and_round_trips() -> None:
    paths = ["a b/c.txt", 'q"uote', "back\\slash", "ümlaut.md"]
    parsed = tomllib.loads(render_tree_lock(paths))
    assert parsed["snapshot"]["paths"] == sorted(paths)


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
    assert tomllib.loads(lock.read_text(encoding="utf-8"))["snapshot"]["paths"] == ["a", "b"]


def test_write_tree_lock_ignores_line_ending_only_difference(tmp_path: Path) -> None:
    lock = tmp_path / "tree.lock.toml"
    crlf = render_tree_lock(["a", "b"]).replace("\n", "\r\n").encode("utf-8")
    lock.write_bytes(crlf)
    assert write_tree_lock(lock, ["a", "b"]) is False
    assert lock.read_bytes() == crlf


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
    data = tomllib.loads(render_tree_lock(["b", "a/"]))
    assert tree_lock_summary(data) == {
        "schema": 2,
        "entry_count": 2,
        "tree_hash": hash_content("a/\nb"),
        "paths": ["a/", "b"],
    }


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
        "  - suggestion: run 'rrt tree --snapshot' to refresh",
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
    assert lines[22] == "  - suggestion: run 'rrt tree --snapshot' to refresh"
    assert len(lines) == 23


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
    assert parsed["snapshot"]["paths"] == sorted(paths)

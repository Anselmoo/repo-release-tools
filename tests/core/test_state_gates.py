"""Tests for the hash-ordered exceptions file `.rrt/gates.toml`."""

from __future__ import annotations

import os
import re
import tomllib
from pathlib import Path

import pytest

from repo_release_tools.state import (
    GATES_DEFAULT,
    GATES_NAME,
    GATES_SCHEMA,
    gates_path,
    merge_gates,
    parse_gates,
    read_gates,
    render_gates,
    tree_lock_sort_key,
    write_gates,
)


def test_names_and_path(tmp_path: Path) -> None:
    assert GATES_NAME == "gates.toml"
    assert GATES_DEFAULT == ".rrt/gates.toml"
    assert GATES_SCHEMA == 1
    assert gates_path(tmp_path) == tmp_path / ".rrt" / "gates.toml"


def test_render_exact_layout() -> None:
    mapping = {"NOTES.md": "Maintainer notes", "scripts/": "Developer helper scripts"}
    text = render_gates(mapping)
    lines = text.splitlines()
    assert lines[:4] == ["[meta]", "schema = 1", "", "[exceptions]"]
    assert sorted(lines[4:]) == sorted(
        ['"scripts/" = "Developer helper scripts"', '"NOTES.md" = "Maintainer notes"']
    )
    assert text.endswith("\n") and not text.endswith("\n\n")


def test_render_empty_mapping_keeps_the_header() -> None:
    assert render_gates({}) == "[meta]\nschema = 1\n\n[exceptions]\n"


def test_render_gates_hash_order() -> None:
    keys = [f"notes/{n:04d}.md" for n in range(1, 4)]
    text = render_gates({key: "Note" for key in keys})
    rendered = [line.split('"')[1] for line in text.splitlines()[4:]]
    assert rendered == sorted(keys, key=tree_lock_sort_key)
    assert rendered != sorted(keys)


def test_render_gates_round_trips_escapes() -> None:
    mapping = {'we"ird\\name.md': 'Say "hi" \\ grüße\tend', "café/": "ü"}
    assert tomllib.loads(render_gates(mapping))["exceptions"] == mapping


def test_write_gates_skips_identical(tmp_path: Path) -> None:
    path = gates_path(tmp_path)
    assert write_gates(path, {"NOTES.md": "Notes"}) is True
    os.utime(path, (1_000_000, 1_000_000))
    assert write_gates(path, {"NOTES.md": "Notes"}) is False
    assert path.stat().st_mtime == 1_000_000


def test_write_gates_ignores_crlf_only_difference(tmp_path: Path) -> None:
    path = gates_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_bytes(render_gates({"NOTES.md": "Notes"}).replace("\n", "\r\n").encode())
    assert write_gates(path, {"NOTES.md": "Notes"}) is False


def test_write_gates_rewrites_on_change(tmp_path: Path) -> None:
    path = gates_path(tmp_path)
    write_gates(path, {"NOTES.md": "Notes"})
    assert write_gates(path, {"NOTES.md": "Other"}) is True
    assert read_gates(path) == {"NOTES.md": "Other"}
    assert not list(path.parent.glob("*.tmp"))


def test_read_gates_missing_file_is_empty(tmp_path: Path) -> None:
    assert read_gates(gates_path(tmp_path)) == {}


def test_read_gates_without_exceptions_table_is_empty(tmp_path: Path) -> None:
    path = tmp_path / "gates.toml"
    path.write_text("[meta]\nschema = 1\n", encoding="utf-8")
    assert read_gates(path) == {}


def test_read_gates_rejects_non_string_values(tmp_path: Path) -> None:
    path = tmp_path / "gates.toml"
    path.write_text('[exceptions]\n"NOTES.md" = 3\n', encoding="utf-8")
    with pytest.raises(ValueError, match="purpose string"):
        read_gates(path)


def test_read_gates_rejects_a_non_table(tmp_path: Path) -> None:
    path = tmp_path / "gates.toml"
    path.write_text("exceptions = 3\n", encoding="utf-8")
    with pytest.raises(ValueError, match="purpose string"):
        read_gates(path)


def test_read_gates_propagates_parse_errors(tmp_path: Path) -> None:
    path = tmp_path / "gates.toml"
    path.write_text("<<<<<<< ours\n", encoding="utf-8")
    with pytest.raises(tomllib.TOMLDecodeError):
        read_gates(path)
    path.write_bytes(b"\xff\xfe")
    with pytest.raises(UnicodeDecodeError):
        read_gates(path)


def test_merge_gates_union_and_conflicts() -> None:
    base = {"keep": "k", "edit": "old", "drop": "d", "clash": "old", "gone": "g"}
    ours = {
        "keep": "k",
        "edit": "new",
        "drop": "d",
        "clash": "mine",
        "added-ours": "a",
        "gone": "g",
    }
    theirs = {"keep": "k", "edit": "old", "clash": "theirs", "added-theirs": "t"}
    merged, conflicts = merge_gates(base, ours, theirs)
    assert merged == {
        "keep": "k",
        "edit": "new",
        "clash": "mine",
        "added-ours": "a",
        "added-theirs": "t",
    }
    assert conflicts == ["clash"]


def test_merge_gates_both_sides_add_different_keys() -> None:
    assert merge_gates({}, {"a": "1"}, {"b": "2"}) == ({"a": "1", "b": "2"}, [])


def test_merge_gates_same_change_on_both_sides_is_not_a_conflict() -> None:
    assert merge_gates({"a": "1"}, {"a": "2"}, {"a": "2"}) == ({"a": "2"}, [])
    assert merge_gates({"a": "1"}, {}, {}) == ({}, [])


def test_merge_gates_takes_theirs_when_only_theirs_changed() -> None:
    assert merge_gates({"a": "1"}, {"a": "1"}, {"a": "2"}) == ({"a": "2"}, [])
    assert merge_gates({"a": "1"}, {"a": "1"}, {}) == ({}, [])


def test_merge_gates_conflict_with_our_deletion_omits_the_key() -> None:
    assert merge_gates({"a": "1"}, {}, {"a": "2"}) == ({}, ["a"])


def test_gates_file_has_no_timestamps() -> None:
    text = render_gates({"NOTES.md": "Notes", "scripts/": "Helpers"})
    assert "generated_at" not in text
    assert not re.search(r"\d{4}-\d{2}-\d{2}", text)


def test_parse_gates_reads_bytes_like_read_gates() -> None:
    raw = render_gates({"NOTES.md": "Notes"}).encode()
    assert parse_gates(raw) == {"NOTES.md": "Notes"}
    assert parse_gates(b"") == {}


def test_parse_gates_names_the_source_and_rejects_bad_input() -> None:
    with pytest.raises(ValueError, match=r"blob: \[exceptions\] must map"):
        parse_gates(b"[exceptions]\nx = 1\n", "blob")
    with pytest.raises(ValueError):
        parse_gates(b"not = [toml")
    with pytest.raises(ValueError):
        parse_gates(b"\xff")

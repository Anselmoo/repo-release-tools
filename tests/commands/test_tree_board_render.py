"""Tests for the board model and its text, JSON and Markdown renderers."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

from repo_release_tools.commands._check_fix import CheckFix
from repo_release_tools.commands._tree_board import (
    UNCONFIGURED_HINT,
    BaseResolution,
    Board,
    BoardRow,
    GatePolicy,
    build_board,
)
from repo_release_tools.commands._tree_board_render import (
    board_to_json,
    display_path,
    markdown_first_line,
    render_board_markdown,
    render_board_text,
)
from repo_release_tools.config import MapConfig
from repo_release_tools.ui import GLYPHS, DryRunPrinter, rule
from repo_release_tools.workflow.git import DiffEntry

HEAD = "b" * 40
BASE_SHA = "a" * 40
TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:")


def make_base(**overrides: Any) -> BaseResolution:
    values: dict[str, Any] = {
        "sha": BASE_SHA,
        "source": "merge-base",
        "default_ref": "origin/main",
        "default_moved": False,
        "error": None,
    }
    values.update(overrides)
    return BaseResolution(**values)


def make_policy(**overrides: Any) -> GatePolicy:
    values: dict[str, Any] = {
        "arch": None,
        "arch_baseline": frozenset(),
        "gate_globs": ("tests/**",),
        "generated": frozenset({"README.md"}),
        "generated_patterns": (),
        "exceptions": {"scripts/": "helper scripts"},
        "map_config": None,
        "board_strict": False,
    }
    values.update(overrides)
    return GatePolicy(**values)


def make_board(
    entries: list[DiffEntry],
    *,
    policy: GatePolicy | None = None,
    base: BaseResolution | None = None,
    new_dirs: frozenset[str] = frozenset(),
    untracked: tuple[str, ...] = (),
    strict: bool = True,
) -> Board:
    return build_board(
        entries,
        policy or make_policy(),
        base=base or make_base(),
        head=HEAD,
        new_dirs=new_dirs,
        untracked=untracked,
        strict=strict,
    )


def sample_entries() -> list[DiffEntry]:
    return [
        DiffEntry("added", "NOTES.md"),
        DiffEntry("added", "scripts/run.sh"),
        DiffEntry("deleted", "old.txt"),
        DiffEntry("renamed", "tests/b.py", "stray/b.py", 90),
        DiffEntry("modified", "README.md"),
    ]


def row_at(board: Board, path: str) -> BoardRow:
    return next(row for row in board.rows if row.path == path)


@pytest.fixture(autouse=True)
def plain_output(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("COLUMNS", "100")
    monkeypatch.delenv("RRT_COLOR", raising=False)


def text_of(board: Board, capsys: pytest.CaptureFixture[str]) -> str:
    render_board_text(board, DryRunPrinter(False))
    return capsys.readouterr().out


def test_board_text_golden(capsys: pytest.CaptureFixture[str]) -> None:
    board = make_board(
        sample_entries(),
        base=make_base(default_moved=True),
        untracked=("tmp.txt",),
    )
    ok, bad, arrow = GLYPHS.bullet.ok, GLYPHS.bullet.error, GLYPHS.arrow.right

    def section(title: str) -> str:
        return rule(title, width=100)

    expected = (
        section("Tree board  base aaaaaaaaaaaa (default branch moved since)") + "\n"
        f"{section('ARRIVALS')}\n"
        f"{arrow} gate: (declared)\n"
        f"  {ok} scripts/run.sh  helper scripts\n"
        f"{arrow} gate: (repo root)\n"
        f"  {bad} NOTES.md  undeclared-root-file\n"
        f'    {arrow} rrt tree declare NOTES.md "<purpose>"  or  git rm -- NOTES.md\n'
        f"{section('DEPARTURES')}\n"
        f"{arrow} gate: (repo root)\n"
        f"  {ok} old.txt\n"
        f"{section('GATE CHANGE')}\n"
        f"{arrow} gate: tests/**\n"
        f"  {ok} stray/b.py {arrow} tests/b.py\n"
        f"{section('REGENERATED')}\n"
        f"{arrow} README.md\n"
        f"{GLYPHS.bullet.warning} untracked, not part of the board "
        "(declare, ignore or delete): tmp.txt\n"
    )
    assert text_of(board, capsys) == expected


def test_board_markdown_compact_golden() -> None:
    board = make_board(sample_entries(), base=make_base(default_moved=True), untracked=("tmp.txt",))
    expected = (
        "rrt board: 2 arrivals, 1 departures, 1 undeclared at bbbbbbbbbbbb\n"
        "\n"
        "Status: `undeclared` · base `aaaaaaaaaaaa` (merge-base, origin/main; "
        "default branch moved since)\n"
        "\n"
        "| Path | Gate | Reason | Fix |\n"
        "| --- | --- | --- | --- |\n"
        "| `NOTES.md` | (repo root) | undeclared-root-file | "
        '`rrt tree declare NOTES.md "<purpose>"` or `git rm -- NOTES.md` |\n'
        "\n"
        "<details><summary>Full board</summary>\n"
        "\n"
        "| Group | Path | Change | Gate | Purpose | Reason | Fix |\n"
        "| --- | --- | --- | --- | --- | --- | --- |\n"
        "| arrivals | `scripts/run.sh` | added | (declared) | helper scripts | declared |  |\n"
        "| arrivals | `NOTES.md` | added | (repo root) |  | undeclared-root-file | "
        '`rrt tree declare NOTES.md "<purpose>"` or `git rm -- NOTES.md` |\n'
        "| departures | `old.txt` | deleted | (repo root) |  | departure |  |\n"
        "| gate-change | `tests/b.py` | renamed from `stray/b.py` | tests/** |  | gate-glob |  |\n"
        "| regenerated | `README.md` | modified | (generated) |  | generated |  |\n"
        "\n"
        "</details>\n"
        "\n"
        "Untracked, not part of the board (declare, ignore or delete): `tmp.txt`\n"
    )
    assert render_board_markdown(board) == expected


def test_board_markdown_full_golden() -> None:
    board = make_board([DiffEntry("added", "NOTES.md")], base=make_base(source="flag"))
    expected = (
        "rrt board: 1 arrivals, 0 departures, 1 undeclared at bbbbbbbbbbbb\n"
        "\n"
        "Status: `undeclared` · base `aaaaaaaaaaaa` (flag, origin/main)\n"
        "\n"
        "| Group | Path | Change | Gate | Purpose | Reason | Fix |\n"
        "| --- | --- | --- | --- | --- | --- | --- |\n"
        "| arrivals | `NOTES.md` | added | (repo root) |  | undeclared-root-file | "
        '`rrt tree declare NOTES.md "<purpose>"` or `git rm -- NOTES.md` |\n'
    )
    assert render_board_markdown(board, compact=False) == expected


def test_markdown_first_line_regex() -> None:
    line = markdown_first_line(make_board(sample_entries()))
    pattern = r"^rrt board: \d+ arrivals, \d+ departures, \d+ undeclared at [0-9a-f]{12}$"
    assert re.match(pattern, line)
    assert render_board_markdown(make_board([])).splitlines()[0] == (
        "rrt board: 0 arrivals, 0 departures, 0 undeclared at bbbbbbbbbbbb"
    )


def test_markdown_first_line_counts_every_failing_row() -> None:
    board = make_board([DiffEntry("added", "NOTES.md"), DiffEntry("added", "stray/a.py")])
    assert markdown_first_line(board).endswith("2 undeclared at bbbbbbbbbbbb")


def test_rename_with_edit_is_one_gate_change_row() -> None:
    board = make_board([DiffEntry("renamed", "tests/new.py", "old/new.py", 70)])
    assert len(board.rows) == 1
    row = board.rows[0]
    assert (row.group, row.change, row.path, row.from_path) == (
        "gate-change",
        "renamed",
        "tests/new.py",
        "old/new.py",
    )
    assert board_to_json(board)["rows"][0]["from"] == "old/new.py"


def test_rename_is_classified_at_its_new_path() -> None:
    board = make_board([DiffEntry("renamed", "NOTES.md", "tests/notes.md", 100)])
    assert not board.rows[0].allowed
    assert board.rows[0].reason == "undeclared-root-file"


def test_copy_is_an_arrival() -> None:
    board = make_board([DiffEntry("copied", "tests/copy.py", "tests/orig.py", 100)])
    assert [(row.group, row.change, row.from_path) for row in board.rows] == [
        ("arrivals", "copied", "tests/orig.py")
    ]


def test_modified_files_produce_no_rows() -> None:
    board = make_board([DiffEntry("modified", "src/a.py"), DiffEntry("type-changed", "b.py")])
    assert board.rows == ()
    assert board.status == "ok"


def test_generated_changes_go_to_regenerated() -> None:
    entries = [
        DiffEntry("modified", "README.md"),
        DiffEntry("added", ".rrt/gates.toml"),
        DiffEntry("deleted", ".rrt/tree.lock.toml"),
    ]
    board = make_board(entries)
    assert {row.group for row in board.rows} == {"regenerated"}
    assert all(row.allowed and row.fix is None for row in board.rows)
    assert board.counts["regenerated"] == 3


def test_departures_are_allowed_without_fix() -> None:
    board = make_board([DiffEntry("deleted", "STRAY.md"), DiffEntry("deleted", "x/y/stray.py")])
    for row in board.rows:
        assert row.group == "departures"
        assert (row.allowed, row.reason, row.fix, row.alt_fix, row.hint) == (
            True,
            "departure",
            None,
            None,
            None,
        )
    assert board.status == "ok"
    assert board.failing == ()


def test_departure_keeps_the_gate_label_and_drops_the_purpose() -> None:
    policy = make_policy(exceptions={"NOTES.md": "notes"})
    row = make_board([DiffEntry("deleted", "NOTES.md")], policy=policy).rows[0]
    assert (row.gate, row.purpose) == ("(repo root)", None)


def test_json_shape_and_checkfix_shape() -> None:
    board = make_board([DiffEntry("added", "NOTES.md"), DiffEntry("modified", "README.md")])
    payload = board_to_json(board)
    assert list(payload) == [
        "check",
        "status",
        "ok",
        "strict",
        "exit_code",
        "head",
        "base",
        "counts",
        "rows",
        "untracked",
        "problems",
        "hint",
    ]
    assert payload["hint"] is None
    assert payload["check"] == "tree-board"
    assert payload["status"] == "undeclared"
    assert (payload["ok"], payload["strict"], payload["exit_code"]) == (False, True, 1)
    assert payload["head"] == HEAD
    assert payload["base"] == {
        "sha": BASE_SHA,
        "source": "merge-base",
        "default_ref": "origin/main",
        "default_moved": False,
    }
    assert payload["counts"] == {
        "arrivals": 1,
        "departures": 0,
        "gate_changes": 0,
        "regenerated": 1,
        "undeclared": 1,
        "forbidden": 0,
    }
    assert payload["untracked"] == []
    assert payload["problems"] == ["NOTES.md: undeclared-root-file"]
    row = payload["rows"][0]
    assert list(row) == [
        "group",
        "path",
        "change",
        "from",
        "gate",
        "purpose",
        "allowed",
        "reason",
        "fix",
        "alt_fix",
        "hint",
    ]
    assert row["fix"] == {
        "command": 'rrt tree declare NOTES.md "<purpose>"',
        "touches": [".rrt/gates.toml"],
    }
    assert row["alt_fix"] == {"command": "git rm -- NOTES.md", "touches": ["NOTES.md"]}
    assert all(set(row[key]) == {"command", "touches"} for key in ("fix", "alt_fix"))
    allowed_row = payload["rows"][1]
    assert (allowed_row["fix"], allowed_row["alt_fix"]) == (None, None)


def test_undeclared_root_file_offers_declare_and_rm(capsys: pytest.CaptureFixture[str]) -> None:
    board = make_board([DiffEntry("added", "NOTES.md")])
    text = text_of(board, capsys)
    assert 'rrt tree declare NOTES.md "<purpose>"' in text
    assert "git rm -- NOTES.md" in text
    row = board_to_json(board)["rows"][0]
    assert row["fix"]["command"].startswith("rrt tree declare")
    assert row["alt_fix"]["command"] == "git rm -- NOTES.md"


def test_outside_gates_row_offers_declare_and_rm() -> None:
    row = make_board([DiffEntry("added", "stray/a.py")]).rows[0]
    assert (row.reason, row.gate) == ("outside-gates", "(no gate)")
    assert row.fix == CheckFix('rrt tree declare stray/a.py "<purpose>"', (".rrt/gates.toml",))
    assert row.alt_fix == CheckFix("git rm -- stray/a.py", ("stray/a.py",))


def test_forbidden_row_shows_gate_rule_and_hint(capsys: pytest.CaptureFixture[str]) -> None:
    from repo_release_tools.config.arch_config import _load_architecture_config

    arch = _load_architecture_config(
        {"root": "src/acme", "top_level_files": [], "layers": [], "units": [{"name": "core"}]}
    )
    board = make_board([DiffEntry("added", "src/acme/stray/mod.py")], policy=make_policy(arch=arch))
    row = board.rows[0]
    assert (row.gate, row.reason, row.allowed) == ("arch src/acme", "arch-undeclared", False)
    assert row.fix == CheckFix("git rm -- src/acme/stray/mod.py", ("src/acme/stray/mod.py",))
    assert row.alt_fix is None
    assert row.hint == "declare it as a unit in [tool.rrt.architecture]"
    assert board.status == "forbidden-gate"
    assert board.counts["forbidden"] == 1 and board.counts["undeclared"] == 0
    text = text_of(board, capsys)
    assert "arch src/acme" in text
    assert "declare it as a unit in [tool.rrt.architecture]" in text
    assert "rrt tree declare" not in text
    assert board_to_json(board)["rows"][0]["alt_fix"] is None


def test_status_precedence() -> None:
    from repo_release_tools.config.arch_config import _load_architecture_config

    arch = _load_architecture_config(
        {"root": "src/acme", "top_level_files": [], "layers": [], "units": [{"name": "core"}]}
    )
    both = [DiffEntry("added", "NOTES.md"), DiffEntry("added", "src/acme/stray/mod.py")]
    policy = make_policy(arch=arch)
    assert make_board([]).status == "ok"
    assert make_board(both[:1], policy=policy).status == "undeclared"
    assert make_board(both, policy=policy).status == "forbidden-gate"
    unreachable = make_base(sha=None, source=None, error="base is gone")
    assert make_board(both, policy=policy, base=unreachable).status == "base-unreachable"
    errored = Board(unreachable, HEAD, (), (), True, error="boom")
    assert errored.status == "error"


@pytest.mark.parametrize(
    ("strict", "entries", "expected"),
    [
        (False, [DiffEntry("added", "NOTES.md")], 0),
        (True, [DiffEntry("added", "NOTES.md")], 1),
        (True, [DiffEntry("deleted", "NOTES.md")], 0),
    ],
)
def test_exit_code_is_one_only_for_strict_violations(
    strict: bool, entries: list[DiffEntry], expected: int
) -> None:
    assert make_board(entries, strict=strict).exit_code == expected


def test_exit_code_is_one_for_error_and_unreachable_base_even_when_advisory() -> None:
    unreachable = make_base(sha=None, source=None, error="base is gone")
    assert make_board([], base=unreachable, strict=False).exit_code == 1
    assert Board(make_base(), HEAD, (), (), False, error="boom").exit_code == 1


def test_purpose_shown_next_to_arrival(capsys: pytest.CaptureFixture[str]) -> None:
    board = make_board([DiffEntry("added", "scripts/run.sh")])
    assert board.rows[0].purpose == "helper scripts"
    assert "scripts/run.sh  helper scripts" in text_of(board, capsys)
    assert board_to_json(board)["rows"][0]["purpose"] == "helper scripts"


def map_policy(**map_overrides: Any) -> GatePolicy:
    values: dict[str, Any] = {"root": "src", "purpose": {}}
    values.update(map_overrides)
    return make_policy(map_config=MapConfig(**values), gate_globs=("src/**",))


def test_purpose_missing_row_for_new_target_dir() -> None:
    board = make_board(
        [DiffEntry("added", "src/acme/new/mod.py")],
        policy=map_policy(),
        new_dirs=frozenset({"src/acme/new"}),
    )
    assert [row.path for row in board.rows] == ["src/acme/new/", "src/acme/new/mod.py"]
    row = board.rows[0]
    assert (row.group, row.change, row.reason, row.allowed) == (
        "arrivals",
        "added",
        "purpose-missing",
        False,
    )
    assert row.fix == CheckFix('rrt tree declare src/acme/new/ "<purpose>"', (".rrt/gates.toml",))
    assert row.alt_fix is None
    assert row.hint == 'or add [tool.rrt.docs.map.purpose] "src/acme/new"'
    assert board.status == "undeclared"
    assert board.counts["undeclared"] == 1


def test_purpose_missing_fix_is_the_same_in_text_json_and_markdown(
    capsys: pytest.CaptureFixture[str],
) -> None:
    board = make_board(
        [DiffEntry("added", "src/acme/new/mod.py")],
        policy=map_policy(),
        new_dirs=frozenset({"src/acme/new"}),
    )
    command = 'rrt tree declare src/acme/new/ "<purpose>"'

    assert command in text_of(board, capsys)
    assert board_to_json(board)["rows"][0]["fix"]["command"] == command
    assert command in render_board_markdown(board)
    assert "rrt docs map" not in text_of(board, capsys) + render_board_markdown(board)


def test_purpose_missing_inside_the_architecture_root_names_only_the_config(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from repo_release_tools.config.arch_config import _load_architecture_config

    arch = _load_architecture_config(
        {"root": "src/acme", "top_level_files": [], "layers": [], "units": [{"name": "core"}]}
    )
    policy = make_policy(
        arch=arch, map_config=MapConfig(root="src", purpose={}), gate_globs=("src/**",)
    )
    board = make_board(
        [DiffEntry("added", "src/acme/core/sub/mod.py")],
        policy=policy,
        new_dirs=frozenset({"src/acme/core/sub"}),
    )

    row = row_at(board, "src/acme/core/sub/")
    assert row.reason == "purpose-missing"
    assert row.fix is None and row.alt_fix is None
    assert row.hint == 'add [tool.rrt.docs.map.purpose] "src/acme/core/sub"'
    text = text_of(board, capsys)
    assert "rrt docs map" not in text and "rrt tree declare" not in text
    payload_row = next(
        item for item in board_to_json(board)["rows"] if item["path"] == "src/acme/core/sub/"
    )
    assert payload_row["fix"] is None


def test_purpose_missing_for_a_non_utf8_directory_offers_no_declaration() -> None:
    board = make_board(
        [DiffEntry("added", "src/bad\udce9dir/mod.py")],
        policy=map_policy(),
        new_dirs=frozenset({"src/bad\udce9dir"}),
    )

    row = row_at(board, "src/bad\udce9dir/")
    assert row.fix is None
    assert row.hint is not None and "not valid UTF-8" in row.hint


@pytest.mark.parametrize(
    ("map_overrides", "new_dir", "entry"),
    [
        ({"purpose": {"src/acme/new": "has one"}}, "src/acme/new", "src/acme/new/mod.py"),
        ({}, "docs/new", "docs/new/mod.py"),
        ({}, "src/acme/.hidden", "src/acme/.hidden/mod.py"),
        ({}, "src/acme/node_modules/x", "src/acme/node_modules/x/mod.py"),
        ({"exclude": ("src/acme/new",)}, "src/acme/new", "src/acme/new/mod.py"),
        ({"include": ("src/other",)}, "src/acme/new", "src/acme/new/mod.py"),
        ({}, "src/acme/new", "src/acme/new/notes.md"),
        ({}, "src/acme/new", "src/acme/other/mod.py"),
    ],
)
def test_new_dir_that_is_not_a_target_or_has_a_purpose_adds_no_row(
    map_overrides: dict[str, Any], new_dir: str, entry: str
) -> None:
    board = make_board(
        [DiffEntry("added", entry)],
        policy=map_policy(**map_overrides),
        new_dirs=frozenset({new_dir}),
    )
    assert [row for row in board.rows if row.reason == "purpose-missing"] == []


@pytest.mark.parametrize("purpose", [{"src/acme": "ancestor only"}, {"src/acme/new": "  "}])
def test_an_ancestor_or_blank_purpose_does_not_count(purpose: dict[str, str]) -> None:
    board = make_board(
        [DiffEntry("added", "src/acme/new/mod.py")],
        policy=map_policy(purpose=purpose),
        new_dirs=frozenset({"src/acme/new"}),
    )
    assert [row.path for row in board.rows if row.reason == "purpose-missing"] == ["src/acme/new/"]


def test_new_dir_declared_in_exceptions_needs_no_purpose_row() -> None:
    policy = make_policy(
        map_config=MapConfig(root="src"),
        exceptions={"src/acme/new/": "declared"},
        gate_globs=("src/**",),
    )
    board = make_board(
        [DiffEntry("added", "src/acme/new/mod.py")],
        policy=policy,
        new_dirs=frozenset({"src/acme/new"}),
    )
    assert [row.reason for row in board.rows] == ["declared"]


def test_a_dot_slash_map_root_matches_like_the_plain_root() -> None:
    board = make_board(
        [DiffEntry("added", "src/new/mod.py")],
        policy=map_policy(root="./src"),
        new_dirs=frozenset({"src/new"}),
    )
    assert [row.path for row in board.rows if row.reason == "purpose-missing"] == ["src/new/"]


def test_new_dir_rows_need_a_map_config() -> None:
    board = make_board(
        [DiffEntry("added", "src/acme/new/mod.py")], new_dirs=frozenset({"src/acme/new"})
    )
    assert [row.path for row in board.rows] == ["src/acme/new/mod.py"]


def test_new_dir_under_a_dot_map_root_is_a_target() -> None:
    board = make_board(
        [DiffEntry("added", "pkg/mod.py")],
        policy=map_policy(root="."),
        new_dirs=frozenset({"pkg"}),
    )
    assert [row.reason for row in board.rows] == ["purpose-missing", "outside-gates"]


def test_dot_purpose_key_is_ignored() -> None:
    policy = make_policy(map_config=MapConfig(root="src", purpose={".": "whole repo"}))
    board = make_board(
        [DiffEntry("added", "NOTES.md"), DiffEntry("added", "stray/a.py")], policy=policy
    )
    assert [row.purpose for row in board.rows] == [None, None]


def test_rows_are_ordered_by_group_then_gate_then_path() -> None:
    entries = [
        DiffEntry("modified", "README.md"),
        DiffEntry("renamed", "tests/z.py", "q/z.py", 90),
        DiffEntry("deleted", "gone.txt"),
        DiffEntry("added", "tests/b.py"),
        DiffEntry("added", "NOTES.md"),
        DiffEntry("added", "tests/a.py"),
        DiffEntry("added", "stray/x.py"),
    ]
    board = make_board(entries)
    assert [(row.group, row.gate, row.path) for row in board.rows] == [
        ("arrivals", "(no gate)", "stray/x.py"),
        ("arrivals", "(repo root)", "NOTES.md"),
        ("arrivals", "tests/**", "tests/a.py"),
        ("arrivals", "tests/**", "tests/b.py"),
        ("departures", "(repo root)", "gone.txt"),
        ("gate-change", "tests/**", "tests/z.py"),
        ("regenerated", "(generated)", "README.md"),
    ]


SURROGATE = "bad\udce9name.md"
HOSTILE = "a b|`c`.md"


def hostile_board() -> Board:
    return make_board(
        [
            DiffEntry("added", SURROGATE),
            DiffEntry("added", HOSTILE),
            DiffEntry("added", "line\nbreak.md"),
            DiffEntry("renamed", f"tests/{SURROGATE}", f"old/{SURROGATE}", 80),
        ],
        untracked=(SURROGATE,),
    )


def test_non_utf8_and_markdown_hostile_paths_render_safely(
    capsys: pytest.CaptureFixture[str],
) -> None:
    board = hostile_board()
    payload = board_to_json(board)
    json.dumps(payload)
    json.dumps(payload, ensure_ascii=False).encode("utf-8")
    markdown = render_board_markdown(board)
    markdown.encode("utf-8")
    text_of(board, capsys).encode("utf-8")

    bad = row_at(board, SURROGATE)
    assert bad.fix is None
    assert bad.alt_fix is None
    assert bad.hint == (
        "name is not valid UTF-8 (shown escaped); "
        "remove it with a byte glob such as git rm -- 'bad?name.md'"
    )

    spaced = row_at(board, HOSTILE)
    assert spaced.fix is not None and spaced.alt_fix is not None
    assert spaced.alt_fix.command == "git rm -- 'a b|`c`.md'"
    assert "``a b\\|`c`.md``" in markdown
    assert "line\\nbreak.md" in markdown
    assert all(
        line.count("|") - line.count("\\|") == 8
        for line in markdown.splitlines()
        if line.startswith("| arrivals")
    )


def test_text_mode_shows_newline_and_tab_in_paths_and_fixes_escaped(
    capsys: pytest.CaptureFixture[str],
) -> None:
    board = make_board(
        [DiffEntry("added", "NOTES\n.md"), DiffEntry("added", "tests/a\tb.py")],
        untracked=("tmp\tx\n.txt",),
    )
    row = row_at(board, "NOTES\n.md")
    assert row.fix is not None and "\n" in row.fix.command

    out = text_of(board, capsys)

    assert "NOTES\\n.md" in out
    assert "tests/a\\tb.py" in out
    assert "rrt tree declare 'NOTES\\n.md'" in out
    assert "git rm -- 'NOTES\\n.md'" in out
    assert "tmp\\tx\\n.txt" in out
    assert "\t" not in out
    assert not any(line.startswith(".md") for line in out.splitlines())


def test_a_name_with_a_space_is_quoted_in_the_fix() -> None:
    row = make_board([DiffEntry("added", "a b.md")]).rows[0]
    assert row.alt_fix is not None
    assert row.alt_fix.command == "git rm -- 'a b.md'"
    assert row.fix is not None and row.fix.command == "rrt tree declare 'a b.md' \"<purpose>\""


def test_display_path_escapes_only_undecodable_bytes() -> None:
    assert display_path(SURROGATE) == "bad\\xe9name.md"
    assert display_path("ünï.md") == "ünï.md"


def test_markdown_escapes_user_text_cells() -> None:
    policy = make_policy(exceptions={"NOTES.md": "a|b `c` <i>\nd"})
    board = make_board([DiffEntry("added", "NOTES.md")], policy=policy)
    markdown = render_board_markdown(board, compact=False)
    assert "a\\|b \\`c\\` &lt;i&gt;\\nd" in markdown


def test_markdown_fence_grows_with_backtick_runs() -> None:
    board = make_board([DiffEntry("added", "tests/``x.py"), DiffEntry("added", "tests/y`")])
    markdown = render_board_markdown(board, compact=False)
    assert "```tests/``x.py```" in markdown
    assert "`` tests/y` ``" in markdown


def test_outputs_contain_no_timestamps(capsys: pytest.CaptureFixture[str]) -> None:
    board = make_board(sample_entries(), untracked=("tmp.txt",))
    assert not TIMESTAMP.search(text_of(board, capsys))
    assert not TIMESTAMP.search(json.dumps(board_to_json(board)))
    assert not TIMESTAMP.search(render_board_markdown(board))
    assert not TIMESTAMP.search(render_board_markdown(board, compact=False))


def unreachable_board() -> Board:
    base = make_base(sha=None, source=None, default_ref=None, error="no base found; fetch more")
    return Board(base, None, (), (), True)


def test_unreachable_base_renders_in_every_format(capsys: pytest.CaptureFixture[str]) -> None:
    board = unreachable_board()
    text = text_of(board, capsys)
    assert text.splitlines()[0] == rule("Tree board  base unknown", width=100)
    assert "no base found; fetch more" in text
    markdown = render_board_markdown(board)
    assert (
        markdown.splitlines()[0] == "rrt board: 0 arrivals, 0 departures, 0 undeclared at unknown"
    )
    assert "Status: `base-unreachable` · base unreachable" in markdown
    assert "Error: no base found; fetch more" in markdown
    payload = board_to_json(board)
    assert payload["status"] == "base-unreachable"
    assert (payload["head"], payload["base"]["sha"]) == (None, None)
    assert payload["problems"] == ["no base found; fetch more"]


def test_error_board_names_the_error_not_the_base(capsys: pytest.CaptureFixture[str]) -> None:
    board = Board(make_base(), HEAD, (), (), False, error="config is broken")
    assert board_to_json(board)["problems"] == ["config is broken"]
    assert "config is broken" in render_board_markdown(board)
    assert "config is broken" in text_of(board, capsys)


def test_markdown_base_without_default_ref_or_source_detail() -> None:
    board = make_board([], base=make_base(default_ref=None, source="gitlab-mr"))
    assert "base `aaaaaaaaaaaa` (gitlab-mr)" in render_board_markdown(board)


def test_markdown_hint_only_cell_for_a_row_without_commands() -> None:
    row = BoardRow(
        "arrivals", "x.py", "added", None, "g", None, False, "outside-gates", None, None, "see docs"
    )
    board = Board(make_base(), HEAD, (row,), (), True)
    assert "| see docs |" in render_board_markdown(board)


def test_clean_board_text_says_there_is_nothing_to_review(
    capsys: pytest.CaptureFixture[str],
) -> None:
    expected = (
        rule("Tree board  base aaaaaaaaaaaa", width=100) + "\n"
        f"{GLYPHS.bullet.ok} No arrivals, departures or gate changes.\n"
    )
    assert text_of(make_board([]), capsys) == expected


def test_text_fix_and_hint_sit_indented_under_their_row(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from repo_release_tools.config.arch_config import _load_architecture_config

    arch = _load_architecture_config(
        {"root": "src/acme", "top_level_files": [], "layers": [], "units": [{"name": "core"}]}
    )
    board = make_board([DiffEntry("added", "src/acme/stray/mod.py")], policy=make_policy(arch=arch))
    lines = text_of(board, capsys).splitlines()
    row_index = next(i for i, line in enumerate(lines) if "src/acme/stray/mod.py  arch" in line)
    assert lines[row_index].startswith("  ")
    assert not lines[row_index].startswith("   ")
    assert lines[row_index + 1].startswith("    ")
    assert lines[row_index + 2].startswith("    ")
    assert "hint: declare it as a unit" in lines[row_index + 2]


def test_byte_glob_keeps_valid_characters_and_quotes_when_needed() -> None:
    row = make_board([DiffEntry("added", "ü \udce9\udcea.md")]).rows[0]
    assert row.hint is not None and "git rm -- 'ü ??.md'" in row.hint


def test_error_status_line_carries_the_message_not_the_base() -> None:
    reachable = Board(make_base(), HEAD, (), (), False, error="git diff failed: boom")
    unknown = Board(make_base(sha=None), None, (), (), False, error="not inside a repo")

    first = render_board_markdown(reachable)
    second = render_board_markdown(unknown)

    assert "Status: `error` · git diff failed: boom\n" in first
    assert "Status: `error` · not inside a repo\n" in second
    assert "base unreachable" not in second
    assert "Error:" not in first + second
    assert "Status: `base-unreachable` · base unreachable" in render_board_markdown(
        Board(make_base(sha=None, error="no base"), None, (), (), False)
    )


def test_unconfigured_board_carries_a_hint_in_every_format(
    capsys: pytest.CaptureFixture[str],
) -> None:
    policy = make_policy(gate_globs=(), exceptions={})
    board = make_board(
        [DiffEntry("added", "src/acme/x.py"), DiffEntry("added", "NOTES.md")], policy=policy
    )

    assert board.hint == UNCONFIGURED_HINT
    assert [(row.path, row.gate, row.allowed) for row in board.rows] == [
        ("NOTES.md", "(repo root)", False),
        ("src/acme/x.py", "(unconfigured)", True),
    ]
    assert board.rows[1].fix is None
    payload = board_to_json(board)
    assert payload["hint"] == UNCONFIGURED_HINT
    assert UNCONFIGURED_HINT not in " ".join(payload["problems"])
    assert board.status == "undeclared"
    lines = render_board_markdown(board).splitlines()
    assert lines[2].startswith("Status: `undeclared`")
    assert f"Hint: {UNCONFIGURED_HINT}" in lines[3:5]
    text = text_of(board, capsys).splitlines()
    assert text[1] == f"{GLYPHS.arrow.right} {UNCONFIGURED_HINT}"


def test_configured_board_has_no_hint(capsys: pytest.CaptureFixture[str]) -> None:
    board = make_board([DiffEntry("added", "tests/a.py")])

    assert board.hint is None
    assert "Hint:" not in render_board_markdown(board)
    assert "No gates configured" not in text_of(board, capsys)


def test_advisory_text_prints_the_failure_as_a_warning(
    capsys: pytest.CaptureFixture[str],
) -> None:
    board = Board(make_base(sha=None, error="no base"), None, (), (), False)

    render_board_text(board, DryRunPrinter(False), advisory=True)

    out = capsys.readouterr().out
    assert f"{GLYPHS.bullet.warning} no base" in out
    assert str(GLYPHS.bullet.error) not in out


FOLDER_FIX = CheckFix('rrt tree declare scripts2/ "<purpose>"', (".rrt/gates.toml",))


def test_arrivals_in_a_new_folder_share_one_folder_declaration(
    capsys: pytest.CaptureFixture[str],
) -> None:
    board = make_board(
        [
            DiffEntry("added", "scripts2/run.sh"),
            DiffEntry("added", "scripts2/sub/lint.sh"),
            DiffEntry("added", "scripts2/build.sh"),
        ],
        new_dirs=frozenset({"scripts2", "scripts2/sub"}),
    )

    assert [row.fix for row in board.rows] == [FOLDER_FIX] * 3
    assert board.rows[0].alt_fix == CheckFix("git rm -- scripts2/build.sh", ("scripts2/build.sh",))
    text = text_of(board, capsys)
    assert text.count('rrt tree declare scripts2/ "<purpose>"') == 1
    assert text.count("same fix as above") == 2
    assert "rrt tree declare scripts2/run.sh" not in text
    assert text.count("git rm -- scripts2/") == 3
    markdown = render_board_markdown(board)
    assert markdown.count('`rrt tree declare scripts2/ "<purpose>"`') >= 3
    payload = board_to_json(board)
    assert {row["fix"]["command"] for row in payload["rows"]} == {FOLDER_FIX.command}


def test_a_new_file_in_an_existing_ungated_folder_is_declared_by_itself() -> None:
    board = make_board(
        [DiffEntry("added", "stray/a.py")], new_dirs=frozenset({"unrelated", "stray/deep"})
    )

    row = board.rows[0]
    assert row.fix == CheckFix('rrt tree declare stray/a.py "<purpose>"', (".rrt/gates.toml",))
    assert row.alt_fix == CheckFix("git rm -- stray/a.py", ("stray/a.py",))


def test_a_new_folder_fix_quotes_the_folder_name() -> None:
    board = make_board([DiffEntry("added", "my dir/a.py")], new_dirs=frozenset({"my dir"}))

    assert board.rows[0].fix == CheckFix(
        "rrt tree declare 'my dir/' \"<purpose>\"", (".rrt/gates.toml",)
    )


def test_a_failing_rename_is_undone_with_git_mv() -> None:
    board = make_board([DiffEntry("renamed", "NOTES.md", "tests/notes.md", 100)])

    row = board.rows[0]
    assert row.group == "gate-change" and not row.allowed
    assert row.fix == CheckFix("git mv -- NOTES.md tests/notes.md", ("tests/notes.md", "NOTES.md"))
    assert row.alt_fix == CheckFix('rrt tree declare NOTES.md "<purpose>"', (".rrt/gates.toml",))


def test_a_misplaced_rename_keeps_shell_quoting_in_git_mv() -> None:
    board = make_board([DiffEntry("renamed", "new dir/b c.py", "tests/b c.py", 90)])

    assert board.rows[0].fix is not None
    assert board.rows[0].fix.command == "git mv -- 'new dir/b c.py' 'tests/b c.py'"


def test_a_forbidden_rename_is_undone_and_not_declarable() -> None:
    from repo_release_tools.config.arch_config import _load_architecture_config

    arch = _load_architecture_config(
        {"root": "src/acme", "top_level_files": [], "layers": [], "units": [{"name": "core"}]}
    )
    board = make_board(
        [DiffEntry("renamed", "src/acme/stray/mod.py", "tools/mod.py", 90)],
        policy=make_policy(arch=arch),
    )

    row = board.rows[0]
    assert row.fix == CheckFix(
        "git mv -- src/acme/stray/mod.py tools/mod.py", ("tools/mod.py", "src/acme/stray/mod.py")
    )
    assert row.alt_fix is None


@pytest.mark.parametrize(
    ("entry", "reason", "hint"),
    [
        (
            "src/acme/bad\udce9dir/mod.py",
            "arch-undeclared",
            "declare it as a unit in [tool.rrt.architecture]",
        ),
        (
            "src/acme/core/bad\udce9.py",
            "arch-unplaced",
            "place unit 'core' in [tool.rrt.architecture].layers",
        ),
    ],
)
def test_a_forbidden_row_with_a_non_utf8_name_carries_the_byte_glob_hint(
    entry: str, reason: str, hint: str
) -> None:
    from repo_release_tools.config.arch_config import _load_architecture_config

    arch = _load_architecture_config(
        {
            "root": "src/acme",
            "top_level_files": [],
            "layers": ["other"],
            "units": [{"name": "core"}, {"name": "other"}],
        }
    )
    board = make_board([DiffEntry("added", entry)], policy=make_policy(arch=arch))

    row = board.rows[0]
    assert row.reason == reason
    assert row.fix is None and row.alt_fix is None
    assert row.hint is not None and row.hint.startswith(f"{hint}; name is not valid UTF-8 (")


def test_a_failing_rename_with_a_non_utf8_name_offers_a_hint_and_no_command() -> None:
    board = make_board([DiffEntry("renamed", f"{SURROGATE}", "tests/old.md", 90)])

    row = board.rows[0]
    assert (row.fix, row.alt_fix) == (None, None)
    assert row.hint is not None and "git rm -- 'bad?name.md'" in row.hint


def test_no_row_prints_a_command_built_from_an_escaped_name() -> None:
    entries = [
        DiffEntry("added", SURROGATE),
        DiffEntry("added", f"stray/{SURROGATE}"),
        DiffEntry("renamed", f"stray/{SURROGATE}", "tests/old.md", 90),
        DiffEntry("renamed", "stray/new.md", f"tests/{SURROGATE}", 90),
    ]
    board = make_board(entries, new_dirs=frozenset({"stray"}))

    for row in board.rows:
        for fix in (row.fix, row.alt_fix):
            assert fix is None or "\\x" not in fix.command
    clean = row_at(board, "stray/new.md")
    assert clean.fix is not None and clean.fix.command == 'rrt tree declare stray/ "<purpose>"'
    assert clean.alt_fix is not None and clean.alt_fix.command == "git rm -- stray/new.md"

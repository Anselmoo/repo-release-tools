"""Tests for the shared check-failure fix hint and JSON helper."""

from __future__ import annotations

import argparse
import io
import json
import sys
from pathlib import Path

import pytest

from repo_release_tools import cli
from repo_release_tools.commands._check_fix import (
    CheckFix,
    add_json_flag,
    emit_check_error,
    emit_check_failure,
    emit_check_ok,
    json_stdout_guard,
    report_unreadable_lock,
)
from repo_release_tools.ui import DryRunPrinter

_FIX = CheckFix(command="rrt tree --snapshot", touches=(".rrt/tree.lock.toml",))


def test_text_mode_prints_one_fix_line_with_touches_on_stderr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    emit_check_failure(
        DryRunPrinter(dry_run=False), check="tree", problems=["x"], fix=_FIX, as_json=False
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    lines = captured.err.splitlines()
    assert len(lines) == 1
    assert lines[0].endswith("Fix: rrt tree --snapshot (rewrites: .rrt/tree.lock.toml)")


def test_text_mode_lists_every_touched_file(capsys: pytest.CaptureFixture[str]) -> None:
    fix = CheckFix(command="rrt x", touches=("a", "b"))
    emit_check_failure(DryRunPrinter(dry_run=False), check="x", problems=[], fix=fix, as_json=False)
    assert capsys.readouterr().err.strip().endswith("Fix: rrt x (rewrites: a, b)")


def test_text_mode_without_touches_omits_rewrites(capsys: pytest.CaptureFixture[str]) -> None:
    fix = CheckFix(command="rrt x", touches=())
    emit_check_failure(DryRunPrinter(dry_run=False), check="x", problems=[], fix=fix, as_json=False)
    line = capsys.readouterr().err.strip()
    assert line.endswith("Fix: rrt x")
    assert "rewrites" not in line


def test_text_mode_honours_explicit_stream() -> None:
    buffer = io.StringIO()
    emit_check_failure(
        DryRunPrinter(dry_run=False),
        check="x",
        problems=[],
        fix=_FIX,
        as_json=False,
        stream=buffer,
    )
    assert "Fix: rrt tree --snapshot" in buffer.getvalue()


def test_json_failure_is_one_object_on_stdout(capsys: pytest.CaptureFixture[str]) -> None:
    emit_check_failure(
        DryRunPrinter(dry_run=False),
        check="tree",
        problems=["café changed"],
        fix=_FIX,
        as_json=True,
    )
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.count("\n") == 1
    assert "café" in captured.out
    assert json.loads(captured.out) == {
        "check": "tree",
        "ok": False,
        "problems": ["café changed"],
        "fix": {"command": "rrt tree --snapshot", "touches": [".rrt/tree.lock.toml"]},
    }


def test_json_ok_shape(capsys: pytest.CaptureFixture[str]) -> None:
    emit_check_ok(DryRunPrinter(dry_run=False), check="drift", as_json=True)
    captured = capsys.readouterr()
    assert captured.err == ""
    assert json.loads(captured.out) == {"check": "drift", "ok": True, "problems": [], "fix": None}


def test_text_ok_prints_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    emit_check_ok(DryRunPrinter(dry_run=False), check="drift", as_json=False)
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "")


def test_guard_diverts_stdout_to_stderr_and_yields_real_stdout(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with json_stdout_guard(True) as json_out:
        print("human")
        emit_check_ok(DryRunPrinter(dry_run=False), check="x", as_json=True, json_out=json_out)
    captured = capsys.readouterr()
    assert captured.err == "human\n"
    assert json.loads(captured.out)["ok"] is True
    assert sys.stdout is not sys.stderr


def test_guard_is_transparent_when_not_json(capsys: pytest.CaptureFixture[str]) -> None:
    with json_stdout_guard(False) as json_out:
        print("human")
        assert json_out is sys.stdout
    assert capsys.readouterr().out == "human\n"


def test_add_json_flag_defaults_false_and_sets_true() -> None:
    parser = argparse.ArgumentParser()
    add_json_flag(parser)
    assert parser.parse_args([]).json is False
    assert parser.parse_args(["--json"]).json is True
    help_text = parser.format_help()
    assert "Emit one JSON object" in help_text


@pytest.mark.parametrize(
    "argv",
    [
        ["tree", "--check", "--json"],
        ["artifacts", "--check", "--json"],
        ["drift", "check", "--json"],
        ["doctor", "--check", "--json"],
    ],
)
def test_real_parser_accepts_json_on_every_wired_check(argv: list[str]) -> None:
    args = cli.build_parser().parse_args(argv)

    assert args.json is True
    assert cli.build_parser().parse_args(argv[:-1]).json is False


def test_main_entrypoint_keeps_stdout_to_one_json_object(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    surface = tmp_path / ".claude" / "settings.json"
    surface.parent.mkdir(parents=True)
    surface.write_text("{}\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["rrt", "drift", "check", "--json"])

    with pytest.raises(SystemExit) as excinfo:
        cli.main()

    captured = capsys.readouterr()
    assert excinfo.value.code == 1
    payload = json.loads(captured.out)
    assert payload["fix"]["command"] == "rrt drift generate"
    assert "drift lockfile is stale" in captured.err


def test_error_json_shape_and_text_noop(capsys: pytest.CaptureFixture[str]) -> None:
    printer = DryRunPrinter(dry_run=False)

    emit_check_error(printer, check="tree", message="boom", as_json=False)
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "")

    emit_check_error(printer, check="tree", message="bo\u00f6m", as_json=True)
    captured = capsys.readouterr()
    assert captured.err == ""
    assert json.loads(captured.out) == {
        "check": "tree",
        "ok": False,
        "problems": ["bo\u00f6m"],
        "fix": None,
    }


def test_error_honours_explicit_json_out() -> None:
    buffer = io.StringIO()
    emit_check_error(
        DryRunPrinter(dry_run=False), check="x", message="m", as_json=True, json_out=buffer
    )
    assert json.loads(buffer.getvalue())["problems"] == ["m"]


@pytest.mark.parametrize(("strict", "rc"), [(True, 1), (False, 0)])
def test_report_unreadable_lock_text_and_exit_code(
    capsys: pytest.CaptureFixture[str], strict: bool, rc: int
) -> None:
    result = report_unreadable_lock(
        DryRunPrinter(dry_run=False), check="tree", fix=_FIX, strict=strict, as_json=False
    )

    err = capsys.readouterr().err
    assert result == rc
    assert "Lock file .rrt/tree.lock.toml is unreadable (merge conflict markers?)" in err
    assert err.count("Fix: rrt tree --snapshot (rewrites: .rrt/tree.lock.toml)") == 1


def test_report_unreadable_lock_json(capsys: pytest.CaptureFixture[str]) -> None:
    report_unreadable_lock(
        DryRunPrinter(dry_run=False), check="tree", fix=_FIX, strict=True, as_json=True
    )

    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "check": "tree",
        "ok": False,
        "problems": ["Lock file .rrt/tree.lock.toml is unreadable (merge conflict markers?)"],
        "fix": {"command": "rrt tree --snapshot", "touches": [".rrt/tree.lock.toml"]},
    }

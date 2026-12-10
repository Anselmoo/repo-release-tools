from __future__ import annotations

import argparse
import json
import os
import shlex
from argparse import Namespace
from pathlib import Path

import pytest

from repo_release_tools.commands.drift_cmd import (
    _collect_drift_sources,
    cmd_check,
    cmd_generate,
    register,
)
from repo_release_tools.state import hash_content


def _touch(path: Path, content: str = "x\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_cmd_generate_writes_lock(tmp_path: Path) -> None:
    _touch(tmp_path / ".claude" / "settings.json", '{"hooks": {}}\n')
    _touch(tmp_path / ".claude" / "hooks" / "sample.py", "print('x')\n")
    _touch(tmp_path / ".github" / "agents" / "sample.agent.md", "---\nname: sample\n---\n")
    _touch(tmp_path / ".github" / "copilot-instructions.md", "# instructions\n")
    _touch(tmp_path / ".github" / "instructions" / "example.md", "# example\n")
    _touch(tmp_path / ".github" / "skills" / "rrt-user-bootstrap" / "SKILL.md", "name: test\n")

    result = cmd_generate(Namespace(root=str(tmp_path), lock_file="drift.lock.toml", dry_run=False))

    lock_path = tmp_path / ".rrt" / "drift.lock.toml"
    rendered = lock_path.read_text(encoding="utf-8")

    assert result == 0
    assert lock_path.exists()
    assert ".claude/settings.json" in rendered
    assert ".github/copilot-instructions.md" in rendered
    assert ".github/skills/rrt-user-bootstrap/SKILL.md" in rendered


def test_cmd_generate_dry_run_does_not_write(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _touch(tmp_path / ".claude" / "settings.json", '{"hooks": {}}\n')

    result = cmd_generate(Namespace(root=str(tmp_path), lock_file="drift.lock.toml", dry_run=True))

    captured = capsys.readouterr()
    assert result == 0
    assert not (tmp_path / ".rrt" / "drift.lock.toml").exists()
    assert "drift lockfile (dry-run, not written)" in captured.out


def test_cmd_check_reports_stale_lock(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _touch(tmp_path / ".claude" / "settings.json", '{"hooks": {}}\n')

    result = cmd_check(Namespace(root=str(tmp_path), lock_file="drift.lock.toml"))

    captured = capsys.readouterr()
    assert result == 1
    assert "drift lockfile is stale" in captured.err
    assert "Fix: rrt drift generate" in captured.err


def test_cmd_check_accepts_current_lock(tmp_path: Path) -> None:
    _touch(tmp_path / ".claude" / "settings.json", '{"hooks": {}}\n')
    assert (
        cmd_generate(Namespace(root=str(tmp_path), lock_file="drift.lock.toml", dry_run=False)) == 0
    )

    assert cmd_check(Namespace(root=str(tmp_path), lock_file="drift.lock.toml")) == 0


def test_register_adds_drift_generate_parser() -> None:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command")
    register(subparsers)

    args = parser.parse_args(["drift", "generate", "--dry-run"])

    assert args.command == "drift"
    assert args.drift_command == "generate"
    assert args.handler.__name__ == "cmd_generate"


def test_collect_drift_sources_skips_dirs_and_dedupes(monkeypatch: pytest.MonkeyPatch) -> None:
    root = Path("/tmp/repo")
    file_path = root / ".claude" / "settings.json"
    dir_path = root / ".claude" / "hooks"

    monkeypatch.setattr(
        Path,
        "glob",
        lambda self, _pattern: [dir_path, file_path, file_path],
    )
    monkeypatch.setattr(Path, "is_file", lambda self: self == file_path)
    monkeypatch.setattr(Path, "read_text", lambda self, encoding="utf-8": "{}")

    sources = _collect_drift_sources(root)

    assert sources == [
        {
            "source_file": ".claude/settings.json",
            "hash": hash_content("{}"),
            "symbols": [],
            "lang": "text",
        },
    ]


_DRIFT_FIX = "Fix: rrt drift generate (rewrites: .rrt/drift.lock.toml)"


def test_cmd_check_text_failure_prints_fix_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    _touch(tmp_path / ".claude" / "settings.json", '{"hooks": {}}\n')

    assert cmd_check(Namespace(root=".", lock_file="drift.lock.toml")) == 1

    err = capsys.readouterr().err
    assert err.count("Fix:") == 1
    assert _DRIFT_FIX in err


def test_cmd_check_json_failure_is_one_object(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    _touch(tmp_path / ".claude" / "settings.json", '{"hooks": {}}\n')

    rc = cmd_check(Namespace(root=".", lock_file="drift.lock.toml", json=True))

    payload = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert payload["check"] == "drift"
    assert payload["ok"] is False
    assert payload["problems"]
    assert payload["fix"] == {
        "command": "rrt drift generate",
        "touches": [".rrt/drift.lock.toml"],
    }


def test_cmd_check_json_pass_reports_ok(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _touch(tmp_path / ".claude" / "settings.json", '{"hooks": {}}\n')
    cmd_generate(Namespace(root=str(tmp_path), lock_file="drift.lock.toml", dry_run=False))
    capsys.readouterr()

    rc = cmd_check(Namespace(root=str(tmp_path), lock_file="drift.lock.toml", json=True))

    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {
        "check": "drift",
        "ok": True,
        "problems": [],
        "fix": None,
    }


def test_cmd_check_fix_command_names_a_custom_lock_file_and_root(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _touch(tmp_path / ".claude" / "settings.json", '{"hooks": {}}\n')

    rc = cmd_check(Namespace(root=str(tmp_path), lock_file="custom.lock.toml", json=True))

    fix = json.loads(capsys.readouterr().out)["fix"]
    assert rc == 1
    assert fix == {
        "command": f"rrt drift generate --root {shlex.quote(str(tmp_path))} --lock-file custom.lock.toml",
        "touches": [".rrt/custom.lock.toml"],
    }


def test_cmd_check_fix_touches_absolute_lock_outside_root(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    _touch(repo / ".claude" / "settings.json", '{"hooks": {}}\n')
    lock = tmp_path / "elsewhere.lock.toml"

    cmd_check(Namespace(root=str(repo), lock_file=str(lock), json=True))

    touches = json.loads(capsys.readouterr().out)["fix"]["touches"]
    assert touches == [lock.as_posix()]


_CONFLICTED = "<<<<<<< HEAD\n[meta]\nschema = 2\n=======\n[meta]\nschema = 1\n>>>>>>> branch\n"


def _conflicted_drift_lock(root: Path) -> None:
    _touch(root / ".claude" / "settings.json", '{"hooks": {}}\n')
    _touch(root / ".rrt" / "drift.lock.toml", _CONFLICTED)


def test_cmd_check_unreadable_lock_text_reports_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    _conflicted_drift_lock(tmp_path)

    assert cmd_check(Namespace(root=".", lock_file="drift.lock.toml")) == 1

    err = capsys.readouterr().err
    assert "Lock file .rrt/drift.lock.toml is unreadable (merge conflict markers?)" in err
    assert err.count("Fix:") == 1
    assert _DRIFT_FIX in err


def test_cmd_check_unreadable_lock_json_reports_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    _conflicted_drift_lock(tmp_path)

    assert cmd_check(Namespace(root=".", lock_file="drift.lock.toml", json=True)) == 1

    assert json.loads(capsys.readouterr().out) == {
        "check": "drift",
        "ok": False,
        "problems": ["Lock file .rrt/drift.lock.toml is unreadable (merge conflict markers?)"],
        "fix": {"command": "rrt drift generate", "touches": [".rrt/drift.lock.toml"]},
    }


def test_generate_repairs_conflicted_lock(tmp_path: Path) -> None:
    _conflicted_drift_lock(tmp_path)
    ns = {"root": str(tmp_path), "lock_file": "drift.lock.toml"}

    assert cmd_generate(Namespace(dry_run=False, **ns)) == 0
    assert cmd_check(Namespace(**ns)) == 0


def _unreadable_surface(root: Path, kind: str) -> Path:
    surface = root / ".claude" / "settings.json"
    surface.parent.mkdir(parents=True)
    if kind == "undecodable":
        surface.write_bytes(b'{"x": "\xff\xfe"}\n')
    else:
        surface.write_text("{}\n", encoding="utf-8")
        surface.chmod(0)
    return surface


_SOURCE_FAILURES = [
    "undecodable",
    pytest.param(
        "unreadable",
        marks=pytest.mark.skipif(
            os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
            reason="chmod 000 does not block this user",
        ),
    ),
]


@pytest.mark.parametrize("kind", _SOURCE_FAILURES)
def test_cmd_check_json_source_failure_is_one_error_object(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    kind: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    surface = _unreadable_surface(tmp_path, kind)

    try:
        result = cmd_check(Namespace(root=".", lock_file="drift.lock.toml", json=True))
    finally:
        surface.chmod(0o644)

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert result == 1
    assert payload["check"] == "drift"
    assert payload["ok"] is False
    assert payload["fix"] is None
    assert len(payload["problems"]) == 1
    assert ".claude/settings.json" in payload["problems"][0]
    assert payload["problems"][0] in captured.err


def test_cmd_check_text_source_failure_names_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    _unreadable_surface(tmp_path, "undecodable")

    assert cmd_check(Namespace(root=".", lock_file="drift.lock.toml")) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Cannot read drift surface" in captured.err
    assert ".claude/settings.json" in captured.err


def test_cmd_check_lock_that_cannot_be_opened_is_one_json_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".rrt" / "drift.lock.toml").mkdir(parents=True)

    assert cmd_check(Namespace(root=".", lock_file="drift.lock.toml", json=True)) == 1

    payload = json.loads(capsys.readouterr().out)
    assert payload["check"] == "drift"
    assert payload["fix"] is None
    assert payload["problems"][0].startswith("Lock file .rrt/drift.lock.toml cannot be read:")


def test_cmd_generate_reports_an_undecodable_surface_without_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _unreadable_surface(tmp_path, "undecodable")

    result = cmd_generate(Namespace(root=str(tmp_path), lock_file="drift.lock.toml", dry_run=False))

    captured = capsys.readouterr()
    assert result == 1
    assert captured.err.count("Cannot read drift surface .claude/settings.json") == 1
    assert not (tmp_path / ".rrt" / "drift.lock.toml").exists()

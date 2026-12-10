"""Integration tests for the `rrt docs map` CLI handler."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

import pytest
from repo_fixtures import init_git_repo

from repo_release_tools.commands.docs_cmd import _cmd_map, cmd_docs


def _make_repo_with_map(tmp_path: Path, *, with_map: bool = True) -> Path:
    """Create a synthetic repo with optional [tool.rrt.docs.map] config."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "src").mkdir()
    (repo / ".rrt").mkdir()
    (repo / "src" / "a").mkdir()
    (repo / "src" / "a" / "m.py").write_text("x = 1\n", encoding="utf-8")
    body = (
        '[project]\nname = "t"\nversion = "0.0.1"\n\n'
        "[tool.rrt.docs]\n"
        "\n[[tool.rrt.version_targets]]\n"
        'path = "pyproject.toml"\nkind = "pep621"\n'
    )
    if with_map:
        body += '\n[tool.rrt.docs.map]\nroot = "src"\n'
    (repo / "pyproject.toml").write_text(body, encoding="utf-8")
    return repo


def test_cmd_map_returns_1_when_map_not_configured(tmp_path: Path) -> None:
    """Without [tool.rrt.docs.map], the command errors with a clear message."""
    repo = _make_repo_with_map(tmp_path, with_map=False)
    args = argparse.Namespace(root=str(repo), check=False, dry_run=False, verbose=0)
    assert _cmd_map(args) == 1


def test_cmd_map_generate_creates_readme(tmp_path: Path) -> None:
    """A successful generate run creates README.md and writes no lock file."""
    repo = _make_repo_with_map(tmp_path)
    args = argparse.Namespace(root=str(repo), check=False, dry_run=False, verbose=0)
    assert _cmd_map(args) == 0
    assert (repo / "src" / "a" / "README.md").exists()
    assert not (repo / ".rrt" / "docs_map.lock.toml").exists()


def test_cmd_map_dry_run_writes_nothing(tmp_path: Path) -> None:
    """Dry-run mode prints what would happen but writes no files."""
    repo = _make_repo_with_map(tmp_path)
    args = argparse.Namespace(root=str(repo), check=False, dry_run=True, verbose=0)
    assert _cmd_map(args) == 0
    assert not (repo / "src" / "a" / "README.md").exists()
    assert not (repo / ".rrt" / "docs_map.lock.toml").exists()


def test_cmd_map_check_passes_after_generate(tmp_path: Path) -> None:
    """`--check` after a fresh generate returns 0 (no drift)."""
    repo = _make_repo_with_map(tmp_path)
    gen_args = argparse.Namespace(root=str(repo), check=False, dry_run=False, verbose=0)
    assert _cmd_map(gen_args) == 0
    check_args = argparse.Namespace(root=str(repo), check=True, dry_run=False, verbose=0)
    assert _cmd_map(check_args) == 0


def test_cmd_map_check_fails_when_drift_detected(tmp_path: Path) -> None:
    """`--check` before any generate reports missing-file drift and returns 1."""
    repo = _make_repo_with_map(tmp_path)
    args = argparse.Namespace(root=str(repo), check=True, dry_run=False, verbose=0)
    assert _cmd_map(args) == 1


def test_cmd_map_check_emits_error_messages(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failing --check writes a drift summary plus a remediation hint."""
    repo = _make_repo_with_map(tmp_path)
    args = argparse.Namespace(root=str(repo), check=True, dry_run=False, verbose=0)
    _cmd_map(args)
    captured = capsys.readouterr()
    assert "drift item" in captured.err
    assert "missing-file: src/a" in captured.err
    assert "rrt docs map" in captured.err


def test_cmd_map_check_fails_on_hand_edited_block(tmp_path: Path) -> None:
    """A hand edit inside the generated block fails `--check` with a stale item."""
    repo = _make_repo_with_map(tmp_path)
    gen = argparse.Namespace(root=str(repo), check=False, dry_run=False, verbose=0)
    assert _cmd_map(gen) == 0
    readme = repo / "src" / "a" / "README.md"
    readme.write_text(readme.read_text().replace("## Purpose", "## Purpose!"), encoding="utf-8")
    check = argparse.Namespace(root=str(repo), check=True, dry_run=False, verbose=0)
    assert _cmd_map(check) == 1


def test_cmd_map_check_writes_nothing(tmp_path: Path) -> None:
    """`--check` is read-only, including for the lock file."""
    repo = _make_repo_with_map(tmp_path)
    args = argparse.Namespace(root=str(repo), check=True, dry_run=False, verbose=0)
    _cmd_map(args)
    assert not (repo / "src" / "a" / "README.md").exists()
    assert not (repo / ".rrt" / "docs_map.lock.toml").exists()


def _write_legacy_lock(repo: Path, text: str = "[meta]\n") -> None:
    """Drop a legacy docs-map lock file into the repo."""
    (repo / ".rrt" / "docs_map.lock.toml").write_text(text, encoding="utf-8")


_LEGACY_WARNING = ".rrt/docs_map.lock.toml is no longer used by rrt docs map; delete it."


def test_cmd_map_generate_warns_once_about_legacy_lock(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Generate warns about a leftover lock file and leaves it untouched."""
    repo = _make_repo_with_map(tmp_path)
    _write_legacy_lock(repo)
    args = argparse.Namespace(root=str(repo), check=False, dry_run=False, verbose=0)
    assert _cmd_map(args) == 0
    captured = capsys.readouterr()
    assert (captured.out + captured.err).count(_LEGACY_WARNING) == 1
    assert (repo / ".rrt" / "docs_map.lock.toml").read_text(encoding="utf-8") == "[meta]\n"


def test_cmd_map_dry_run_warns_about_legacy_lock(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A dry run reports the leftover lock file too."""
    repo = _make_repo_with_map(tmp_path)
    _write_legacy_lock(repo)
    args = argparse.Namespace(root=str(repo), check=False, dry_run=True, verbose=0)
    assert _cmd_map(args) == 0
    captured = capsys.readouterr()
    assert _LEGACY_WARNING in captured.out + captured.err


@pytest.mark.parametrize("lock_text", ["", "not = [valid toml", '[entries."src/a"]\nhash = "x"\n'])
def test_cmd_map_check_warns_and_ignores_lock_content(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], lock_text: str
) -> None:
    """`--check` warns about the lock file and its result never depends on it."""
    repo = _make_repo_with_map(tmp_path)
    gen = argparse.Namespace(root=str(repo), check=False, dry_run=False, verbose=0)
    assert _cmd_map(gen) == 0
    _write_legacy_lock(repo, lock_text)
    capsys.readouterr()
    check = argparse.Namespace(root=str(repo), check=True, dry_run=False, verbose=0)
    assert _cmd_map(check) == 0
    captured = capsys.readouterr()
    assert (captured.out + captured.err).count(_LEGACY_WARNING) == 1


def test_cmd_map_check_with_legacy_lock_still_fails_on_drift(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A lock file does not hide drift; the warning is emitted alongside the failure."""
    repo = _make_repo_with_map(tmp_path)
    _write_legacy_lock(repo)
    check = argparse.Namespace(root=str(repo), check=True, dry_run=False, verbose=0)
    assert _cmd_map(check) == 1
    captured = capsys.readouterr()
    assert _LEGACY_WARNING in captured.err + captured.out
    assert "missing-file: src/a" in captured.err


def test_cmd_map_warns_with_the_configured_lock_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The warning names the lock file the config points at."""
    repo = _make_repo_with_map(tmp_path)
    pyproject = repo / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text(encoding="utf-8") + 'lock_file = "custom_map.lock.toml"\n',
        encoding="utf-8",
    )
    (repo / ".rrt" / "custom_map.lock.toml").write_text("", encoding="utf-8")
    args = argparse.Namespace(root=str(repo), check=False, dry_run=False, verbose=0)
    assert _cmd_map(args) == 0
    captured = capsys.readouterr()
    assert ".rrt/custom_map.lock.toml is no longer used by rrt docs map; delete it." in (
        captured.out + captured.err
    )


def test_cmd_map_warns_with_absolute_path_outside_the_repo(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A lock path outside the repo is shown as given rather than crashing."""
    repo = _make_repo_with_map(tmp_path)
    outside = tmp_path / "elsewhere.lock.toml"
    outside.write_text("", encoding="utf-8")
    pyproject = repo / "pyproject.toml"
    pyproject.write_text(
        pyproject.read_text(encoding="utf-8") + f'lock_file = "{outside.as_posix()}"\n',
        encoding="utf-8",
    )
    args = argparse.Namespace(root=str(repo), check=False, dry_run=False, verbose=0)
    assert _cmd_map(args) == 0
    captured = capsys.readouterr()
    assert f"{outside.as_posix()} is no longer used by rrt docs map; delete it." in (
        captured.out + captured.err
    )


def test_cmd_map_without_legacy_lock_prints_no_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """No lock file, no warning."""
    repo = _make_repo_with_map(tmp_path)
    args = argparse.Namespace(root=str(repo), check=False, dry_run=False, verbose=0)
    assert _cmd_map(args) == 0
    captured = capsys.readouterr()
    assert "no longer used" not in captured.out + captured.err


def test_cmd_docs_routes_map_action(tmp_path: Path) -> None:
    """The top-level `cmd_docs` dispatcher routes `docs_action='map'` to `_cmd_map`."""
    repo = _make_repo_with_map(tmp_path)
    args = argparse.Namespace(
        root=str(repo),
        docs_action="map",
        check=False,
        dry_run=False,
        verbose=0,
    )
    assert cmd_docs(args) == 0


# ---------------------------------------------------------------------------
# Relative root (B1): the CLI default is "." — every test above passes an
# absolute root, which hid a relative_to() mismatch against the resolved
# map root.
# ---------------------------------------------------------------------------


def test_cmd_map_generate_with_default_relative_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Generate succeeds when run from the repo with the default root ``"."``."""
    repo = _make_repo_with_map(tmp_path)
    monkeypatch.chdir(repo)
    args = argparse.Namespace(root=".", check=False, dry_run=False, verbose=0)
    assert _cmd_map(args) == 0
    assert (repo / "src" / "a" / "README.md").exists()
    assert not (repo / ".rrt" / "docs_map.lock.toml").exists()


def test_cmd_map_dry_run_with_default_relative_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dry run with the default root lists targets without raising."""
    repo = _make_repo_with_map(tmp_path)
    monkeypatch.chdir(repo)
    args = argparse.Namespace(root=".", check=False, dry_run=True, verbose=0)
    assert _cmd_map(args) == 0
    assert not (repo / "src" / "a" / "README.md").exists()


def test_cmd_map_check_with_default_relative_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--check`` with the default root passes after a generate."""
    repo = _make_repo_with_map(tmp_path)
    monkeypatch.chdir(repo)
    assert _cmd_map(argparse.Namespace(root=".", check=False, dry_run=False, verbose=0)) == 0
    assert _cmd_map(argparse.Namespace(root=".", check=True, dry_run=False, verbose=0)) == 0


def test_docs_map_hooks_with_default_relative_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ``docs-map-update`` and ``docs-map-check`` hooks work from the repo cwd."""
    from repo_release_tools.workflow import hooks

    repo = _make_repo_with_map(tmp_path)
    monkeypatch.chdir(repo)
    assert hooks.main(["docs-map-update"]) == 0
    assert (repo / "src" / "a" / "README.md").exists()
    assert hooks.main(["docs-map-check"]) == 0


def test_docs_map_hooks_converge_on_nested_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One ``docs-map-update`` leaves nested targets that ``docs-map-check`` accepts."""
    from repo_release_tools.workflow import hooks

    repo = _make_repo_with_map(tmp_path)
    (repo / "src" / "a" / "sub").mkdir()
    (repo / "src" / "a" / "sub" / "m.py").write_text("x = 1\n", encoding="utf-8")
    monkeypatch.chdir(repo)
    assert hooks.main(["docs-map-update"]) == 0
    assert hooks.main(["docs-map-check"]) == 0


def _check_args(repo: Path, **overrides: object) -> argparse.Namespace:
    values: dict[str, object] = {
        "root": str(repo),
        "check": True,
        "dry_run": False,
        "verbose": 0,
        "json": False,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def test_cmd_map_check_prints_one_fix_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_repo_with_map(tmp_path)

    assert _cmd_map(_check_args(repo)) == 1

    err = capsys.readouterr().err
    assert err.count("Fix: ") == 1
    assert f"Fix: rrt docs map --root {repo} (rewrites: src/a/README.md)" in err
    assert "docs-map-update" not in err


def test_cmd_map_check_fix_line_omits_the_default_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_repo_with_map(tmp_path)
    monkeypatch.chdir(repo)

    assert _cmd_map(_check_args(repo, root=".")) == 1

    assert "Fix: rrt docs map (rewrites: src/a/README.md)" in capsys.readouterr().err


def test_cmd_map_check_json_failure_is_one_object_on_stdout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_repo_with_map(tmp_path)

    assert _cmd_map(_check_args(repo, json=True)) == 1

    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "check": "docs-map",
        "ok": False,
        "problems": ["missing-file: src/a"],
        "fix": {"command": f"rrt docs map --root {repo}", "touches": ["src/a/README.md"]},
    }
    assert "Fix:" not in captured.err
    assert "drift item" in captured.err


def test_cmd_map_check_json_pass_is_one_ok_object(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_repo_with_map(tmp_path)
    assert _cmd_map(_check_args(repo, check=False)) == 0
    capsys.readouterr()

    assert _cmd_map(_check_args(repo, json=True)) == 0

    assert json.loads(capsys.readouterr().out) == {
        "check": "docs-map",
        "ok": True,
        "problems": [],
        "fix": None,
    }


def test_cmd_map_check_json_when_map_is_not_configured(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_repo_with_map(tmp_path, with_map=False)

    assert _cmd_map(_check_args(repo, json=True)) == 1

    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "check": "docs-map",
        "ok": False,
        "problems": ["[tool.rrt.docs.map] is not configured."],
        "fix": None,
    }
    assert "is not configured" in captured.err


def test_cmd_map_json_without_check_prints_no_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_repo_with_map(tmp_path)

    assert _cmd_map(_check_args(repo, check=False, json=True)) == 0

    out = capsys.readouterr().out
    assert "created" in out
    assert not out.lstrip().startswith("{")


def test_cmd_map_check_fix_line_names_every_drifted_file_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_repo_with_map(tmp_path)
    (repo / "src" / "b").mkdir()
    (repo / "src" / "b" / "m.py").write_text("x = 1\n", encoding="utf-8")

    assert _cmd_map(_check_args(repo, json=True)) == 1

    touches = json.loads(capsys.readouterr().out)["fix"]["touches"]
    assert touches == ["src/a/README.md", "src/b/README.md"]


def test_cmd_map_reports_cleaned_orphans(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_repo_with_map(tmp_path)
    orphan = repo / "src" / "gone" / "README.md"
    orphan.parent.mkdir()
    orphan.write_text(
        "keep\n<!-- rrt:auto:start:rrt-docs-map -->\nold\n<!-- rrt:auto:end:rrt-docs-map -->\n",
        encoding="utf-8",
    )
    assert _cmd_map(_check_args(repo, check=True, json=True)) == 1
    assert "orphan-block: src/gone" in capsys.readouterr().err

    assert _cmd_map(_check_args(repo, check=False)) == 0

    out = capsys.readouterr().out
    assert "cleaned: src/gone/README.md" in out
    assert "1 cleaned" in out
    assert orphan.read_text(encoding="utf-8") == "keep\n"
    assert _cmd_map(_check_args(repo)) == 0


def test_docs_map_check_hook_accepts_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from repo_release_tools.workflow import hooks

    repo = _make_repo_with_map(tmp_path)
    monkeypatch.chdir(repo)

    assert hooks.main(["docs-map-check", "--json"]) == 1

    payload = json.loads(capsys.readouterr().out)
    assert payload["check"] == "docs-map"
    assert payload["fix"]["command"] == "rrt docs map"


def test_cmd_map_check_json_when_the_config_cannot_be_loaded(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _make_repo_with_map(tmp_path)
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "t"\nversion = "0.0.1"\n\n[tool.rrt]\n[tool.rrt.docs.map]\nroot = 5\n',
        encoding="utf-8",
    )

    assert _cmd_map(_check_args(repo, json=True)) == 1

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["check"] == "docs-map"
    assert payload["ok"] is False
    assert payload["fix"] is None
    assert payload["problems"] == [captured.err.strip().splitlines()[-1].removeprefix("✖ ")]


def test_cmd_map_config_error_still_propagates_without_json(tmp_path: Path) -> None:
    repo = _make_repo_with_map(tmp_path)
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "t"\nversion = "0.0.1"\n\n[tool.rrt]\n[tool.rrt.docs.map]\nroot = 5\n',
        encoding="utf-8",
    )

    with pytest.raises((FileNotFoundError, ValueError)):
        _cmd_map(_check_args(repo))


_UNTERMINATED = "intro\n<!-- rrt:auto:start:rrt-docs-map -->\nhand written\n"


def _repo_with_unterminated_readme(tmp_path: Path) -> tuple[Path, Path]:
    repo = _make_repo_with_map(tmp_path)
    readme = repo / "src" / "a" / "README.md"
    readme.write_text(_UNTERMINATED, encoding="utf-8")
    return repo, readme


def test_cmd_map_check_json_for_a_missing_end_marker_is_a_manual_repair(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _readme = _repo_with_unterminated_readme(tmp_path)

    assert _cmd_map(_check_args(repo, json=True)) == 1

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["fix"] is None
    assert payload["problems"] == [
        "malformed-anchor: src/a (restore the end marker in src/a/README.md)"
    ]
    assert "Fix:" not in captured.err
    assert "rrt docs map" not in captured.err


def test_cmd_map_check_text_for_a_missing_end_marker_prints_no_fix_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _readme = _repo_with_unterminated_readme(tmp_path)

    assert _cmd_map(_check_args(repo)) == 1

    err = capsys.readouterr().err
    assert "restore the end marker in src/a/README.md" in err
    assert "Fix:" not in err


def test_cmd_map_check_keeps_the_fix_for_the_other_drift_when_one_file_is_malformed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _readme = _repo_with_unterminated_readme(tmp_path)
    (repo / "src" / "b").mkdir()
    (repo / "src" / "b" / "m.py").write_text("x = 1\n", encoding="utf-8")

    assert _cmd_map(_check_args(repo, json=True)) == 1

    payload = json.loads(capsys.readouterr().out)
    assert payload["fix"] == {
        "command": f"rrt docs map --root {repo}",
        "touches": ["src/b/README.md"],
    }
    assert len(payload["problems"]) == 2


def test_cmd_map_generate_does_not_crash_on_a_missing_end_marker(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, readme = _repo_with_unterminated_readme(tmp_path)

    assert _cmd_map(_check_args(repo, check=False)) == 0

    captured = capsys.readouterr()
    assert "malformed-anchor: src/a/README.md has no end marker" in captured.err
    assert "1 malformed" in captured.out
    assert readme.read_text(encoding="utf-8") == _UNTERMINATED


def test_cmd_map_dry_run_reports_a_missing_end_marker_instead_of_a_write(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _readme = _repo_with_unterminated_readme(tmp_path)

    assert _cmd_map(_check_args(repo, check=False, dry_run=True)) == 0

    captured = capsys.readouterr()
    assert "has no end marker" in captured.err
    assert "would write" not in captured.out.lower()


def _set_map_config(repo: Path, extra: str) -> None:
    text = (repo / "pyproject.toml").read_text(encoding="utf-8")
    head = text.split("[tool.rrt.docs.map]")[0]
    (repo / "pyproject.toml").write_text(
        f'{head}[tool.rrt.docs.map]\nroot = "src"\n{extra}', encoding="utf-8"
    )


def _file_bytes(repo: Path) -> dict[str, bytes]:
    return {
        path.relative_to(repo).as_posix(): path.read_bytes()
        for path in repo.rglob("*")
        if path.is_file() and ".git" not in path.relative_to(repo).parts
    }


def _real_run_writes(repo: Path) -> set[str]:
    before = _file_bytes(repo)
    assert _cmd_map(_check_args(repo, check=False)) == 0
    after = _file_bytes(repo)
    return {rel for rel, data in after.items() if before.get(rel) != data}


def _repo_with_a_current_parent_and_a_missing_child(tmp_path: Path, *, git: bool) -> Path:
    repo = _make_repo_with_map(tmp_path)
    (repo / "src" / "a" / "sub").mkdir()
    (repo / "src" / "a" / "sub" / "m.py").write_text("x = 1\n", encoding="utf-8")
    if git:
        init_git_repo(repo)
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    _set_map_config(repo, 'exclude = ["src/a/sub"]\n')
    assert _cmd_map(_check_args(repo, check=False)) == 0
    _set_map_config(repo, "")
    return repo


@pytest.mark.parametrize("git", [True, False])
def test_check_touches_lists_the_parent_the_settling_pass_rewrites(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], git: bool
) -> None:
    repo = _repo_with_a_current_parent_and_a_missing_child(tmp_path, git=git)
    capsys.readouterr()

    assert _cmd_map(_check_args(repo, json=True)) == 1
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["problems"] == ["missing-file: src/a/sub"]
    touches = set(payload["fix"]["touches"])

    assert touches == _real_run_writes(repo)
    assert touches == {"src/a/README.md", "src/a/sub/README.md"}
    assert _cmd_map(_check_args(repo)) == 0


def test_check_touches_leaves_an_existing_parent_alone_under_on_conflict_skip(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo_with_a_current_parent_and_a_missing_child(tmp_path, git=True)
    _set_map_config(repo, 'on_conflict = "skip"\n')
    capsys.readouterr()

    assert _cmd_map(_check_args(repo, json=True)) == 1
    touches = set(json.loads(capsys.readouterr().out)["fix"]["touches"])

    assert touches == _real_run_writes(repo) == {"src/a/sub/README.md"}


def test_check_touches_skips_a_malformed_parent_the_run_would_not_write(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo_with_a_current_parent_and_a_missing_child(tmp_path, git=True)
    parent = repo / "src" / "a" / "README.md"
    parent.write_text(_UNTERMINATED, encoding="utf-8")
    capsys.readouterr()

    assert _cmd_map(_check_args(repo, json=True)) == 1
    touches = set(json.loads(capsys.readouterr().out)["fix"]["touches"])

    assert touches == _real_run_writes(repo) == {"src/a/sub/README.md"}
    assert parent.read_text(encoding="utf-8") == _UNTERMINATED

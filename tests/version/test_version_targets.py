"""Unit tests for the python_version and go_version target kinds."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from repo_release_tools.config import VALID_TARGET_KINDS, RrtConfig, VersionGroup, VersionTarget
from repo_release_tools.version.targets import (
    _JSON_KINDS,
    _REGEX_KINDS,
    VersionWriteEvent,
    _detect_json_indent,
    check_autodetected_version_consistency,
    read_current_version,
    read_group_current_version,
    read_group_version_strings,
    read_mcp_server_json_version,
    read_package_json_version,
    read_toml_field,
    read_version_string,
    render_version_updates,
    replace_all_versions_atomic,
    replace_kind_pattern_version,
    replace_mcp_server_json_version,
    replace_mcpb_manifest_version,
    replace_package_json_version,
    replace_package_lock_json_version,
    replace_pattern_version,
    replace_version_in_file,
)

# ---------------------------------------------------------------------------
# python_version – read
# ---------------------------------------------------------------------------


def test_read_python_version_double_quotes(tmp_path: Path) -> None:
    f = tmp_path / "__init__.py"
    f.write_text('__version__ = "1.2.3"\n', encoding="utf-8")
    target = VersionTarget(path=f, kind="python_version")
    assert read_version_string(target) == "1.2.3"


def test_read_python_version_single_quotes(tmp_path: Path) -> None:
    f = tmp_path / "__init__.py"
    f.write_text("__version__ = '4.5.6'\n", encoding="utf-8")
    target = VersionTarget(path=f, kind="python_version")
    assert read_version_string(target) == "4.5.6"


def test_read_python_version_with_spaces(tmp_path: Path) -> None:
    f = tmp_path / "__version__.py"
    f.write_text('__version__  =  "0.0.1"\n', encoding="utf-8")
    target = VersionTarget(path=f, kind="python_version")
    assert read_version_string(target) == "0.0.1"


def test_read_python_version_missing_raises(tmp_path: Path) -> None:
    f = tmp_path / "__init__.py"
    f.write_text("# no version here\n", encoding="utf-8")
    target = VersionTarget(path=f, kind="python_version")
    with pytest.raises(RuntimeError, match="Could not find __version__"):
        read_version_string(target)


# ---------------------------------------------------------------------------
# python_version – write
# ---------------------------------------------------------------------------


def test_replace_python_version_double_quotes(tmp_path: Path) -> None:
    f = tmp_path / "__init__.py"
    f.write_text('"""Package."""\n\n__version__ = "1.0.0"\n', encoding="utf-8")
    target = VersionTarget(path=f, kind="python_version")
    replace_version_in_file(target, "2.0.0", dry_run=False)
    assert '__version__ = "2.0.0"' in f.read_text(encoding="utf-8")


def test_replace_python_version_single_quotes(tmp_path: Path) -> None:
    f = tmp_path / "__init__.py"
    f.write_text("__version__ = '0.1.0'\n", encoding="utf-8")
    target = VersionTarget(path=f, kind="python_version")
    replace_version_in_file(target, "0.2.0", dry_run=False)
    assert "__version__ = '0.2.0'" in f.read_text(encoding="utf-8")


def test_replace_python_version_dry_run_no_write(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    f = tmp_path / "__init__.py"
    original = '__version__ = "1.0.0"\n'
    f.write_text(original, encoding="utf-8")
    target = VersionTarget(path=f, kind="python_version")
    event = replace_version_in_file(target, "1.1.0", dry_run=True)
    assert f.read_text(encoding="utf-8") == original
    # The write primitive is headless: it returns an event and prints nothing.
    assert capsys.readouterr().out == ""
    assert event == VersionWriteEvent(path=f, new_version="1.1.0", dry_run=True)


def test_replace_python_version_same_version_raises(tmp_path: Path) -> None:
    f = tmp_path / "__init__.py"
    f.write_text('__version__ = "1.0.0"\n', encoding="utf-8")
    target = VersionTarget(path=f, kind="python_version")
    with pytest.raises(RuntimeError):
        replace_version_in_file(target, "1.0.0", dry_run=False)


def test_read_python_version_indented(tmp_path: Path) -> None:
    f = tmp_path / "__init__.py"
    f.write_text('    __version__ = "3.0.0"\n', encoding="utf-8")
    target = VersionTarget(path=f, kind="python_version")
    assert read_version_string(target) == "3.0.0"


def test_replace_python_version_indented(tmp_path: Path) -> None:
    f = tmp_path / "__init__.py"
    f.write_text('    __version__ = "3.0.0"\n', encoding="utf-8")
    target = VersionTarget(path=f, kind="python_version")
    replace_version_in_file(target, "3.1.0", dry_run=False)
    assert '    __version__ = "3.1.0"' in f.read_text(encoding="utf-8")


def test_python_version_mismatched_quotes_not_matched(tmp_path: Path) -> None:
    """A pattern with mismatched opening/closing quotes should not be matched."""
    f = tmp_path / "__init__.py"
    # Double-quote open, single-quote close – not a valid Python string literal
    f.write_text("__version__ = \"1.0.0'\n", encoding="utf-8")
    target = VersionTarget(path=f, kind="python_version")
    with pytest.raises(RuntimeError, match="Could not find __version__"):
        read_version_string(target)


# ---------------------------------------------------------------------------
# go_version – leading whitespace and const (...) block
# ---------------------------------------------------------------------------


def test_read_go_version_leading_whitespace(tmp_path: Path) -> None:
    f = tmp_path / "version.go"
    f.write_text('package version\n\n\tconst Version = "1.2.3"\n', encoding="utf-8")
    target = VersionTarget(path=f, kind="go_version")
    assert read_version_string(target) == "1.2.3"


def test_replace_go_version_leading_whitespace(tmp_path: Path) -> None:
    f = tmp_path / "version.go"
    f.write_text('package version\n\n\tconst Version = "1.2.3"\n', encoding="utf-8")
    target = VersionTarget(path=f, kind="go_version")
    replace_version_in_file(target, "1.3.0", dry_run=False)
    assert 'Version = "1.3.0"' in f.read_text(encoding="utf-8")


def test_read_go_version_const_block(tmp_path: Path) -> None:
    f = tmp_path / "version.go"
    f.write_text(
        'package version\n\nconst (\n\tVersion = "2.0.0"\n\tOther = "x"\n)\n',
        encoding="utf-8",
    )
    target = VersionTarget(path=f, kind="go_version")
    assert read_version_string(target) == "2.0.0"


def test_replace_go_version_const_block(tmp_path: Path) -> None:
    f = tmp_path / "version.go"
    original = 'package version\n\nconst (\n\tVersion = "2.0.0"\n\tOther = "x"\n)\n'
    f.write_text(original, encoding="utf-8")
    target = VersionTarget(path=f, kind="go_version")
    replace_version_in_file(target, "2.1.0", dry_run=False)
    assert 'Version = "2.1.0"' in f.read_text(encoding="utf-8")
    assert 'Other = "x"' in f.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# go_version – read
# ---------------------------------------------------------------------------


def test_read_go_version_const(tmp_path: Path) -> None:
    f = tmp_path / "version.go"
    f.write_text('package version\n\nconst Version = "1.0.0"\n', encoding="utf-8")
    target = VersionTarget(path=f, kind="go_version")
    assert read_version_string(target) == "1.0.0"


def test_read_go_version_var(tmp_path: Path) -> None:
    f = tmp_path / "version.go"
    f.write_text('package version\n\nvar Version = "2.3.4"\n', encoding="utf-8")
    target = VersionTarget(path=f, kind="go_version")
    assert read_version_string(target) == "2.3.4"


def test_read_go_version_missing_raises(tmp_path: Path) -> None:
    f = tmp_path / "version.go"
    f.write_text("package version\n", encoding="utf-8")
    target = VersionTarget(path=f, kind="go_version")
    with pytest.raises(RuntimeError, match="Could not find Version"):
        read_version_string(target)


# ---------------------------------------------------------------------------
# go_version – write
# ---------------------------------------------------------------------------


def test_replace_go_version_const(tmp_path: Path) -> None:
    f = tmp_path / "version.go"
    f.write_text('package version\n\nconst Version = "1.0.0"\n', encoding="utf-8")
    target = VersionTarget(path=f, kind="go_version")
    replace_version_in_file(target, "1.1.0", dry_run=False)
    assert 'const Version = "1.1.0"' in f.read_text(encoding="utf-8")


def test_replace_go_version_var(tmp_path: Path) -> None:
    f = tmp_path / "version.go"
    f.write_text('package version\n\nvar Version = "0.9.0"\n', encoding="utf-8")
    target = VersionTarget(path=f, kind="go_version")
    replace_version_in_file(target, "1.0.0", dry_run=False)
    assert 'var Version = "1.0.0"' in f.read_text(encoding="utf-8")


def test_replace_go_version_dry_run_no_write(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    f = tmp_path / "version.go"
    original = 'package version\n\nconst Version = "1.0.0"\n'
    f.write_text(original, encoding="utf-8")
    target = VersionTarget(path=f, kind="go_version")
    event = replace_version_in_file(target, "2.0.0", dry_run=True)
    assert f.read_text(encoding="utf-8") == original
    assert capsys.readouterr().out == ""
    assert event == VersionWriteEvent(path=f, new_version="2.0.0", dry_run=True)


# ---------------------------------------------------------------------------
# VersionTarget.validate() – new kinds accepted
# ---------------------------------------------------------------------------


def test_validate_python_version_kind() -> None:
    target = VersionTarget(path=Path("__init__.py"), kind="python_version")
    target.validate()  # must not raise


def test_validate_go_version_kind() -> None:
    target = VersionTarget(path=Path("version.go"), kind="go_version")
    target.validate()  # must not raise


def test_validate_unknown_kind_raises() -> None:
    target = VersionTarget(path=Path("file.py"), kind="ruby_version")
    with pytest.raises(ValueError, match="kind must be one of"):
        target.validate()


# ---------------------------------------------------------------------------
# replace_pin_in_file
# ---------------------------------------------------------------------------


def test_replace_pin_in_file_updates_version(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    from repo_release_tools.config import PinTarget
    from repo_release_tools.version.targets import replace_pin_in_file

    f = tmp_path / "action.md"
    f.write_text("- uses: Anselmoo/repo-release-tools@v0.1.7\n", encoding="utf-8")
    pin = PinTarget(
        path=f,
        pattern=r"(Anselmoo/repo-release-tools@v)(\d+\.\d+\.\d+)()",
    )

    replace_pin_in_file(pin, "1.0.0", dry_run=False)

    assert "v1.0.0" in f.read_text(encoding="utf-8")
    assert "v0.1.7" not in f.read_text(encoding="utf-8")


def test_replace_pin_in_file_dry_run_does_not_write(
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    from repo_release_tools.config import PinTarget
    from repo_release_tools.version.targets import replace_pin_in_file

    f = tmp_path / "action.md"
    original = "- uses: Anselmoo/repo-release-tools@v0.1.7\n"
    f.write_text(original, encoding="utf-8")
    pin = PinTarget(
        path=f,
        pattern=r"(Anselmoo/repo-release-tools@v)(\d+\.\d+\.\d+)()",
    )

    replace_pin_in_file(pin, "1.0.0", dry_run=True)

    # File must be unchanged in dry-run mode
    assert f.read_text(encoding="utf-8") == original
    out = capsys.readouterr().out
    assert "Would update" in out


def test_replace_pin_in_file_already_current_skips(
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    from repo_release_tools.config import PinTarget
    from repo_release_tools.version.targets import replace_pin_in_file

    f = tmp_path / "action.md"
    f.write_text("- uses: Anselmoo/repo-release-tools@v1.0.0\n", encoding="utf-8")
    pin = PinTarget(
        path=f,
        pattern=r"(Anselmoo/repo-release-tools@v)(\d+\.\d+\.\d+)()",
    )

    replace_pin_in_file(pin, "1.0.0", dry_run=False)

    out = capsys.readouterr().out
    assert "already" in out.lower() or "up to date" in out.lower() or "pin" in out.lower()


def test_replace_pin_in_file_no_match_warns(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    from repo_release_tools.config import PinTarget
    from repo_release_tools.version.targets import replace_pin_in_file

    f = tmp_path / "notes.md"
    f.write_text("# Just some notes\n", encoding="utf-8")
    pin = PinTarget(
        path=f,
        pattern=r"(Anselmoo/repo-release-tools@v)(\d+\.\d+\.\d+)()",
    )

    replace_pin_in_file(pin, "1.0.0", dry_run=False, pin_target_missing="warn")

    captured = capsys.readouterr()
    assert "did not match" in captured.out.lower() or "skipping" in captured.out.lower()


def test_replace_pin_in_file_replaces_all_occurrences(
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    """replace_pin_in_file updates every occurrence, not just the first."""
    from repo_release_tools.config import PinTarget
    from repo_release_tools.version.targets import replace_pin_in_file

    f = tmp_path / "action.md"
    content = (
        "- uses: Anselmoo/repo-release-tools@v0.1.7\n"
        "# also: Anselmoo/repo-release-tools@v0.1.7\n"
        "- uses: Anselmoo/repo-release-tools@v0.1.7\n"
    )
    f.write_text(content, encoding="utf-8")
    pin = PinTarget(
        path=f,
        pattern=r"(Anselmoo/repo-release-tools@v)(\d+\.\d+\.\d+)()",
    )

    replace_pin_in_file(pin, "2.0.0", dry_run=False)

    updated = f.read_text(encoding="utf-8")
    assert updated.count("v2.0.0") == 3
    assert "v0.1.7" not in updated


def test_replace_pin_in_file_matches_subpath_action_reference(
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    """The action.py pin pattern must also match monorepo-subpath action refs
    (e.g. Anselmoo/repo-release-tools/actions/publish-snapshot@vX.Y.Z), not just
    the bare owner/repo@v form. Regression test for issue #143."""
    from repo_release_tools.config import PinTarget
    from repo_release_tools.version.targets import replace_pin_in_file

    f = tmp_path / "action.py"
    content = (
        "- uses: Anselmoo/repo-release-tools@v1.12.0\n"
        "- uses: Anselmoo/repo-release-tools/actions/publish-snapshot@v1.11.1\n"
    )
    f.write_text(content, encoding="utf-8")
    pin = PinTarget(
        path=f,
        pattern=r"(Anselmoo/repo-release-tools(?:/[\w.-]+)*@v|rev: v)(\d+\.\d+\.\d+)()",
    )

    replace_pin_in_file(pin, "1.13.0", dry_run=False)

    updated = f.read_text(encoding="utf-8")
    assert "Anselmoo/repo-release-tools@v1.13.0" in updated
    assert "Anselmoo/repo-release-tools/actions/publish-snapshot@v1.13.0" in updated
    assert "v1.12.0" not in updated
    assert "v1.11.1" not in updated


def test_replace_pin_in_file_subpath_pattern_does_not_overmatch(
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    """The widened subpath pattern must not match unrelated repos that merely
    share a name prefix (e.g. a fork or an unrelated owner)."""
    from repo_release_tools.config import PinTarget
    from repo_release_tools.version.targets import replace_pin_in_file

    f = tmp_path / "notes.md"
    content = (
        "- uses: Anselmoo/repo-release-tools-fork@v1.0.0\n"
        "- uses: SomeOther/repo-release-tools@v1.0.0\n"
    )
    f.write_text(content, encoding="utf-8")
    pin = PinTarget(
        path=f,
        pattern=r"(Anselmoo/repo-release-tools(?:/[\w.-]+)*@v|rev: v)(\d+\.\d+\.\d+)()",
    )

    replace_pin_in_file(pin, "2.0.0", dry_run=False, pin_target_missing="warn")

    assert f.read_text(encoding="utf-8") == content
    captured = capsys.readouterr()
    assert "did not match" in captured.out.lower() or "skipping" in captured.out.lower()


def test_read_current_version_helpers(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[project]\nname = "x"\nversion = "1.2.3"\n', encoding="utf-8")
    target = VersionTarget(path=pyproject, kind="pep621")
    group = VersionGroup(
        name="default",
        release_branch="release/v{version}",
        changelog_file=tmp_path / "CHANGELOG.md",
        lock_command=[],
        generated_files=[],
        version_targets=[target],
    )
    cfg = RrtConfig(root=tmp_path, config_file=pyproject, version_groups=[group])

    assert str(read_current_version(cfg)) == "1.2.3"
    assert str(read_group_current_version(group)) == "1.2.3"
    assert read_group_version_strings(group) == [(target, "1.2.3")]


def test_check_autodetected_version_consistency_not_autodetected(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[project]\nname = "x"\nversion = "1.2.3"\n', encoding="utf-8")
    target = VersionTarget(path=pyproject, kind="pep621")
    group = VersionGroup(
        name="default",
        release_branch="release/v{version}",
        changelog_file=tmp_path / "CHANGELOG.md",
        lock_command=[],
        generated_files=[],
        version_targets=[target],
    )
    cfg = RrtConfig(
        root=tmp_path,
        config_file=pyproject,
        version_groups=[group],
        autodetected=False,
    )
    assert check_autodetected_version_consistency(cfg) is None


def test_read_version_string_pep621_missing_raises(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[project]\nname = "x"\n', encoding="utf-8")
    target = VersionTarget(path=pyproject, kind="pep621")
    with pytest.raises(RuntimeError, match=r"Could not find \[project\]\.version"):
        read_version_string(target)


def test_read_version_string_pattern_no_match_raises(tmp_path: Path) -> None:
    f = tmp_path / "file.txt"
    f.write_text("version: 1.0.0\n", encoding="utf-8")
    target = VersionTarget(path=f, pattern=r"^(v)(\d+\.\d+\.\d+)()$")
    with pytest.raises(RuntimeError, match="Could not match configured pattern"):
        read_version_string(target)


def test_read_version_string_kind_pattern(tmp_path: Path) -> None:
    f = tmp_path / "pyproject.toml"
    f.write_text('dependencies = [\n    "ruff==0.15.18",\n]\n', encoding="utf-8")
    target = VersionTarget(path=f, kind="pattern", pattern=r'"ruff==(\d+\.\d+\.\d+)"')
    assert read_version_string(target) == "0.15.18"


def test_read_version_string_kind_pattern_multiline_file(tmp_path: Path) -> None:
    f = tmp_path / "pyproject.toml"
    f.write_text(
        '[project]\nname = "my-pkg"\n\n[project.dependencies]\nruff = "ruff==1.2.3"\n',
        encoding="utf-8",
    )
    target = VersionTarget(path=f, kind="pattern", pattern=r"ruff==(\d+\.\d+\.\d+)")
    assert read_version_string(target) == "1.2.3"


def test_read_version_string_kind_pattern_no_match_raises(tmp_path: Path) -> None:
    f = tmp_path / "file.txt"
    f.write_text("no version here\n", encoding="utf-8")
    target = VersionTarget(path=f, kind="pattern", pattern=r'"ruff==(\d+\.\d+\.\d+)"')
    with pytest.raises(RuntimeError, match="Could not match configured pattern"):
        read_version_string(target)


def test_replace_kind_pattern_version_basic() -> None:
    text = 'dependencies = [\n    "ruff==0.15.18",\n]\n'
    result = replace_kind_pattern_version(text, r'"ruff==(\d+\.\d+\.\d+)"', "1.0.0")
    assert result == 'dependencies = [\n    "ruff==1.0.0",\n]\n'


def test_replace_kind_pattern_version_first_occurrence_only() -> None:
    text = '"ruff==1.0.0"\n"ruff==1.0.0"\n'
    result = replace_kind_pattern_version(text, r'"ruff==(\d+\.\d+\.\d+)"', "2.0.0")
    # count=1: only the first occurrence is replaced
    assert result == '"ruff==2.0.0"\n"ruff==1.0.0"\n'


def test_replace_kind_pattern_version_preserves_surrounding_text() -> None:
    text = 'name = "my-pkg"\ndeps = ["ruff==0.5.0", "black==24.0"]\n'
    result = replace_kind_pattern_version(text, r"ruff==(\d+\.\d+\.\d+)", "0.6.0")
    assert result == 'name = "my-pkg"\ndeps = ["ruff==0.6.0", "black==24.0"]\n'


def test_replace_kind_pattern_version_no_match_raises() -> None:
    with pytest.raises(RuntimeError, match="Configured pattern did not match"):
        replace_kind_pattern_version("no version here", r'"ruff==(\d+\.\d+\.\d+)"', "1.0.0")


def test_replace_version_in_file_kind_pattern(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    f = tmp_path / "pyproject.toml"
    f.write_text('dependencies = ["ruff==0.15.18"]\n', encoding="utf-8")
    target = VersionTarget(path=f, kind="pattern", pattern=r'"ruff==(\d+\.\d+\.\d+)"')
    replace_version_in_file(target, "1.0.0", dry_run=False)
    assert f.read_text(encoding="utf-8") == 'dependencies = ["ruff==1.0.0"]\n'


def test_replace_version_in_file_kind_pattern_dry_run(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    f = tmp_path / "pyproject.toml"
    original = 'dependencies = ["ruff==0.15.18"]\n'
    f.write_text(original, encoding="utf-8")
    target = VersionTarget(path=f, kind="pattern", pattern=r'"ruff==(\d+\.\d+\.\d+)"')
    event = replace_version_in_file(target, "1.0.0", dry_run=True)
    assert f.read_text(encoding="utf-8") == original  # file unchanged
    assert capsys.readouterr().out == ""
    assert event == VersionWriteEvent(path=f, new_version="1.0.0", dry_run=True)


def test_replace_all_versions_atomic_kind_pattern(tmp_path: Path) -> None:
    f = tmp_path / "pyproject.toml"
    f.write_text('dependencies = ["ruff==0.15.18"]\n', encoding="utf-8")
    target = VersionTarget(path=f, kind="pattern", pattern=r'"ruff==(\d+\.\d+\.\d+)"')
    replace_all_versions_atomic([target], "1.0.0", dry_run=False)
    assert f.read_text(encoding="utf-8") == 'dependencies = ["ruff==1.0.0"]\n'


# ---------------------------------------------------------------------------
# PEP 440 write validation (issue #229) -- applies to kind='pep621' and
# ci_format='pep440' targets, both via replace_version_in_file (ci-version
# apply) and replace_all_versions_atomic (bump).
# ---------------------------------------------------------------------------


def _pep621_target(path: Path) -> VersionTarget:
    path.write_text('[project]\nname = "x"\nversion = "1.0.0"\n', encoding="utf-8")
    return VersionTarget(path=path, kind="pep621")


def test_replace_version_in_file_pep621_accepts_plain_release(tmp_path: Path) -> None:
    target = _pep621_target(tmp_path / "pyproject.toml")
    replace_version_in_file(target, "2.0.0", dry_run=False)
    assert 'version = "2.0.0"' in target.path.read_text(encoding="utf-8")


def test_replace_version_in_file_pep621_accepts_alpha_beta_rc(tmp_path: Path) -> None:
    target = _pep621_target(tmp_path / "pyproject.toml")
    replace_version_in_file(target, "2.0.0-beta.2", dry_run=False)
    assert 'version = "2.0.0-beta.2"' in target.path.read_text(encoding="utf-8")


def test_replace_version_in_file_pep621_rejects_local_segment(tmp_path: Path) -> None:
    target = _pep621_target(tmp_path / "pyproject.toml")
    with pytest.raises(RuntimeError, match="local-version segment"):
        replace_version_in_file(target, "2.0.0+build.5", dry_run=False)
    # File must be untouched: the guard fires before any content is computed/written.
    assert 'version = "1.0.0"' in target.path.read_text(encoding="utf-8")


def test_replace_version_in_file_pep621_rejects_invalid_pep440(tmp_path: Path) -> None:
    target = _pep621_target(tmp_path / "pyproject.toml")
    with pytest.raises(RuntimeError, match="not a valid PEP 440 version identifier"):
        replace_version_in_file(target, "not-a-version", dry_run=False)


def test_replace_version_in_file_ci_format_pep440_rejects_local_segment(tmp_path: Path) -> None:
    f = tmp_path / "version.py"
    f.write_text('__version__ = "1.0.0"\n', encoding="utf-8")
    target = VersionTarget(path=f, kind="python_version", ci_format="pep440")
    with pytest.raises(RuntimeError, match="local-version segment"):
        replace_version_in_file(target, "1.0.0+build.5", dry_run=False)


def test_replace_version_in_file_non_pep440_target_ignores_local_segment(tmp_path: Path) -> None:
    """A target that isn't kind='pep621' or ci_format='pep440' is unguarded."""
    f = tmp_path / "version.py"
    f.write_text('__version__ = "1.0.0"\n', encoding="utf-8")
    target = VersionTarget(path=f, kind="python_version")
    replace_version_in_file(target, "1.0.0+build.5", dry_run=False)
    assert '__version__ = "1.0.0+build.5"' in f.read_text(encoding="utf-8")


def test_replace_all_versions_atomic_pep621_rejects_local_segment(tmp_path: Path) -> None:
    target = _pep621_target(tmp_path / "pyproject.toml")
    with pytest.raises(RuntimeError, match="local-version segment"):
        replace_all_versions_atomic([target], "1.0.0+build.5", dry_run=False)
    assert 'version = "1.0.0"' in target.path.read_text(encoding="utf-8")


def test_replace_all_versions_atomic_pep621_dry_run_rejects_local_segment(tmp_path: Path) -> None:
    """Validation fires in dry-run mode too, so a preview surfaces the same error."""
    target = _pep621_target(tmp_path / "pyproject.toml")
    with pytest.raises(RuntimeError, match="local-version segment"):
        replace_all_versions_atomic([target], "1.0.0+build.5", dry_run=True)


def test_read_toml_field_missing_section_missing_field_and_non_string(tmp_path: Path) -> None:
    f = tmp_path / "x.toml"
    f.write_text("[project]\nname='x'\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match=r"Missing section \[tool\.rrt\]"):
        read_toml_field(f, section="tool.rrt", field="version")

    f.write_text("[project]\nname='x'\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="Missing field 'version'"):
        read_toml_field(f, section="project", field="version")

    f.write_text("[project]\nversion=1\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="is not a string"):
        read_toml_field(f, section="project", field="version")


def test_read_package_json_version_error_paths(tmp_path: Path) -> None:
    f = tmp_path / "package.json"
    f.write_text("[]", encoding="utf-8")
    with pytest.raises(RuntimeError, match="top-level object"):
        read_package_json_version(f)

    f.write_text('{"name":"x"}', encoding="utf-8")
    with pytest.raises(RuntimeError, match="Could not find top-level version"):
        read_package_json_version(f)

    f.write_text('{"version":1}', encoding="utf-8")
    with pytest.raises(RuntimeError, match="is not a string"):
        read_package_json_version(f)


def test_replace_package_json_version_error_paths_and_newline_behavior() -> None:
    with pytest.raises(RuntimeError, match="top-level object"):
        replace_package_json_version("[]", "1.2.3")

    with pytest.raises(RuntimeError, match="Could not find top-level version"):
        replace_package_json_version('{"name":"x"}', "1.2.3")

    with pytest.raises(RuntimeError, match="must be a string"):
        replace_package_json_version('{"version":1}', "1.2.3")

    updated = replace_package_json_version('{"version":"1.0.0"}\n', "1.2.3")
    assert updated.endswith("\n")


def test_read_mcp_server_json_version_error_paths(tmp_path: Path) -> None:
    f = tmp_path / "server.json"
    f.write_text("[]", encoding="utf-8")
    with pytest.raises(RuntimeError, match="top-level object"):
        read_mcp_server_json_version(f)

    f.write_text('{"name":"x"}', encoding="utf-8")
    with pytest.raises(RuntimeError, match="Could not find top-level version"):
        read_mcp_server_json_version(f)

    f.write_text('{"version":1}', encoding="utf-8")
    with pytest.raises(RuntimeError, match="is not a string"):
        read_mcp_server_json_version(f)

    f.write_text('{"version":"1.0.0"}', encoding="utf-8")
    assert read_mcp_server_json_version(f) == "1.0.0"


def test_replace_mcp_server_json_version_error_paths() -> None:
    with pytest.raises(RuntimeError, match="top-level object"):
        replace_mcp_server_json_version("[]", "1.2.3")

    with pytest.raises(RuntimeError, match="Could not find top-level version"):
        replace_mcp_server_json_version('{"name":"x"}', "1.2.3")

    with pytest.raises(RuntimeError, match="must be a string"):
        replace_mcp_server_json_version('{"version":1}', "1.2.3")


def test_replace_mcp_server_json_version_updates_all_package_shapes() -> None:
    """Top-level version, pypi package version, and an oci image tag all move together."""
    text = (
        "{\n"
        '  "version": "1.0.0",\n'
        '  "packages": [\n'
        '    {"registryType": "pypi", "identifier": "acme-tool", "version": "1.0.0"},\n'
        '    {"registryType": "oci", "identifier": "ghcr.io/acme/tool:1.0.0"}\n'
        "  ]\n"
        "}\n"
    )
    updated = replace_mcp_server_json_version(text, "1.2.3")
    import json as _json

    data = _json.loads(updated)
    assert data["version"] == "1.2.3"
    assert data["packages"][0]["version"] == "1.2.3"
    assert data["packages"][0]["identifier"] == "acme-tool"
    assert "version" not in data["packages"][1]
    assert data["packages"][1]["identifier"] == "ghcr.io/acme/tool:1.2.3"
    assert updated.endswith("\n")


def test_replace_mcp_server_json_version_skips_non_object_package_entries() -> None:
    """A malformed (non-object) packages[] entry is skipped rather than crashing."""
    text = '{"version": "1.0.0", "packages": ["not-an-object", {"registryType": "pypi", "identifier": "acme-tool", "version": "1.0.0"}]}'
    updated = replace_mcp_server_json_version(text, "1.2.3")
    import json as _json

    data = _json.loads(updated)
    assert data["packages"][0] == "not-an-object"
    assert data["packages"][1]["version"] == "1.2.3"


def _server_json(
    *, version: str = "1.18.0", pypi: str = "1.18.0", identifier: object = "ghcr.io/x/y:1.18.0"
) -> str:
    """Return a server.json with one pypi, one npm and one oci package."""
    return json.dumps(
        {
            "version": version,
            "packages": [
                {"registryType": "pypi", "identifier": "y", "version": pypi},
                {"registryType": "npm", "identifier": "@x/y", "version": version},
                {"registryType": "oci", "identifier": identifier},
            ],
        }
    )


def test_replace_mcp_server_json_version_renders_each_field_in_its_format() -> None:
    """Issue #271 F25: semver for the server and npm, PEP 440 for pypi, a tag for oci."""
    data = json.loads(replace_mcp_server_json_version(_server_json(), "1.19.0-rc.1"))

    assert data["version"] == "1.19.0-rc.1"
    pypi, npm, oci = data["packages"]
    assert pypi["version"] == "1.19.0rc1"
    assert npm["version"] == "1.19.0-rc.1"
    assert oci["identifier"] == "ghcr.io/x/y:1.19.0-rc.1"


@pytest.mark.parametrize(
    ("old", "identifier", "new", "expected"),
    [
        ("1.18.0", "ghcr.io/x/y:1.18.0", "1.19.0", "ghcr.io/x/y:1.19.0"),
        ("1.18.0+b.1", "ghcr.io/x/y:1.18.0-b.1", "1.19.0+b.2", "ghcr.io/x/y:1.19.0-b.2"),
        ("1.19.0rc1", "ghcr.io/x/y:1.19.0rc1", "1.19.0", "ghcr.io/x/y:1.19.0"),
        ("1.18.0", "ghcr.io/x/y:1.19.0-rc.1", "1.19.0-rc.1", "ghcr.io/x/y:1.19.0-rc.1"),
        ("1.18.0", "ghcr.io/x/y:1.19.0rc1", "1.19.0rc1", "ghcr.io/x/y:1.19.0-rc.1"),
        ("1.18.0", "localhost:5000/y:1.18.0", "1.19.0", "localhost:5000/y:1.19.0"),
        ("2026.05.14", "ghcr.io/x/y:2026.05.14", "2026.05.15", "ghcr.io/x/y:2026.05.15"),
        ("1.18.0", "ghcr.io/x/y:v1.18.0", "1.19.0rc1", "ghcr.io/x/y:v1.19.0-rc.1"),
        ("1.18.0", "ghcr.io/x/y:v1.19.0", "1.19.0", "ghcr.io/x/y:v1.19.0"),
    ],
)
def test_replace_mcp_server_json_version_moves_the_oci_tag(
    old: str, identifier: str, new: str, expected: str
) -> None:
    """The tag may hold the old or the new version, raw or rendered."""
    text = _server_json(version=old, pypi=old, identifier=identifier)
    data = json.loads(replace_mcp_server_json_version(text, new))
    assert data["packages"][2]["identifier"] == expected


@pytest.mark.parametrize(
    ("identifier", "found"),
    [
        ("ghcr.io/x/y:latest", "tag 'latest'"),
        ("ghcr.io/x/y:1.17.0", "tag '1.17.0'"),
        ("ghcr.io/x/y:v1.17.0", "tag 'v1.17.0'"),
        ("ghcr.io/x/y", "no tag"),
        ("localhost:5000/y", "no tag"),
        ("ghcr.io/x/y@sha256:abc", "a digest"),
        ("ghcr.io/x/y:1.18.0@sha256:abc", "a digest"),
        ("", "no tag"),
        (None, "no tag"),
    ],
)
def test_replace_mcp_server_json_version_refuses_an_oci_identifier_it_cannot_move(
    identifier: object, found: str
) -> None:
    """The error names the identifier, what was found and the expected tag."""
    with pytest.raises(RuntimeError) as excinfo:
        replace_mcp_server_json_version(_server_json(identifier=identifier), "1.19.0")
    message = str(excinfo.value)
    assert repr(identifier) in message
    assert found in message
    assert "'1.18.0'" in message


def test_replace_mcp_server_json_version_normalises_a_current_file() -> None:
    """Same version in, same version out: only the wrongly spelled pypi field changes."""
    text = _server_json(
        version="1.19.0-rc.1", pypi="1.19.0-rc.1", identifier="ghcr.io/x/y:1.19.0-rc.1"
    )
    once = replace_mcp_server_json_version(text, "1.19.0-rc.1")
    assert json.loads(once)["packages"][0]["version"] == "1.19.0rc1"
    assert replace_mcp_server_json_version(once, "1.19.0-rc.1") == once


def test_atomic_write_checks_the_oci_tag_before_any_file_changes(tmp_path: Path) -> None:
    """Dry-run and live report the bad identifier, and neither touches another target."""
    py = tmp_path / "__init__.py"
    py.write_text('__version__ = "1.18.0"\n', encoding="utf-8")
    server = tmp_path / "server.json"
    server.write_text(_server_json(identifier="ghcr.io/x/y:latest"), encoding="utf-8")
    targets = [
        VersionTarget(path=py, kind="python_version"),
        VersionTarget(path=server, kind="mcp_server_json"),
    ]

    for dry_run in (True, False):
        with pytest.raises(RuntimeError, match="ghcr.io/x/y:latest"):
            replace_all_versions_atomic(targets, "1.19.0", dry_run=dry_run)
        assert py.read_text(encoding="utf-8") == '__version__ = "1.18.0"\n'


def test_render_version_updates_reads_through_the_given_reader(tmp_path: Path) -> None:
    """The pure render step can run on file contents that are not on disk."""
    target = VersionTarget(path=tmp_path / "not-there.py", kind="python_version")

    updates = render_version_updates(
        [target], "1.1.0", read_text=lambda path: f'__version__ = "1.0.0"  # {path.name}\n'
    )

    assert updates == [
        (
            target.path,
            '__version__ = "1.0.0"  # not-there.py\n',
            '__version__ = "1.1.0"  # not-there.py\n',
        )
    ]
    assert not target.path.exists()


def test_mcp_server_json_target_round_trips_through_read_and_replace_version_in_file(
    tmp_path: Path,
) -> None:
    f = tmp_path / "server.json"
    f.write_text(
        "{\n"
        '  "version": "0.1.0",\n'
        '  "packages": [\n'
        '    {"registryType": "pypi", "identifier": "acme-tool", "version": "0.1.0"},\n'
        '    {"registryType": "oci", "identifier": "ghcr.io/acme/tool:0.1.0"}\n'
        "  ]\n"
        "}\n",
        encoding="utf-8",
    )
    target = VersionTarget(path=f, kind="mcp_server_json")
    assert read_version_string(target) == "0.1.0"

    replace_version_in_file(target, "0.2.0", dry_run=False)

    import json as _json

    data = _json.loads(f.read_text(encoding="utf-8"))
    assert data["version"] == "0.2.0"
    assert data["packages"][0]["version"] == "0.2.0"
    assert data["packages"][1]["identifier"] == "ghcr.io/acme/tool:0.2.0"


def test_replace_pattern_version_no_match_raises() -> None:
    with pytest.raises(RuntimeError, match="Configured pattern did not match"):
        replace_pattern_version("x", r"^(v)(\d+\.\d+\.\d+)()$", "1.2.3")


def test_replace_pattern_target_atomic_updates_file(tmp_path: Path) -> None:
    """Atomic version replacement should handle regex-based targets too."""
    f = tmp_path / "README.md"
    f.write_text("version: v1.2.3", encoding="utf-8")
    target = VersionTarget(path=f, pattern=r"^(version: v)(\d+\.\d+\.\d+)(.*)$")

    replace_all_versions_atomic([target], "2.0.0", dry_run=False)

    assert f.read_text(encoding="utf-8") == "version: v2.0.0"


def test_detect_json_indent_tab() -> None:
    text = '{\n\t"version": "1.0.0"\n}\n'
    assert _detect_json_indent(text) == "\t"


# ---------------------------------------------------------------------------
# cargo_toml – read and replace
# ---------------------------------------------------------------------------


def test_read_cargo_toml_version(tmp_path: Path) -> None:
    f = tmp_path / "Cargo.toml"
    f.write_text('[package]\nname = "my-crate"\nversion = "1.2.3"\n', encoding="utf-8")
    target = VersionTarget(path=f, kind="cargo_toml")
    assert read_version_string(target) == "1.2.3"


def test_read_cargo_toml_version_missing_raises(tmp_path: Path) -> None:
    f = tmp_path / "Cargo.toml"
    f.write_text('[package]\nname = "my-crate"\n', encoding="utf-8")
    target = VersionTarget(path=f, kind="cargo_toml")
    with pytest.raises(RuntimeError, match="Could not find"):
        read_version_string(target)


def test_replace_cargo_toml_version(tmp_path: Path) -> None:
    f = tmp_path / "Cargo.toml"
    f.write_text('[package]\nname = "my-crate"\nversion = "1.2.3"\n', encoding="utf-8")
    target = VersionTarget(path=f, kind="cargo_toml")
    replace_version_in_file(target, "1.3.0", dry_run=False)
    assert 'version = "1.3.0"' in f.read_text()


# ---------------------------------------------------------------------------
# maven_pom – read and replace
# ---------------------------------------------------------------------------


def test_read_maven_pom_version(tmp_path: Path) -> None:
    f = tmp_path / "pom.xml"
    f.write_text(
        "<?xml version='1.0'?>\n<project>\n  <version>1.2.3</version>\n</project>\n",
        encoding="utf-8",
    )
    target = VersionTarget(path=f, kind="maven_pom")
    assert read_version_string(target) == "1.2.3"


def test_read_maven_pom_version_missing_raises(tmp_path: Path) -> None:
    f = tmp_path / "pom.xml"
    f.write_text("<?xml version='1.0'?>\n<project>\n</project>\n", encoding="utf-8")
    target = VersionTarget(path=f, kind="maven_pom")
    with pytest.raises(RuntimeError, match="Could not find"):
        read_version_string(target)


def test_replace_maven_pom_version(tmp_path: Path) -> None:
    f = tmp_path / "pom.xml"
    f.write_text(
        "<?xml version='1.0'?>\n<project>\n  <version>1.2.3</version>\n</project>\n",
        encoding="utf-8",
    )
    target = VersionTarget(path=f, kind="maven_pom")
    replace_version_in_file(target, "2.0.0", dry_run=False)
    assert "<version>2.0.0</version>" in f.read_text()


# ---------------------------------------------------------------------------
# gemspec – read and replace
# ---------------------------------------------------------------------------


def test_read_gemspec_version(tmp_path: Path) -> None:
    f = tmp_path / "mygem.gemspec"
    f.write_text(
        'Gem::Specification.new do |spec|\n  spec.version = "1.2.3"\nend\n',
        encoding="utf-8",
    )
    target = VersionTarget(path=f, kind="gemspec")
    assert read_version_string(target) == "1.2.3"


def test_read_gemspec_version_missing_raises(tmp_path: Path) -> None:
    f = tmp_path / "mygem.gemspec"
    f.write_text("Gem::Specification.new do |spec|\nend\n", encoding="utf-8")
    target = VersionTarget(path=f, kind="gemspec")
    with pytest.raises(RuntimeError, match="Could not find"):
        read_version_string(target)


def test_replace_gemspec_version(tmp_path: Path) -> None:
    f = tmp_path / "mygem.gemspec"
    f.write_text(
        'Gem::Specification.new do |spec|\n  spec.version = "1.2.3"\nend\n',
        encoding="utf-8",
    )
    target = VersionTarget(path=f, kind="gemspec")
    replace_version_in_file(target, "1.3.0", dry_run=False)
    assert 'spec.version = "1.3.0"' in f.read_text()


# ---------------------------------------------------------------------------
# csproj – read and replace
# ---------------------------------------------------------------------------


def test_read_csproj_version(tmp_path: Path) -> None:
    f = tmp_path / "MyApp.csproj"
    f.write_text(
        '<Project Sdk="Microsoft.NET.Sdk">\n  <PropertyGroup>\n    <Version>1.2.3</Version>\n  </PropertyGroup>\n</Project>\n',
        encoding="utf-8",
    )
    target = VersionTarget(path=f, kind="csproj")
    assert read_version_string(target) == "1.2.3"


def test_read_csproj_version_missing_raises(tmp_path: Path) -> None:
    f = tmp_path / "MyApp.csproj"
    f.write_text('<Project Sdk="Microsoft.NET.Sdk">\n</Project>\n', encoding="utf-8")
    target = VersionTarget(path=f, kind="csproj")
    with pytest.raises(RuntimeError, match="Could not find"):
        read_version_string(target)


def test_replace_csproj_version(tmp_path: Path) -> None:
    f = tmp_path / "MyApp.csproj"
    f.write_text(
        '<Project Sdk="Microsoft.NET.Sdk">\n  <PropertyGroup>\n    <Version>1.2.3</Version>\n  </PropertyGroup>\n</Project>\n',
        encoding="utf-8",
    )
    target = VersionTarget(path=f, kind="csproj")
    replace_version_in_file(target, "2.0.0", dry_run=False)
    assert "<Version>2.0.0</Version>" in f.read_text()


# ---------------------------------------------------------------------------
# VALID_TARGET_KINDS includes all new kinds
# ---------------------------------------------------------------------------


def test_validate_cargo_toml_kind() -> None:
    target = VersionTarget(path=Path("Cargo.toml"), kind="cargo_toml")
    target.validate()


def test_validate_maven_pom_kind() -> None:
    target = VersionTarget(path=Path("pom.xml"), kind="maven_pom")
    target.validate()


def test_validate_gemspec_kind() -> None:
    target = VersionTarget(path=Path("mygem.gemspec"), kind="gemspec")
    target.validate()


def test_validate_csproj_kind() -> None:
    target = VersionTarget(path=Path("MyApp.csproj"), kind="csproj")
    target.validate()


def test_validate_mcpb_manifest_kind() -> None:
    target = VersionTarget(path=Path("manifest.json"), kind="mcpb_manifest")
    target.validate()


def test_mcpb_manifest_target_writes_the_semver_spelling(tmp_path: Path) -> None:
    """Issue #271 F29: only the top-level version moves, in the form the manifest needs."""
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        '{\n  "manifest_version": "0.3",\n  "name": "y",\n  "version": "1.18.0",\n'
        '  "server": {"type": "uv", "version": "1.18.0"}\n}\n',
        encoding="utf-8",
    )
    target = VersionTarget(path=manifest, kind="mcpb_manifest")
    assert read_version_string(target) == "1.18.0"

    preview = replace_version_in_file(target, "1.19.0rc1", dry_run=True)
    assert preview == VersionWriteEvent(manifest, "1.19.0-rc.1", dry_run=True)
    assert read_version_string(target) == "1.18.0"

    replace_version_in_file(target, "1.19.0rc1", dry_run=False)

    data = json.loads(manifest.read_text(encoding="utf-8"))
    assert data["version"] == "1.19.0-rc.1"
    assert data["manifest_version"] == "0.3"
    assert data["server"]["version"] == "1.18.0"
    with pytest.raises(RuntimeError, match="had no effect"):
        replace_version_in_file(target, "1.19.0rc1", dry_run=False)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[]", "top-level object"),
        ('{"name": "y"}', "Could not find top-level version"),
        ('{"version": 1}', "must be a string"),
    ],
)
def test_replace_mcpb_manifest_version_error_paths(text: str, message: str) -> None:
    with pytest.raises(RuntimeError, match=message) as excinfo:
        replace_mcpb_manifest_version(text, "1.2.3")
    assert "manifest.json" in str(excinfo.value)


def test_package_lock_target_writes_both_versions_of_the_root_package(tmp_path: Path) -> None:
    """npm names the root package twice; versions of dependencies stay as they are."""
    lock = tmp_path / "package-lock.json"
    lock.write_text(
        '{\n  "name": "site",\n  "version": "1.0.0",\n  "lockfileVersion": 3,\n'
        '  "packages": {\n    "": {\n      "name": "site",\n      "version": "1.0.0"\n    },\n'
        '    "node_modules/dep": {\n      "version": "1.0.0"\n    }\n  }\n}\n',
        encoding="utf-8",
    )
    before = lock.read_text(encoding="utf-8")
    target = VersionTarget(path=lock, kind="package_lock_json")
    target.validate()
    assert read_version_string(target) == "1.0.0"

    replace_version_in_file(target, "1.1.0-rc.1", dry_run=False)

    assert lock.read_text(encoding="utf-8") == before.replace("1.0.0", "1.1.0-rc.1", 2)


@pytest.mark.parametrize(
    "packages",
    [None, [], {}, {"": 3}, {"": {"name": "site"}}],
    ids=["lockfile-v1", "list", "no-root", "root-not-an-object", "root-without-version"],
)
def test_package_lock_without_a_root_version_gets_only_the_top_level_one(packages: object) -> None:
    document = {"version": "1.0.0"} | ({} if packages is None else {"packages": packages})
    updated = json.loads(replace_package_lock_json_version(json.dumps(document), "1.1.0"))
    assert updated == document | {"version": "1.1.0"}


def test_validate_mcp_server_json_kind() -> None:
    target = VersionTarget(path=Path("server.json"), kind="mcp_server_json")
    target.validate()


def test_regex_kinds_cover_all_regex_shaped_target_kinds() -> None:
    """Guard against #210: the two match blocks silently drifting apart.

    ``_REGEX_KINDS`` is the single source of truth for every regex-shaped
    kind; it must cover exactly every valid kind except the JSON-shaped ones
    (``_JSON_KINDS``), ``citation_cff`` (version and date) and ``pattern`` (user-supplied, not in
    VALID_TARGET_KINDS).
    """
    assert _JSON_KINDS == {
        "package_json",
        "package_lock_json",
        "mcp_server_json",
        "mcpb_manifest",
        "codemeta_json",
        "zenodo_json",
    }
    assert set(_REGEX_KINDS) == VALID_TARGET_KINDS - _JSON_KINDS - {"citation_cff"}


# ---------------------------------------------------------------------------
# update_version_targets_atomic
# ---------------------------------------------------------------------------


def test_update_version_targets_atomic_dry_run(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    from repo_release_tools.version.targets import replace_all_versions_atomic

    f = tmp_path / "__init__.py"
    f.write_text('__version__ = "1.0.0"\n', encoding="utf-8")
    target = VersionTarget(path=f, kind="python_version")

    events = replace_all_versions_atomic([target], "2.0.0", dry_run=True)

    # File must NOT be written in dry-run mode
    assert f.read_text() == '__version__ = "1.0.0"\n'
    assert capsys.readouterr().out == ""
    assert events == [VersionWriteEvent(path=f, new_version="2.0.0", dry_run=True)]


def test_update_version_targets_atomic_writes_file(tmp_path: Path) -> None:
    from repo_release_tools.version.targets import replace_all_versions_atomic

    f = tmp_path / "__init__.py"
    f.write_text('__version__ = "1.0.0"\n', encoding="utf-8")
    target = VersionTarget(path=f, kind="python_version")

    replace_all_versions_atomic([target], "2.0.0", dry_run=False)

    assert "2.0.0" in f.read_text()


def test_update_version_targets_atomic_rollback_on_failure(tmp_path: Path) -> None:
    """If a write fails partway through, already-written files are restored."""
    from unittest.mock import patch

    from repo_release_tools.version.targets import replace_all_versions_atomic

    f1 = tmp_path / "a/__init__.py"
    f1.parent.mkdir()
    f1.write_text('__version__ = "1.0.0"\n', encoding="utf-8")
    f2 = tmp_path / "b/__init__.py"
    f2.parent.mkdir()
    f2.write_text('__version__ = "1.0.0"\n', encoding="utf-8")

    t1 = VersionTarget(path=f1, kind="python_version")
    t2 = VersionTarget(path=f2, kind="python_version")

    original_write = Path.write_text
    call_count = [0]

    def fail_second(self: Path, data: str, **kwargs: str) -> None:
        call_count[0] += 1
        if call_count[0] == 2:
            raise OSError("disk full")
        original_write(self, data, **kwargs)

    with patch.object(Path, "write_text", fail_second):
        with pytest.raises(OSError, match="disk full"):
            replace_all_versions_atomic([t1, t2], "2.0.0", dry_run=False)

    # f1 should be rolled back to original content
    assert "1.0.0" in f1.read_text()
    assert "1.0.0" in f2.read_text()


# ---------------------------------------------------------------------------
# replace_pin_in_file — pin_target_missing="warn"
# ---------------------------------------------------------------------------


def test_replace_pin_in_file_no_match_error(tmp_path: Path) -> None:
    from repo_release_tools.config import PinTarget
    from repo_release_tools.version.targets import replace_pin_in_file

    f = tmp_path / "README.md"
    f.write_text("no version here\n", encoding="utf-8")
    pin = PinTarget(path=f, pattern=r"(version=)(\d+\.\d+\.\d+)")

    with pytest.raises(RuntimeError, match="Pin pattern did not match"):
        replace_pin_in_file(pin, "2.0.0", dry_run=False, pin_target_missing="error")


# ---------------------------------------------------------------------------
# replace_all_versions_atomic – error paths (lines 116, 130-131)
# ---------------------------------------------------------------------------


def test_replace_all_versions_atomic_same_version_raises(tmp_path: Path) -> None:
    """RuntimeError when current version already equals the target version."""
    f = tmp_path / "__init__.py"
    f.write_text('__version__ = "1.0.0"\n', encoding="utf-8")
    target = VersionTarget(path=f, kind="python_version")
    with pytest.raises(RuntimeError):
        replace_all_versions_atomic([target], "1.0.0", dry_run=False)


def test_replace_all_versions_atomic_rollback_failure_is_surfaced(tmp_path: Path) -> None:
    """Phase-2 write failure triggers rollback; a failed restore is reported, not swallowed."""
    f1 = tmp_path / "a.py"
    f1.write_text('__version__ = "1.0.0"\n', encoding="utf-8")
    f2 = tmp_path / "b.py"
    f2.write_text('__version__ = "1.0.0"\n', encoding="utf-8")

    target1 = VersionTarget(path=f1, kind="python_version")
    target2 = VersionTarget(path=f2, kind="python_version")

    call_n = [0]
    _real_write = Path.write_text  # type: ignore[attr-defined]

    def _write(
        self: Path,
        data: str,
        encoding: str | None = None,
        errors: str | None = None,
        newline: str | None = None,
    ) -> None:
        call_n[0] += 1
        if call_n[0] == 2:
            raise PermissionError("disk full")
        if call_n[0] == 3:
            raise OSError("can't restore")
        _real_write(self, data, encoding=encoding, errors=errors, newline=newline)

    with patch.object(Path, "write_text", _write):
        with pytest.raises(RuntimeError) as exc_info:
            replace_all_versions_atomic([target1, target2], "2.0.0", dry_run=False)

    message = str(exc_info.value)
    # The original failure and the rollback failure are both surfaced, with the
    # affected path named, so an operator can find and fix the file by hand.
    assert "disk full" in message
    assert "can't restore" in message
    assert str(f1) in message
    assert exc_info.value.__cause__ is not None
    assert isinstance(exc_info.value.__cause__, PermissionError)


def test_npm_and_cargo_manifests_keep_the_semver_spelling(tmp_path: Path) -> None:
    from repo_release_tools.config import VersionTarget
    from repo_release_tools.version.targets import replace_version_in_file

    package = tmp_path / "package.json"
    package.write_text('{\n  "version": "1.0.0"\n}\n', encoding="utf-8")
    replace_version_in_file(
        VersionTarget(path=package, kind="package_json"), "1.1.0rc1", dry_run=False
    )
    assert '"1.1.0-rc.1"' in package.read_text(encoding="utf-8")
    pep440 = VersionTarget(path=package, kind="package_json", ci_format="pep440")
    replace_version_in_file(pep440, "1.1.0rc2", dry_run=False)
    assert '"1.1.0rc2"' in package.read_text(encoding="utf-8")


# -- citation files -----------------------------------------------------------

_CFF = """cff-version: 1.2.0
version: {version}
date-released: {date}
preferred-citation:
  version: 0.1.0
  date-released: 2001-01-01
"""


@pytest.fixture
def today(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr("repo_release_tools.version.targets._release_date", lambda: "2030-02-03")
    return "2030-02-03"


@pytest.mark.parametrize(
    ("before", "date", "new", "after", "new_date"),
    [
        ("1.0.0", "2020-01-01", "1.1.0", "1.1.0", "2030-02-03"),
        ('"1.0.0"  # x', "'2020-01-01'", "1.1.0", '"1.1.0"  # x', "'2030-02-03'"),
        ("1.0.0", "2020-01-01 # x", "2030.02", '"2030.02"', "2030-02-03 # x"),
    ],
)
def test_citation_cff(
    tmp_path: Path, today: str, before: str, date: str, new: str, after: str, new_date: str
) -> None:
    from repo_release_tools.config import VersionTarget
    from repo_release_tools.version.targets import read_version_string, replace_version_in_file

    path = tmp_path / "CITATION.cff"
    path.write_text(_CFF.format(version=before, date=date), encoding="utf-8")
    target = VersionTarget(path=path, kind="citation_cff")
    assert read_version_string(target) == "1.0.0"
    replace_version_in_file(target, new, dry_run=False)
    assert path.read_text(encoding="utf-8") == _CFF.format(version=after, date=new_date)
    assert read_version_string(target) == new


def test_citation_cff_without_a_version_or_date(tmp_path: Path, today: str) -> None:
    from repo_release_tools.config import VersionTarget
    from repo_release_tools.version import targets

    assert targets.replace_citation_cff_version("version: 1.0.0\n", "1.1.0") == "version: 1.1.0\n"
    path = tmp_path / "CITATION.cff"
    path.write_text("cff-version: 1.2.0\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="top-level version"):
        targets.read_version_string(VersionTarget(path=path, kind="citation_cff"))


@pytest.mark.parametrize(
    ("kind", "field"), [("codemeta_json", "dateModified"), ("zenodo_json", "publication_date")]
)
def test_citation_json(tmp_path: Path, today: str, kind: str, field: str) -> None:
    import json

    from repo_release_tools.config import VersionTarget
    from repo_release_tools.version.targets import read_version_string, replace_version_in_file

    path = tmp_path / "citation.json"
    target = VersionTarget(path=path, kind=kind)
    for dates in ({field: "2020-01-01", "datePublished": "2001-01-01"}, {}):
        path.write_text(json.dumps({"version": "1.0.0", **dates}), encoding="utf-8")
        assert read_version_string(target) == "1.0.0"
        replace_version_in_file(target, "1.1.0", dry_run=False)
        expected = {"version": "1.1.0", **dates} | ({field: today} if dates else {})
        assert json.loads(path.read_text(encoding="utf-8")) == expected


def test_release_date_is_an_iso_date() -> None:
    import datetime as dt

    from repo_release_tools.version.targets import _release_date

    assert dt.date.fromisoformat(_release_date())

"""Unit tests for content-based `rrt docs map` drift detection."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from repo_fixtures import init_git_repo
from repo_fixtures import make_repo as _make_repo

from repo_release_tools.commands import docs_map_lock
from repo_release_tools.commands.docs_map import generate
from repo_release_tools.commands.docs_map_lock import (
    DriftItem,
    compute_block_hash,
    detect_drift,
    legacy_lockfile,
)
from repo_release_tools.config import MapConfig

_START = "<!-- rrt:auto:start:rrt-docs-map -->"
_END = "<!-- rrt:auto:end:rrt-docs-map -->"


def _generated_repo(tmp_path: Path, cfg: MapConfig | None = None) -> tuple[Path, MapConfig]:
    """Return a repo with two target directories and generated READMEs."""
    repo = _make_repo(tmp_path, {"src/a/m.py": "", "src/b/m.py": ""})
    config = cfg or MapConfig(root="src")
    generate(config, repo)
    return repo, config


def _git_add(repo: Path, *paths: str) -> None:
    """Stage *paths* in the repo's index."""
    subprocess.run(["git", "add", *paths], cwd=repo, check=True, capture_output=True)


def _init_tracked(repo: Path) -> None:
    """Turn the generated repo into a git repo whose source files are tracked."""
    init_git_repo(repo)
    _git_add(repo, "src/a/m.py", "src/b/m.py")


# ---------------------------------------------------------------------------
# compute_block_hash
# ---------------------------------------------------------------------------


def test_compute_block_hash_format() -> None:
    """The hash is prefixed with sha256: and contains the hex digest."""
    h = compute_block_hash("hello\n")
    assert h.startswith("sha256:")
    assert len(h) == len("sha256:") + 64


def test_compute_block_hash_deterministic() -> None:
    """Hashing the same text twice yields the same digest."""
    assert compute_block_hash("body") == compute_block_hash("body")


def test_compute_block_hash_distinguishes_inputs() -> None:
    """Different inputs hash differently."""
    assert compute_block_hash("a") != compute_block_hash("b")


# ---------------------------------------------------------------------------
# detect_drift: round trip with generate
# ---------------------------------------------------------------------------


def test_detect_drift_clean_after_generate(tmp_path: Path) -> None:
    """A fresh generate leaves zero drift and writes no lock file."""
    repo, cfg = _generated_repo(tmp_path)
    assert detect_drift(cfg, repo) == []
    assert not (repo / ".rrt").exists()


@pytest.mark.parametrize("file_name", ["README.md", "README.mdx", "README.rst", "INDEX.txt"])
def test_detect_drift_round_trips_for_every_file_name(tmp_path: Path, file_name: str) -> None:
    """Whatever the generator writes, the checker accepts."""
    cfg = MapConfig(root="src", file_name=file_name)
    repo, _ = _generated_repo(tmp_path, cfg)
    assert detect_drift(cfg, repo) == []


def test_detect_drift_clean_after_generate_with_nested_targets(tmp_path: Path) -> None:
    """Child READMEs created in the same run are already in the parent's tree."""
    repo = _make_repo(tmp_path, {"src/a/m.py": "", "src/a/sub/m.py": "", "src/a/sub/x/m.py": ""})
    cfg = MapConfig(root="src")
    generate(cfg, repo)
    assert detect_drift(cfg, repo) == []


def test_detect_drift_clean_when_prose_surrounds_the_block(tmp_path: Path) -> None:
    """Hand-written prose outside the anchors never counts as drift."""
    repo, cfg = _generated_repo(tmp_path)
    readme = repo / "src" / "a" / "README.md"
    readme.write_text("# Title\n\nintro\n\n" + readme.read_text() + "\nfooter\n", encoding="utf-8")
    assert detect_drift(cfg, repo) == []


def test_detect_drift_accepts_crlf_files(tmp_path: Path) -> None:
    """A checkout that converted line endings to CRLF is not drift."""
    repo, cfg = _generated_repo(tmp_path)
    readme = repo / "src" / "a" / "README.md"
    readme.write_bytes(readme.read_bytes().replace(b"\n", b"\r\n"))
    assert detect_drift(cfg, repo) == []


def test_detect_drift_reports_crlf_file_with_real_edit(tmp_path: Path) -> None:
    """CRLF normalisation does not mask a genuine edit."""
    repo, cfg = _generated_repo(tmp_path)
    readme = repo / "src" / "a" / "README.md"
    edited = readme.read_text().replace("## Purpose", "## Purpose (edited)")
    readme.write_bytes(edited.replace("\n", "\r\n").encode("utf-8"))
    assert [d.kind for d in detect_drift(cfg, repo)] == ["stale"]


# ---------------------------------------------------------------------------
# detect_drift: one test per kind
# ---------------------------------------------------------------------------


def test_detect_drift_flags_hand_edited_block_as_stale(tmp_path: Path) -> None:
    """Editing text inside the generated block is reported as stale."""
    repo, cfg = _generated_repo(tmp_path)
    readme = repo / "src" / "a" / "README.md"
    readme.write_text(readme.read_text().replace("## Purpose", "## Purpose!"), encoding="utf-8")
    drift = detect_drift(cfg, repo)
    assert len(drift) == 1
    item = drift[0]
    assert (item.kind, item.directory) == ("stale", "src/a")
    assert item.expected_hash is not None and item.actual_hash is not None
    assert item.expected_hash != item.actual_hash
    assert item.actual_hash.startswith("sha256:")


def test_detect_drift_flags_new_source_layout_as_stale(tmp_path: Path) -> None:
    """A change in the directory tree makes the stored block stale."""
    repo, cfg = _generated_repo(tmp_path)
    (repo / "src" / "a" / "extra.py").write_text("", encoding="utf-8")
    assert [(d.kind, d.directory) for d in detect_drift(cfg, repo)] == [("stale", "src/a")]


def test_detect_drift_flags_trailing_blank_lines_as_stale(tmp_path: Path) -> None:
    """Extra blank lines inside the anchors are rewritten by generate, so they drift."""
    repo, cfg = _generated_repo(tmp_path)
    readme = repo / "src" / "a" / "README.md"
    readme.write_text(readme.read_text().replace(_END, "\n" + _END), encoding="utf-8")
    assert [d.kind for d in detect_drift(cfg, repo)] == ["stale"]


def test_detect_drift_flags_missing_file(tmp_path: Path) -> None:
    """A target directory without its purpose file is missing-file."""
    repo, cfg = _generated_repo(tmp_path)
    (repo / "src" / "b" / "README.md").unlink()
    drift = detect_drift(cfg, repo)
    assert [(d.kind, d.directory) for d in drift] == [("missing-file", "src/b")]
    assert drift[0].actual_hash is None
    assert drift[0].expected_hash is not None


def test_detect_drift_treats_directory_in_place_of_file_as_missing(tmp_path: Path) -> None:
    """A directory squatting on the purpose-file name is not a file."""
    repo, cfg = _generated_repo(tmp_path)
    readme = repo / "src" / "b" / "README.md"
    readme.unlink()
    readme.mkdir()
    assert [d.kind for d in detect_drift(cfg, repo)] == ["missing-file"]


def test_detect_drift_flags_missing_anchor(tmp_path: Path) -> None:
    """A file with no anchor pair is missing-anchor."""
    repo, cfg = _generated_repo(tmp_path)
    (repo / "src" / "a" / "README.md").write_text("# Hand written\n", encoding="utf-8")
    drift = detect_drift(cfg, repo)
    assert [(d.kind, d.directory) for d in drift] == [("missing-anchor", "src/a")]
    assert drift[0].actual_hash is None
    assert drift[0].expected_hash is not None


def test_detect_drift_missing_anchor_reported_for_error_mode(tmp_path: Path) -> None:
    """Only the skip mode suppresses missing-anchor."""
    cfg = MapConfig(root="src", on_conflict="error")
    repo, _ = _generated_repo(tmp_path, cfg)
    (repo / "src" / "a" / "README.md").write_text("# Hand written\n", encoding="utf-8")
    assert [d.kind for d in detect_drift(cfg, repo)] == ["missing-anchor"]


def test_detect_drift_skip_mode_suppresses_missing_anchor(tmp_path: Path) -> None:
    """With on_conflict='skip' a file without the anchor is left alone."""
    cfg = MapConfig(root="src", on_conflict="skip")
    repo, _ = _generated_repo(tmp_path, cfg)
    (repo / "src" / "a" / "README.md").write_text("# Hand written\n", encoding="utf-8")
    assert detect_drift(cfg, repo) == []


def test_detect_drift_skip_mode_reports_only_missing_file(tmp_path: Path) -> None:
    """Skip mode never rewrites existing files, so only a missing file can drift."""
    cfg = MapConfig(root="src", on_conflict="skip")
    repo, _ = _generated_repo(tmp_path, cfg)
    (repo / "src" / "b" / "README.md").unlink()
    readme = repo / "src" / "a" / "README.md"
    readme.write_text(readme.read_text().replace("## Purpose", "## Edited"), encoding="utf-8")
    assert [(d.kind, d.directory) for d in detect_drift(cfg, repo)] == [("missing-file", "src/b")]


def test_detect_drift_skip_mode_ignores_stale_block(tmp_path: Path) -> None:
    """A hand-edited block under skip is not drift, since generate cannot fix it."""
    cfg = MapConfig(root="src", on_conflict="skip")
    repo, _ = _generated_repo(tmp_path, cfg)
    readme = repo / "src" / "a" / "README.md"
    readme.write_text(readme.read_text().replace("## Purpose", "## Edited"), encoding="utf-8")
    assert detect_drift(cfg, repo) == []


def test_detect_drift_unterminated_anchor_under_skip_is_not_drift(tmp_path: Path) -> None:
    """An unterminated anchor under skip is left alone, like any existing file."""
    cfg = MapConfig(root="src", on_conflict="skip")
    repo, _ = _generated_repo(tmp_path, cfg)
    (repo / "src" / "a" / "README.md").write_text(f"{_START}\nbody\n", encoding="utf-8")
    assert detect_drift(cfg, repo) == []


def test_detect_drift_flags_unterminated_anchor_as_malformed(tmp_path: Path) -> None:
    """A start marker without its end marker is its own kind, not ordinary stale content."""
    repo, cfg = _generated_repo(tmp_path)
    (repo / "src" / "a" / "README.md").write_text(f"{_START}\nbody\n", encoding="utf-8")
    drift = detect_drift(cfg, repo)
    assert [(d.kind, d.directory) for d in drift] == [("malformed-anchor", "src/a")]
    assert drift[0].actual_hash is None


def test_detect_drift_tolerates_invalid_utf8(tmp_path: Path) -> None:
    """Undecodable bytes make the block differ instead of crashing the check."""
    repo, cfg = _generated_repo(tmp_path)
    readme = repo / "src" / "a" / "README.md"
    readme.write_bytes(readme.read_bytes().replace(b"## Purpose", b"## Purpose \xff"))
    assert [d.kind for d in detect_drift(cfg, repo)] == ["stale"]


def test_detect_drift_returns_empty_without_targets(tmp_path: Path) -> None:
    """A map root with no source directories has nothing to drift."""
    repo = _make_repo(tmp_path, {"src/notes.txt": ""})
    assert detect_drift(MapConfig(root="src"), repo) == []


def test_detect_drift_sorts_results_by_kind_then_directory(tmp_path: Path) -> None:
    """Drift items are returned in a stable order: kind then directory."""
    repo = _make_repo(tmp_path, {f"src/{n}/m.py": "" for n in "abcd"})
    cfg = MapConfig(root="src")
    generate(cfg, repo)
    (repo / "src" / "d" / "README.md").unlink()
    (repo / "src" / "c" / "README.md").unlink()
    (repo / "src" / "b" / "README.md").write_text("plain\n", encoding="utf-8")
    (repo / "src" / "a" / "README.md").write_text(f"{_START}\nx\n{_END}\n", encoding="utf-8")
    keys = [(d.kind, d.directory) for d in detect_drift(cfg, repo)]
    assert keys == [
        ("missing-anchor", "src/b"),
        ("missing-file", "src/c"),
        ("missing-file", "src/d"),
        ("stale", "src/a"),
    ]


# ---------------------------------------------------------------------------
# detect_drift: orphan blocks
# ---------------------------------------------------------------------------


def test_orphan_block_without_git_lists_every_file_under_root(tmp_path: Path) -> None:
    """Outside git, a non-target directory carrying the anchor is an orphan."""
    repo, cfg = _generated_repo(tmp_path)
    (repo / "src" / "gone").mkdir()
    (repo / "src" / "gone" / "README.md").write_text(
        f"intro\n{_START}\nold body\n{_END}\n", encoding="utf-8"
    )
    drift = detect_drift(cfg, repo)
    assert [(d.kind, d.directory) for d in drift] == [("orphan-block", "src/gone")]
    assert drift[0].expected_hash is None
    assert drift[0].actual_hash == compute_block_hash("old body\n")


def test_orphan_block_ignores_files_without_the_anchor(tmp_path: Path) -> None:
    """A plain README in a non-target directory is not an orphan block."""
    repo, cfg = _generated_repo(tmp_path)
    (repo / "src" / "docs").mkdir()
    (repo / "src" / "docs" / "README.md").write_text("# Notes\n", encoding="utf-8")
    assert detect_drift(cfg, repo) == []


def test_orphan_block_ignores_other_file_names(tmp_path: Path) -> None:
    """Only files named like the configured purpose file are inspected."""
    repo, cfg = _generated_repo(tmp_path)
    (repo / "src" / "gone").mkdir()
    (repo / "src" / "gone" / "OTHER.md").write_text(f"{_START}\nx\n{_END}\n", encoding="utf-8")
    assert detect_drift(cfg, repo) == []


def test_orphan_block_fallback_skips_ignored_and_hidden_directories(tmp_path: Path) -> None:
    """The non-git walk skips hidden and tool-owned directories."""
    repo, cfg = _generated_repo(tmp_path)
    for name in ("node_modules", ".hidden"):
        (repo / "src" / name).mkdir()
        (repo / "src" / name / "README.md").write_text(f"{_START}\nx\n{_END}\n", encoding="utf-8")
    assert detect_drift(cfg, repo) == []


def test_orphan_block_reports_unterminated_anchor_as_malformed(tmp_path: Path) -> None:
    """A dangling start marker in a non-target directory cannot be cleaned by the tool."""
    repo, cfg = _generated_repo(tmp_path)
    (repo / "src" / "gone").mkdir()
    (repo / "src" / "gone" / "README.md").write_text(f"{_START}\nold\n", encoding="utf-8")
    drift = detect_drift(cfg, repo)
    assert [(d.kind, d.directory, d.actual_hash) for d in drift] == [
        ("malformed-anchor", "src/gone", None)
    ]


def test_orphan_block_in_git_repo_uses_tracked_files_only(tmp_path: Path) -> None:
    """Tracked orphans are reported; untracked ones are left alone."""
    repo, cfg = _generated_repo(tmp_path)
    _init_tracked(repo)
    for name in ("tracked", "untracked"):
        (repo / "src" / name).mkdir()
        (repo / "src" / name / "README.md").write_text(f"{_START}\nx\n{_END}\n", encoding="utf-8")
    _git_add(repo, "src/tracked/README.md")
    drift = detect_drift(cfg, repo)
    assert [(d.kind, d.directory) for d in drift] == [("orphan-block", "src/tracked")]


def test_orphan_block_in_git_repo_skips_tracked_files_deleted_from_disk(tmp_path: Path) -> None:
    """A tracked path that no longer exists on disk cannot hold a block."""
    repo, cfg = _generated_repo(tmp_path)
    _init_tracked(repo)
    (repo / "src" / "gone").mkdir()
    gone = repo / "src" / "gone" / "README.md"
    gone.write_text(f"{_START}\nx\n{_END}\n", encoding="utf-8")
    _git_add(repo, "src/gone/README.md")
    gone.unlink()
    assert detect_drift(cfg, repo) == []


def test_orphan_block_in_git_repo_ignores_files_outside_root(tmp_path: Path) -> None:
    """Tracked files beside the map root, even with a shared prefix, are not orphans."""
    repo, cfg = _generated_repo(tmp_path)
    _init_tracked(repo)
    for rel in ("src2/x/README.md", "other/README.md"):
        target = repo / rel
        target.parent.mkdir(parents=True)
        target.write_text(f"{_START}\nx\n{_END}\n", encoding="utf-8")
        _git_add(repo, rel)
    assert detect_drift(cfg, repo) == []


def test_orphan_block_in_git_repo_ignores_target_directories(tmp_path: Path) -> None:
    """Tracked purpose files in real targets are compared, never orphaned."""
    repo, cfg = _generated_repo(tmp_path)
    _init_tracked(repo)
    _git_add(repo, "src/a/README.md", "src/b/README.md")
    assert detect_drift(cfg, repo) == []


def test_map_root_itself_is_never_a_target_so_its_block_is_an_orphan(tmp_path: Path) -> None:
    """An anchored file directly in the map root has no matching target."""
    repo, cfg = _generated_repo(tmp_path)
    (repo / "src" / "README.md").write_text(f"{_START}\nx\n{_END}\n", encoding="utf-8")
    assert [(d.kind, d.directory) for d in detect_drift(cfg, repo)] == [("orphan-block", "src")]


def test_orphan_block_with_dot_root_in_git_repo(tmp_path: Path) -> None:
    """A map root of '.' treats every tracked purpose file as in scope."""
    repo = _make_repo(tmp_path, {"pkg/m.py": ""})
    cfg = MapConfig(root=".")
    generate(cfg, repo)
    (repo / "docs").mkdir()
    (repo / "docs" / "README.md").write_text(f"{_START}\nx\n{_END}\n", encoding="utf-8")
    init_git_repo(repo)
    _git_add(repo, "pkg/m.py")
    _git_add(repo, "docs/README.md", "pkg/README.md")
    assert [(d.kind, d.directory) for d in detect_drift(cfg, repo)] == [("orphan-block", "docs")]


# ---------------------------------------------------------------------------
# legacy_lockfile
# ---------------------------------------------------------------------------


def test_legacy_lockfile_none_when_absent(tmp_path: Path) -> None:
    """No lock file on disk means nothing to warn about."""
    assert legacy_lockfile(MapConfig(root="src"), tmp_path) is None


def test_legacy_lockfile_returns_default_path_when_present(tmp_path: Path) -> None:
    """The default lock path is returned when the file exists."""
    lock = tmp_path / ".rrt" / "docs_map.lock.toml"
    lock.parent.mkdir()
    lock.write_text("", encoding="utf-8")
    assert legacy_lockfile(MapConfig(root="src"), tmp_path) == lock


def test_legacy_lockfile_honours_custom_lock_file(tmp_path: Path) -> None:
    """A configured lock_file is resolved like the state helper resolves it."""
    lock = tmp_path / ".rrt" / "custom_map.lock.toml"
    lock.parent.mkdir()
    lock.write_text("", encoding="utf-8")
    cfg = MapConfig(root="src", lock_file="custom_map.lock.toml")
    assert legacy_lockfile(cfg, tmp_path) == lock


def test_lockfile_content_never_changes_the_drift_result(tmp_path: Path) -> None:
    """A stale or garbage lock file neither creates nor hides drift."""
    repo, cfg = _generated_repo(tmp_path)
    lock = repo / ".rrt" / "docs_map.lock.toml"
    lock.parent.mkdir()
    lock.write_text("not = [valid toml", encoding="utf-8")
    assert detect_drift(cfg, repo) == []


def test_removed_lockfile_api_stays_removed() -> None:
    """The lock read/write helpers are gone from the module."""
    for name in ("read_lockfile", "write_lockfile", "refresh_lockfile", "compute_desired_hashes"):
        assert not hasattr(docs_map_lock, name)


def test_drift_item_fields_round_trip() -> None:
    """DriftItem stores all four fields and exposes them by attribute."""
    item = DriftItem(kind="stale", directory="src/a", expected_hash="x", actual_hash="y")
    assert item.kind == "stale"
    assert item.directory == "src/a"
    assert item.expected_hash == "x"
    assert item.actual_hash == "y"

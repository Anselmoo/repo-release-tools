"""Unit tests for the per-directory purpose-doc generator core."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from repo_fixtures import init_git_repo
from repo_fixtures import make_repo as _make_repo

from repo_release_tools.commands.docs_map import (
    MAP_ANCHOR_ID,
    TREE_ANCHOR_ID,
    MapResult,
    apply_to_file,
    build_full_block,
    build_prompts_section,
    build_purpose_section,
    build_tree_section,
    clean_orphan,
    generate,
    iter_target_directories,
)
from repo_release_tools.commands.docs_map_lock import detect_drift
from repo_release_tools.config import MapConfig

# ---------------------------------------------------------------------------
# iter_target_directories
# ---------------------------------------------------------------------------


def test_iter_target_directories_lists_source_bearing_dirs(tmp_path: Path) -> None:
    """Directories containing at least one source file are returned, sorted."""
    repo = _make_repo(
        tmp_path,
        {
            "src/a/mod_a.py": "x = 1\n",
            "src/b/mod_b.py": "y = 2\n",
            "src/c/notes.md": "# just markdown\n",  # no source file
        },
    )
    cfg = MapConfig(root="src")
    dirs = iter_target_directories(cfg, repo)
    rels = [d.relative_to(repo).as_posix() for d in dirs]
    assert rels == ["src/a", "src/b"]


def test_iter_target_directories_skips_ignored_names(tmp_path: Path) -> None:
    """__pycache__ and dotted directories are skipped."""
    repo = _make_repo(
        tmp_path,
        {
            "src/a/mod.py": "x = 1\n",
            "src/__pycache__/x.cpython-312.pyc": "binary",
            "src/.hidden/y.py": "z = 1\n",
        },
    )
    cfg = MapConfig(root="src")
    dirs = iter_target_directories(cfg, repo)
    rels = [d.relative_to(repo).as_posix() for d in dirs]
    assert rels == ["src/a"]


def test_iter_target_directories_respects_exclude(tmp_path: Path) -> None:
    """Directories matching exclude globs are filtered out."""
    repo = _make_repo(
        tmp_path,
        {
            "src/a/mod_a.py": "x = 1\n",
            "src/vendor/v.py": "v = 1\n",
        },
    )
    cfg = MapConfig(root="src", exclude=("src/vendor",))
    dirs = iter_target_directories(cfg, repo)
    rels = [d.relative_to(repo).as_posix() for d in dirs]
    assert rels == ["src/a"]


def test_iter_target_directories_respects_include(tmp_path: Path) -> None:
    """When include globs are set, only matching directories are returned."""
    repo = _make_repo(
        tmp_path,
        {
            "src/a/mod_a.py": "x = 1\n",
            "src/b/mod_b.py": "y = 1\n",
        },
    )
    cfg = MapConfig(root="src", include=("src/a",))
    dirs = iter_target_directories(cfg, repo)
    rels = [d.relative_to(repo).as_posix() for d in dirs]
    assert rels == ["src/a"]


def test_iter_target_directories_missing_root_returns_empty(tmp_path: Path) -> None:
    """A configured root that does not exist returns no directories."""
    cfg = MapConfig(root="does/not/exist")
    assert iter_target_directories(cfg, tmp_path) == []


# ---------------------------------------------------------------------------
# build_purpose_section
# ---------------------------------------------------------------------------


def test_build_purpose_section_uses_configured_text(tmp_path: Path) -> None:
    """The configured purpose text is rendered under the Purpose header."""
    repo = _make_repo(tmp_path, {"src/a/m.py": ""})
    cfg = MapConfig(root="src", purpose={"src/a": "Holds the A module."})
    section = build_purpose_section(repo / "src" / "a", cfg, repo)
    assert "## Purpose" in section
    assert "Holds the A module." in section


def test_build_purpose_section_falls_back_to_placeholder(tmp_path: Path) -> None:
    """When no purpose is configured, a placeholder noting the path is rendered."""
    repo = _make_repo(tmp_path, {"src/a/m.py": ""})
    cfg = MapConfig(root="src")
    section = build_purpose_section(repo / "src" / "a", cfg, repo)
    assert "No purpose configured" in section
    assert "`src/a`" in section


# ---------------------------------------------------------------------------
# build_tree_section
# ---------------------------------------------------------------------------


def test_build_tree_section_emits_anchored_block(tmp_path: Path) -> None:
    """The Tree section wraps an ASCII tree in its own inner anchor pair."""
    repo = _make_repo(tmp_path, {"src/a/m.py": "", "src/a/sub/n.py": ""})
    cfg = MapConfig(root="src", tree_max_depth=2)
    section = build_tree_section(repo / "src" / "a", cfg)
    assert f"<!-- rrt:auto:start:{TREE_ANCHOR_ID} -->" in section
    assert f"<!-- rrt:auto:end:{TREE_ANCHOR_ID} -->" in section
    assert "m.py" in section
    assert "sub/" in section


def test_build_tree_section_respects_max_depth_zero(tmp_path: Path) -> None:
    """tree_max_depth=0 emits an empty tree body (just the header)."""
    repo = _make_repo(tmp_path, {"src/a/m.py": ""})
    cfg = MapConfig(root="src", tree_max_depth=0)
    section = build_tree_section(repo / "src" / "a", cfg)
    assert "m.py" not in section
    assert "```text" in section


def test_render_directory_tree_swallows_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unreadable subdirectories should not crash the renderer."""
    repo = _make_repo(tmp_path, {"src/a/m.py": "", "src/a/sub/n.py": ""})
    original = Path.iterdir

    def _flaky(self: Path) -> object:
        if self.name == "sub":
            raise PermissionError("denied")
        return original(self)

    monkeypatch.setattr(Path, "iterdir", _flaky)
    cfg = MapConfig(root="src", tree_max_depth=3)
    section = build_tree_section(repo / "src" / "a", cfg)
    # The unreadable subdir is still listed at the parent level; its body is empty.
    assert "sub/" in section


# ---------------------------------------------------------------------------
# build_prompts_section
# ---------------------------------------------------------------------------


def test_build_prompts_section_empty_when_unconfigured() -> None:
    """No configured prompts means no prompt section at all."""
    assert build_prompts_section(MapConfig()) == ""


def test_build_prompts_section_includes_self_check() -> None:
    """self-check prompt is rendered when configured."""
    section = build_prompts_section(MapConfig(prompts=("self-check",)))
    assert "self-check" in section.lower()
    assert "auto-update" not in section.lower()


def test_build_prompts_section_includes_both() -> None:
    """Both prompts are rendered when both are configured, in order."""
    section = build_prompts_section(MapConfig(prompts=("self-check", "auto-update")))
    assert section.index("self-check") < section.index("Auto-update")


# ---------------------------------------------------------------------------
# build_full_block
# ---------------------------------------------------------------------------


def test_build_full_block_includes_all_sections(tmp_path: Path) -> None:
    """The full block contains Purpose, Tree, and Prompts when configured."""
    repo = _make_repo(tmp_path, {"src/a/m.py": ""})
    cfg = MapConfig(
        root="src",
        purpose={"src/a": "A purpose."},
        prompts=("self-check",),
    )
    block = build_full_block(repo / "src" / "a", cfg, repo)
    assert "## Purpose" in block
    assert "## Tree" in block
    assert "## LLM prompts" in block


def test_build_full_block_omits_prompts_when_not_configured(tmp_path: Path) -> None:
    """No prompts configured → no Prompts header in the block."""
    repo = _make_repo(tmp_path, {"src/a/m.py": ""})
    cfg = MapConfig(root="src")
    block = build_full_block(repo / "src" / "a", cfg, repo)
    assert "## LLM prompts" not in block


# ---------------------------------------------------------------------------
# apply_to_file
# ---------------------------------------------------------------------------


def test_apply_to_file_creates_when_missing(tmp_path: Path) -> None:
    """A missing file is created with the outer anchor pair and content."""
    target = tmp_path / "README.md"
    result = apply_to_file(target, "PURPOSE BODY\n", on_conflict="merge")
    assert result.status == "created"
    text = target.read_text(encoding="utf-8")
    assert f"<!-- rrt:auto:start:{MAP_ANCHOR_ID} -->" in text
    assert "PURPOSE BODY" in text


def test_apply_to_file_dry_run_creates_no_file(tmp_path: Path) -> None:
    """dry_run=True returns a 'created' result but never writes."""
    target = tmp_path / "README.md"
    result = apply_to_file(target, "X\n", on_conflict="merge", dry_run=True)
    assert result.status == "created"
    assert not target.exists()


def test_apply_to_file_updates_existing_anchor(tmp_path: Path) -> None:
    """Existing files with our anchor have their body replaced."""
    target = tmp_path / "README.md"
    target.write_text(
        "# Top prose\n"
        f"<!-- rrt:auto:start:{MAP_ANCHOR_ID} -->\nOLD\n<!-- rrt:auto:end:{MAP_ANCHOR_ID} -->\n"
        "# Bottom prose\n",
        encoding="utf-8",
    )
    result = apply_to_file(target, "NEW BODY\n", on_conflict="merge")
    assert result.status == "updated"
    text = target.read_text(encoding="utf-8")
    assert "NEW BODY" in text
    assert "# Top prose" in text
    assert "# Bottom prose" in text
    assert "OLD" not in text


def test_apply_to_file_inserts_anchor_into_existing_file(tmp_path: Path) -> None:
    """In merge mode, a file without our anchor gets the anchor appended."""
    target = tmp_path / "README.md"
    target.write_text("# Hand-curated\n", encoding="utf-8")
    result = apply_to_file(target, "PURPOSE\n", on_conflict="merge")
    assert result.status == "updated"
    text = target.read_text(encoding="utf-8")
    assert "# Hand-curated" in text
    assert "PURPOSE" in text


def test_apply_to_file_uptodate_when_block_unchanged(tmp_path: Path) -> None:
    """No-op when the desired content already matches what is on disk."""
    target = tmp_path / "README.md"
    apply_to_file(target, "BODY\n", on_conflict="merge")
    result = apply_to_file(target, "BODY\n", on_conflict="merge")
    assert result.status == "uptodate"


def test_apply_to_file_skip_does_not_touch_existing(tmp_path: Path) -> None:
    """skip mode leaves an existing file alone."""
    target = tmp_path / "README.md"
    original = "# Curated\n"
    target.write_text(original, encoding="utf-8")
    result = apply_to_file(target, "GENERATED\n", on_conflict="skip")
    assert result.status == "skipped"
    assert target.read_text(encoding="utf-8") == original


def test_apply_to_file_skip_creates_when_missing(tmp_path: Path) -> None:
    """skip mode still creates the file when it does not exist."""
    target = tmp_path / "README.md"
    result = apply_to_file(target, "BODY\n", on_conflict="skip")
    assert result.status == "created"
    assert target.exists()


def test_apply_to_file_error_raises_without_anchor(tmp_path: Path) -> None:
    """error mode refuses to touch a file that lacks the outer anchor."""
    target = tmp_path / "README.md"
    target.write_text("# Curated\n", encoding="utf-8")
    with pytest.raises(ValueError, match="exists without the"):
        apply_to_file(target, "X\n", on_conflict="error")


def test_apply_to_file_error_updates_when_anchor_present(tmp_path: Path) -> None:
    """error mode allows updates when the anchor is already in place."""
    target = tmp_path / "README.md"
    target.write_text(
        f"<!-- rrt:auto:start:{MAP_ANCHOR_ID} -->\nOLD\n<!-- rrt:auto:end:{MAP_ANCHOR_ID} -->\n",
        encoding="utf-8",
    )
    result = apply_to_file(target, "NEW\n", on_conflict="error")
    assert result.status == "updated"


# ---------------------------------------------------------------------------
# generate (end-to-end orchestrator)
# ---------------------------------------------------------------------------


def test_generate_returns_one_result_per_target_directory(tmp_path: Path) -> None:
    """One MapResult per discovered directory is returned."""
    repo = _make_repo(tmp_path, {"src/a/m.py": "", "src/b/m.py": ""})
    cfg = MapConfig(root="src")
    results = generate(cfg, repo)
    assert len(results) == 2
    assert all(isinstance(r, MapResult) for r in results)
    assert {r.directory.name for r in results} == {"a", "b"}


def test_generate_dry_run_writes_nothing(tmp_path: Path) -> None:
    """dry_run=True returns results without creating any files."""
    repo = _make_repo(tmp_path, {"src/a/m.py": ""})
    cfg = MapConfig(root="src")
    results = generate(cfg, repo, dry_run=True)
    assert results[0].status == "created"
    assert not (repo / "src" / "a" / "README.md").exists()


def test_generate_uses_configured_file_name(tmp_path: Path) -> None:
    """generate honors MapConfig.file_name when materializing the doc."""
    repo = _make_repo(tmp_path, {"src/a/m.py": ""})
    cfg = MapConfig(root="src", file_name="PURPOSE.md")
    results = generate(cfg, repo)
    assert results[0].file_path.name == "PURPOSE.md"
    assert (repo / "src" / "a" / "PURPOSE.md").exists()


def test_generate_is_idempotent_after_creating_files(tmp_path: Path) -> None:
    """A second run finds every file up to date, with the new file in its own tree."""
    repo = _make_repo(tmp_path, {"src/a/m.py": ""})
    cfg = MapConfig(root="src")
    first = generate(cfg, repo)
    assert [r.status for r in first] == ["created"]
    assert "README.md" in (repo / "src" / "a" / "README.md").read_text(encoding="utf-8")
    assert first[0].desired_block == build_full_block(first[0].directory, cfg, repo)
    assert [r.status for r in generate(cfg, repo)] == ["uptodate"]


def test_generate_is_idempotent_for_nested_targets(tmp_path: Path) -> None:
    """A README created in a child directory also appears in the parent's tree."""
    repo = _make_repo(tmp_path, {"src/a/m.py": "", "src/a/sub/m.py": ""})
    cfg = MapConfig(root="src")
    first = generate(cfg, repo)
    assert [r.status for r in first] == ["created", "created"]
    assert [r.status for r in generate(cfg, repo)] == ["uptodate", "uptodate"]


def test_generate_is_idempotent_when_only_the_child_is_new(tmp_path: Path) -> None:
    """A parent file that is already settled is refreshed when a child file appears."""
    repo = _make_repo(tmp_path, {"src/a/m.py": ""})
    cfg = MapConfig(root="src")
    generate(cfg, repo)
    (repo / "src" / "a" / "sub").mkdir()
    (repo / "src" / "a" / "sub" / "m.py").write_text("", encoding="utf-8")
    first = {r.directory.name: r.status for r in generate(cfg, repo)}
    assert first == {"a": "updated", "sub": "created"}
    assert {r.status for r in generate(cfg, repo)} == {"uptodate"}


def test_generate_second_pass_keeps_skip_mode_for_existing_files(tmp_path: Path) -> None:
    """Under skip, existing files are never rewritten, even by the settling pass."""
    repo = _make_repo(tmp_path, {"src/a/m.py": "", "src/b/m.py": ""})
    (repo / "src" / "a" / "README.md").write_text("hand written\n", encoding="utf-8")
    cfg = MapConfig(root="src", on_conflict="skip")
    statuses = {r.directory.name: r.status for r in generate(cfg, repo)}
    assert statuses == {"a": "skipped", "b": "created"}
    assert (repo / "src" / "a" / "README.md").read_text(encoding="utf-8") == "hand written\n"
    assert {r.status for r in generate(cfg, repo)} == {"skipped"}


def test_generate_dry_run_reports_first_pass_statuses_only(tmp_path: Path) -> None:
    """A dry run cannot settle, so a parent reads uptodate while a real run rewrites it."""
    repo = _make_repo(tmp_path, {"src/a/m.py": "", "src/a/sub/m.py": ""})
    generate(MapConfig(root="src", include=("src/a",)), repo)
    cfg = MapConfig(root="src")
    dry = {r.directory.name: r.status for r in generate(cfg, repo, dry_run=True)}
    assert dry == {"a": "uptodate", "sub": "created"}
    real = {r.directory.name: r.status for r in generate(cfg, repo)}
    assert real == {"a": "updated", "sub": "created"}


# ---------------------------------------------------------------------------
# trees list git-tracked paths
# ---------------------------------------------------------------------------

_START = f"<!-- rrt:auto:start:{MAP_ANCHOR_ID} -->"
_END = f"<!-- rrt:auto:end:{MAP_ANCHOR_ID} -->"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _git_repo(tmp_path: Path, layout: dict[str, str], *, track: tuple[str, ...]) -> Path:
    """Build a git repo from *layout* and stage only the *track* paths."""
    repo = _make_repo(tmp_path, layout)
    init_git_repo(repo)
    _git(repo, "add", *track)
    return repo


def _tree_body(readme: Path) -> str:
    text = readme.read_text(encoding="utf-8")
    return text.split(f"<!-- rrt:auto:start:{TREE_ANCHOR_ID} -->")[1].split(
        f"<!-- rrt:auto:end:{TREE_ANCHOR_ID} -->"
    )[0]


def test_tree_omits_untracked_and_ignored_files_in_a_git_repo(tmp_path: Path) -> None:
    repo = _git_repo(
        tmp_path,
        {
            "src/a/m.py": "",
            "src/a/notes.md": "",
            "src/a/local.py": "",
            "src/a/scratch/tmp.py": "",
            ".gitignore": "ignored.py\n",
            "src/a/ignored.py": "",
        },
        track=("src/a/m.py", "src/a/notes.md", ".gitignore"),
    )

    generate(MapConfig(root="src"), repo)

    body = _tree_body(repo / "src" / "a" / "README.md")
    assert "m.py" in body
    assert "notes.md" in body
    assert "local.py" not in body
    assert "scratch" not in body
    assert "ignored.py" not in body


def test_tree_lists_directories_first_then_alphabetically(tmp_path: Path) -> None:
    repo = _git_repo(
        tmp_path,
        {"src/a/zeta.py": "", "src/a/alpha.py": "", "src/a/pkg/x.py": "", "src/a/Beta/y.py": ""},
        track=("src/a",),
    )

    generate(MapConfig(root="src"), repo)

    lines = _tree_body(repo / "src" / "a" / "README.md").splitlines()
    names = [line.split("── ", 1)[1] for line in lines if "── " in line and "│" not in line[:1]]
    assert names[:2] == ["Beta/", "pkg/"]
    assert names[2:] == ["README.md", "alpha.py", "zeta.py"]


def test_tree_skips_hidden_and_tool_directories_and_honours_depth(tmp_path: Path) -> None:
    repo = _git_repo(
        tmp_path,
        {
            "src/a/m.py": "",
            "src/a/.hidden/h.py": "",
            "src/a/__pycache__/c.py": "",
            "src/a/deep/er/x.py": "",
        },
        track=("src/a",),
    )

    generate(MapConfig(root="src", tree_max_depth=2), repo)

    body = _tree_body(repo / "src" / "a" / "README.md")
    assert ".hidden" not in body
    assert "__pycache__" not in body
    assert "er/" in body
    assert "x.py" not in body


def test_tree_leaves_out_a_tracked_file_deleted_from_disk(tmp_path: Path) -> None:
    repo = _git_repo(
        tmp_path, {"src/a/m.py": "", "src/a/gone.py": ""}, track=("src/a/m.py", "src/a/gone.py")
    )
    (repo / "src" / "a" / "gone.py").unlink()

    generate(MapConfig(root="src"), repo)

    body = _tree_body(repo / "src" / "a" / "README.md")
    assert "gone.py" not in body
    assert "m.py" in body


def test_tree_shows_a_submodule_checkout_as_one_directory(tmp_path: Path) -> None:
    repo = _git_repo(
        tmp_path, {"src/a/m.py": "", "src/a/vendor/inner.py": ""}, track=("src/a/m.py",)
    )
    _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{'a' * 40},src/a/vendor")

    generate(MapConfig(root="src"), repo)

    body = _tree_body(repo / "src" / "a" / "README.md")
    assert "vendor/" in body
    assert "inner.py" not in body


def test_generating_then_staging_leaves_no_drift(tmp_path: Path) -> None:
    """A new README counts as present before it is staged, so staging does not stale it."""
    repo = _git_repo(
        tmp_path, {"src/a/m.py": "", "src/a/sub/m.py": ""}, track=("src/a/m.py", "src/a/sub/m.py")
    )
    cfg = MapConfig(root="src")

    generate(cfg, repo)
    assert detect_drift(cfg, repo) == []
    _git(repo, "add", "-A")

    assert detect_drift(cfg, repo) == []
    assert {r.status for r in generate(cfg, repo)} == {"uptodate"}
    assert "README.md" in _tree_body(repo / "src" / "a" / "README.md")


def test_untracked_file_does_not_make_a_committed_readme_stale(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path, {"src/a/m.py": ""}, track=("src/a/m.py",))
    cfg = MapConfig(root="src")
    generate(cfg, repo)
    _git(repo, "add", "-A")

    (repo / "src" / "a" / "local.py").write_text("x = 1\n", encoding="utf-8")

    assert detect_drift(cfg, repo) == []
    assert {r.status for r in generate(cfg, repo)} == {"uptodate"}


# ---------------------------------------------------------------------------
# orphan purpose files
# ---------------------------------------------------------------------------


def _orphan_repo(tmp_path: Path, orphan_text: str) -> tuple[Path, MapConfig, Path]:
    repo = _make_repo(tmp_path, {"src/a/m.py": ""})
    orphan = repo / "src" / "gone" / "README.md"
    orphan.parent.mkdir()
    orphan.write_text(orphan_text, encoding="utf-8")
    return repo, MapConfig(root="src"), orphan


def test_generate_strips_an_orphan_block_and_keeps_the_prose(tmp_path: Path) -> None:
    repo, cfg, orphan = _orphan_repo(tmp_path, f"# Notes\n\n{_START}\nold\n{_END}\n\nafter\n")

    results = generate(cfg, repo)

    assert [(r.status, r.file_path) for r in results] == [
        ("created", repo / "src" / "a" / "README.md"),
        ("cleaned", orphan),
    ]
    assert orphan.read_text(encoding="utf-8") == "# Notes\n\n\nafter\n"
    assert detect_drift(cfg, repo) == []


def test_generate_empties_an_orphan_that_held_only_the_block(tmp_path: Path) -> None:
    """The file stays, so the trees that list it do not change underneath a settled run."""
    repo, cfg, orphan = _orphan_repo(tmp_path, f"{_START}\nold\n{_END}\n")

    results = generate(cfg, repo)

    assert results[-1].status == "cleaned"
    assert orphan.read_text(encoding="utf-8").strip() == ""
    assert detect_drift(cfg, repo) == []


def test_cleaning_an_orphan_under_a_live_target_settles_in_one_run(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, {"src/a/m.py": ""})
    orphan = repo / "src" / "a" / "old" / "README.md"
    orphan.parent.mkdir()
    orphan.write_text(f"{_START}\nold\n{_END}\n", encoding="utf-8")
    cfg = MapConfig(root="src")

    generate(cfg, repo)

    assert detect_drift(cfg, repo) == []
    assert {r.status for r in generate(cfg, repo)} == {"uptodate"}


def test_cleaning_an_orphan_under_a_live_target_stays_settled_after_staging(
    tmp_path: Path,
) -> None:
    repo = _git_repo(tmp_path, {"src/a/m.py": ""}, track=("src/a/m.py",))
    orphan = repo / "src" / "a" / "old" / "README.md"
    orphan.parent.mkdir()
    orphan.write_text(f"{_START}\nold\n{_END}\n", encoding="utf-8")
    _git(repo, "add", "src/a/old/README.md")
    cfg = MapConfig(root="src")

    generate(cfg, repo)
    assert detect_drift(cfg, repo) == []
    _git(repo, "add", "-A")

    assert detect_drift(cfg, repo) == []
    assert {r.status for r in generate(cfg, repo)} == {"uptodate"}


def test_generate_dry_run_reports_orphans_without_touching_them(tmp_path: Path) -> None:
    text = f"# Notes\n{_START}\nold\n{_END}\n"
    repo, cfg, orphan = _orphan_repo(tmp_path, text)

    results = generate(cfg, repo, dry_run=True)

    assert results[-1].status == "cleaned"
    assert orphan.read_text(encoding="utf-8") == text


def test_generate_leaves_orphans_alone_under_skip(tmp_path: Path) -> None:
    text = f"{_START}\nold\n{_END}\n"
    repo, _, orphan = _orphan_repo(tmp_path, text)
    cfg = MapConfig(root="src", on_conflict="skip")

    results = generate(cfg, repo)

    assert [r.status for r in results] == ["created"]
    assert orphan.read_text(encoding="utf-8") == text
    assert detect_drift(cfg, repo) == []


def test_generate_cleans_an_orphan_with_crlf_line_endings(tmp_path: Path) -> None:
    repo, cfg, orphan = _orphan_repo(tmp_path, "")
    orphan.write_bytes(f"keep\r\n{_START}\r\nold\r\n{_END}\r\n".encode())

    results = generate(cfg, repo)

    assert results[-1].status == "cleaned"
    assert orphan.read_text(encoding="utf-8") == "keep\n"


def test_clean_orphan_skips_a_block_without_an_end_marker(tmp_path: Path) -> None:
    orphan = tmp_path / "README.md"
    orphan.write_text(f"keep\n{_START}\nold\n", encoding="utf-8")

    result = clean_orphan(orphan)

    assert result.status == "skipped"
    assert orphan.read_text(encoding="utf-8") == f"keep\n{_START}\nold\n"


def test_clean_orphan_skips_a_file_that_is_not_utf8(tmp_path: Path) -> None:
    orphan = tmp_path / "README.md"
    data = f"keep \xff\n{_START}\nold\n{_END}\n".encode("latin-1")
    orphan.write_bytes(data)

    result = clean_orphan(orphan)

    assert result.status == "skipped"
    assert orphan.read_bytes() == data


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
@pytest.mark.parametrize("target_at_generate", [True, False])
def test_tracked_symlink_is_a_leaf_whatever_its_target_does(
    tmp_path: Path, target_at_generate: bool
) -> None:
    repo = _git_repo(
        tmp_path, {"src/a/m.py": "", "src/a/pkg/x.py": "", "src/a/zz.py": ""}, track=("src/a",)
    )
    os.symlink("elsewhere", repo / "src" / "a" / "link")
    _git(repo, "add", "src/a/link")
    if target_at_generate:
        (repo / "src" / "a" / "elsewhere").mkdir()
    cfg = MapConfig(root="src")

    generate(cfg, repo)
    lines = _tree_body(repo / "src" / "a" / "README.md").splitlines()
    names = [line.split("── ", 1)[1] for line in lines if "── " in line]
    assert names == ["pkg/", "README.md", "x.py", "README.md", "link", "m.py", "zz.py"]

    target = repo / "src" / "a" / "elsewhere"
    if target_at_generate:
        target.rmdir()
    else:
        target.mkdir()
    assert detect_drift(cfg, repo) == []


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_filesystem_fallback_shows_a_symlink_to_a_directory_as_a_file(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, {"src/a/m.py": "", "src/a/real/x.py": ""})
    os.symlink("real", repo / "src" / "a" / "link")

    generate(MapConfig(root="src"), repo)

    lines = _tree_body(repo / "src" / "a" / "README.md").splitlines()
    names = [line.split("── ", 1)[1] for line in lines if "── " in line]
    assert "link" in names
    assert "link/" not in names
    assert names.count("x.py") == 1


def test_generate_skips_a_file_whose_end_marker_is_missing_and_finishes_the_rest(
    tmp_path: Path,
) -> None:
    repo = _make_repo(tmp_path, {"src/a/m.py": "", "src/b/m.py": ""})
    broken = repo / "src" / "a" / "README.md"
    broken.write_text(f"intro\n{_START}\nhand written\n", encoding="utf-8")
    cfg = MapConfig(root="src")

    results = generate(cfg, repo)

    assert [(r.directory.name, r.status) for r in results] == [("a", "malformed"), ("b", "created")]
    assert broken.read_text(encoding="utf-8") == f"intro\n{_START}\nhand written\n"
    assert [(d.kind, d.directory) for d in detect_drift(cfg, repo)] == [
        ("malformed-anchor", "src/a")
    ]

"""Tests for gate classification behind `rrt tree board`."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from repo_fixtures import init_git_repo

from repo_release_tools.architecture.core import (
    classify_arch_entry,
    collect_findings,
    declared_entry_names,
    unit_is_placed,
)
from repo_release_tools.commands import _tree_board as tb
from repo_release_tools.commands._tree_board import (
    FORBIDDEN_REASONS,
    UNDECLARED_REASONS,
    GatePolicy,
    classify_path,
    load_gate_policy,
    purpose_for,
)
from repo_release_tools.config import ArchitectureConfig, MapConfig
from repo_release_tools.config.arch_config import _load_architecture_config


def make_arch(
    *units: str,
    layers: list[str] | None = None,
    top_level_files: list[str] | None = None,
    root: str = "src/acme",
) -> ArchitectureConfig:
    raw: dict[str, Any] = {
        "root": root,
        "top_level_files": ["__init__.py"] if top_level_files is None else top_level_files,
        "layers": layers or [],
        "units": [{"name": name} for name in units],
    }
    config = _load_architecture_config(raw)
    assert config is not None
    return config


def make_policy(**overrides: Any) -> GatePolicy:
    values: dict[str, Any] = {
        "arch": None,
        "arch_baseline": frozenset(),
        "gate_globs": (),
        "generated": frozenset(),
        "generated_patterns": (),
        "exceptions": {},
        "map_config": None,
        "board_strict": False,
    }
    values.update(overrides)
    return GatePolicy(**values)


def test_reason_vocabulary() -> None:
    assert FORBIDDEN_REASONS == {"arch-undeclared", "arch-unplaced"}
    assert UNDECLARED_REASONS == {"undeclared-root-file", "outside-gates", "purpose-missing"}


# ---------------------------------------------------------------------------
# Root files
# ---------------------------------------------------------------------------


def test_root_file_needs_declaration() -> None:
    policy = make_policy(exceptions={"NOTES.md": "Working notes."})
    declared = classify_path("NOTES.md", policy)
    assert (declared.allowed, declared.reason, declared.purpose) == (
        True,
        "declared",
        "Working notes.",
    )
    stray = classify_path("TODO.md", policy)
    assert (stray.allowed, stray.reason, stray.hint) == (False, "undeclared-root-file", None)
    assert stray.reason in UNDECLARED_REASONS


def test_root_file_ignores_gate_globs() -> None:
    policy = make_policy(gate_globs=("*", "docs/**"))
    verdict = classify_path("TODO.md", policy)
    assert (verdict.allowed, verdict.reason) == (False, "undeclared-root-file")
    assert classify_path("docs/a.md", policy).reason == "gate-glob"


def test_folder_declaration_does_not_cover_a_root_file() -> None:
    policy = make_policy(exceptions={"scripts/": "Helper scripts."})
    assert classify_path("scripts", policy).reason == "undeclared-root-file"


# ---------------------------------------------------------------------------
# Architecture root
# ---------------------------------------------------------------------------


def test_arch_unit_file_allowed() -> None:
    policy = make_policy(arch=make_arch("core"))
    verdict = classify_path("src/acme/core/deep/x.py", policy)
    assert (verdict.gate, verdict.allowed, verdict.reason) == ("arch src/acme", True, "arch-unit")


def test_arch_top_level_file_allowed() -> None:
    policy = make_policy(arch=make_arch("core"))
    verdict = classify_path("src/acme/__init__.py", policy)
    assert (verdict.allowed, verdict.reason) == (True, "arch-top-level-file")


def test_arch_ignored_entries_allowed() -> None:
    policy = make_policy(arch=make_arch("core"))
    for path in ("src/acme/__pycache__/x.pyc", "src/acme/.hidden/x", "src/acme/build/x.py"):
        verdict = classify_path(path, policy)
        assert (verdict.allowed, verdict.reason) == (True, "arch-ignored"), path


def test_module_outside_declared_units_is_forbidden() -> None:
    policy = make_policy(arch=make_arch("core"))
    verdict = classify_path("src/acme/stray.py", policy)
    assert verdict.gate == "arch src/acme"
    assert (verdict.allowed, verdict.reason) == (False, "arch-undeclared")
    assert verdict.reason in FORBIDDEN_REASONS
    assert verdict.hint == "declare it as a unit in [tool.rrt.architecture]"


def test_unplaced_unit_is_forbidden() -> None:
    policy = make_policy(arch=make_arch("core", "util", layers=["core"]))
    verdict = classify_path("src/acme/util/x.py", policy)
    assert (verdict.allowed, verdict.reason) == (False, "arch-unplaced")
    assert verdict.hint == "place unit 'util' in [tool.rrt.architecture].layers"
    assert classify_path("src/acme/core/x.py", policy).reason == "arch-unit"


def test_baselined_entry_is_allowed() -> None:
    policy = make_policy(
        arch=make_arch("core", "util", layers=["core"]),
        arch_baseline=frozenset({"undeclared:src/acme/stray.py", "unplaced:src/acme/util"}),
    )
    stray = classify_path("src/acme/stray.py", policy)
    util = classify_path("src/acme/util/x.py", policy)
    assert [(v.allowed, v.reason, v.gate) for v in (stray, util)] == [
        (True, "arch-baselined", "arch src/acme")
    ] * 2
    assert classify_path("src/acme/other.py", policy).reason == "arch-undeclared"


def test_arch_root_is_normalised_and_matched_by_directory() -> None:
    policy = make_policy(arch=make_arch("core", root="./src/acme/"), gate_globs=("src/**",))
    assert classify_path("src/acme/stray.py", policy).gate == "arch src/acme"
    assert classify_path("src/acme2/x.py", policy).reason == "gate-glob"
    assert classify_path("src/acme", policy).reason == "gate-glob"


def test_repo_root_as_arch_root_classifies_the_first_segment() -> None:
    policy = make_policy(arch=make_arch("core", root="."))
    assert classify_path("core/x.py", policy).reason == "arch-unit"
    verdict = classify_path("stray/x.py", policy)
    assert (verdict.gate, verdict.reason) == ("arch .", "arch-undeclared")


def test_exception_never_overrides_arch_root() -> None:
    policy = make_policy(
        arch=make_arch("core"),
        exceptions={"src/acme/stray.py": "Nope.", "src/acme/": "Whole root."},
        gate_globs=("src/**",),
    )
    verdict = classify_path("src/acme/stray.py", policy)
    assert (verdict.allowed, verdict.reason) == (False, "arch-undeclared")


# ---------------------------------------------------------------------------
# Declarations, gate globs, generated paths
# ---------------------------------------------------------------------------


def test_gate_glob_allows_tests_and_fixtures() -> None:
    policy = make_policy(gate_globs=("docs/**", "tests/**"))
    verdict = classify_path("tests/fixtures/data/x.json", policy)
    assert (verdict.gate, verdict.allowed, verdict.reason) == ("tests/**", True, "gate-glob")
    assert classify_path("docs/guide.md", policy).gate == "docs/**"


def test_outside_gates_is_undeclared() -> None:
    policy = make_policy(gate_globs=("tests/**",))
    verdict = classify_path("tools/run.py", policy)
    assert (verdict.gate, verdict.allowed, verdict.reason) == ("(no gate)", False, "outside-gates")
    assert verdict.reason in UNDECLARED_REASONS


def test_declared_file_and_folder_exceptions() -> None:
    policy = make_policy(exceptions={"tools/run.py": "Runner.", "scripts/": "Helper scripts."})
    file_verdict = classify_path("tools/run.py", policy)
    folder_verdict = classify_path("scripts/x.sh", policy)
    nested = classify_path("scripts/deep/y.sh", policy)
    assert [(v.gate, v.allowed, v.reason) for v in (file_verdict, folder_verdict, nested)] == [
        ("(declared)", True, "declared")
    ] * 3
    assert (file_verdict.purpose, folder_verdict.purpose) == ("Runner.", "Helper scripts.")
    assert classify_path("tools/other.py", policy).reason == "outside-gates"
    assert classify_path("scripts2/x.sh", policy).reason == "outside-gates"


def test_declaration_wins_over_gate_glob_and_longest_folder_wins() -> None:
    policy = make_policy(
        exceptions={"docs/": "All docs.", "docs/api/": "API docs."},
        gate_globs=("docs/**",),
    )
    verdict = classify_path("docs/api/x.md", policy)
    assert (verdict.reason, verdict.purpose) == ("declared", "API docs.")


def test_generated_paths_exempt() -> None:
    policy = make_policy(
        generated=frozenset({"HANDOFF.md"}),
        generated_patterns=("docs/**/gen-*.md",),
    )
    for path in ("HANDOFF.md", ".rrt/x.toml", "docs/a/gen-1.md", ".rrt/deep/y.json"):
        verdict = classify_path(path, policy)
        assert (verdict.gate, verdict.allowed, verdict.reason, verdict.purpose) == (
            "(generated)",
            True,
            "generated",
            None,
        ), path
    assert classify_path("docs/a/hand.md", policy).reason == "outside-gates"


def test_policy_without_architecture_config() -> None:
    bare = make_policy()
    assert classify_path("src/acme/x.py", bare).reason == "outside-gates"
    with_src = make_policy(gate_globs=("src/**",))
    verdict = classify_path("src/acme/x.py", with_src)
    assert (verdict.gate, verdict.reason) == ("src/**", "gate-glob")


# ---------------------------------------------------------------------------
# Purposes
# ---------------------------------------------------------------------------


def test_purpose_from_nearest_docs_map_dir() -> None:
    map_config = MapConfig(
        purpose={"src/acme": "The package.", "src/acme/core": "Core logic.", "docs": "Docs."}
    )
    policy = make_policy(map_config=map_config, exceptions={"src/acme/core/x.py": "Special."})
    assert purpose_for("src/acme/core/deep/y.py", policy) == "Core logic."
    assert purpose_for("src/acme/other/y.py", policy) == "The package."
    assert purpose_for("src/acme/core", policy) == "Core logic."
    assert purpose_for("src/acme/core/x.py", policy) == "Special."
    assert purpose_for("tools/y.py", policy) is None
    assert purpose_for("README.md", policy) is None
    assert purpose_for("README.md", make_policy()) is None
    verdict = classify_path(
        "docs/a.md", make_policy(map_config=map_config, gate_globs=("docs/**",))
    )
    assert verdict.purpose == "Docs."


# ---------------------------------------------------------------------------
# Arch predicates
# ---------------------------------------------------------------------------


def test_arch_predicates() -> None:
    arch = make_arch("core", "util", layers=["core"], top_level_files=["__init__.py", "sub/x.py"])
    assert declared_entry_names(arch) == ("core", "util", "__init__.py", "sub/x.py")
    core, util = arch.units
    assert unit_is_placed(arch, core) and not unit_is_placed(arch, util)
    assert unit_is_placed(make_arch("core"), core)
    assert classify_arch_entry(arch, "core") == ("unit", core)
    assert classify_arch_entry(arch, "util") == ("unplaced", util)
    assert classify_arch_entry(arch, "__init__.py") == ("top-level-file", None)
    assert classify_arch_entry(arch, "sub") == ("top-level-file", None)
    assert classify_arch_entry(arch, ".hidden") == ("ignored", None)
    assert classify_arch_entry(arch, "stray.py") == ("undeclared", None)


def test_declared_name_beats_the_hidden_name_filter() -> None:
    arch = make_arch("build", top_level_files=[".keep"])
    assert classify_arch_entry(arch, "build")[0] == "unit"
    assert classify_arch_entry(arch, ".keep") == ("top-level-file", None)


def test_arch_predicates_parity_with_collect_findings(tmp_path: Path) -> None:
    arch = make_arch(
        "core",
        "util",
        "gone",
        layers=["core"],
        top_level_files=["__init__.py"],
    )
    files = [
        "src/acme/__init__.py",
        "src/acme/core/__init__.py",
        "src/acme/util/__init__.py",
        "src/acme/stray.py",
        "src/acme/other/__init__.py",
        "src/acme/.cache/x",
        "src/acme/__pycache__/x.pyc",
        "src/acme/build/x.py",
    ]
    for rel in files:
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("", encoding="utf-8")
    findings = collect_findings(arch, tmp_path, is_ignored=None)
    first_level = {path.name for path in (tmp_path / "src/acme").iterdir()}
    flagged = {
        f"{placement}:src/acme/{name}"
        for name in first_level
        if (placement := classify_arch_entry(arch, name)[0]) in ("undeclared", "unplaced")
    }
    expected = {f.id for f in findings if f.kind in ("undeclared", "unplaced")}
    assert (
        flagged
        == expected
        == {
            "undeclared:src/acme/stray.py",
            "undeclared:src/acme/other",
            "unplaced:src/acme/util",
        }
    )


# ---------------------------------------------------------------------------
# Policy loading
# ---------------------------------------------------------------------------

_BASE = """\
[project]
name = "example"
version = "0.1.0"

[tool.rrt]

[[tool.rrt.version_targets]]
path = "pyproject.toml"
kind = "pep621"
"""

_FULL = (
    _BASE
    + """
[tool.rrt.git]
generated = ["HANDOFF.md"]

[tool.rrt.tree]
gates = ["tests/**", "docs/**"]
board_strict = true

[tool.rrt.docs.map]
root = "src"
purpose = { "src/acme" = "The package." }

[tool.rrt.architecture]
root = "src/acme"
top_level_files = ["__init__.py"]
layers = ["core"]

[[tool.rrt.architecture.units]]
name = "core"
"""
)


def test_policy_without_any_rrt_config_is_empty(tmp_path: Path) -> None:
    policy = load_gate_policy(tmp_path)
    assert policy == make_policy()


def test_policy_without_tool_rrt_section_is_empty(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\n', encoding="utf-8")
    assert load_gate_policy(tmp_path) == make_policy()


def test_policy_from_config_without_architecture(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(_BASE, encoding="utf-8")
    policy = load_gate_policy(tmp_path)
    assert policy.arch is None
    assert policy.arch_baseline == frozenset()
    assert policy.gate_globs == ()
    assert policy.exceptions == {}
    assert classify_path("src/acme/x.py", policy).reason == "outside-gates"


def test_policy_loads_every_source(tmp_path: Path) -> None:
    init_git_repo(tmp_path)
    (tmp_path / "pyproject.toml").write_text(_FULL, encoding="utf-8")
    (tmp_path / "HANDOFF.md").write_text("x", encoding="utf-8")
    (tmp_path / ".rrt").mkdir()
    (tmp_path / ".rrt" / "architecture.baseline.toml").write_text(
        '[baseline]\nfindings = ["undeclared:src/acme/stray.py"]\n', encoding="utf-8"
    )
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True, capture_output=True)
    policy = load_gate_policy(tmp_path)
    assert policy.arch is not None and policy.arch.root == "src/acme"
    assert policy.arch_baseline == {"undeclared:src/acme/stray.py"}
    assert policy.gate_globs == ("tests/**", "docs/**")
    assert policy.board_strict is True
    assert policy.generated_patterns == ("HANDOFF.md",)
    assert "HANDOFF.md" in policy.generated
    assert ".rrt/architecture.baseline.toml" in policy.generated
    assert policy.exceptions == {}
    assert policy.map_config is not None
    assert purpose_for("src/acme/core/x.py", policy) == "The package."
    assert classify_path("src/acme/stray.py", policy).reason == "arch-baselined"


def test_policy_without_baseline_file_has_empty_baseline(tmp_path: Path) -> None:
    init_git_repo(tmp_path)
    (tmp_path / "pyproject.toml").write_text(_FULL, encoding="utf-8")
    assert load_gate_policy(tmp_path).arch_baseline == frozenset()


def test_invalid_config_raises_value_error(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        _BASE + "\n[tool.rrt.tree]\nboard_strict = 3\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="Failed to load rrt configuration"):
        load_gate_policy(tmp_path)


def test_unreadable_baseline_raises_value_error(tmp_path: Path) -> None:
    init_git_repo(tmp_path)
    (tmp_path / "pyproject.toml").write_text(_FULL, encoding="utf-8")
    (tmp_path / ".rrt").mkdir()
    (tmp_path / ".rrt" / "architecture.baseline.toml").write_text("not = [toml", encoding="utf-8")
    with pytest.raises(ValueError, match="architecture baseline"):
        load_gate_policy(tmp_path)


def test_git_failure_while_listing_generated_paths_raises_value_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "pyproject.toml").write_text(_BASE, encoding="utf-8")

    def boom(root: Path) -> object:
        raise RuntimeError("git ls-files failed: not a repository")

    monkeypatch.setattr(tb, "collect_generated_paths", boom)
    with pytest.raises(ValueError, match="generated paths.*not a repository"):
        load_gate_policy(tmp_path)

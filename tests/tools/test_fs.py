"""Tests for the shared filesystem classification helpers."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from repo_release_tools.tools.fs import is_real_dir


def test_is_real_dir_true_only_for_a_directory_itself(tmp_path: Path) -> None:
    (tmp_path / "d").mkdir()
    (tmp_path / "f").write_text("x", encoding="utf-8")

    assert is_real_dir(tmp_path / "d")
    assert not is_real_dir(tmp_path / "f")
    assert not is_real_dir(tmp_path / "missing")


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
@pytest.mark.parametrize("target_exists", [True, False])
def test_is_real_dir_false_for_a_symlink_whatever_its_target(
    tmp_path: Path, target_exists: bool
) -> None:
    if target_exists:
        (tmp_path / "t").mkdir()
    os.symlink("t", tmp_path / "link")

    assert not is_real_dir(tmp_path / "link")

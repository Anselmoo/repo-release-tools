"""The ``mcp-server`` preset of ``rrt init``."""

from __future__ import annotations

import json
from pathlib import Path
from typing import get_args

import pytest

from repo_release_tools import cli
from repo_release_tools.config import load_config_from_path, recommend_init_config_for_mcp_server
from repo_release_tools.mcp.apps import INIT_TARGETS, RrtInitForm

LABEL = "LABEL io.modelcontextprotocol.server.name="


def run(argv: list[str]) -> int:
    """Parse *argv* as the CLI does and run its handler."""
    args = cli.build_parser().parse_args(argv)
    return args.handler(args)


def _targets(root: Path) -> list[tuple[str, str | None]]:
    """Load the written .rrt.toml and return its version targets."""
    group = load_config_from_path(root, root / ".rrt.toml").resolve_group()
    assert group.primary_target() is group.version_targets[0]
    return [(target.path.name, target.kind) for target in group.version_targets]


@pytest.fixture(autouse=True)
def _in_tmp_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)


def test_empty_repository_gets_the_starter(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The preset names pyproject.toml and server.json, and writes one file."""
    assert run(["init", "--target", "mcp-server"]) == 0
    assert _targets(tmp_path) == [("pyproject.toml", "pep621"), ("server.json", "mcp_server_json")]
    assert [path.name for path in tmp_path.iterdir()] == [".rrt.toml"]
    text = (tmp_path / ".rrt.toml").read_text(encoding="utf-8")
    assert '# kind = "mcpb_manifest"' in text
    assert f'{LABEL}"io.github.<owner>/<server>"' in capsys.readouterr().out


@pytest.mark.parametrize("version", ["1.2.0", "0.9.0"])
def test_detected_manifests_are_kept(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], version: str
) -> None:
    """A server.json that autodetection leaves out is part of the preset all the same."""
    (tmp_path / "package.json").write_text('{"version": "1.2.0"}', encoding="utf-8")
    (tmp_path / "server.json").write_text(
        json.dumps(
            {
                "$schema": "https://static.modelcontextprotocol.io/schemas/x/server.schema.json",
                "name": "io.github.acme/demo",
                "version": version,
            }
        ),
        encoding="utf-8",
    )
    assert run(["init", "--target", "mcp-server"]) == 0
    assert _targets(tmp_path) == [
        ("package.json", "package_json"),
        ("server.json", "mcp_server_json"),
    ]
    assert f'{LABEL}"io.github.acme/demo"' in capsys.readouterr().out


def test_dry_run_writes_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(["init", "--target", "mcp-server", "--dry-run"]) == 0
    assert list(tmp_path.iterdir()) == []
    out = capsys.readouterr().out
    assert "mcp_server_json" in out
    assert LABEL in out


def test_uncommented_bundle_target_loads(tmp_path: Path) -> None:
    """The commented block is valid configuration as it stands."""
    text = recommend_init_config_for_mcp_server(tmp_path)
    head, _, block = text.partition("# [[tool.rrt.version_targets]]")
    lines = ["[[tool.rrt.version_targets]]", *(line.lstrip("# ") for line in block.splitlines())]
    (tmp_path / ".rrt.toml").write_text(head + "\n".join(lines) + "\n", encoding="utf-8")
    assert _targets(tmp_path)[-1] == ("manifest.json", "mcpb_manifest")


def test_mcp_form_offers_the_preset() -> None:
    """The MCP form accepts what the CLI accepts."""
    assert "mcp-server" in INIT_TARGETS
    assert get_args(RrtInitForm.model_fields["target"].annotation) == INIT_TARGETS

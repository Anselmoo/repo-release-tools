"""Tests for the approval settings of ``[tool.rrt.publish_targets.<name>]``."""

from __future__ import annotations

import json
import tomllib
from fnmatch import fnmatch
from pathlib import Path

import pytest

from repo_release_tools.config import (
    ContentException,
    ContentRule,
    PublishTarget,
    load_publish_rules,
    load_publish_targets,
)
from repo_release_tools.config.core import _load_publish_targets
from repo_release_tools.config.reference import render_reference_toml

_SCHEMA_PATH = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "repo_release_tools"
    / "_data"
    / "rrt-config.schema.json"
)

_FINGERPRINT = "0123456789abcdef"
_RULE = {"name": "host", "pattern": r"internal\.example\.com"}
_EXCEPTION = {
    "rule": "host",
    "path": "docs/example.md",
    "finding": _FINGERPRINT,
    "reason": "Placeholder",
}


def _load(**entry: object) -> PublishTarget:
    return _load_publish_targets({"demo": {"remote": "public", **entry}})["demo"]


def test_defaults_leave_the_gate_off() -> None:
    target = _load()
    assert target.require_approval is False
    assert target.approval_sources == ("note",)
    assert target.approval_environment == "publish"
    assert target.review_template is None
    assert target.content_rules == ()
    assert target.exceptions == ()


def test_all_keys_are_read() -> None:
    target = _load(
        require_approval=True,
        approval_sources=["note", "github", "gitlab"],
        approval_environment="mirror",
        review_template="ci/review.html",
        content_rules=[_RULE],
        exceptions=[_EXCEPTION],
    )
    assert target == PublishTarget(
        remote="public",
        require_approval=True,
        approval_sources=("note", "github", "gitlab"),
        approval_environment="mirror",
        review_template="ci/review.html",
        content_rules=(ContentRule("host", r"internal\.example\.com"),),
        exceptions=(ContentException("host", "docs/example.md", _FINGERPRINT, "Placeholder"),),
    )


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ({"require_approval": "true"}, "require_approval must be true or false"),
        ({"require_approval": 1}, "require_approval must be true or false"),
        ({"approval_sources": "note"}, "approval_sources must be a list"),
        ({"approval_sources": []}, "approval_sources must name at least one"),
        ({"approval_sources": ["email"]}, "unknown approval source 'email'"),
        ({"approval_sources": ["note", "note"]}, "approval_sources has duplicates"),
        ({"approval_environment": ""}, "approval_environment must be a non-empty string"),
        ({"review_template": 1}, "review_template must be a non-empty string"),
        ({"review_template": ""}, "review_template must be a non-empty string"),
        ({"review_template": "/etc/x.html"}, "review_template must be a path inside"),
        ({"review_template": "../x.html"}, "review_template must be a path inside"),
        ({"content_rules": {"name": "x"}}, "content_rules must be an array of tables"),
        ({"content_rules": ["x"]}, "content_rules must be an array of tables"),
        ({"content_rules": [{"name": "x"}]}, "content_rules.*non-empty 'pattern'"),
        ({"content_rules": [{"name": "", "pattern": "x"}]}, "content_rules.*non-empty 'name'"),
        ({"content_rules": [{**_RULE, "flags": "i"}]}, "content_rules.*unknown key.*flags"),
        ({"content_rules": [{"name": "x", "pattern": "("}]}, "rule 'x'.*invalid pattern"),
        (
            {"content_rules": [{"name": "x", "pattern": "a{99999999999999999999}"}]},
            "rule 'x'.*invalid pattern",
        ),
        ({"content_rules": [_RULE, _RULE]}, "content_rules.*name 'host' is used twice"),
        ({"exceptions": "x"}, "exceptions must be an array of tables"),
        ({"exceptions": [_EXCEPTION]}, "exception for unknown rule 'host'"),
        (
            {"content_rules": [_RULE], "exceptions": [{**_EXCEPTION, "reason": ""}]},
            "exceptions.*non-empty 'reason'",
        ),
        (
            {"content_rules": [_RULE], "exceptions": [{**_EXCEPTION, "finding": "abc"}]},
            "'finding'.*16 hex digits",
        ),
        (
            {"content_rules": [_RULE], "exceptions": [{**_EXCEPTION, "expires": "x"}]},
            "exceptions.*unknown key.*expires",
        ),
    ],
)
def test_malformed_settings_are_refused(entry: dict[str, object], message: str) -> None:
    """A gate that is misconfigured must stop, also while it is switched off."""
    with pytest.raises(ValueError, match=message) as error:
        _load(**entry)
    assert "publish_targets.demo" in str(error.value)


def test_unknown_key_is_refused_only_when_approval_is_required() -> None:
    assert _load(excludes=["internal/*"]).exclude == ()
    assert _load(require_approval=False, excludes=["internal/*"]).exclude == ()
    with pytest.raises(ValueError, match="publish_targets.demo has unknown key.*excludes"):
        _load(require_approval=True, excludes=["internal/*"])


@pytest.mark.parametrize(
    "key",
    [
        "requires_approval",
        "require-approval",
        "Require_Approval",
        "require_aproval",
        "approval",
        "needs_approved",
    ],
)
def test_a_misspelled_gate_does_not_switch_the_gate_off(key: str) -> None:
    with pytest.raises(ValueError, match=f"publish_targets.demo has unknown key.*{key}"):
        _load(**{key: True})


def test_a_gate_setting_makes_unknown_keys_an_error() -> None:
    """Rules without the switch show that somebody wants the gate."""
    assert _load(content_rules=[_RULE]).require_approval is False
    with pytest.raises(ValueError, match="unknown key.*excludes"):
        _load(content_rules=[_RULE], excludes=["internal/*"])


def test_publish_targets_load_without_version_targets(tmp_path: Path) -> None:
    """A gate must be seen even when the rest of the config is incomplete."""
    assert load_publish_targets(tmp_path) == {}
    config = tmp_path / "pyproject.toml"
    config.write_text('[project]\nname = "demo"\n', encoding="utf-8")
    assert load_publish_targets(tmp_path) == {}
    config.write_text(
        '[tool.rrt.publish_targets.demo]\nremote = "public"\nrequire_approval = true\n',
        encoding="utf-8",
    )
    assert load_publish_targets(tmp_path)["demo"].require_approval is True


@pytest.mark.parametrize("text", ["[tool.rrt\n", "[tool.rrt]\npublish_targets = 1\n"])
def test_publish_targets_that_cannot_be_read_are_an_error(tmp_path: Path, text: str) -> None:
    (tmp_path / "pyproject.toml").write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="Failed to load the publish targets"):
        load_publish_targets(tmp_path)


def test_github_targets_need_their_own_environment() -> None:
    """GitHub compares environment names without case, so rrt has to as well."""
    raw: dict[str, dict[str, object]] = {
        "one": {"remote": "a", "approval_sources": ["github"]},
        "two": {
            "remote": "b",
            "approval_sources": ["note", "github"],
            "approval_environment": "Publish",
        },
    }
    with pytest.raises(ValueError, match="'one' and 'two'.*approval_environment"):
        _load_publish_targets(raw)
    raw["two"]["approval_environment"] = "publish-two"
    assert set(_load_publish_targets(raw)) == {"one", "two"}


def test_targets_without_github_may_share_the_environment() -> None:
    raw = {
        "one": {"remote": "a", "approval_sources": ["github"]},
        "two": {"remote": "b", "approval_sources": ["gitlab"]},
    }
    assert set(_load_publish_targets(raw)) == {"one", "two"}


def test_schema_describes_every_key_the_loader_reads() -> None:
    schema = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
    entry = schema["properties"]["publish_targets"]["additionalProperties"]
    assert set(entry["properties"]) == set(PublishTarget.__dataclass_fields__)
    assert entry["additionalProperties"] is False
    assert entry["required"] == ["remote"]
    for key, model in (("content_rules", ContentRule), ("exceptions", ContentException)):
        item = entry["properties"][key]["items"]
        assert set(item["properties"]) == set(model.__dataclass_fields__)
        assert set(item["required"]) == set(model.__dataclass_fields__)


def test_reference_shows_a_named_target() -> None:
    schema = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
    parsed = tomllib.loads(render_reference_toml(schema))["tool"]["rrt"]
    target = parsed["publish_targets"]["example"]
    assert set(target) == set(PublishTarget.__dataclass_fields__)


def test_include_and_history_are_read() -> None:
    target = _load()
    assert (target.include, target.history, target.message) == (None, "replace", "Initial commit")
    target = _load(include=["src/", "*.md"], history="keep")
    assert target.include == ("src/", "*.md")
    assert (target.history, target.message) == ("keep", "Update snapshot")
    assert _load(history="keep", message="Sync").message == "Sync"


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ({"include": []}, "include must name at least one pattern"),
        ({"include": "src/"}, "include must be a list"),
        ({"include": [""]}, "include must be a list"),
        ({"include": ["/src/"]}, "must be relative"),
        ({"include": ["src/../docs/"]}, "must be relative"),
        ({"include": ["[z-a]"]}, "invalid path pattern"),
        ({"history": "append"}, "unknown history 'append'"),
        # A misspelled include would publish everything.
        ({"includes": ["src/"]}, "unknown key.*includes"),
        ({"include_only": ["src/"]}, "unknown key.*include_only"),
        ({"histroy": "keep"}, "unknown key.*histroy"),
    ],
)
def test_a_wrong_include_or_history_is_refused(entry: dict[str, object], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _load(**entry)


def test_approval_for_changes_is_read_and_needs_the_gate() -> None:
    assert _load(require_approval=True).require_approval_for_changes is False
    target = _load(require_approval=True, require_approval_for_changes=True)
    assert target.require_approval_for_changes is True
    with pytest.raises(ValueError, match="demo.*needs require_approval = true"):
        _load(require_approval_for_changes=True)
    with pytest.raises(ValueError, match="require_approval_for_changes must be true or false"):
        _load(require_approval=True, require_approval_for_changes="yes")


_GATED = {"require_approval": True, "rules_file": "private/rules.toml"}


def test_a_rules_file_is_only_a_path_until_it_is_needed() -> None:
    """A public clone holds the setting without the file, and other commands work there."""
    target = _load(**_GATED)
    assert target.rules_file == "private/rules.toml"
    assert (target.exclude, target.include, target.content_rules) == ((), None, ())
    assert _load().rules_file is None


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ({"rules_file": "r.toml"}, "rules_file needs require_approval"),
        ({**_GATED, "rules_file": ""}, "rules_file must be a non-empty string"),
        ({**_GATED, "rules_file": "/r.toml"}, "rules_file must be a path inside"),
        ({**_GATED, "rules_file": "../r.toml"}, "rules_file must be a path inside"),
        ({**_GATED, "rules_file": "."}, "rules_file must be a path inside"),
        ({**_GATED, "exclude": []}, "exclude belongs in the rules_file"),
        ({**_GATED, "include": ["a"]}, "include belongs in the rules_file"),
        ({**_GATED, "content_rules": [_RULE]}, "content_rules belongs in the rules_file"),
        ({"rule_file": "r.toml"}, "unknown key"),
    ],
)
def test_a_wrong_rules_file_setting_is_refused(entry: dict[str, object], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _load(**entry)


def _with_rules(tmp_path: Path, text: str) -> PublishTarget:
    (tmp_path / "private").mkdir()
    (tmp_path / "private" / "rules.toml").write_text(text, encoding="utf-8")
    return load_publish_rules(tmp_path, "demo", _load(**_GATED))


def test_the_rules_file_fills_the_target_and_stays_private_itself(tmp_path: Path) -> None:
    text = f"""
include = ["docs/", "private/"]
exclude = ["docs/internal/*"]

[[content_rules]]
name = "host"
pattern = 'internal\\.example\\.com'

[[exceptions]]
rule = "host"
path = "docs/example.md"
finding = "{_FINGERPRINT}"
reason = "Placeholder"
"""
    target = _with_rules(tmp_path, text)
    assert target.include == ("docs/", "private/")
    assert target.exclude == ("docs/internal/*", "private/rules.toml")
    assert target.content_rules == (ContentRule("host", r"internal\.example\.com"),)
    assert target.exceptions[0].reason == "Placeholder"


def test_a_rules_file_name_with_glob_characters_is_excluded_literally(tmp_path: Path) -> None:
    (tmp_path / "r[1].toml").write_text('exclude = ["a"]\n', encoding="utf-8")
    loaded = load_publish_rules(
        tmp_path, "demo", _load(require_approval=True, rules_file="r[1].toml")
    )
    assert fnmatch("r[1].toml", loaded.exclude[-1])


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "holds none of"),
        ('excludes = ["a"]\n', "unknown key"),
        ('exclude = ["a"]\nrequire_approval = false\n', "unknown key"),
        ("exclude = [\n", "private/rules.toml"),
        ('exclude = "a"\n', "exclude must be a list"),
        ("include = []\n", "include must name"),
        ('[[exceptions]]\nrule = "x"\npath = "a"\nfinding = "0"\nreason = "r"\n', "unknown rule"),
    ],
)
def test_a_wrong_rules_file_is_refused(tmp_path: Path, text: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _with_rules(tmp_path, text)


def test_a_missing_rules_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r"private/rules\.toml cannot be read"):
        load_publish_rules(tmp_path, "demo", _load(**_GATED))


def test_a_target_without_a_rules_file_is_left_alone(tmp_path: Path) -> None:
    target = _load(exclude=["a"])
    assert load_publish_rules(tmp_path, "demo", target) is target

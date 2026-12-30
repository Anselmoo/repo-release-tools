"""Tests for the small reader of workflow YAML. Expected values follow YAML 1.2."""

from __future__ import annotations

import doctest

import pytest

from repo_release_tools.tools import workflow_yaml
from repo_release_tools.tools.workflow_yaml import (
    Node,
    WorkflowSyntaxError,
    is_mapping,
    is_null,
    is_sequence,
    read_document,
    read_mapping,
    read_scalar,
    read_strings,
)


def _key(text: str, key: str = "k") -> Node:
    return read_document(text)[key]


def test_doctests() -> None:
    assert doctest.testmod(workflow_yaml).failed == 0


@pytest.mark.parametrize(
    ("text", "keys"),
    [
        ("a: 1\nb: 2\n", ["a", "b"]),
        ("a: 1\r\nb: 2\r\n", ["a", "b"]),
        ("a: 1\rb: 2", ["a", "b"]),
        ("\ufeffa: 1", ["a"]),
        ("# c\n\n--- # start\na: 1", ["a"]),
        ("  a: 1\n  b: 2", ["a", "b"]),
        ("'on': x\n\"jobs\": y\nx y.z/w-1 : z", ["on", "jobs", "x y.z/w-1"]),
        ("a:\n  b: 1\n# note\n   \n  c: 2\nd: 3", ["a", "d"]),
        ("a:\n- x\n-\n- y\nd: 3", ["a", "d"]),
        ("a: [\n  x\n]\nb: {\n  y: 1\n}\nd: 3", ["a", "b", "d"]),
        ("a: |\n  # text\n  on: push\n\n  \tx\nd: 3", ["a", "d"]),
    ],
)
def test_document_keys(text: str, keys: list[str]) -> None:
    assert list(read_document(text)) == keys


@pytest.mark.parametrize(
    "text",
    [
        "",
        "# only a comment\n",
        "just text",
        "- a\n- b",
        "{on: push, jobs: {}}",
        "a: 1\na: 2",
        "a: 1\n---\nb: 2",
        "  a: 1\nb: 2",
        "a: 1\n- x",
        "a: 1\n]",
        "<<: *base",
        "&x a: 1",
        "? a\n: 1",
        '"\\x6fn": push',
        "\ta: 1",
        "a: 1\n...",
        "%YAML 1.2\n---\na: 1",
    ],
)
def test_unreadable_documents(text: str) -> None:
    with pytest.raises(WorkflowSyntaxError):
        read_document(text)


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("k: v", "v"),
        ("k: v # c", "v"),
        ("k: v#c", "v#c"),
        ("k: v\n  # c\n", "v"),
        ("k: a\n  b\n\n  c # d", "a b c"),
        ("k: # c\n  a", "a"),
        ("k: 'it''s # x' # c", "it's # x"),
        ('k: "a\\"b\\u0041\\/" ', 'a"bA/'),
        ('k: "a\n  b"', "a b"),
        ("k: >-\n  a &&\n  # b\n\n  c\n", "a && # b c"),
        ("k: |2- # c\n   a", "a"),
        ("k: |-2\n   a", "a"),
        ("k: -x", "-x"),
        ("k: a:b", "a:b"),
        ("k: ${{ x }}", "${{ x }}"),
        ("k: v[0-9]+", "v[0-9]+"),
        ("k: contains(x, 'a') || !y", "contains(x, 'a') || !y"),
    ],
)
def test_scalars(text: str, value: str) -> None:
    assert read_scalar(_key(text)) == value


@pytest.mark.parametrize(
    "value",
    [
        "",
        "&a x",
        "*a",
        "!x",
        "%x",
        "@x",
        "`x`",
        "[a]",
        "{a: b}",
        "a: b",
        "a:",
        "a\n  b: c",
        "- a",
        "-",
        "? a",
        "a # c\n  b",
        "a\n  # c\n  b",
        "'a",
        "'a' b",
        '"\\x41"',
        '"\\q"',
        ">x\n  a",
    ],
)
def test_unreadable_scalars(value: str) -> None:
    with pytest.raises(WorkflowSyntaxError):
        read_scalar(_key(f"k: {value}"))


@pytest.mark.parametrize(
    ("value", "strings"),
    [
        ("v*", ["v*"]),
        ("[]", []),
        ("[a]", ["a"]),
        ("[a, 'b, c', \"d]\", ] # x", ["a", "b, c", "d]"]),
        ("[don't, it's]", ["don't", "it's"]),
        ("['v[0-9]+', '!x']", ["v[0-9]+", "!x"]),
        ("[a\\b]", ["a\\b"]),
        ("[a#b]\n  # c", ["a#b"]),
        ("\n  - a # c\n\n  # c\n  - 'b'\n", ["a", "b"]),
        ("# c\n- a\n- v[12].*", ["a", "v[12].*"]),
        ("\n  -\n    a\n  -   b", ["a", "b"]),
    ],
)
def test_strings(value: str, strings: list[str]) -> None:
    assert read_strings(_key(f"k: {value}")) == strings


@pytest.mark.parametrize(
    "value",
    [
        "",
        "null",
        "{a: b}",
        "[a, , b]",
        "[,]",
        "[a",
        "[a] b",
        "[a # c]",
        "['a]",
        "[*a]",
        "[!a]",
        "[v[0-9]]",
        "[a}]",
        "[${{ x }}]",
        "[[a]]",
        "[a,\n  b]",
        "[\n  a\n]",
        "\n  - [a]",
        "\n  - a: b",
        "\n  - - a",
        "\n  - *a",
        "\n  - |\n    a",
        "\n  - a\n  b",
        "\n    - a\n  - b",
        "\n  -",
        "\n  - a\n\t- b",
    ],
)
def test_unreadable_strings(value: str) -> None:
    with pytest.raises(WorkflowSyntaxError):
        read_strings(_key(f"k: {value}"))


@pytest.mark.parametrize(
    ("value", "keys"),
    [
        ("", []),
        ("~ # c", []),
        ("{}", []),
        ("{a, b: 1, 'c': [x, y], d: {e: f}}", ["a", "b", "c", "d"]),
        ('{a: "x, y", b: }', ["a", "b"]),
        ("# c\n  a:\n  b: 1", ["a", "b"]),
    ],
)
def test_mappings(value: str, keys: list[str]) -> None:
    assert list(read_mapping(_key(f"k: {value}"))) == keys


def test_nested_flow_values_can_be_read() -> None:
    push = read_mapping(_key("k: {push: {tags: [v*, 'x'], branches: main}}"))["push"]
    filters = read_mapping(push)
    assert read_strings(filters["tags"]) == ["v*", "x"]
    assert read_strings(filters["branches"]) == ["main"]


@pytest.mark.parametrize(
    "value",
    [
        "x",
        "[a]",
        "*a",
        "&a\n  b: 1",
        "\n  - a",
        "{a: 1, a: 2}",
        "{*a : 1}",
        '{"a":1}',
        "{\n  a: 1\n}",
    ],
)
def test_unreadable_mappings(value: str) -> None:
    with pytest.raises(WorkflowSyntaxError):
        read_mapping(_key(f"k: {value}"))


@pytest.mark.parametrize(
    ("value", "kind"),
    [
        ("", "null"),
        ("null", "null"),
        ("# c\n  # c", "null"),
        ("[a]", "sequence"),
        ("\n  - a", "sequence"),
        ("\n  -\n    a", "sequence"),
        ("{a: 1}", "mapping"),
        ("\n  a: 1", "mapping"),
        ("a", "scalar"),
    ],
)
def test_kinds(value: str, kind: str) -> None:
    node = _key(f"k: {value}")
    found = {"null": is_null(node), "sequence": is_sequence(node), "mapping": is_mapping(node)}
    assert [name for name, holds in found.items() if holds] == [kind] * (kind != "scalar")


def test_text_keeps_every_line() -> None:
    assert _key("k: a # b\n  c\n").text == "a # b\n  c\n"

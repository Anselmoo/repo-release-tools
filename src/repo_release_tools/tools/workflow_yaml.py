r"""Read the few YAML forms that GitHub workflow files use, without a YAML library.

This is not a YAML parser. It splits a text by indentation and reads a value only
when somebody asks for it, so an exotic construct in one step does not make the
rest of the file unreadable. What it does read, it reads as YAML does. Everything
else raises :class:`WorkflowSyntaxError`; the reader never guesses.

Read: block mappings and sequences, flow collections on one line, plain, quoted and
block scalars, comments. Refused: anchors, aliases, tags, flow collections over
several lines, tabs as indentation, duplicate keys and multiple documents.

Examples:
    >>> top = read_document("on:\n  push:\n    tags: [v*, 'x']  # why\n")
    >>> read_strings(read_mapping(read_mapping(top["on"])["push"])["tags"])
    ['v*', 'x']
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass

_KEY = re.compile(
    r"""(?P<key>"[^"\\]*"|'[^']*'|\w[\w./ -]*?)\s*:(?:\s+(?P<value>.*))?""", re.DOTALL
)
_ITEM = re.compile(r"-(?:\s+(?P<value>.*))?")
_QUOTED = re.compile(r""""(?:[^"\\]|\\.)*"|'(?:[^']|'')*'""")
_BLOCK_HEADER = re.compile(r"[|>](?:[+-]?[1-9]?|[1-9][+-])(?:\s+#.*)?")
_COMMENT = re.compile(r"(?:^|\s)#.*")
_NULLS = frozenset({"", "~", "null", "Null", "NULL"})
#: Characters that cannot start a plain scalar: anchor, alias, tag, block scalar and
#: reserved indicators, and the brackets of a flow collection.
_INDICATORS = "&*!|>%@`[]{},\"'"
_CLOSING = {"[": "]", "{": "}"}


class WorkflowSyntaxError(ValueError):
    """The text uses a YAML form that this reader does not support."""


@dataclass(frozen=True)
class Node:
    """One value that has not been read yet.

    Attributes:
        value: Text behind the key or the ``-``, comments included.
        body: The raw lines below it that belong to it.
        flow: ``True`` for an entry of a flow collection, where brackets inside a
            plain scalar are an error.
    """

    value: str = ""
    body: tuple[str, ...] = ()
    flow: bool = False

    @property
    def text(self) -> str:
        """The raw text of the value and its body, for searching."""
        return "\n".join((self.value, *self.body))


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _is_content(line: str) -> bool:
    """Return whether *line* is neither blank nor a comment."""
    stripped = line.strip()
    return bool(stripped) and not stripped.startswith("#")


def _uncomment(text: str) -> str:
    """Return a plain or empty value without its trailing comment."""
    return _COMMENT.sub("", text, count=1).strip()


def _continues(value: str, stripped: str) -> bool:
    """Return whether a line at the key's own indentation still belongs to *value*.

    That is a sequence below an empty value, or the bracket that closes a flow
    collection over several lines.
    """
    if stripped.startswith("- ") or stripped == "-":
        return not _uncomment(value)
    return value[:1] in _CLOSING and stripped[0] == _CLOSING[value[0]]


def _entries(lines: Sequence[str], pattern: re.Pattern[str]) -> Iterator[tuple[str | None, Node]]:
    """Split *lines* at their common indentation into entries that start like *pattern*.

    Yields:
        The unquoted key, or ``None`` for a sequence item, and its value.
    """
    base: int | None = None
    current: tuple[str | None, str, list[str]] | None = None
    for line in lines:
        indent = _indent(line)
        if current is not None and (not line.strip() or indent > (base or 0)):
            current[2].append(line)
            continue
        if not _is_content(line):
            continue
        stripped = line.lstrip(" ").rstrip()
        if base is None:
            base = indent
        at_key = current is not None and pattern is _KEY and indent == base
        if current is not None and at_key and _continues(current[1], stripped):
            current[2].append(line)
            continue
        match = pattern.fullmatch(stripped)
        if indent != base or match is None:
            raise WorkflowSyntaxError(f"cannot read the line {stripped!r}")
        if current is not None:
            yield current[0], Node(current[1], tuple(current[2]))
        key = match["key"].strip("\"'") if pattern is _KEY else None
        current = key, match["value"] or "", []
    if current is not None:
        yield current[0], Node(current[1], tuple(current[2]))


def _unique(entries: Iterator[tuple[str | None, Node]]) -> dict[str, Node]:
    """Return *entries* as a mapping; a repeated key is an error, as it is on GitHub."""
    found: dict[str, Node] = {}
    for key, node in entries:
        if key in found:
            raise WorkflowSyntaxError(f"the key {key!r} appears twice")
        found[str(key)] = node
    return found


def _flow_parts(text: str) -> list[str]:
    """Split a flow collection such as ``[a, 'b, c']`` into the raw text of its entries."""
    parts: list[str] = []
    stack = [_CLOSING[text[0]]]
    start = index = 1
    while index < len(text):
        char = text[index]
        before = text[start:index].strip()
        if char in "\"'" and (not before or before[-1] in "[{,:"):
            quoted = _QUOTED.match(text, index)
            if quoted is None:
                break
            index = quoted.end()
            continue
        if char == "#" and text[index - 1].isspace():
            break
        if char in _CLOSING:
            stack.append(_CLOSING[char])
        elif char == stack[-1]:
            stack.pop()
            if not stack:
                if _uncomment(text[index + 1 :]):
                    break
                return _without_trailing_comma([*parts, before])
        elif char == "," and len(stack) == 1:
            parts.append(before)
            start = index + 1
        index += 1
    raise WorkflowSyntaxError(f"cannot read the list or mapping {text!r} as one line")


def _without_trailing_comma(parts: list[str]) -> list[str]:
    """Drop the empty last entry of ``[]`` and ``[a, ]``; refuse any other empty entry."""
    kept = parts if parts[-1] else parts[:-1]
    if not all(kept):
        raise WorkflowSyntaxError("a list or mapping has an empty entry")
    return kept


def _flow_entries(node: Node) -> list[str]:
    """Return the entries of a flow collection that ends on its own line."""
    if any(map(_is_content, node.body)):
        raise WorkflowSyntaxError("a list or mapping in brackets spans several lines")
    return _flow_parts(node.value.strip())


def _flow_pair(part: str) -> tuple[str | None, Node]:
    """Return one ``key: value`` entry of a flow mapping; ``{a}`` means ``{a: null}``."""
    match = _KEY.fullmatch(part) or _KEY.fullmatch(f"{part}:")
    if match is None:
        raise WorkflowSyntaxError(f"cannot read the entry {part!r}")
    return match["key"].strip("\"'"), Node(match["value"] or "", flow=True)


def is_null(node: Node) -> bool:
    """Return whether *node* holds nothing."""
    return _uncomment(node.value) in _NULLS and not any(map(_is_content, node.body))


def is_sequence(node: Node) -> bool:
    """Return whether *node* holds a list, in block or flow form."""
    if _uncomment(node.value):
        return node.value.startswith("[")
    first = next(filter(_is_content, node.body), "").strip()
    return first.startswith("- ") or first == "-"


def is_mapping(node: Node) -> bool:
    """Return whether *node* holds a mapping, in block or flow form."""
    if _uncomment(node.value):
        return node.value.startswith("{")
    return not is_null(node) and not is_sequence(node)


def read_document(text: str) -> dict[str, Node]:
    """Return the top-level keys of a workflow file with their unread values.

    Raises:
        WorkflowSyntaxError: When the text is empty or not one block mapping.
    """
    lines = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    first = next((i for i, line in enumerate(lines) if _is_content(line)), None)
    if first is None:
        raise WorkflowSyntaxError("the file is empty")
    if _uncomment(lines[first]) == "---":
        lines = lines[first + 1 :]
    return _unique(_entries(lines, _KEY))


def read_mapping(node: Node) -> dict[str, Node]:
    """Return the keys of a mapping with their unread values; empty for null.

    Raises:
        WorkflowSyntaxError: When *node* is not a mapping that this reader supports.
    """
    if is_null(node):
        return {}
    if not is_mapping(node):
        raise WorkflowSyntaxError(f"expected a mapping, not {node.value or 'a list'!r}")
    if node.value.startswith("{"):
        return _unique(map(_flow_pair, _flow_entries(node)))
    return _unique(_entries(node.body, _KEY))


def read_strings(node: Node) -> list[str]:
    """Return a list of strings; a single string counts as a list of one.

    Raises:
        WorkflowSyntaxError: When *node* is empty, or an entry is not a one-line string.
    """
    if not is_sequence(node):
        items = [node]
    elif node.value.startswith("["):
        items = [Node(part, flow=True) for part in _flow_entries(node)]
    else:
        items = [item for _, item in _entries(node.body, _ITEM)]
    if any(is_null(item) or _BLOCK_HEADER.fullmatch(item.value) for item in items):
        raise WorkflowSyntaxError("a list or one of its entries is empty or a block scalar")
    return [read_scalar(item) for item in items]


def read_scalar(node: Node) -> str:
    """Return the text of a scalar. Line breaks inside it become single spaces.

    Raises:
        WorkflowSyntaxError: When *node* is empty, a collection, or uses an anchor,
            an alias, a tag or an escape that this reader does not know.
    """
    value = node.value.strip()
    if _BLOCK_HEADER.fullmatch(value):
        return " ".join(line.strip() for line in node.body if line.strip())
    if value[:1] in ('"', "'"):
        return _read_quoted(" ".join([value, *(line.strip() for line in node.body)]))
    return _read_plain([value, *node.body], flow=node.flow)


def _read_quoted(text: str) -> str:
    """Return the content of a quoted scalar with an optional comment behind it."""
    match = _QUOTED.match(text)
    if match is None or _uncomment(text[match.end() :]):
        raise WorkflowSyntaxError(f"cannot read the quoted text {text!r}")
    quoted = match.group()
    if quoted[0] == "'":
        return quoted[1:-1].replace("''", "'")
    try:
        return json.loads(quoted, strict=False)
    except ValueError:
        raise WorkflowSyntaxError(f"cannot read the escapes in {quoted}") from None


def _read_plain(lines: Sequence[str], *, flow: bool) -> str:
    """Return a plain scalar, folded into one line. A comment ends it."""
    text = ""
    ended = False
    for line in filter(str.strip, lines):
        piece = _uncomment(line)
        if ended and piece:
            raise WorkflowSyntaxError(f"cannot read {piece!r} behind a comment")
        text = f"{text} {piece}".strip()
        ended = bool(text) and piece != line.strip()
    if (
        not text
        or text[0] in _INDICATORS
        or re.match(r"[-?](?:\s|$)", text)
        or re.search(r":(?:\s|$)", text)
        or (flow and re.search(r"[\[\]{}]", text))
    ):
        raise WorkflowSyntaxError(f"cannot read the value {text!r}")
    return text

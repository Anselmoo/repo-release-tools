"""Renderers for the `rrt tree board` arrivals board: text, JSON and Markdown.

The text renderer prints through the shared `repo_release_tools.ui` printer and
line helpers, groups rows by gate and collapses regenerated paths to one line.
The JSON renderer builds one object with a fixed key set, and the Markdown
renderer starts with a stable first line so tools can find and replace the note.
No output carries a timestamp. Every path is shown through `display_path`, so a
name that is not valid UTF-8 never makes printing or serializing raise. Markdown
cells escape the table separator, backticks and newlines.

Caveats: when `HEAD` is unknown the first Markdown line ends in `unknown`
instead of a sha. Consumers should match the `rrt board:` prefix. They should
read the Status line, or the JSON `status`, as the authority on the outcome.

rrt:docs-exempt — published through the `rrt tree` topic doc in commands/tree.py.
"""

from __future__ import annotations

from itertools import groupby
from typing import Any

from repo_release_tools.commands._check_fix import CheckFix
from repo_release_tools.commands._tree_board import (
    GROUP_ORDER,
    Board,
    BoardGroup,
    BoardRow,
    display_path,
)
from repo_release_tools.ui import GLYPHS, DryRunPrinter

__all__ = [
    "board_to_json",
    "display_path",
    "markdown_first_line",
    "oneline",
    "render_board_markdown",
    "render_board_text",
]

_GROUP_TITLES: dict[BoardGroup, str] = {
    "arrivals": "ARRIVALS",
    "departures": "DEPARTURES",
    "gate-change": "GATE CHANGE",
    "regenerated": "REGENERATED",
}


def _sha12(sha: str | None) -> str:
    """Return the first 12 characters of *sha*, or ``unknown`` when it is missing."""
    return sha[:12] if sha else "unknown"


def oneline(text: str) -> str:
    """Return *text* safe to print: undecodable bytes and control characters are escaped."""
    shown = display_path(text)
    return "".join(
        char if char.isprintable() else char.encode("unicode_escape").decode("ascii")
        for char in shown
    )


def _fix_json(fix: CheckFix | None) -> dict[str, Any] | None:
    """Return the ``{command, touches}`` object of *fix*, or ``None``."""
    if fix is None:
        return None
    return {"command": display_path(fix.command), "touches": [display_path(t) for t in fix.touches]}


def _row_json(row: BoardRow) -> dict[str, Any]:
    """Return the JSON object of one board row."""
    return {
        "group": row.group,
        "path": display_path(row.path),
        "change": row.change,
        "from": None if row.from_path is None else display_path(row.from_path),
        "gate": row.gate,
        "purpose": row.purpose,
        "allowed": row.allowed,
        "reason": row.reason,
        "fix": _fix_json(row.fix),
        "alt_fix": _fix_json(row.alt_fix),
        "hint": row.hint,
    }


def _problems(board: Board) -> list[str]:
    """Return the problem lines: the error, an unreachable base, then each failing row."""
    problems: list[str] = []
    if board.error is not None:
        problems.append(board.error)
    elif board.base.error is not None:
        problems.append(board.base.error)
    problems.extend(f"{display_path(row.path)}: {row.reason}" for row in board.failing)
    return problems


def board_to_json(board: Board) -> dict[str, Any]:
    """Return the board as one JSON-serializable object with a fixed key set.

    Args:
        board: The board to describe.

    Returns:
        The object with ``check``, ``status``, ``ok``, ``strict``, ``exit_code``,
        ``head``, ``base``, ``counts``, ``rows``, ``untracked``, ``problems`` and
        ``hint``. The hint is advice, not a problem, so it never enters ``problems``.
        Paths and commands are display-safe, so serializing never raises.
    """
    base = board.base
    return {
        "check": "tree-board",
        "status": board.status,
        "ok": board.status == "ok",
        "strict": board.strict,
        "exit_code": board.exit_code,
        "head": board.head,
        "base": {
            "sha": base.sha,
            "source": base.source,
            "default_ref": base.default_ref,
            "default_moved": base.default_moved,
        },
        "counts": board.counts,
        "rows": [_row_json(row) for row in board.rows],
        "untracked": [display_path(path) for path in board.untracked],
        "problems": _problems(board),
        "hint": board.hint,
    }


def markdown_first_line(board: Board) -> str:
    """Return the stable first line of the Markdown note.

    The words are fixed so tools can parse the line, and no plural logic applies.
    ``U`` counts every row that is not allowed.
    """
    counts = board.counts
    return (
        f"rrt board: {counts['arrivals']} arrivals, {counts['departures']} departures, "
        f"{len(board.failing)} undeclared at {_sha12(board.head)}"
    )


def _md_text(text: str) -> str:
    """Return *text* escaped for a Markdown table cell outside a code span."""
    escaped = oneline(text)
    for char, replacement in (("|", "\\|"), ("`", "\\`"), ("<", "&lt;"), (">", "&gt;")):
        escaped = escaped.replace(char, replacement)
    return escaped


def _md_code(text: str) -> str:
    """Return *text* as a code span that stays valid when it contains backticks or pipes."""
    body = oneline(text).replace("|", "\\|")
    runs = [len(run) for run in _backtick_runs(body)]
    fence = "`" * (max(runs, default=0) + 1)
    pad = " " if body.startswith("`") or body.endswith("`") else ""
    return f"{fence}{pad}{body}{pad}{fence}"


def _backtick_runs(text: str) -> list[str]:
    """Return the maximal runs of backticks in *text*."""
    return ["".join(run) for key, run in groupby(text) if key == "`"]


def _md_row(cells: list[str]) -> str:
    """Return one Markdown table row."""
    return "| " + " | ".join(cells) + " |"


def _fix_cell(row: BoardRow) -> str:
    """Return the Markdown cell with a row's fix commands and hint."""
    parts = [_md_code(fix.command) for fix in (row.fix, row.alt_fix) if fix is not None]
    text = " or ".join(parts)
    if row.hint:
        text = f"{text} ({_md_text(row.hint)})" if text else _md_text(row.hint)
    return text


def _change_cell(row: BoardRow) -> str:
    """Return the Markdown change cell, naming the old path of a rename or copy."""
    if row.from_path is None:
        return row.change
    return f"{row.change} from {_md_code(row.from_path)}"


def _failing_table(board: Board) -> list[str]:
    """Return the table of failing rows with their fixes."""
    lines = [_md_row(["Path", "Gate", "Reason", "Fix"]), _md_row(["---"] * 4)]
    lines.extend(
        _md_row([_md_code(row.path), _md_text(row.gate), row.reason, _fix_cell(row)])
        for row in board.failing
    )
    return lines


def _full_table(board: Board) -> list[str]:
    """Return the table of every row."""
    header = ["Group", "Path", "Change", "Gate", "Purpose", "Reason", "Fix"]
    lines = [_md_row(header), _md_row(["---"] * len(header))]
    for row in board.rows:
        cells = [
            row.group,
            _md_code(row.path),
            _change_cell(row),
            _md_text(row.gate),
            _md_text(row.purpose or ""),
            row.reason,
            _fix_cell(row),
        ]
        lines.append(_md_row(cells))
    return lines


def _status_line(board: Board) -> str:
    """Return the Markdown line naming the status and the base."""
    base = board.base
    if board.error is not None:
        where = _md_text(board.error)
    elif base.sha is None:
        where = "base unreachable"
    else:
        origin = f"{base.source}, {base.default_ref}" if base.default_ref else f"{base.source}"
        moved = "; default branch moved since" if base.default_moved else ""
        where = f"base `{_sha12(base.sha)}` ({origin}{moved})"
    return f"Status: `{board.status}` · {where}"


def render_board_markdown(board: Board, *, compact: bool = True) -> str:
    """Render the board as a Markdown note.

    Args:
        board: The board to render.
        compact: Show the failing rows and put the full board inside a
            ``<details>`` block. With ``False`` the full board is inline.

    Returns:
        Markdown text ending in a newline. The first line is
        ``markdown_first_line``, followed by the status line, which carries the
        message of an error, and the board's hint when it has one.
    """
    lines = [markdown_first_line(board), "", _status_line(board)]
    if board.hint:
        lines += ["", f"Hint: {_md_text(board.hint)}"]
    if board.error is None and board.base.error is not None and not board.base.reachable:
        lines += ["", f"Error: {_md_text(board.base.error)}"]
    if compact and board.failing:
        lines += ["", *_failing_table(board)]
    if board.rows:
        full = _full_table(board)
        if compact:
            lines += ["", "<details><summary>Full board</summary>", "", *full, "", "</details>"]
        else:
            lines += ["", *full]
    if board.untracked:
        shown = ", ".join(_md_code(path) for path in board.untracked)
        lines += ["", f"Untracked, not part of the board (declare, ignore or delete): {shown}"]
    return "\n".join(lines) + "\n"


def _text_row(row: BoardRow, printer: DryRunPrinter, shown_fixes: set[str]) -> None:
    """Print one board row, then the fix and hint lines of a failing row.

    A primary fix that an earlier row of the group already printed, such as
    one folder declaration shared by several arrivals, is not repeated.
    """
    detail = oneline(row.path)
    if row.from_path is not None:
        detail = f"{oneline(row.from_path)} {GLYPHS.arrow.right} {detail}"
    if not row.allowed:
        detail += f"  {row.reason}"
    if row.purpose:
        detail += f"  {oneline(row.purpose)}"
    printer.line(detail, ok=row.allowed, indent=2)
    fixes = [oneline(fix.command) for fix in (row.fix, row.alt_fix) if fix is not None]
    if row.fix is not None and row.fix.command in shown_fixes:
        fixes[0] = "same fix as above"
    elif row.fix is not None:
        shown_fixes.add(row.fix.command)
    if fixes:
        printer.action("  or  ".join(fixes), indent=4)
    if row.hint:
        printer.meta("hint", oneline(row.hint), indent=4)


def _text_group(group: BoardGroup, rows: list[BoardRow], printer: DryRunPrinter) -> None:
    """Print one group: regenerated paths on one line, other rows under their gate."""
    printer.section(_GROUP_TITLES[group])
    if group == "regenerated":
        printer.action(", ".join(oneline(row.path) for row in rows))
        return
    for gate, gate_rows in groupby(rows, key=lambda row: row.gate):
        printer.meta("gate", oneline(gate))
        shown_fixes: set[str] = set()
        for row in gate_rows:
            _text_row(row, printer, shown_fixes)


def render_board_text(board: Board, printer: DryRunPrinter, *, advisory: bool = False) -> None:
    """Print the board as text through the shared ui printer.

    Args:
        board: The board to print.
        printer: The printer every line goes through, so colour, glyphs and
            width follow the terminal.
        advisory: Print the failure of the board, an error or an unreachable
            base, as a warning instead of an error. The caller sets it when
            the failure does not fail the command.

    The first line names the base, the next one the board's hint. Empty groups
    are skipped. Failing rows end with their fix commands and hint. The
    untracked warning comes last.
    """
    moved = " (default branch moved since)" if board.base.default_moved else ""
    printer.section(f"Tree board  base {_sha12(board.base.sha)}{moved}")
    if board.hint:
        printer.line(oneline(board.hint))
    error = board.error or (board.base.error if not board.base.reachable else None)
    if error and advisory:
        printer.warn(oneline(error))
    elif error:
        printer.line(oneline(error), ok=False)
    if not board.rows and not error:
        printer.ok("No arrivals, departures or gate changes.")
    for group in GROUP_ORDER:
        rows = [row for row in board.rows if row.group == group]
        if rows:
            _text_group(group, rows, printer)
    if board.untracked:
        shown = ", ".join(oneline(path) for path in board.untracked)
        printer.warn(f"untracked, not part of the board (declare, ignore or delete): {shown}")

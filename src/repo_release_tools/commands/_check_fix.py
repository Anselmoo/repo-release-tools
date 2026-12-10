"""Fix hints and machine-readable results for failing ``--check`` commands.

A failing check should tell an agent the exact repair command and the files
that command rewrites, so the failure is fixed without searching. This module
owns that one wording and the one JSON shape shared by ``rrt tree --check``,
``rrt artifacts --check``, ``rrt drift check``, ``rrt doctor --check`` and
``rrt docs map --check``.

Text mode prints a single ``Fix: <command> (rewrites: <files>)`` line after the
command's own problem output. JSON mode prints exactly one object on stdout::

    {"check": "tree", "ok": false, "problems": [...],
     "fix": {"command": "rrt tree --snapshot", "touches": [".rrt/tree.lock.toml"]}}

A passing check in JSON mode prints the same object with ``"ok": true``, an
empty ``problems`` list and ``"fix": null``. An early error exit (bad flags,
missing root, unreadable configuration) prints ``"ok": false`` with the error
as the only problem and ``"fix": null``, so every exit path leaves exactly one
parseable object on stdout. A lock the operating system refuses to read (a
permission error, a directory in its place) is a failed check with ``"fix": null``,
because rewriting cannot help while it stays unreadable. Exit codes are never
changed here.

Commands read the flag with ``getattr(args, "json", False)`` so namespaces
built by hand (for example by ``rrt-hooks``) without the attribute keep working.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
import tomllib
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from repo_release_tools.state import LockReadError
from repo_release_tools.ui import DryRunPrinter, VerbosePrinter

Printer = DryRunPrinter | VerbosePrinter

LOCK_UNREADABLE_ERRORS = (tomllib.TOMLDecodeError, UnicodeDecodeError, LockReadError)
"""Errors a lock file raises when it cannot be parsed or opened.

A parse failure usually means merge conflict markers. A ``LockReadError`` means
the operating system refused to read the file, for example a permission error.
"""

JSON_FLAG_HELP = "Emit one JSON object with the result and the fix command (for agents and CI)."


@dataclass(frozen=True)
class CheckFix:
    """The repair for a failing check.

    Attributes:
        command: Shell command that repairs the failure, for example
            ``rrt tree --snapshot``.
        touches: Repo-relative POSIX paths the command rewrites. May be empty.
    """

    command: str
    touches: tuple[str, ...]


def repo_relative(path: Path, base: Path) -> str:
    """Return ``path`` relative to ``base`` as POSIX text for a ``touches`` entry.

    Args:
        path: File a fix command rewrites, typically a lock file.
        base: Directory the entry should be relative to, normally the repo root.

    Returns:
        The relative POSIX path, or the absolute POSIX path when ``path`` lies
        outside ``base`` (for example an absolute ``--lock-file``).
    """
    try:
        return path.relative_to(base).as_posix()
    except ValueError:
        return path.as_posix()


def add_json_flag(parser: argparse.ArgumentParser | argparse._ArgumentGroup) -> None:
    """Register the shared ``--json`` flag on ``parser``.

    Args:
        parser: Parser, subparser or argument group (a mutually exclusive group
            keeps ``--json`` apart from another output flag) that owns the flag.
    """
    parser.add_argument("--json", action="store_true", default=False, help=JSON_FLAG_HELP)


@contextlib.contextmanager
def json_stdout_guard(as_json: bool) -> Generator[IO[str]]:
    """Keep human output off stdout while a command runs in JSON mode.

    In JSON mode ``sys.stdout`` is pointed at ``sys.stderr`` for the duration
    of the block, so every human line a command prints becomes a stderr
    diagnostic. The yielded stream is the real stdout, which is where the JSON
    object belongs; pass it to the ``emit_*`` helpers as ``json_out``.

    Args:
        as_json: Whether the command was asked for JSON output.

    Yields:
        The stream that must receive the JSON object.
    """
    real_stdout = sys.stdout
    if as_json:
        with contextlib.redirect_stdout(sys.stderr):
            yield real_stdout
    else:
        yield real_stdout


def _dump(payload: dict[str, Any], out: IO[str] | None) -> None:
    """Write ``payload`` as one JSON line to ``out`` (stdout when ``None``)."""
    stream = out if out is not None else sys.stdout
    stream.write(json.dumps(payload, ensure_ascii=False) + "\n")


def _fix_line(fix: CheckFix) -> str:
    """Render the single human ``Fix:`` line for ``fix``."""
    line = f"Fix: {fix.command}"
    if fix.touches:
        line += f" (rewrites: {', '.join(fix.touches)})"
    return line


def emit_check_failure(
    printer: Printer,
    *,
    check: str,
    problems: list[str],
    fix: CheckFix | None,
    as_json: bool,
    stream: IO[str] | None = None,
    json_out: IO[str] | None = None,
) -> None:
    """Report a failed check: a ``Fix:`` line as text, or one JSON object.

    Args:
        printer: Printer used for the text-mode ``Fix:`` line.
        check: Short check name, for example ``"tree"``.
        problems: The drift or regression messages the command already built.
        fix: Repair command and the files it rewrites, or ``None`` when no
            command repairs the failure. Text mode then prints no ``Fix:`` line
            and JSON mode reports ``"fix": null``.
        as_json: Print the JSON object instead of the ``Fix:`` line.
        stream: Text-mode destination; ``sys.stderr`` resolved at call time
            when ``None``.
        json_out: JSON-mode destination; ``sys.stdout`` when ``None``.
    """
    if as_json:
        _dump(
            {
                "check": check,
                "ok": False,
                "problems": problems,
                "fix": None
                if fix is None
                else {"command": fix.command, "touches": list(fix.touches)},
            },
            json_out,
        )
        return
    if fix is not None:
        printer.action(_fix_line(fix), stream=stream if stream is not None else sys.stderr)


def emit_check_error(
    printer: Printer,
    *,
    check: str,
    message: str,
    as_json: bool,
    json_out: IO[str] | None = None,
) -> None:
    """Report an early error exit as JSON so stdout always parses.

    Covers failures that stop a check before it can compare anything: a bad
    flag combination, a missing root, an unreadable configuration. The object
    has ``"ok": false``, the message as the only problem and no fix. Text mode
    prints nothing extra because the command has already printed its error.

    Args:
        printer: Unused in text mode; accepted for symmetry with
            :func:`emit_check_failure`.
        check: Short check name, for example ``"tree"``.
        message: The error text the command printed on stderr.
        as_json: Print the JSON object; when false this is a no-op.
        json_out: JSON-mode destination; ``sys.stdout`` when ``None``.
    """
    del printer
    if as_json:
        _dump({"check": check, "ok": False, "problems": [message], "fix": None}, json_out)


def report_unreadable_lock(
    printer: Printer,
    *,
    check: str,
    fix: CheckFix,
    strict: bool,
    as_json: bool,
    error: BaseException | None = None,
    json_out: IO[str] | None = None,
) -> int:
    """Report a lock file that cannot be read as a failed check.

    A lock left with merge conflict markers fails to parse. That is a failed
    check, not a crash: the error line is printed on stderr, followed by the
    same fix the command offers for ordinary drift (or the JSON object).

    A lock the operating system refuses to open (a ``LockReadError``) is
    reported the same way but with the reason and no fix. Rewriting cannot
    help while the file stays unreadable, so the text mode prints no ``Fix:``
    line and the JSON object carries ``"fix": null``.

    Args:
        printer: Printer for the error line and the text-mode ``Fix:`` line.
        check: Short check name, for example ``"tree"``.
        fix: The command's normal repair; ``touches[0]`` names the lock.
        strict: Whether the command exits 1 on a failed check.
        as_json: Print the JSON object instead of the ``Fix:`` line.
        error: The exception that was caught; selects the message and the fix.
        json_out: JSON-mode destination; ``sys.stdout`` when ``None``.

    Returns:
        The exit code the command uses for a failed check: 1 when ``strict``,
        otherwise 0.
    """
    lock = fix.touches[0]
    repair: CheckFix | None = fix
    if isinstance(error, LockReadError):
        message = f"Lock file {lock} cannot be read: {error.strerror or error}"
        repair = None
    else:
        message = f"Lock file {lock} is unreadable (merge conflict markers?)"
    printer.line(message, ok=False, stream=sys.stderr)
    emit_check_failure(
        printer, check=check, problems=[message], fix=repair, as_json=as_json, json_out=json_out
    )
    return 1 if strict else 0


def emit_check_ok(
    printer: Printer,
    *,
    check: str,
    as_json: bool,
    json_out: IO[str] | None = None,
) -> None:
    """Report a passing check as JSON; text mode prints nothing extra.

    Args:
        printer: Unused in text mode; accepted for symmetry with
            :func:`emit_check_failure`.
        check: Short check name, for example ``"tree"``.
        as_json: Print the JSON object; when false this is a no-op.
        json_out: JSON-mode destination; ``sys.stdout`` when ``None``.
    """
    del printer
    if as_json:
        _dump({"check": check, "ok": True, "problems": [], "fix": None}, json_out)

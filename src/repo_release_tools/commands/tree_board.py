"""The `rrt tree` verbs: `declare` writes the exceptions file, `board` shows the arrivals.

`rrt tree declare <path> "<purpose>"` records one root file or folder in
`.rrt/gates.toml`. The file is hash-ordered and written atomically, only when
its content changes, so two branches that declare different paths merge
cleanly. A path inside the architecture root is refused, because the
architecture model decides there.

`rrt tree board` compares the working tree with a base commit and lists what
the branch brings in. It is advisory by default and fails on violations with
`--strict` or `[tool.rrt.tree].board_strict`. The exit code is 0 or 1. The
cause is the `status` of the `--json` object. Untracked files only warn. In
`--json` and `--markdown` mode stdout holds one document on every exit path,
and the human lines go to stderr. `run_board` builds the board without
printing, so a hook or a tool server can reuse it.

`rrt tree` already takes an optional positional PATH, so the verbs are not a
plain subparser. When the first token is a verb, its own parser runs.
Otherwise a twin parser without verbs parses the line, so `rrt tree src`
and `rrt tree ./board` keep selecting a directory.

rrt:docs-exempt — published through the `rrt tree` topic doc in commands/tree.py.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import posixpath
import sys
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path, PurePath

from repo_release_tools.architecture.core import arch_root_prefix
from repo_release_tools.commands._check_fix import add_json_flag, json_stdout_guard
from repo_release_tools.commands._cli_shared import add_dry_run_flag
from repo_release_tools.commands._tree_board import (
    BaseResolution,
    Board,
    GatePolicy,
    build_board,
    load_gate_policy,
    resolve_base,
)
from repo_release_tools.commands._tree_board_render import (
    board_to_json,
    oneline,
    render_board_markdown,
    render_board_text,
)
from repo_release_tools.config import ArchitectureConfig, is_missing_tool_rrt_error, load_config
from repo_release_tools.state import GATES_DEFAULT, gates_path, read_gates, write_gates
from repo_release_tools.ui import DryRunPrinter
from repo_release_tools.workflow import git
from repo_release_tools.workflow.git import DiffEntry

TREE_VERBS: tuple[str, ...] = ("board", "declare")

_NOT_UTF8 = "name is not valid UTF-8; rename or git rm it"


def _has_surrogate(text: str) -> bool:
    """Return whether *text* holds a lone surrogate, which no UTF-8 file can carry."""
    return any(unicodedata.category(char) == "Cs" for char in text)


def normalize_declared_path(raw: str, *, repo_root: Path, cwd: Path) -> str:
    """Turn a path typed in *cwd* into the repo-relative POSIX key of the exceptions file.

    The path is resolved lexically against *cwd*: `./` and `..` segments are
    folded. The filesystem is read only to tell a directory from a file. A trailing `/` is kept, so
    `scripts/` stays a folder entry. So does `scripts/.` and the bare name of
    an existing directory, so a declaration covers the folder's children. A
    symlink to a directory stays a file entry.

    Args:
        raw: The path as typed.
        repo_root: Repository root.
        cwd: Directory the command runs in; it must lie inside *repo_root*.

    Returns:
        The normalized key, for example `NOTES.md` or `scripts/`.

    Raises:
        ValueError: The path is empty, absolute, names the repository root,
            escapes the repository, holds a lone surrogate, or *cwd* is outside
            the repository.
    """
    if _has_surrogate(raw):
        raise ValueError(_NOT_UTF8)
    if not raw:
        raise ValueError("path must not be empty")
    if raw.startswith("/") or PurePath(raw).is_absolute():
        raise ValueError(f"path must be relative to the repository: {raw}")
    try:
        start = cwd.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        raise ValueError(f"working directory {cwd} is outside the repository") from None
    joined = posixpath.normpath(posixpath.join(start, raw))
    if joined == ".":
        raise ValueError("path must name a file or folder, not the repository root")
    if joined == ".." or joined.startswith("../"):
        raise ValueError(f"path escapes the repository: {raw}")
    is_folder = raw.endswith(("/", "/.")) or _is_real_directory(repo_root / joined)
    return f"{joined}/" if is_folder else joined


def _is_real_directory(path: Path) -> bool:
    """Return whether *path* is a directory that is not a symlink; git tracks a symlink as a file."""
    return path.is_dir() and not path.is_symlink()


def _check_purpose(purpose: str) -> None:
    """Raise ``ValueError`` unless *purpose* is one non-blank line of printable text."""
    if not purpose.strip():
        raise ValueError("purpose must not be empty")
    if any(unicodedata.category(char) in ("Cc", "Cs") for char in purpose):
        raise ValueError("purpose must be one line without control characters")


def _inside_arch_root(path: str, arch: ArchitectureConfig) -> bool:
    """Return whether *path* lies where the architecture model decides.

    Mirrors the board's classification: a sibling such as `src/acme2` is
    outside the root `src/acme`, and with a root of `.` repo-root files stay
    declarable because the board handles them before the architecture.
    """
    _root, prefix = arch_root_prefix(arch)
    return path.startswith(prefix) and (bool(prefix) or "/" in path)


def declare(
    repo_root: Path,
    path: str,
    purpose: str,
    *,
    arch: ArchitectureConfig | None,
    dry_run: bool,
) -> bool:
    """Record *path* with *purpose* in `.rrt/gates.toml`.

    Args:
        repo_root: Repository root.
        path: Normalized key from :func:`normalize_declared_path`.
        purpose: One line of text saying why the path exists.
        arch: The architecture declaration, or ``None``.
        dry_run: Check everything but write nothing.

    Returns:
        ``True`` when the file was (or, in a dry run, would be) written,
        ``False`` when the declaration already exists unchanged.

    Raises:
        ValueError: The purpose is blank or multi-line, the name holds a lone
            surrogate, the path is inside the architecture root, or the
            exceptions file cannot be read.
    """
    if _has_surrogate(path):
        raise ValueError(_NOT_UTF8)
    _check_purpose(purpose)
    if arch is not None and _inside_arch_root(path, arch):
        raise ValueError(
            f"{path} is inside the architecture root; declare it in [tool.rrt.architecture] instead"
        )
    target = gates_path(repo_root)
    try:
        exceptions = read_gates(target)
    except ValueError as exc:
        raise ValueError(f"Failed to read the exceptions file {target}: {exc}") from exc
    if exceptions.get(path) == purpose:
        return False
    if not dry_run:
        write_gates(target, {**exceptions, path: purpose})
    return True


def _fail(printer: DryRunPrinter, message: str) -> int:
    """Print *message* as an error on stderr and return exit code 1."""
    printer.line(message, ok=False, stream=sys.stderr)
    return 1


def _load_arch(repo_root: Path) -> ArchitectureConfig | None:
    """Return the ``[tool.rrt.architecture]`` declaration, or ``None`` without rrt config.

    Only the config is read, so an unreadable architecture baseline or a
    failing git call never blocks a declaration.

    Raises:
        ValueError: The rrt config is invalid.
    """
    try:
        return load_config(repo_root).architecture
    except FileNotFoundError:
        return None
    except ValueError as exc:
        if is_missing_tool_rrt_error(exc):
            return None
        raise ValueError(f"Failed to load rrt configuration: {exc}") from exc


def cmd_tree_declare(args: argparse.Namespace) -> int:
    """Run `rrt tree declare`; print what changed and return 0, or print the error and return 1."""
    printer = DryRunPrinter(args.dry_run)
    cwd = Path.cwd()
    repo_root = git.repository_root(cwd)
    if repo_root is None:
        return _fail(printer, "not inside a git repository")
    try:
        path = normalize_declared_path(args.path, repo_root=repo_root, cwd=cwd)
        arch = _load_arch(repo_root)
        written = declare(repo_root, path, args.purpose, arch=arch, dry_run=args.dry_run)
    except (OSError, ValueError) as exc:
        return _fail(printer, str(exc))
    if not written:
        printer.line(f"{path} is already declared")
    elif args.dry_run:
        printer.would_write(GATES_DEFAULT, f"declare {path}")
    else:
        printer.ok(f"Declared {path} in {GATES_DEFAULT}")
    return 0


def _error_board(message: str, *, strict: bool) -> Board:
    """Return the board of a failure that stopped the run before any row existed."""
    return Board(BaseResolution(None, None, None, False, None), None, (), (), strict, message)


def _new_directories(
    repo_root: Path, base_sha: str, entries: Sequence[DiffEntry]
) -> frozenset[str]:
    """Return the parent directories of arrivals that do not exist at *base_sha*.

    Args:
        repo_root: Repository root.
        base_sha: The commit the board diffs against.
        entries: The diff entries; added, copied and renamed paths count as arrivals.

    Raises:
        RuntimeError: When git cannot list the directories of *base_sha*.
    """
    parents = {
        posixpath.dirname(entry.path)
        for entry in entries
        if entry.change in ("added", "copied", "renamed")
    }
    parents.discard("")
    return frozenset(parents - git.existing_directories(repo_root, base_sha, parents))


def _diff_entries(repo_root: Path, base_sha: str, *, staged: bool) -> list[DiffEntry]:
    """Return the diff from *base_sha* to ``HEAD``, or to the index when *staged*.

    Raises:
        RuntimeError: When git fails. For the index the message names an
            unmerged index, which git reports as status ``U`` and the board
            cannot read.
    """
    try:
        return git.diff_name_status(repo_root, base_sha, index=staged)
    except RuntimeError as exc:
        if not staged:
            raise
        raise RuntimeError(
            f"cannot read the staged changes: {exc}; an unmerged index (merge conflict) "
            "cannot be diffed, so resolve it first or run without --staged"
        ) from exc


def _board_for(
    repo_root: Path,
    policy: GatePolicy,
    *,
    base_flag: str | None,
    env: Mapping[str, str],
    staged: bool,
    strict: bool,
) -> Board:
    """Resolve the base, diff against it and build the board.

    The base comes from the policy's primary remote. An unreachable base is
    never replaced by another one: the board then has no rows. A git failure
    after the base is resolved, whether a git error, an unreadable file or a bad
    value, gives an error board that keeps the base and whatever head and
    untracked paths were read before the failure.
    """
    base = resolve_base(repo_root, flag=base_flag, env=env, remote=policy.primary_remote)
    head: str | None = None
    entries: list[DiffEntry] = []
    new_dirs: frozenset[str] = frozenset()
    untracked: list[str] = []
    try:
        head = git.resolve_commit(repo_root, "HEAD")
        untracked = sorted(entry.path for entry in git.dirty_entries(repo_root) if entry.untracked)
        if base.sha is not None:
            entries = _diff_entries(repo_root, base.sha, staged=staged)
            new_dirs = _new_directories(repo_root, base.sha, entries)
        return build_board(
            entries,
            policy,
            base=base,
            head=head,
            new_dirs=new_dirs,
            untracked=untracked,
            strict=strict,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        return Board(base, head, (), tuple(untracked), strict, str(exc))


def run_board(
    repo_root: Path,
    *,
    base_flag: str | None,
    env: Mapping[str, str],
    staged: bool,
    strict: bool | None,
) -> Board:
    """Build the arrivals board of *repo_root*. It never prints and never writes.

    This is the shared core of the command, the hook and the tool server.

    Args:
        repo_root: Repository root.
        base_flag: Value of ``--base``, or ``None``.
        env: Environment to read the CI base variables from.
        staged: Diff the index instead of ``HEAD``.
        strict: ``True`` or ``False`` to force strictness, or ``None`` to read
            ``[tool.rrt.tree].board_strict``.

    Returns:
        The board. An invalid config, an unreadable exceptions file, a failing
        git call or an unmerged index gives a board whose ``error`` says why, so
        the caller never sees a traceback. An unreachable base gives a board
        without rows.
    """
    try:
        policy = load_gate_policy(repo_root)
    except (OSError, ValueError) as exc:
        return _error_board(str(exc), strict=bool(strict))
    effective = policy.board_strict if strict is None else strict
    try:
        return _board_for(
            repo_root, policy, base_flag=base_flag, env=env, staged=staged, strict=effective
        )
    except (OSError, ValueError) as exc:
        return _error_board(str(exc), strict=effective)


def run_board_at(
    cwd: Path,
    *,
    base_flag: str | None,
    env: Mapping[str, str],
    staged: bool,
    strict: bool | None,
) -> Board:
    """Find the repository that holds *cwd* and build its board.

    The single entry point of the command and the tool server. Outside a git
    repository it returns an error board, so the caller never sees an exception.

    Args:
        cwd: Any directory inside the repository.
        base_flag: Value of ``--base``, or ``None``.
        env: Environment to read the CI base variables from.
        staged: Diff the index instead of ``HEAD``.
        strict: ``True`` or ``False`` to force strictness, or ``None`` to read
            ``[tool.rrt.tree].board_strict``.

    Returns:
        The board, as :func:`run_board` returns it.
    """
    repo_root = git.repository_root(cwd)
    if repo_root is None:
        return _error_board("not inside a git repository", strict=bool(strict))
    return run_board(repo_root, base_flag=base_flag, env=env, staged=staged, strict=strict)


def board_exit_code(board: Board, *, allow_unreachable_base: bool = False) -> int:
    """Return the process exit code of *board*: 0 or 1.

    An error is 1. An unreachable base is 1, unless *allow_unreachable_base* is
    set. A strict board with undeclared or forbidden rows is 1. Anything else is 0.
    """
    if allow_unreachable_base and board.status == "base-unreachable":
        return 0
    return board.exit_code


def _untracked_warning(count: int) -> str:
    """Return the exact warning for *count* untracked files."""
    noun = "file" if count == 1 else "files"
    return f"{count} untracked {noun}: declare, ignore or delete"


def _print_board_text(
    board: Board, printer: DryRunPrinter, *, to_stderr: bool, advisory: bool
) -> None:
    """Print the text board, then the untracked warning with the paths beneath it.

    The renderer gets a board without untracked paths, so the warning is printed once.
    With *to_stderr* the board is a failure report and goes to stderr. With
    *advisory* its failure is a warning, because the exit code is 0.
    """
    with contextlib.redirect_stdout(sys.stderr) if to_stderr else contextlib.nullcontext():
        render_board_text(replace(board, untracked=()), printer, advisory=advisory)
        if board.untracked:
            printer.warn(_untracked_warning(len(board.untracked)))
            for path in board.untracked:
                printer.list_item(oneline(path), indent=2)


def failure_text(board: Board) -> str | None:
    """Return the message of an error or an unreachable base, else ``None``."""
    return board.error or (board.base.error if not board.base.reachable else None)


def _print_diagnostics(
    board: Board, printer: DryRunPrinter, *, failure: str | None, code: int
) -> None:
    """Print the human lines of a machine-mode run; stdout is stderr while the guard is on.

    The failure is an error line when the exit code is 1, and a warning when it is 0.
    """
    if failure and code == 1:
        printer.line(failure, ok=False, stream=sys.stderr)
    elif failure:
        printer.warn(failure)
    if board.untracked:
        printer.warn(_untracked_warning(len(board.untracked)))


def cmd_tree_board(args: argparse.Namespace) -> int:
    """Run `rrt tree board`; print the board and return its exit code, 0 or 1.

    The repository is found from the working directory. With ``--json`` or
    ``--markdown`` stdout carries one document on every path, errors included,
    and every human line goes to stderr. A failure the board cannot recover
    from, such as a missing repository, is reported as ``status: "error"``.
    With ``--allow-unreachable-base`` an unreachable base is a warning and the
    exit code and the JSON ``exit_code`` are 0.
    """
    machine = bool(args.json or args.markdown)
    printer = DryRunPrinter(False)
    with json_stdout_guard(machine) as real_stdout:
        board = run_board_at(
            Path.cwd(),
            base_flag=args.base,
            env=os.environ,
            staged=args.staged,
            strict=args.strict,
        )
        code = board_exit_code(board, allow_unreachable_base=args.allow_unreachable_base)
        failure = failure_text(board)
        if args.json:
            payload = board_to_json(board)
            payload["exit_code"] = code
            real_stdout.write(json.dumps(payload) + "\n")
        elif args.markdown:
            real_stdout.write(render_board_markdown(board, compact=not args.full))
        else:
            _print_board_text(
                board,
                printer,
                to_stderr=code == 1 and failure is not None,
                advisory=code == 0,
            )
        if machine:
            _print_diagnostics(board, printer, failure=failure, code=code)
        if code == 0 and board.status == "base-unreachable":
            printer.warn("continuing because --allow-unreachable-base is set")
    return code


def add_tree_board_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the `board` arguments and set its handler.

    ``--json`` and ``--markdown`` exclude each other. ``--strict`` and
    ``--no-strict`` default to ``None``, which reads the config value.
    """
    parser.add_argument("--base", metavar="SHA", help="Diff against this commit.")
    parser.add_argument(
        "--strict",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Exit 1 on violations (default: [tool.rrt.tree].board_strict, else advisory).",
    )
    output = parser.add_mutually_exclusive_group()
    add_json_flag(output)
    output.add_argument(
        "--markdown",
        action="store_true",
        default=False,
        help="Emit a Markdown note with a stable first line.",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        default=False,
        help="With --markdown, show the full board inline instead of inside <details>.",
    )
    parser.add_argument(
        "--staged",
        action="store_true",
        default=False,
        help="Diff the index instead of HEAD, so staged changes appear.",
    )
    parser.add_argument(
        "--allow-unreachable-base",
        action="store_true",
        default=False,
        help="Exit 0 with a warning when the base cannot be resolved (for advisory hooks).",
    )
    parser.set_defaults(handler=cmd_tree_board)


def _add_declare_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the `declare` arguments: the path, its purpose and `--dry-run`."""
    parser.add_argument("path", metavar="PATH", help="File or folder (end with / for a folder).")
    parser.add_argument("purpose", metavar="PURPOSE", help="One line saying why the path exists.")
    add_dry_run_flag(parser, "writing the exceptions file")
    parser.set_defaults(handler=cmd_tree_declare)


def install_tree_verbs(
    tree_parser: argparse.ArgumentParser,
    add_tree_arguments: Callable[[argparse.ArgumentParser], None],
) -> None:
    """Add the `board` and `declare` verbs to *tree_parser* without breaking `rrt tree PATH`.

    The verbs are real subparsers, so help, docs and shell completion list
    them. Parsing is routed by the first token: a verb runs its own parser,
    and anything else runs a twin of *tree_parser* that has no verbs.

    Args:
        tree_parser: The parser of `rrt tree`, already holding its arguments.
        add_tree_arguments: Adds every `rrt tree` argument and default to a
            parser. It builds the verb-free twin.
    """
    verbs = tree_parser.add_subparsers(
        dest="tree_action", metavar="[VERB]", required=False, title="Verbs", prog=tree_parser.prog
    )
    add_tree_board_arguments(
        verbs.add_parser("board", help="Compare the working tree against a base.")
    )
    declare_parser = verbs.add_parser(
        "declare", help=f"Declare a root file or folder in {GATES_DEFAULT}."
    )
    _add_declare_arguments(declare_parser)
    twin: list[argparse.ArgumentParser] = []

    def route(
        args: Sequence[str] | None = None, namespace: argparse.Namespace | None = None
    ) -> tuple[argparse.Namespace, list[str]]:
        tokens = list(sys.argv[1:] if args is None else args)
        target = namespace if namespace is not None else argparse.Namespace()
        if tokens and tokens[0] in TREE_VERBS:
            target.tree_action = tokens[0]
            return verbs.choices[tokens[0]].parse_known_args(tokens[1:], target)
        if any(token in ("-h", "--help") for token in tokens):
            return type(tree_parser).parse_known_args(tree_parser, ["--help"], target)
        if not twin:
            twin.append(_build_twin(tree_parser, add_tree_arguments))
        return twin[0].parse_known_args(tokens, target)

    tree_parser.__dict__["parse_known_args"] = route


def _build_twin(
    tree_parser: argparse.ArgumentParser,
    add_tree_arguments: Callable[[argparse.ArgumentParser], None],
) -> argparse.ArgumentParser:
    """Build the verb-free copy of *tree_parser* that parses `rrt tree PATH ...`."""
    twin = type(tree_parser)(
        prog=tree_parser.prog,
        description=tree_parser.description,
        epilog=tree_parser.epilog,
        formatter_class=tree_parser.formatter_class,
    )
    add_tree_arguments(twin)
    twin.set_defaults(tree_action=None)
    return twin

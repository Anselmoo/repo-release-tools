"""The `rrt tree` verbs: `declare` writes the exceptions file, `board` is reserved.

`rrt tree declare <path> "<purpose>"` records one root file or folder in
`.rrt/gates.toml`. The file is hash-ordered and written atomically, only when
its content changes, so two branches that declare different paths merge
cleanly. A path inside the architecture root is refused, because the
architecture model decides there.

`rrt tree` already takes an optional positional PATH, so the verbs are not a
plain subparser. When the first token is a verb, its own parser runs.
Otherwise a twin parser without verbs parses the line, so `rrt tree src`
and `rrt tree ./board` keep selecting a directory.

rrt:docs-exempt — published through the `rrt tree` topic doc in commands/tree.py.
"""

from __future__ import annotations

import argparse
import posixpath
import sys
import unicodedata
from collections.abc import Callable, Sequence
from pathlib import Path, PurePath

from repo_release_tools.architecture.core import arch_root_prefix
from repo_release_tools.commands._cli_shared import add_dry_run_flag
from repo_release_tools.config import ArchitectureConfig, is_missing_tool_rrt_error, load_config
from repo_release_tools.state import GATES_DEFAULT, gates_path, read_gates, write_gates
from repo_release_tools.ui import DryRunPrinter
from repo_release_tools.workflow import git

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


def cmd_tree_board(args: argparse.Namespace) -> int:
    """Reserve `rrt tree board`; it reports that the board is not available yet."""
    return _fail(DryRunPrinter(False), "rrt tree board is not available yet")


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
    verbs.add_parser("board", help="Compare the working tree against a base.").set_defaults(
        handler=cmd_tree_board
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

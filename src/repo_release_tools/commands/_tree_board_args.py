"""The `rrt tree board` flags, kept apart so `rrt-hooks` can build its parser cheaply.

`rrt-hooks tree-board` must declare the same flags as `rrt tree board`, before
it parses a single token. Importing them from `commands/tree_board.py` pulls
in the board engine, the renderers and the config loader for every hook run.
This module imports only the shared `--json` flag helper, so the hook path
loads the engine only when the `tree-board` hook really runs.

rrt:docs-exempt — published through the `rrt tree` topic doc in commands/tree.py.
"""

from __future__ import annotations

import argparse

from repo_release_tools.commands._check_fix import add_json_flag


def add_tree_board_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the `board` flags to *parser*. The caller sets the handler.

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

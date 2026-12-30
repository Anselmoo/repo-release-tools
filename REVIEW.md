# Rules for the pull request review

Read by [pr-review-gate](https://github.com/Anselmoo/pr-review-gate) from the default branch.

- Every command that changes files accepts `--dry-run`, and a dry run writes nothing.
- With `--json`, stdout holds valid JSON on every path, errors included.
- The CLI, `rrt-hooks` and the MCP tools agree, except where the internal contracts below name a difference. A change to one of them usually needs the others.
- Exit codes and output follow `docs/src/content/docs/reference/internal-contracts.mdx`.
- File names under `.rrt/` come from `state.py`. No other module defines its own.
- Output goes through `repo_release_tools.ui`, not through a bare `print()`.
- The CLI gets no new runtime dependency.
- Module docstrings under `commands/`, `workflow/`, `integrations/` and `eol/` are published on the docs site. A changed behavior needs a changed docstring.
- `[Unreleased]` in `CHANGELOG.md` is written by a hook. Do not ask for manual edits.
- Style, formatting and coverage are checked by CI. Do not report them.

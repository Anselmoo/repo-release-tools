"""GitHub Action documentation for repo-release-tools."""

from __future__ import annotations

GITHUB_ACTION_DOC = """# GitHub Action

Use the GitHub Action when you want CI to enforce the same policy that
`rrt-hooks` can enforce locally.

## Overview

The composite Action runs `rrt-hooks` checks inside a GitHub Actions job. It
validates branch names, Conventional Commit subjects, and changelog policy.
Optional inputs add doctor, release-health, folder, and artifact checks. Reach
for it when CI has to be the gate, not just the contributor's machine.

## Minimal workflow

```yaml
- uses: actions/checkout@v6
  with:
    fetch-depth: 0

- uses: Anselmoo/repo-release-tools@v2.3.0
  with:
    check-branch-name: "true"
    check-commit-subject: "true"
    check-changelog: "true"
```

`fetch-depth: 0` is required because changelog and commit-subject checks use
`git log` and commit metadata. A shallow checkout makes those checks flaky at
best and misleading at worst — tiny chaos gremlin, large confusion.

## What it checks

- branch naming
- Conventional Commit subjects
- changelog policy
- optional clean-worktree enforcement
- optional `rrt doctor` core automation checks
- optional `rrt release check` release-target validation
- optional folder structure validation (`check-folder`)
- optional artifact hash integrity (`check-artifacts`)
- optional tree lock and docs map checks (`check-tree`, `check-docs-map`)
- optional arrivals board for the branch (`check-tree-board`)

It can also plan a release (`release-plan`), so that later jobs know what to publish.

## Changelog strategy: use `auto` unless you have a reason not to

`changelog-strategy` controls how CI decides whether a changelog is valid.

| Strategy | When to use it | What passes |
|---|---|---|
| `auto` *(default)* | most repositories | follows `changelog_workflow` from repo config |
| `per-commit` | every changelog-relevant commit must touch `CHANGELOG.md` | `CHANGELOG.md` appears in the commit's changed files |
| `unreleased` | you maintain `[Unreleased]` continuously, often via hooks | `## [Unreleased]` is non-empty |
| `release-only` | changelog is generated or reviewed only when cutting a release | check is skipped during normal CI |

### How `auto` resolves

| `changelog_workflow` | Action behavior when `changelog-strategy: auto` |
|---|---|
| `incremental` *(default)* | resolves to `per-commit` |
| `squash` | resolves to `release-only` |
| not configured | resolves to `per-commit` |

Use an explicit override only when you want CI to be stricter or looser than
the repo default. A common example is pairing local `rrt-update-unreleased`
hooks with CI `changelog-strategy: "unreleased"`.

## Examples

### Default CI setup

```yaml
- uses: Anselmoo/repo-release-tools@v2.3.0
  with:
    check-changelog: "true"
    changelog-strategy: "auto"
```

### Hook-managed `[Unreleased]` workflow

```yaml
- uses: Anselmoo/repo-release-tools@v2.3.0
  with:
    check-changelog: "true"
    changelog-strategy: "unreleased"
```

### Release-time changelog workflow

```yaml
- uses: Anselmoo/repo-release-tools@v2.3.0
  with:
    check-changelog: "true"
    changelog-strategy: "release-only"
```

### Release workflow that follows the plan

```yaml
on:
  push:
    tags: ["v*.*.*"]

jobs:
  plan:
    runs-on: ubuntu-latest
    outputs:
      release-plan: ${{ steps.rrt.outputs.release-plan }}
      oci-tags: ${{ steps.rrt.outputs.oci-tags }}
    steps:
      - uses: actions/checkout@v6
        with:
          fetch-depth: 0
      - uses: Anselmoo/repo-release-tools@v2.3.0
        id: rrt
        with:
          release-plan: "true"

  docker:
    needs: plan
    if: fromJSON(needs.plan.outputs.release-plan).publish
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v6
      - uses: docker/build-push-action@v7
        with:
          push: true
          tags: ${{ needs.plan.outputs.oci-tags }}
```

A failed plan job skips every job that needs it, so a wrong tag publishes nothing.

## Inputs

| Input | Default | Description |
|---|---|---|
| `check-branch-name` | `"true"` | Validate branch naming convention |
| `check-commit-subject` | `"true"` | Validate Conventional Commit subject |
| `check-changelog` | `"true"` | Validate changelog policy for changelog-relevant commits |
| `changelog-strategy` | `"auto"` | `auto` / `incremental` / `per-commit` / `unreleased` / `release-only` |
| `changelog-file` | `"CHANGELOG.md"` | Path to changelog file |
| `check-dirty-tree` | `"false"` | Fail when generated files leave the work tree dirty |
| `check-doctor` | `"false"` | Run `rrt doctor` core automation checks |
| `check-release-health` | `"false"` | Run `rrt release check` for version targets, pin targets, and changelog files |
| `check-folder` | `"false"` | Fail if the repository folder structure violates `[tool.rrt.folders]` config |
| `check-artifacts` | `"false"` | Fail if generated artifact hashes disagree with `.rrt/artifacts.lock.toml` |
| `check-tree` | `"false"` | Fail if the tracked paths disagree with `.rrt/tree.lock.toml` |
| `check-tree-board` | `"false"` | Fail if the branch adds, removes or renames an undeclared or misplaced file |
| `check-docs-map` | `"false"` | Fail if an `rrt docs map` block differs from its target file |
| `release-plan` | `"false"` | Run `rrt release plan` and set the release outputs |
| `release-tag` | — | Tag for `release-plan`; the pushed tag, else the tag of the current version |
| `release-group` | — | Version group for `release-plan`; the default group when unset |
| `branch-name` | — | Override the branch name to validate |
| `branch-ref-type` | — | Override branch ref type detection |
| `commit-subject` | — | Override the commit subject to validate |

`check-dirty-tree` defaults to `"false"` because GitHub Actions checkouts are
normally clean already. Turn it on when a workflow generates files and you want
the job to assert that nothing was left uncommitted.

`check-doctor` runs `rrt doctor`, which verifies core automation wiring such as
hook and CI integration surfaces.

`check-release-health` runs `rrt release check`, which verifies that version
targets, pin targets, and changelog files in repo config are reachable and
well-formed. It is the better release gate when your repository relies on
config-driven version updates.

`check-folder` runs `rrt-hooks folder-check`, which validates the repository
directory layout against the `[tool.rrt.folders]` configuration. Use it to
enforce a consistent project structure across contributors and CI environments.

`check-artifacts` runs `rrt-hooks artifacts-check`, which compares generated
artifact hashes against the committed `.rrt/artifacts.lock.toml`. It detects
artifacts that were regenerated but not re-snapshotted, or vice versa.

`check-tree` runs `rrt-hooks tree-check`, which compares the git-tracked paths
with the committed `.rrt/tree.lock.toml`. It lists each added and removed path.
Fix a failure with `rrt tree --snapshot`.

`check-tree-board` runs `rrt-hooks tree-board --strict --markdown`. It lists what the
branch adds, removes or renames, and writes the board with one fix per row to the
job summary. See "Tree board in CI" below for the checkout it needs.

`check-docs-map` runs `rrt-hooks docs-map-check`, which compares each generated
docs map block with the block stored in its target file. No lock file is read.
Fix a failure with `rrt docs map`.

`release-plan` runs `rrt release plan --github-output`. On a tag it adds `--strict`,
so a tag that differs from the version files fails the step. On any other ref the plan
is a preview.

## Tree board in CI

`check-tree-board` compares the branch with its base commit, so the job needs
the full history. Check out with `fetch-depth: 0`, as in the minimal workflow.
A shallow clone cannot reach the base. The step then fails with
`base-unreachable`, and the job summary names the `git fetch` that cures it.

On GitLab, run `rrt tree board --markdown` in a merge request pipeline and post
the note yourself. The snippet posts a new note on each run. A tool can find an
earlier note by its first line, which starts with `rrt board:`. Set `GIT_DEPTH`
to `0` for the same reason as above.

The board picks its base from the CI variables. On GitLab it prefers
`CI_MERGE_REQUEST_TARGET_BRANCH_SHA`, which only merged-results and merge-train
pipelines set. Otherwise it uses `CI_MERGE_REQUEST_DIFF_BASE_SHA`. If the chosen
variable is set but its commit is missing, the board reports `base-unreachable`
and never tries the next source.

```yaml
tree-board:
  rules:
    - if: $CI_PIPELINE_SOURCE == "merge_request_event"
  variables:
    GIT_DEPTH: "0"
  script:
    - status=0
    - uvx --from repo-release-tools rrt tree board --markdown --strict > tree-board.md || status=$?
    - >
      curl --fail --request POST --header "PRIVATE-TOKEN: $NOTE_TOKEN"
      --data-urlencode "body@tree-board.md"
      "$CI_API_V4_URL/projects/$CI_PROJECT_ID/merge_requests/$CI_MERGE_REQUEST_IID/notes"
    - exit $status
```

## Outputs

| Output | Description |
|---|---|
| `detected-version` | Published version for this run, printed by `rrt ci-version compute` |
| `changelog-status` | `clean`, `dirty`, or `missing` for the `[Unreleased]` section |
| `health-summary` | JSON object summarising the policy check results |
| `release-plan` | One-line JSON object of `rrt release plan` |
| `oci-tags` | Full image references to push, one per line |
| `move-latest` | `true` when the image tag `latest` moves |
| `mcp-registry-publish` | `true` when the version goes to the MCP Registry |
| `mcpb-version` | Version of the `.mcpb` bundle, or empty |
| `is-prerelease` | `true` for a pre-release or a dev build |

The last six outputs are empty unless `release-plan` is `"true"`. The JSON object also
holds the channel and the reason for each destination that is left out.

`detected-version` follows the `rrt ci-version compute` rules. A `v*` tag build
yields the tag without its leading `v`. A `main` build yields
`{base}.dev{run_id}{run_attempt:02d}`. Any other ref yields the configured base
version. The output is empty when no version target can be read.

## Caveats

- `fetch-depth: 0` is required. Shallow checkouts break the changelog and
  commit-subject checks.
- Tag-triggered workflows skip branch-name validation automatically.
- The action installs `repo-release-tools` from the action checkout, not from
  the consumer repository.
- `changelog-strategy` defaults to `auto`, so CI can follow repository config
  instead of forcing one changelog policy everywhere.
- Only `check-branch-name`, `check-commit-subject` and `check-changelog`
  default to `"true"`. Every other check is opt-in, including dirty-tree,
  doctor, release-health, eol, docs, folder, artifacts, tree, tree board and
  docs map.
- The version pin in each example tracks the current release. Pin the tag you
  actually want.

## Related docs

- [publish-snapshot Action](/repo-release-tools/publish-snapshot-action/) for
  publishing a snapshot to a mirror remote
- [publish-review Action](/repo-release-tools/publish-review-action/) for
  approving what such a snapshot makes public
- [Hooks](/repo-release-tools/commands/hooks/) for running the same checks
  locally
- [`rrt doctor`](/repo-release-tools/commands/doctor/) for the checks behind
  `check-doctor`
- [`rrt branch`](/repo-release-tools/commands/branch/) for the naming
  convention CI validates
"""

GITHUB_ACTION_PUBLISH_SNAPSHOT_DOC = """# publish-snapshot Action

A dedicated composite Action for `rrt git publish-snapshot`. It publishes a
snapshot of tracked content to a secondary remote, such as a public downstream
mirror of a privately developed repository.

## Overview

Use this Action to refresh a public mirror from a private repository. It
force-pushes one commit with no history to the remote named by `target`.
The remote, branch, message and path lists come from a
`[tool.rrt.publish_targets.<name>]` config entry. With `history = "keep"` it adds
one commit to the mirror instead and keeps what is there.

It is deliberately **not** part of the main `repo-release-tools` Action.
That action is a set of read-only, idempotent policy checks meant to run on
every PR. `publish-snapshot` is destructive and belongs on a different
trigger. Use push-to-main, a schedule, or `workflow_dispatch`. Keeping it in
its own composite action isolates that risk profile.

A target with `require_approval = true` also needs the approval of a person.
See the publish-review Action for the setup with a review job.

## Choose what becomes public

```toml
[tool.rrt.publish_targets.public-preview]
remote = "https://github.com/acme/mirror"
include = ["src/", "docs/**/*.md", "README.md", "LICENSE"]
exclude = ["src/internal/**"]
history = "keep"
```

With `include`, a new file stays private until somebody names it. In `include` a
`*` stays inside one folder and `**` crosses folders. `docs/` means everything
below that folder. `exclude` still applies on top. Its `*` also crosses folders.

| `history` | What the mirror gets |
|---|---|
| `replace` *(default)* | One commit without history, by force-push |
| `keep` | One new commit on top of its history; refused when the mirror moved |

A `keep` commit names its source in the trailer `Rrt-Source-Commit`. The default
message is then `Update snapshot`. `rrt git backport-from-target` leaves out every
commit that `publish-snapshot` made, so it lists only work done on the mirror.

## Examples

```yaml
name: Refresh public mirror

on:
  push:
    branches: [main]
  workflow_dispatch: {}

jobs:
  publish-snapshot:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v6
        with:
          fetch-depth: 0

      - uses: Anselmoo/repo-release-tools/actions/publish-snapshot@v2.3.0
        with:
          target: public-preview
          confirm: "true"
```

## Inputs

| Input | Default | Description |
|---|---|---|
| `target` | — (required) | Named `[tool.rrt.publish_targets.<name>]` entry with the remote, branch, message, path lists and history mode |
| `confirm` | `"false"` | Set `"true"` to actually force-push; otherwise this only previews with `--dry-run` |
| `tree` | `""` | Finished tree or commit to publish instead of a snapshot of `HEAD`; needs `require_approval = true` |
| `expect-digest` | `""` | Digest from the publish-review Action; another result now is refused |
| `github-token` | `${{ github.token }}` | Reads the approvals of the run; needs `actions: read` |
| `python-version` | `"3.12"` | Python version used to run repo-release-tools |
| `working-directory` | `"."` | Repository path to install and run repo-release-tools from |

## Caveats

With `history = "keep"`, a file that was public once stays in the history of the
mirror. Leaving it out later removes it from the newest commit only. The public
trailer shows the ID of a private commit, which tells nothing about its content.

Force-pushing does not immediately purge old objects on the remote host.
They can remain fetchable by direct SHA until the host runs garbage
collection. If secrets were ever committed, run `git filter-repo` or the BFG
Repo-Cleaner first. This action only controls what is visible going forward.
Clones or forks made before the force-push retain the old history locally,
which is outside this tool's control. Always run with `confirm: "false"`
(the default) first and inspect the dry-run output before flipping it on.

The job needs a Git identity, for example through `GIT_AUTHOR_NAME`,
`GIT_AUTHOR_EMAIL`, `GIT_COMMITTER_NAME` and `GIT_COMMITTER_EMAIL`.

## Related docs

- [publish-review Action](/repo-release-tools/publish-review-action/) for the
  review and the approval before a publish
- [GitHub Action](/repo-release-tools/action/) for the read-only policy checks
  that run on every PR
- [rrt CLI](/repo-release-tools/commands/rrt-cli/) for the underlying
  `rrt git publish-snapshot` command
"""

GITHUB_ACTION_PUBLISH_REVIEW_DOC = r"""# publish-review Action

A composite Action for `rrt git publish-review`. It shows what a publish would
make public, before `publish-snapshot` pushes it.

## Overview

A publish target with `require_approval = true` has a gate. New files, matches
of a content rule and files no rule could read need the approval of a person.
Changes to files that are public already pass without one, unless the target sets
`require_approval_for_changes = true`.

This Action compares the snapshot with the mirror and uploads a review page.
It passes a digest to the publish job. The publish is refused when the result
is another one by then. A missing approval does not fail the Action. An
unreadable mirror or a broken configuration does.

## Configure the target

```toml
[tool.rrt.publish_targets.mirror]
remote = "https://github.com/acme/mirror"
exclude = ["internal/**", "pyproject.toml"]
require_approval = true
approval_sources = ["note", "github"]

[[tool.rrt.publish_targets.mirror.content_rules]]
name = "internal-host"
pattern = "corp\\.example"
```

Rules search text line by line. They also search file paths, the commit message
and the commit identity. They look inside zip and tar archives, wheels, office
files, notebooks and the metadata of images and PDF files too. An
archive, image or PDF file still counts as not checked, so a person looks at a new one. The review prints a ready `exceptions` block for each
finding. Paste it into the configuration to accept that finding for good.

`approval_sources` names what counts as an approval:

| Source | Approval |
|---|---|
| `note` *(default)* | A person confirms the digest in a terminal; a Git note records it |
| `github` | A person approves the environment named in `approval_environment` |
| `gitlab` | A person starts a manual job on a protected branch |

Once one target has the gate, `--remote` without a target is refused in this
repository. So is a target without a gate that goes to the same mirror, whatever
its branch. Give that target the gate as well.

### Approve every change

```toml
require_approval = true
require_approval_for_changes = true
```

Every changed file then waits for an approval as well, also without a finding. The
review page shows its difference to the mirror. With `--file` the approval counts
for that difference only. It ends when the file on either side changes. A changed file
with a finding needs one more approval after the publish, unless you add an exception. A removed
file needs no approval, because nothing becomes public with it.

### Keep the rules private

The names in an exclude list or a rule can tell something themselves. Move them to a
file of their own when `pyproject.toml` is public:

```toml
[tool.rrt.publish_targets.mirror]
remote = "https://github.com/acme/mirror"
require_approval = true
rules_file = "private/publish-rules.toml"
```

```toml
# private/publish-rules.toml
exclude = ["internal/**"]

[[content_rules]]
name = "internal-host"
pattern = "corp\\.example"
```

The file takes `include`, `exclude`, `content_rules` and `exceptions`. None of them may
stay in the public table then. Every target leaves the file out by itself, so it needs
no exclude. A finished tree that holds the committed version is refused, also under another path.
An older version is not recognized, so look at new files in a tree.
Only its path stays visible in the public configuration.

Commit the file in the private repository. An untracked file or a wrong path stops the
publish of every target, because rrt could not leave the file out then. A file with an
error stops its own target only. A changed file ends the approval of the whole result.
Other commands do not read the file, so they also work in a clone of the mirror.

The preview, error messages and the review page can show names from the file. Keep the
logs and artifacts of the review private too.

## Examples

### Approve in a terminal

```bash
rrt git publish-review mirror                  # writes the page, exits 1
rrt git publish-review mirror --approve HEAD   # asks for the digest
rrt git publish-snapshot mirror --yes-i-know-this-overwrites-remote-history
```

The approval is a Git note on the commit. Share it to use it elsewhere, for
example in CI:

```bash
git push origin refs/notes/rrt/publish-approvals
git fetch origin refs/notes/rrt/publish-approvals:refs/notes/rrt/publish-approvals
```

### Approve single files

```bash
rrt git publish-review mirror --approve HEAD --file docs/new.md --file logo.png
```

This records the named files instead of the whole result. Such an approval counts
in later commits as well. It ends when the content of the file changes or a rule finds something else in it.
`<message>` and `<identity>` stand for findings in the commit message and identity.

### Publish a finished tree

A build step may prepare the public files itself. Commit its result, for example on
a branch `build/mirror`. Then review and publish that tree:

```bash
rrt git publish-review mirror --tree build/mirror --approve HEAD
rrt git publish-snapshot mirror --tree build/mirror \
  --yes-i-know-this-overwrites-remote-history
```

The mirror gets exactly this tree, without `include` and `exclude`. The message and
identity come from the reviewed commit, and the history of that commit stays private.
A tree always needs an approval, also one without a new file. `<tree>` stands for the
tree with its message and identity when you approve with `--file`. Without `require_approval` the publish is refused.
Uncommitted changes block it too, because the rules are read from the checkout.

With `history = "keep"` the message also gets the `Rrt-Source-Commit` trailer. It names
`HEAD`, not the reviewed commit. Both Actions take the tree as their `tree` input.

### Review what another tool pushes

```bash
rrt git publish-review mirror --commit HEAD   # one commit against its parent
```

`--commit` does not read the mirror. Push only after exit code 0, and push exactly
what was reviewed. rrt does not publish a single commit itself. The review shows a changed file as
the difference to the parent. The approval of such a file counts for this commit
only, never for a snapshot that would publish the whole file.

### Approve on GitHub

Create an environment named `publish`. Add required reviewers and restrict it to
the default branch. Store the mirror token there as `MIRROR_TOKEN`.

```yaml
name: Refresh public mirror

on:
  push:
    branches: [main]

permissions:
  contents: read
  actions: read

concurrency:
  group: publish-mirror

env:
  GIT_AUTHOR_NAME: Mirror Bot
  GIT_AUTHOR_EMAIL: mirror@example.com
  GIT_COMMITTER_NAME: Mirror Bot
  GIT_COMMITTER_EMAIL: mirror@example.com

jobs:
  review:
    runs-on: ubuntu-latest
    outputs:
      digest: ${{ steps.review.outputs.digest }}
    steps:
      - uses: actions/checkout@v6
        with:
          persist-credentials: false
      - uses: Anselmoo/repo-release-tools/actions/publish-review@v2.3.0
        id: review
        with:
          target: mirror

  publish:
    needs: review
    runs-on: ubuntu-latest
    environment: publish
    steps:
      - uses: actions/checkout@v6
        with:
          persist-credentials: false
      - name: Use the mirror token
        env:
          MIRROR_TOKEN: ${{ secrets.MIRROR_TOKEN }}
        run: |
          git config --global \
            url."https://x-access-token:${MIRROR_TOKEN}@github.com/acme/mirror".insteadOf \
            "https://github.com/acme/mirror"
      - uses: Anselmoo/repo-release-tools/actions/publish-snapshot@v2.3.0
        with:
          target: mirror
          confirm: "true"
          expect-digest: ${{ needs.review.outputs.digest }}
```

Read the page in the artifacts of the run, then approve the `publish` job. With
this workflow a person approves every publish, also one with nothing new.

To skip the question then, give the job another environment:

```yaml
    environment: ${{ needs.review.outputs.needs-approval == 'true' && 'publish' || 'publish-clean' }}
```

Hand `needs-approval` over as a second job output. `publish-clean` needs the
token too, and it has no reviewers. Restrict it to the default branch.

### Approve on GitLab

Set `approval_sources = ["gitlab"]` and protect the default branch. Store
`MIRROR_TOKEN` as a masked and protected variable.

```yaml
variables:
  GIT_AUTHOR_NAME: Mirror Bot
  GIT_AUTHOR_EMAIL: mirror@example.com
  GIT_COMMITTER_NAME: Mirror Bot
  GIT_COMMITTER_EMAIL: mirror@example.com

publish-review:
  stage: test
  image: ghcr.io/astral-sh/uv:python3.12-bookworm
  rules:
    - if: $CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH
  script:
    - mkdir -p review && echo "/review/" >> .git/info/exclude
    - status=0
    - uvx --from repo-release-tools rrt git publish-review mirror --json
      --output review/page.html > review/result.json || status=$?
    - test "$status" -le 1
    - python3 -c 'import json; print("REVIEW_DIGEST=" + json.load(open("review/result.json"))["digest"])'
      > review/digest.env
  artifacts:
    access: developer
    expire_in: 7 days
    paths: [review/page.html]
    reports:
      dotenv: review/digest.env

publish-mirror:
  stage: deploy
  image: ghcr.io/astral-sh/uv:python3.12-bookworm
  needs: [publish-review]
  rules:
    - if: $CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH
      when: manual
  script:
    - git config --global
      url."https://oauth2:${MIRROR_TOKEN}@gitlab.com/acme/mirror".insteadOf
      "https://gitlab.com/acme/mirror"
    - uvx --from repo-release-tools rrt git publish-snapshot mirror
      --yes-i-know-this-overwrites-remote-history --expect-digest "$REVIEW_DIGEST"
```

The JSON has no matched text, but the page has. Keep the page out of job logs.

## Inputs

| Input | Default | Description |
|---|---|---|
| `target` | — (required) | Named `[tool.rrt.publish_targets.<name>]` entry to review |
| `tree` | `""` | Finished tree or commit to review instead of a snapshot of `HEAD` |
| `python-version` | `"3.12"` | Python version used to run repo-release-tools |
| `working-directory` | `"."` | Repository path to run repo-release-tools in |

## Outputs

| Output | Description |
|---|---|
| `digest` | Digest of the result, for `expect-digest` of publish-snapshot |
| `needs-approval` | `"true"` when a needed approval is missing |
| `page` | Path of the review page on the runner |

## Caveats

What an approval covers:

- Without `--file` it counts for one commit, one target and one result. A new commit, a moved
  mirror or a changed rule needs a new review.
- An approval on GitHub or GitLab belongs to the run, not to the digest. Only
  `expect-digest` ties the two together, so without it no CI approval counts.
- Notes count in CI only when `approval_sources` lists `note`.
- It covers the commit identity, because that becomes public. Both CI jobs need
  the same Git identity. So does a CI job that uses a note from your terminal.
- A new commit message alone needs no approval. The rules do search it.
- Binary files, submodules and git-lfs pointers count as not checked. A new or
  changed one always needs approval.
- Submodule content and git-lfs objects are not in the review.

What it does not protect against:

- The gate is as trustworthy as the source branch. Whoever can change the
  configuration there can switch it off. Protect the branch.
- Protect the workflow file as well. After the approval any job of that run
  could publish.
- A note is no proof against a program with a shell. An agent that can open a
  terminal can also answer the question. Use `github` or `gitlab` against that.
- The `gitlab` source trusts the variables of the runner. It sends no request.
- On GitHub, administrators can bypass the reviewers unless the environment
  forbids it.

What the platforms need:

- Required reviewers on GitHub Free, Pro and Team exist only for public
  repositories. The `github` source works on github.com only.
- Naming the persons who may start the GitLab job needs Premium.
- Two targets with the `github` source need different values for
  `approval_environment`.

What becomes public by the way:

- The configuration with its rules is part of the snapshot unless you exclude
  its file or use `rules_file`.
- The review page quotes findings. Artifacts of a public source repository can
  be downloaded by everyone. The Action deletes the page after 7 days.

## Related docs

- [publish-snapshot Action](/repo-release-tools/publish-snapshot-action/) for
  the publish itself
- [`rrt git`](/repo-release-tools/commands/git_cmd/) for the commands behind
  both Actions
"""

# Ordered source-owned topic docs for docs generation.
SOURCE_OWNED_TOPIC_DOCS: tuple[tuple[str, str], ...] = (
    ("action", GITHUB_ACTION_DOC),
    ("publish-snapshot-action", GITHUB_ACTION_PUBLISH_SNAPSHOT_DOC),
    ("publish-review-action", GITHUB_ACTION_PUBLISH_REVIEW_DOC),
)

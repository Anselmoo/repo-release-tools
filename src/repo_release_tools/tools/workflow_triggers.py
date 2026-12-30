"""Find the GitHub Actions jobs that a release starts.

The input is the text of the workflow files, the tag and whether the version is a
pre-release. Two things are assumed to happen: the tag is pushed, and a GitHub release
for it is published. Everything here works on text only.

The answer is a best effort. A workflow that cannot be read is reported with the
status ``unknown`` and is never left out. Conditions are shown, not evaluated.

The rules follow the GitHub documentation, "Events that trigger workflows" and
"Workflow syntax for GitHub Actions":

- ``push`` with neither tag nor branch filters runs for a tag, with only branch filters
  it does not. Path filters are not evaluated for tags.
- ``release`` activity ``created`` does not fire for a draft, and ``prereleased`` does
  not fire for a pre-release that was a draft. ``published`` fires for both.
- ``workflow_run`` runs whatever the result of the first workflow was, and chains at
  most three levels.
- A job is skipped when a job that it needs was skipped, unless it has its own ``if``.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Literal

from repo_release_tools.tools.workflow_yaml import (
    Node,
    WorkflowSyntaxError,
    is_mapping,
    is_null,
    read_document,
    read_mapping,
    read_scalar,
    read_strings,
)

JobStatus = Literal["starts", "conditional", "unknown"]

WORKFLOW_DIR = ".github/workflows"
UNKNOWN_EFFECT = "unknown"
OTHER_EFFECT = "other"
PACKAGE_UPLOAD = "package upload"

#: Text in a job that shows what it does, per effect.
_EFFECT_MARKERS: dict[str, re.Pattern[str]] = {
    PACKAGE_UPLOAD: re.compile(
        r"pypa/gh-action-pypi-publish|JS-DevTools/npm-publish|changesets/action"
        r"|rubygems/release-gem|katyo/publish-crates|\bsemantic-release\b"
        r"|\b(?:twine\s+upload|gem\s+push|nuget\s+push|helm\s+push)\b"
        r"|\b(?:uv|poetry|flit|hatch|pdm|cargo|npm|pnpm|yarn|bun|deno|jsr|lerna|vsce|ovsx"
        r"|mcp-publisher)[ \t]+(?:npm[ \t]+|-\S+[ \t]+(?:[^-\s]\S*[ \t]+)?)*"
        r"publish\b(?!.*--dry-run)"
        r"|\bmvnw?[ \t].*\bdeploy\b|\bgradlew?[ \t].*\bpublish(?!\w*ToMavenLocal)"
    ),
    "image push": re.compile(
        r"\b(?:docker|podman|buildah|crane)\s+(?:image\s+)?push\b|\bdocker[ \t].*[ \t]--push\b"
        r"|\bskopeo\s+copy\b|redhat-actions/push-to-registry"
        r"|docker/(?:build-push|bake)-action@(?=[\s\S]*^\s*push:\s*(?!['\"]?false\b)\S)",
        re.MULTILINE,
    ),
    "github release": re.compile(
        r"softprops/action-gh-release|ncipollo/release-action|actions/create-release"
        r"|goreleaser/goreleaser-action|release-drafter/release-drafter"
        r"|googleapis/release-please-action|\bsemantic-release\b"
        r"|\bgh\s+release\s+(?:create|upload|edit)\b"
    ),
    "docs deploy": re.compile(
        r"actions/deploy-pages|peaceiris/actions-gh-pages|JamesIves/github-pages-deploy-action"
        r"|\bmkdocs\s+gh-deploy\b|\bmike\s+deploy\b|\bgh-pages\s+-d\b"
    ),
}
#: An alias such as ``steps: *steps`` hides what a job does.
_ALIAS = re.compile(r"^\s*(?:-\s+)?(?:[\w-]+:\s+)?\*[\w-]+\s*(?:#.*)?$", re.MULTILINE)

_RELEASE_TYPES = frozenset(
    {"published", "unpublished", "created", "edited", "deleted", "prereleased", "released"}
)
_PUSH_FILTERS = frozenset(
    {"tags", "tags-ignore", "branches", "branches-ignore", "paths", "paths-ignore"}
)
#: Events that a release job can cause, for example with a deployment.
_FOLLOW_UPS = frozenset({"deployment", "deployment_status", "page_build", "registry_package"})
#: Events that neither a tag nor a published release causes. ``workflow_dispatch`` and
#: ``repository_dispatch`` need somebody, or a job, to send them.
_UNRELATED = frozenset(
    {
        "branch_protection_rule",
        "check_run",
        "check_suite",
        "delete",
        "discussion",
        "discussion_comment",
        "fork",
        "gollum",
        "image_version",
        "issue_comment",
        "issues",
        "label",
        "merge_group",
        "milestone",
        "public",
        "pull_request",
        "pull_request_review",
        "pull_request_review_comment",
        "pull_request_target",
        "repository_dispatch",
        "schedule",
        "status",
        "watch",
        "workflow_call",
        "workflow_dispatch",
    }
)
_CHAIN_LEVELS = 3

_GLOB_TOKEN = re.compile(
    r"\\(?P<escaped>.)|(?P<stars>\*\*?)|(?P<quantifier>[?+])"
    r"|\[(?P<set>(?:[A-Za-z0-9](?:-[A-Za-z0-9])?)+)\]|(?P<literal>[^\\\[\]])",
    re.DOTALL,
)


@dataclass(frozen=True)
class ReleaseJob:
    """One job that a release starts or may start.

    Attributes:
        workflow: File name of the workflow, such as ``publish.yml``.
        job: Job id; ``caller / called`` for a job of a local reusable workflow.
            ``None`` when the workflow could not be read that far.
        name: Display name of the job, when it has one.
        effect: ``package upload``, ``image push``, ``github release``, ``docs deploy``,
            several of them joined by a comma, ``other`` when no known marker was found,
            or ``unknown`` when the steps cannot be seen.
        irreversible: Whether the effect cannot be undone; ``None`` when it is unknown.
        condition: Why the job may not run, or what could not be read.
        status: ``starts``, ``conditional`` or ``unknown``.
    """

    workflow: str
    job: str | None
    name: str | None
    effect: str
    irreversible: bool | None
    condition: str | None
    status: JobStatus


@dataclass(frozen=True)
class _Trigger:
    """How the release reaches a workflow or a job."""

    status: JobStatus
    condition: str | None = None

    def only_if(self, condition: str) -> _Trigger:
        """Return this trigger with one more condition; ``unknown`` stays unknown."""
        status: JobStatus = "unknown" if self.status == "unknown" else "conditional"
        parts = dict.fromkeys(filter(None, (self.condition, condition)))
        return _Trigger(status, "; ".join(parts))


_STARTS = _Trigger("starts")


def _merge(triggers: Iterable[_Trigger]) -> _Trigger | None:
    """Combine alternative triggers: one that starts wins, then one that is unknown."""
    found = list(dict.fromkeys(triggers))
    if not found or _STARTS in found:
        return _STARTS if found else None
    status: JobStatus = "conditional"
    if any(trigger.status == "unknown" for trigger in found):
        status = "unknown"
        found = [trigger for trigger in found if trigger.status == "unknown"]
    return _Trigger(status, " or ".join(filter(None, (t.condition for t in found))))


def _glob(pattern: str) -> re.Pattern[str]:
    """Compile a GitHub filter pattern.

    ``*`` matches anything but ``/``, ``**`` anything, ``[]`` one listed character.
    ``?`` and ``+`` repeat the character before them, unlike in a shell.

    Raises:
        WorkflowSyntaxError: For a form that the documentation does not describe.
    """
    regex = ""
    position = 0
    repeatable = False
    while position < len(pattern):
        token = _GLOB_TOKEN.match(pattern, position)
        if token is None or (token["quantifier"] and not repeatable):
            raise WorkflowSyntaxError(f"cannot read the pattern {pattern!r}")
        position = token.end()
        repeatable = not (token["stars"] or token["quantifier"])
        if token["stars"]:
            regex += ".*" if token["stars"] == "**" else "[^/]*"
        elif token["quantifier"]:
            regex += token["quantifier"]
        elif token["set"]:
            regex += f"[{token['set']}]"
        else:
            regex += re.escape(token["escaped"] or token["literal"])
    try:
        return re.compile(regex, re.DOTALL)
    except re.error:
        raise WorkflowSyntaxError(f"cannot read the pattern {pattern!r}") from None


def matches_filter(patterns: Sequence[str], ref: str) -> bool:
    """Return whether *ref* passes a filter; the last pattern that matches it decides.

    Args:
        patterns: Patterns in file order. A leading ``!`` excludes what it matches.
        ref: Tag, branch or workflow name.

    Raises:
        WorkflowSyntaxError: When a pattern holds an expression or cannot be read.

    Examples:
        >>> matches_filter(["v*", "!v*-rc*"], "v1.0.0-rc.1")
        False
    """
    included = False
    for pattern in patterns:
        if "${{" in pattern:
            raise WorkflowSyntaxError(f"the pattern {pattern!r} holds an expression")
        if _glob(pattern.removeprefix("!")).fullmatch(ref):
            included = not pattern.startswith("!")
    return included


def _checked_keys(node: Node, event: str, known: frozenset[str]) -> dict[str, Node]:
    """Return the filters of *event*; a filter that is not *known* is an error."""
    filters = read_mapping(node)
    for key in filters:
        if key not in known:
            raise WorkflowSyntaxError(f"{event} has an unknown filter {key!r}")
    return filters


def _push_trigger(node: Node, tag: str) -> _Trigger | None:
    """Decide whether the push of *tag* passes the filters of ``push``."""
    filters = _checked_keys(node, "push", _PUSH_FILTERS)
    if "tags" in filters and "tags-ignore" in filters:
        raise WorkflowSyntaxError("push has both tags and tags-ignore")
    if "tags" in filters:
        return _STARTS if matches_filter(read_strings(filters["tags"]), tag) else None
    if "tags-ignore" in filters:
        return None if matches_filter(read_strings(filters["tags-ignore"]), tag) else _STARTS
    return None if {"branches", "branches-ignore"} & set(filters) else _STARTS


def _release_trigger(node: Node, prerelease: bool | None) -> _Trigger | None:
    """Decide which activity types of ``release`` a published release fires."""
    filters = _checked_keys(node, "release", frozenset({"types"}))
    if "types" not in filters or is_null(filters["types"]):
        return _STARTS
    types = read_strings(filters["types"])
    for name in types:
        if name not in _RELEASE_TYPES:
            raise WorkflowSyntaxError(f"release has an unknown type {name!r}")
    fired = {
        "published": _STARTS,
        "released": _STARTS
        if prerelease is False
        else _Trigger("conditional", "only if the release is not marked as a pre-release"),
        "prereleased": _Trigger(
            "conditional", "only for a pre-release that was not a draft before"
        ),
        "created": _Trigger("conditional", "only if the release was not a draft before"),
    }
    return _merge(fired[name] for name in types if name in fired)


def _event_trigger(event: str, node: Node, tag: str, prerelease: bool | None) -> _Trigger | None:
    """Return how the release fires one event of ``on``, or ``None`` when it does not.

    ``workflow_run`` depends on the other workflows and is resolved by :func:`_chain`.
    """
    try:
        if event == "push":
            return _push_trigger(node, tag)
        if event == "release":
            return _release_trigger(node, prerelease)
    except WorkflowSyntaxError as exc:
        return _Trigger("unknown", str(exc))
    if event == "create":
        return _STARTS
    if event in _FOLLOW_UPS:
        return _Trigger("conditional", f"only if the release causes a {event} event")
    if event in _UNRELATED or event == "workflow_run":
        return None
    return _Trigger("unknown", f"unknown event {event!r}")


@dataclass(frozen=True)
class _Workflow:
    """One workflow file, as far as it can be read.

    Attributes:
        path: Path from the repository root.
        name: Name that ``workflow_run`` refers to; ``None`` when it cannot be read.
        events: Events of ``on`` with their unread filters.
        jobs: Job ids with their unread content; empty when they cannot be read.
        trigger_problem: Why the events cannot be read.
        jobs_problem: Why the jobs cannot be read.
    """

    path: str
    name: str | None = None
    events: Mapping[str, Node] = field(default_factory=dict)
    jobs: Mapping[str, Node] = field(default_factory=dict)
    trigger_problem: str | None = None
    jobs_problem: str | None = None

    @property
    def file(self) -> str:
        """The file name without the workflow folder."""
        return self.path.removeprefix(f"{WORKFLOW_DIR}/")

    def direct_trigger(self, tag: str, prerelease: bool | None) -> _Trigger | None:
        """Return how the tag or the published release itself starts this workflow."""
        if self.trigger_problem is not None:
            return _Trigger("unknown", self.trigger_problem)
        found = (_event_trigger(*item, tag, prerelease) for item in self.events.items())
        return _merge(filter(None, found))


def _read_name(path: str, node: Node) -> str | None:
    """Return the workflow name; its path when it has none, ``None`` when unreadable."""
    try:
        return path if is_null(node) else read_scalar(node)
    except WorkflowSyntaxError:
        return None


def _read_events(node: Node | None) -> dict[str, Node]:
    """Return the events of ``on`` in its scalar, list or mapping form."""
    if node is None:
        raise WorkflowSyntaxError("there is no `on` key")
    if is_mapping(node):
        return read_mapping(node)
    return dict.fromkeys(read_strings(node), Node())


def _read_workflow(path: str, text: str | None) -> _Workflow:
    """Read as much of one workflow file as possible and record what cannot be read."""
    if text is None:
        problem = "the file cannot be read"
        return _Workflow(path, trigger_problem=problem, jobs_problem=problem)
    try:
        keys = read_document(text)
    except WorkflowSyntaxError as exc:
        return _Workflow(path, trigger_problem=str(exc), jobs_problem=str(exc))
    workflow = _Workflow(path, name=_read_name(path, keys.get("name", Node())))
    try:
        workflow = replace(workflow, events=_read_events(keys.get("on")))
    except WorkflowSyntaxError as exc:
        workflow = replace(workflow, trigger_problem=str(exc))
    try:
        jobs = read_mapping(keys.get("jobs", Node()))
    except WorkflowSyntaxError as exc:
        return replace(workflow, jobs_problem=str(exc))
    return replace(workflow, jobs=jobs, jobs_problem=None if jobs else "it has no jobs")


@dataclass(frozen=True)
class _Follower:
    """The ``workflow_run`` event of one workflow.

    Attributes:
        patterns: Names of the workflows it waits for.
        filtered: Whether it also has a branch filter. GitHub does not document what
            that filter compares for a tag, so the result is a condition.
        unmatched: Whether a pattern names no workflow that can be read.
    """

    patterns: tuple[str, ...]
    filtered: bool
    unmatched: bool

    def after(self, workflow: _Workflow, trigger: _Trigger) -> _Trigger | None:
        """Return how this follower starts when *workflow* is started by *trigger*."""
        if workflow.name is None:
            text = f"it may run after {workflow.file}, whose name cannot be read"
            return _Trigger("unknown", text) if self.unmatched else None
        if not matches_filter(self.patterns, workflow.name):
            return None
        found = _STARTS
        if trigger.condition is not None:
            text = f"only after {workflow.name!r} ({trigger.condition})"
            found = _Trigger(trigger.status, text)
        return found.only_if("only if its branch filter fits") if self.filtered else found


def _read_follower(node: Node, names: Collection[str]) -> _Follower:
    """Read a ``workflow_run`` event.

    Args:
        node: Content of the event.
        names: Names of all workflows that can be read. A pattern that equals one of
            them is meant literally, as in ``Build (C++)``.
    """
    filters = _checked_keys(
        node, "workflow_run", frozenset({"workflows", "types", "branches", "branches-ignore"})
    )
    patterns = [
        re.sub(r"([*?+!\\\[\]])", r"\\\1", pattern) if pattern in names else pattern
        for pattern in read_strings(filters.get("workflows", Node()))
    ]
    unmatched = [
        pattern for pattern in patterns if not any(matches_filter([pattern], n) for n in names)
    ]
    return _Follower(
        patterns=tuple(patterns),
        filtered=bool({"branches", "branches-ignore"} & set(filters)),
        unmatched=bool(unmatched),
    )


def _chain(
    workflows: Sequence[_Workflow], tag: str, prerelease: bool | None
) -> dict[str, _Trigger]:
    """Return how each workflow is started, directly or by ``workflow_run``.

    Every round looks only at the workflows that the round before started, so the
    number of rounds is the number of levels that GitHub allows.
    """
    names = {workflow.name for workflow in workflows if workflow.name is not None}
    followers: dict[str, _Follower] = {}
    reached: dict[str, list[_Trigger]] = {workflow.path: [] for workflow in workflows}
    for workflow in workflows:
        direct = workflow.direct_trigger(tag, prerelease)
        reached[workflow.path] += [direct] if direct else []
        try:
            if "workflow_run" in workflow.events:
                node = workflow.events["workflow_run"]
                followers[workflow.path] = _read_follower(node, names)
        except WorkflowSyntaxError as exc:
            reached[workflow.path].append(_Trigger("unknown", str(exc)))
    level = {path: trigger for path, found in reached.items() if (trigger := _merge(found))}
    for _ in range(_CHAIN_LEVELS):
        started = [
            (workflow, level[workflow.path]) for workflow in workflows if workflow.path in level
        ]
        level = {
            path: trigger
            for path, follower in followers.items()
            if (trigger := _merge(filter(None, (follower.after(*item) for item in started))))
        }
        for path, trigger in level.items():
            reached[path].append(trigger)
    return {path: trigger for path, found in reached.items() if (trigger := _merge(found))}


def job_effect(text: str) -> str:
    """Name what a job does, judged by known actions and commands in its *text*.

    Comments and step names are ignored. What a script, a Makefile target or a local
    action does is not visible here, so such a job is ``other``.
    """
    lines = [line for line in text.split("\n") if not re.match(r"\s*(?:#|(?:-\s+)?name:)", line)]
    code = re.sub(r"\\\n\s*", " ", "\n".join(lines))
    effects = [effect for effect, marker in _EFFECT_MARKERS.items() if marker.search(code)]
    if not effects and _ALIAS.search(code):
        return UNKNOWN_EFFECT
    return ", ".join(effects) or OTHER_EFFECT


def _own_condition(keys: Mapping[str, Node]) -> str | None:
    """Return the ``if`` of a job; its raw text when it is not a scalar this can read."""
    if "if" not in keys:
        return None
    try:
        return read_scalar(keys["if"])
    except WorkflowSyntaxError:
        return " ".join(keys["if"].text.split()) or "an empty `if`"


def _job_conditions(jobs: Mapping[str, Mapping[str, Node] | None]) -> dict[str, str]:
    """Return why a job may be skipped, for each job that may be.

    Args:
        jobs: The keys of every job of one workflow, ``None`` for an unreadable one.

    A job without an ``if`` is skipped along with any job that it needs.
    """
    conditions: dict[str, str] = {}
    needs: dict[str, list[str]] = {}
    for job, keys in jobs.items():
        own = "it cannot be read" if keys is None else _own_condition(keys)
        if own is not None:
            conditions[job] = own
        elif keys is not None and "needs" in keys:
            try:
                needs[job] = read_strings(keys["needs"])
            except WorkflowSyntaxError:
                conditions[job] = "only if the jobs in its `needs` run"
    for _ in jobs:
        for job, required in needs.items():
            skippable = [name for name in required if name in conditions]
            if skippable:
                conditions.setdefault(job, f"only if {' and '.join(skippable)} runs")
    return conditions


def _read_job(node: Node) -> Mapping[str, Node] | str:
    """Return the keys of a job, or the reason why they cannot be read."""
    try:
        return read_mapping(node) or "it is empty"
    except WorkflowSyntaxError as exc:
        return str(exc)


@dataclass(frozen=True)
class _JobReader:
    """Lists the jobs of a workflow and of the local reusable workflows it calls.

    Attributes:
        workflows: Every workflow of the repository by path.
        file: File name that is reported for each job.
    """

    workflows: Mapping[str, _Workflow]
    file: str

    def unknown(
        self, job: str | None, name: str | None, trigger: _Trigger, problem: str
    ) -> ReleaseJob:
        """Return the entry for something that cannot be read because of *problem*."""
        reason = trigger.only_if(problem).condition
        return ReleaseJob(self.file, job, name, UNKNOWN_EFFECT, None, reason, "unknown")

    def read(
        self,
        workflow: _Workflow,
        trigger: _Trigger,
        callers: tuple[str, ...] = (),
        prefix: str = "",
    ) -> Iterator[ReleaseJob]:
        """List the jobs of *workflow*.

        Args:
            workflow: Workflow to list.
            trigger: How the release starts it.
            callers: Paths of the workflows that call it, to stop at a cycle.
            prefix: Ids of the jobs that call it, each followed by ``/``.
        """
        if workflow.jobs_problem is not None:
            job = prefix.removesuffix(" / ") or None
            yield self.unknown(job, None, trigger, workflow.jobs_problem)
            return
        jobs = {job: _read_job(node) for job, node in workflow.jobs.items()}
        conditions = _job_conditions(
            {job: None if isinstance(keys, str) else keys for job, keys in jobs.items()}
        )
        for job, keys in jobs.items():
            if isinstance(keys, str):
                yield self.unknown(prefix + job, None, trigger, keys)
                continue
            reached = trigger.only_if(conditions[job]) if job in conditions else trigger
            name = _read_name("", keys.get("name", Node())) or None
            if "uses" in keys:
                path = (*callers, workflow.path)
                yield from self.call(prefix + job, name, keys["uses"], reached, path)
                continue
            effect = job_effect(workflow.jobs[job].text)
            yield self.entry(prefix + job, name, effect, reached)

    def entry(self, job: str, name: str | None, effect: str, trigger: _Trigger) -> ReleaseJob:
        """Return the entry for a job whose trigger is known."""
        irreversible = None if effect == UNKNOWN_EFFECT else PACKAGE_UPLOAD in effect
        condition, status = trigger.condition, trigger.status
        return ReleaseJob(self.file, job, name, effect, irreversible, condition, status)

    def call(
        self, job: str, name: str | None, uses: Node, trigger: _Trigger, callers: tuple[str, ...]
    ) -> Iterator[ReleaseJob]:
        """List the jobs behind the ``uses`` of a job.

        A workflow from another repository is one entry with an unknown effect.
        """
        try:
            target = read_scalar(uses)
        except WorkflowSyntaxError as exc:
            yield self.unknown(job, name, trigger, str(exc))
            return
        if not target.startswith("./"):
            yield self.entry(job, name, UNKNOWN_EFFECT, trigger)
            return
        path = target.removeprefix("./")
        if path not in self.workflows or path in callers:
            yield self.unknown(job, name, trigger, f"cannot follow the call of {target}")
            return
        yield from self.read(self.workflows[path], trigger, callers, f"{job} / ")


def release_jobs(
    files: Mapping[str, str | None], tag: str, *, prerelease: bool | None
) -> tuple[ReleaseJob, ...]:
    """List the jobs that start when *tag* is pushed and its release is published.

    Args:
        files: Text of every workflow file by its path from the repository root;
            ``None`` for a file that cannot be read.
        tag: Full tag name, prefix included.
        prerelease: Whether the version is a pre-release; ``None`` when that is not known.

    Returns:
        The jobs by workflow path, then in file order. A workflow that cannot be read
        has at least one entry with the status ``unknown``.
    """
    workflows = {path: _read_workflow(path, files[path]) for path in sorted(files)}
    triggers = _chain(list(workflows.values()), tag, prerelease)
    return tuple(
        job
        for path, workflow in workflows.items()
        if path in triggers
        for job in _JobReader(workflows, workflow.file).read(workflow, triggers[path])
    )

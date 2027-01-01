"""Build the snapshot commit and read what the mirror holds.

Only Git plumbing is used, on a temporary index. The work tree, the real index and the
branches stay out of it, and no hook runs before the push, so the tree that is reviewed is
the tree that is pushed. Every failure raises :class:`PublishReviewError`; no function
falls back to a guess.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from collections.abc import Iterable
from contextlib import suppress
from fnmatch import fnmatch
from pathlib import Path
from types import TracebackType

from repo_release_tools.publish.models import (
    COMMIT,
    SOURCE_TRAILER,
    TREE,
    MirrorUnreadableError,
    PublishedState,
    PublishReviewError,
    SnapshotSpec,
    TreeEntry,
)
from repo_release_tools.tools.path_globs import matches_any

REMOTE_TIMEOUT = 600.0
"""Seconds after which a mirror that does not answer counts as unreadable."""

PUBLISHED_REF_PREFIX = "refs/rrt/published/"
"""Namespace of the local refs that keep the fetched mirror state."""

_URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>]+")
_USER_KEEPING_SCHEMES = ("ssh", "git+ssh", "ssh+git")


def resolve_excluded_paths(
    tracked_files: list[str], patterns: tuple[str, ...], include: tuple[str, ...] | None = None
) -> list[str]:
    """Return the entries of *tracked_files* that stay private.

    Args:
        tracked_files: Repo-relative POSIX paths.
        patterns: Exclude globs, matched with ``fnmatch``: ``*`` also crosses ``/``.
        include: Globs of the only paths that may become public, matched with
            :func:`matches_any`: ``*`` stays inside one folder. ``None`` allows all.
    """
    return [
        path
        for path in tracked_files
        if any(fnmatch(path, pattern) for pattern in patterns)
        or (include is not None and not matches_any(path, include))
    ]


def _git_command(*args: str) -> list[str]:
    """Return a git command line that runs no repository hook."""
    return ["git", "-c", f"core.hooksPath={os.devnull}", *args]


def _git_environment(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return the environment for git: no prompt, and the real objects.

    ``git replace`` makes git show another object than the one a push sends, so
    replacements are switched off.
    """
    return {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        **(extra or {}),
    }


def _git(
    root: Path,
    *args: str,
    data: bytes = b"",
    env: dict[str, str] | None = None,
    accept: tuple[int, ...] = (0,),
) -> bytes:
    """Run a local git command and return its raw output.

    Args:
        root: Directory to run in.
        *args: Subcommand and its arguments.
        data: Standard input.
        env: Extra environment variables.
        accept: Exit codes that count as success.

    Raises:
        PublishReviewError: When git cannot run or exits with another code.
    """
    try:
        result = subprocess.run(
            _git_command(*args),
            cwd=root,
            env=_git_environment(env),
            input=data,
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise PublishReviewError(f"git could not run: {exc}") from exc
    if result.returncode not in accept:
        detail = os.fsdecode(result.stderr).strip() or f"exit {result.returncode}"
        raise PublishReviewError(f"git {args[0]} failed: {detail}")
    return result.stdout


def _git_line(root: Path, *args: str) -> str:
    """Return the output of a git command that prints a single line."""
    return os.fsdecode(_git(root, *args)).strip()


def _top_level(root: Path) -> Path:
    """Return the top of the work tree, which index paths are relative to."""
    return Path(os.fsdecode(_git(root, "rev-parse", "--show-toplevel").removesuffix(b"\n")))


def _split_nul(data: bytes) -> list[str]:
    """Decode NUL-separated names; a name that is not UTF-8 keeps its bytes."""
    return [os.fsdecode(item) for item in data.split(b"\0") if item]


def _read_tree(root: Path, treeish: str) -> dict[str, TreeEntry]:
    """Return every file of *treeish*, submodules included as single entries."""
    files: dict[str, TreeEntry] = {}
    for record in _split_nul(_git(root, "ls-tree", "-r", "-z", "--full-tree", treeish)):
        meta, _, path = record.partition("\t")
        mode, _, blob = meta.split(" ")
        files[path] = TreeEntry(mode=mode, blob=blob)
    return files


def _rewrite_rules(root: Path) -> dict[str, list[tuple[str, str]]]:
    """Return the ``url.<base>.insteadOf`` rules as ``kind -> [(prefix, base)]``."""
    rules: dict[str, list[tuple[str, str]]] = {"insteadof": [], "pushinsteadof": []}
    pattern = r"^url\..*\.(push)?insteadof$"
    output = _git(root, "config", "-z", "--get-regexp", pattern, accept=(0, 1))
    for record in _split_nul(output):
        key, _, prefix = record.partition("\n")
        base, _, kind = key.removeprefix("url.").rpartition(".")
        rules[kind].append((prefix, base))
    return rules


def _rewritten(url: str, rules: Iterable[tuple[str, str]]) -> str | None:
    """Return *url* after the rule with the longest matching prefix, or ``None``."""
    matching = [rule for rule in rules if url.startswith(rule[0])]
    if not matching:
        return None
    prefix, base = max(matching, key=lambda rule: len(rule[0]))
    return base + url[len(prefix) :]


def push_urls(root: Path, remote: str) -> list[str]:
    """Return every URL that a push to *remote* goes to, after the ``insteadOf`` rules.

    Args:
        root: Directory inside the repository.
        remote: Name of a remote, or a URL or path.

    Raises:
        PublishReviewError: When git fails.
    """
    if remote in os.fsdecode(_git(root, "remote")).splitlines():
        output = _git(root, "remote", "get-url", "--push", "--all", "--", remote)
        return os.fsdecode(output).splitlines()
    rules = _rewrite_rules(root)
    return [
        _rewritten(remote, rules["pushinsteadof"])
        or _rewritten(remote, rules["insteadof"])
        or remote
    ]


def resolve_push_url(root: Path, remote: str) -> str:
    """Return the one URL that a push to *remote* goes to.

    The result may hold credentials: use it for git and :func:`strip_credentials` for
    everything a person sees. It is final. Pass it to git together with
    :func:`pinned_url_environment`, or git applies the ``insteadOf`` rules once more.

    Args:
        root: Directory inside the repository.
        remote: Name of a remote, or a URL or path. A relative path is relative to the
            top level of the work tree.

    Raises:
        PublishReviewError: When *remote* is empty, looks like an option or has several
            push URLs, or when an ``insteadOf`` rule covers exactly the resolved URL.
            In the last two cases the mirror that is read would not be the only one
            that is written.
    """
    if not remote.strip() or remote.startswith("-"):
        raise PublishReviewError(f"Not a usable remote: {remote!r}")
    urls = push_urls(root, remote)
    if len(urls) != 1:
        raise PublishReviewError(
            f"Remote {remote!r} has {len(urls)} push URLs. Publish to exactly one."
        )
    url = urls[0]
    rules = _rewrite_rules(root)
    if any(prefix == url != base for kind in rules.values() for prefix, base in kind):
        raise PublishReviewError(
            f"The Git configuration rewrites {strip_credentials(url)} to another URL, so the "
            "mirror that is read may not be the one that is written."
        )
    return url


def pinned_url_environment(url: str) -> dict[str, str]:
    """Return environment variables that make git use *url* exactly as it is.

    The configuration can rewrite fetch and push URLs differently, so the same URL could
    be read from one host and pushed to another. Git applies the rule with the longest
    prefix; a rule that maps the whole URL to itself therefore wins. It goes through the
    environment, because a URL with credentials must not appear in the process list.
    """
    count = int(os.environ.get("GIT_CONFIG_COUNT") or 0)
    return {
        "GIT_CONFIG_COUNT": str(count + 2),
        f"GIT_CONFIG_KEY_{count}": f"url.{url}.insteadOf",
        f"GIT_CONFIG_VALUE_{count}": url,
        f"GIT_CONFIG_KEY_{count + 1}": f"url.{url}.pushInsteadOf",
        f"GIT_CONFIG_VALUE_{count + 1}": url,
    }


def strip_credentials(url: str) -> str:
    """Return *url* without user name, password, query and fragment.

    An SSH user name is part of the address and no secret, so it stays. Paths and
    ``user@host:path`` addresses cannot hold a password and are returned unchanged.
    """
    scheme, separator, rest = url.partition("://")
    if not separator:
        return url
    rest = re.split(r"[?#]", rest, maxsplit=1)[0]
    authority, slash, path = rest.partition("/")
    user_info, at, host = authority.rpartition("@")
    if at and scheme.lower() in _USER_KEEPING_SCHEMES:
        host = f"{user_info.partition(':')[0]}@{host}"
    return f"{scheme}://{host}{slash}{path}"


def redact(text: str, *secrets: str) -> str:
    """Return *text* with the credentials of every URL in it left out.

    Args:
        text: Output of git or a message for a person.
        *secrets: URLs known to be in use. They are replaced as a whole first, which also
            works for a password with a quote, where a search for URLs would stop.
    """
    for url in secrets:
        text = text.replace(url, strip_credentials(url))
    return _URL_RE.sub(lambda match: strip_credentials(match[0]), text)


def _identity(root: Path) -> str:
    """Return the author and committer lines the next commit gets, without the time."""
    lines = []
    for role, variable in (("author", "GIT_AUTHOR_IDENT"), ("committer", "GIT_COMMITTER_IDENT")):
        person = _git_line(root, "var", variable).rsplit(" ", 2)[0]
        lines.append(f"{role} {person}")
    return "\n".join(lines)


def _write_snapshot_tree(
    root: Path, commit: str, exclude: tuple[str, ...], include: tuple[str, ...] | None
) -> str:
    """Write the tree of *commit* without the private paths and return its id."""
    excluded = resolve_excluded_paths(list(_read_tree(root, commit)), exclude, include)
    with tempfile.TemporaryDirectory(prefix="rrt-publish-") as directory:
        env = {"GIT_INDEX_FILE": str(Path(directory) / "index")}
        _git(root, "read-tree", commit, env=env)
        names = b"".join(os.fsencode(path) + b"\0" for path in excluded)
        _git(root, "update-index", "--force-remove", "-z", "--stdin", data=names, env=env)
        return os.fsdecode(_git(root, "write-tree", env=env)).strip()


def with_source_trailer(root: Path, message: str, commit: str) -> str:
    """Return *message* with the trailer that names the source *commit*, and only that one.

    Raises:
        PublishReviewError: When git fails.
    """
    # Without --no-divider, a "---" line in the message ends it and git log finds no trailer.
    trailer = ("--no-divider", "--if-exists=replace", "--trailer", f"{SOURCE_TRAILER}: {commit}")
    text = os.fsencode(message.rstrip("\n") + "\n")
    return os.fsdecode(_git(root, "interpret-trailers", *trailer, data=text)).rstrip("\n")


def commits_after_snapshot(root: Path, head: str) -> list[str]:
    """Return ``sha subject`` of the commits that somebody else made after the last snapshot.

    Args:
        root: Directory inside the repository.
        head: Fetched commit on the mirror branch.

    Returns:
        The commits, newest first and without merges; empty when no commit names its
        source, because it is unknown then what rrt has published.

    Raises:
        PublishReviewError: When git fails.
    """
    form = f"--format=%H %(trailers:key={SOURCE_TRAILER},valueonly,separator=%x2C)"
    for line in os.fsdecode(
        _git(root, "log", "--no-show-signature", form, head, "--")
    ).splitlines():
        commit, _, source = line.partition(" ")
        if source:
            options = ("--no-merges", "--no-show-signature", "--format=%h %s")
            log = _git(root, "log", *options, f"{commit}..{head}", "--")
            return os.fsdecode(log).splitlines()
    return []


def build_snapshot(
    root: Path,
    *,
    target: str,
    push_url: str,
    branch: str,
    message: str,
    exclude: tuple[str, ...],
    include: tuple[str, ...] | None = None,
    name_source: bool = False,
) -> SnapshotSpec:
    """Return everything a publish of the ``HEAD`` commit would make public.

    Args:
        root: Directory inside the repository.
        target: Name of the publish target.
        push_url: Where the snapshot goes. Its credentials are not kept.
        branch: Branch on the mirror.
        message: Message of the snapshot commit.
        exclude: Globs of the target and the command line, relative to the top level.
        include: Globs of the only paths that may become public; ``None`` allows all.
        name_source: Whether the message gets a trailer with the source commit.

    Raises:
        PublishReviewError: When an argument is invalid, nothing is left to publish or
            git fails.
    """
    root = _top_level(root)
    if not message.strip():
        raise PublishReviewError("The commit message is empty.")
    try:
        _git(root, "check-ref-format", f"refs/heads/{branch}")
    except PublishReviewError as exc:
        raise PublishReviewError(f"{branch!r} is not a valid branch name.") from exc
    commit = _git_line(root, "rev-parse", "--verify", "HEAD^{commit}")
    tree = _write_snapshot_tree(root, commit, exclude, include)
    files = _read_tree(root, tree)
    if not files:
        raise PublishReviewError("There is nothing to publish: no file is left in the snapshot.")
    return SnapshotSpec(
        target=target,
        remote_url=strip_credentials(push_url),
        branch=branch,
        message=with_source_trailer(root, message, commit) if name_source else message,
        identity=_identity(root),
        commit=commit,
        tree=tree,
        files=files,
    )


def _object_id(root: Path, name: str, kind: str) -> str | None:
    """Return the id of the *kind* of object that *name* leads to, or ``None``."""
    # In two steps, because git would read "HEAD:docs^{tree}" as a path named "docs^{tree}".
    for suffix in ("", f"^{{{kind}}}"):
        options = ("--verify", "--quiet", "--end-of-options")
        output = _git(root, "rev-parse", *options, name + suffix, accept=(0, 1, 128))
        name = os.fsdecode(output).strip()
        if not name:
            return None
    return name


def _commit_texts(root: Path, commit: str) -> tuple[str, str]:
    """Return the message and the author and committer lines of *commit*."""
    form = "--format=author %an <%ae>%ncommitter %cn <%ce>%n%B"
    shown = os.fsdecode(_git(root, "show", "-s", "--no-show-signature", form, commit))
    author, committer, message = shown.split("\n", 2)
    return message.rstrip("\n"), f"{author}\n{committer}"


def _refuse_hidden_content(root: Path, tree: str) -> None:
    """Refuse a *tree* that holds something a list of its files does not show.

    That is an empty folder, whose name would become public, or a path that occurs twice.
    Neither survives the way through an index, so git writes another tree then.

    Raises:
        PublishReviewError: When it does, or git cannot read the tree.
    """
    with tempfile.TemporaryDirectory(prefix="rrt-publish-") as directory:
        env = {"GIT_INDEX_FILE": str(Path(directory) / "index")}
        # After read-tree, write-tree would return the remembered id and compare nothing.
        listed = _git(root, "ls-tree", "-r", "-z", "--full-tree", tree)
        _git(root, "update-index", "-z", "--index-info", data=listed, env=env)
        written = os.fsdecode(_git(root, "write-tree", env=env)).strip()
    if written != tree:
        raise PublishReviewError(
            f"The tree {tree} holds something a review cannot show, such as an empty folder or "
            "an invalid entry."
        )


def head_blobs(root: Path, paths: Iterable[str]) -> set[str]:
    """Return the object ids that *paths* have in ``HEAD``; a missing path has none.

    Raises:
        PublishReviewError: When git fails.
    """
    files = _read_tree(root, "HEAD")
    return {files[path].blob for path in paths if path in files}


def describe_tree(
    root: Path,
    *,
    target: str,
    push_url: str,
    branch: str,
    name: str,
    message: str,
    default: str,
    name_source: bool = False,
) -> SnapshotSpec:
    """Return what a push of a finished tree would make public.

    Nothing is left out of the tree. The source commit is ``HEAD``, because the approval is
    noted there and a CI job runs for it.

    Args:
        root: Directory inside the repository.
        target: Name of the publish target.
        push_url: Where the tree goes. Its credentials are not kept.
        branch: Branch on the mirror.
        name: A tree, or a commit whose message and identity become public with it.
        message: Commit message; empty for the one of the commit.
        default: Message for a tree without a commit.
        name_source: Whether the message gets a trailer with the source commit.

    Raises:
        PublishReviewError: When *name* is no tree, the tree is empty or holds something a
            review cannot show, or git fails.
    """
    root = _top_level(root)
    tree = _object_id(root, name, "tree")
    if tree is None:
        raise PublishReviewError(f"{name!r} is not a tree or commit in this repository.")
    commit = _object_id(root, name, "commit")
    text, identity = _commit_texts(root, commit) if commit else (default, _identity(root))
    files = _read_tree(root, tree)
    if not files:
        raise PublishReviewError(f"There is nothing to publish: {name!r} holds no file.")
    _refuse_hidden_content(root, tree)
    source = _git_line(root, "rev-parse", "--verify", "HEAD^{commit}")
    text = message or text
    return SnapshotSpec(
        target=target,
        remote_url=strip_credentials(push_url),
        branch=branch,
        message=with_source_trailer(root, text, source) if name_source else text,
        identity=identity,
        commit=source,
        tree=tree,
        files=files,
        kind=TREE,
    )


def describe_commit(
    root: Path, *, target: str, push_url: str, branch: str, name: str
) -> tuple[SnapshotSpec, PublishedState]:
    """Return what one commit makes public, and the state of its first parent.

    The mirror is not asked. Everything the first parent holds counts as public.

    Args:
        root: Directory inside the repository.
        target: Name of the publish target.
        push_url: Where the commit goes. Its credentials are not kept.
        branch: Branch on the mirror.
        name: The commit.

    Raises:
        PublishReviewError: When *name* is no commit or git fails.
    """
    root = _top_level(root)
    commit = _object_id(root, name, "commit")
    if commit is None:
        raise PublishReviewError(f"{name!r} is not a commit in this repository.")
    message, identity = _commit_texts(root, commit)
    spec = SnapshotSpec(
        target=target,
        remote_url=strip_credentials(push_url),
        branch=branch,
        message=message,
        identity=identity,
        commit=commit,
        tree=_git_line(root, "rev-parse", "--verify", f"{commit}^{{tree}}"),
        files=_read_tree(root, commit),
        kind=COMMIT,
    )
    parent = _object_id(root, f"{commit}^1", "commit")
    if parent is None:
        if _git_line(root, "rev-parse", "--is-shallow-repository") == "true":
            raise PublishReviewError(
                f"The parent of {commit} is not known, because the clone is shallow. Fetch it first."
            )
        return spec, PublishedState()
    return spec, PublishedState(commit=parent, files=_read_tree(root, parent))


def _identity_environment(identity: str) -> dict[str, str]:
    """Return environment variables that make git commit with the reviewed *identity*."""
    variables = {}
    for line in identity.splitlines():
        role, _, person = line.partition(" ")
        name, _, email = person.removesuffix(">").rpartition(" <")
        variables[f"GIT_{role.upper()}_NAME"] = name
        variables[f"GIT_{role.upper()}_EMAIL"] = email
    return variables


def commit_snapshot(root: Path, spec: SnapshotSpec, *, parent: str | None = None) -> str:
    """Create the snapshot commit and return its id.

    No branch points to it; push the id itself. It is signed when ``commit.gpgsign`` is
    set, which ``git commit-tree`` would ignore otherwise.

    A finished tree gets the author and committer that were reviewed with it, because it may
    come from a commit that somebody else made.

    Args:
        root: Directory inside the repository.
        spec: The snapshot.
        parent: Commit it is added to; ``None`` for a commit without history.

    Raises:
        PublishReviewError: When the commit would not get the identity in *spec*, or git
            cannot create or sign the commit.
    """
    finished = spec.kind == TREE
    if not finished and (identity := _identity(root)) != spec.identity:
        raise PublishReviewError(
            f"The commit identity changed since the review:\n{spec.identity}\nis now\n{identity}"
        )
    signing = _git_line(root, "config", "--type=bool", "--default=false", "--get", "commit.gpgsign")
    options = ["-S"] if signing == "true" else []
    if parent is not None:
        options += ["-p", parent]
    message = os.fsencode(spec.message.rstrip("\n") + "\n")
    env = _identity_environment(spec.identity) if finished else None
    commit = os.fsdecode(_git(root, "commit-tree", *options, spec.tree, data=message, env=env))
    commit = commit.strip()
    if finished and (written := _commit_texts(root, commit)[1]) != spec.identity:
        raise PublishReviewError(
            f"Git writes another identity than the reviewed one:\n{spec.identity}\nis now\n{written}"
        )
    return commit


def push_snapshot(
    root: Path,
    destination: str,
    commit: str,
    branch: str,
    *,
    lease: PublishedState | None,
    pinned: bool,
) -> None:
    """Push *commit* to *branch* of the mirror, replacing what is there.

    The ``pre-push`` hook of the repository runs, because git-lfs uploads its files
    there. It cannot change what is pushed.

    Args:
        root: Directory inside the repository.
        destination: Remote name or URL; the result of :func:`resolve_push_url` when
            *pinned*.
        commit: Result of :func:`commit_snapshot`.
        branch: Branch on the mirror.
        lease: Reviewed mirror state. The push is refused when the branch no longer
            holds it. ``None`` overwrites whatever is there.
        pinned: Whether *destination* is final. Git then applies no ``insteadOf`` rule,
            asks for no password and pushes neither tags nor submodules along.

    Raises:
        PublishReviewError: When git fails, with its message but without credentials.
    """
    ref = f"refs/heads/{branch}"
    options = ["--force"] if lease is None else [f"--force-with-lease={ref}:{lease.commit or ''}"]
    environment = dict(os.environ)
    if pinned:
        options += ["--no-follow-tags", "--recurse-submodules=no"]
        environment = _git_environment(pinned_url_environment(destination))
    try:
        result = subprocess.run(
            ["git", "push", *options, "--", destination, f"{commit}:{ref}"],
            cwd=root,
            env=environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise PublishReviewError(f"git could not run: {exc}") from exc
    if result.returncode != 0:
        output = redact(os.fsdecode(result.stderr or result.stdout).strip(), destination)
        moved = "The mirror changed since the review. " if "stale info" in output else ""
        raise PublishReviewError(f"{moved}git push failed (exit {result.returncode}): {output}")


def _ask_mirror(root: Path, url: str, command: str, *args: str) -> bytes:
    """Run ``git <command>`` against the mirror and return its output.

    Raises:
        MirrorUnreadableError: On every failure. Git's own output is left out, because
            it can repeat a URL with credentials.
    """
    try:
        result = subprocess.run(
            _git_command(command, *args),
            cwd=root,
            env=_git_environment(pinned_url_environment(url)),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            timeout=REMOTE_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        reason = "timed out"
    except OSError:
        reason = "could not run"
    else:
        if result.returncode == 0:
            return result.stdout
        reason = f"failed (exit {result.returncode})"
    raise MirrorUnreadableError(
        f"Cannot read the mirror {strip_credentials(url)}: git {command} {reason}."
    )


def _lists_ref(listing: bytes, ref: str) -> bool:
    """Return whether ``git ls-remote`` output names exactly *ref*."""
    return any(line.partition(b"\t")[2] == os.fsencode(ref) for line in listing.split(b"\n"))


def encoded_name(target: str) -> str:
    """Return *target* for use in a ref or file name, every unusual character encoded."""
    return re.sub(r"[^A-Za-z0-9_-]", lambda match: f"%{ord(match[0]):x}%", target)


def read_published(root: Path, push_url: str, branch: str, target: str) -> PublishedState:
    """Return what *branch* of the mirror holds now.

    The mirror state is fetched into a ref below :data:`PUBLISHED_REF_PREFIX`. The
    commit in the result is the fetched one, so it fits the files and a
    ``--force-with-lease``.

    Args:
        root: Directory inside the repository.
        push_url: Result of :func:`resolve_push_url`.
        branch: Branch on the mirror; no other branch and no tag counts.
        target: Name of the publish target.

    Raises:
        MirrorUnreadableError: When git gives no answer. Only a mirror that answered
            without listing the branch counts as empty.
    """
    root = _top_level(root)
    ref = f"refs/heads/{branch}"
    if not _lists_ref(
        _ask_mirror(root, push_url, "ls-remote", "--heads", "--", push_url, ref), ref
    ):
        return PublishedState()
    local = PUBLISHED_REF_PREFIX + encoded_name(target)
    options = ("--quiet", "--no-tags", "--no-prune", "--no-write-fetch-head", "--no-auto-gc")
    refspec = f"+{ref}:{local}"
    _ask_mirror(
        root, push_url, "fetch", *options, "--no-recurse-submodules", "--", push_url, refspec
    )
    try:
        commit = _git_line(root, "rev-parse", "--verify", f"{local}^{{commit}}")
        return PublishedState(commit=commit, files=_read_tree(root, commit))
    except PublishReviewError as exc:
        raise MirrorUnreadableError(f"Cannot read the fetched mirror state: {exc}") from exc


class BlobReader:
    """Read blobs through one ``git cat-file --batch`` process.

    Use it as a context manager and call it with an object id::

        with BlobReader(root) as read:
            content = read(entry.blob)
    """

    def __init__(self, root: Path) -> None:
        """Start the git process.

        Raises:
            PublishReviewError: When git cannot run.
        """
        try:
            self._process = subprocess.Popen(
                _git_command("cat-file", "--batch"),
                cwd=root,
                env=_git_environment(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            raise PublishReviewError(f"git could not run: {exc}") from exc

    def __call__(self, blob: str) -> bytes:
        """Return the content of *blob*.

        Raises:
            PublishReviewError: When the object is missing, incomplete or no blob.
        """
        stdin, stdout = self._process.stdin, self._process.stdout
        assert stdin is not None and stdout is not None
        line = b""
        with suppress(OSError):  # A stopped git breaks the pipe or ends its output.
            stdin.write(f"{blob}\n".encode("ascii"))
            stdin.flush()
            line = stdout.readline()
        if not line:
            raise PublishReviewError(f"Cannot read object {blob}: git stopped")
        header = line.split()
        if len(header) != 3:
            raise PublishReviewError(f"Cannot read object {blob}")
        size = int(header[2])
        content = stdout.read(size + 1)
        if len(content) != size + 1:
            raise PublishReviewError(f"Object {blob} is incomplete")
        if header[1] != b"blob":
            raise PublishReviewError(f"Object {blob} is not a blob")
        return content[:-1]

    def __enter__(self) -> BlobReader:
        """Return the reader itself."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Stop the git process."""
        self._process.kill()
        self._process.communicate()

"""Tests for the review page. The page is parsed, not only searched for strings."""

from __future__ import annotations

from dataclasses import replace
from html.parser import HTMLParser

import pytest
from publish_fixtures import COMMIT, DIGEST, make_review

from repo_release_tools.publish.models import (
    MESSAGE_PATH,
    FileChange,
    Finding,
    PublishedState,
    PublishReviewError,
    Review,
)
from repo_release_tools.publish.render import PLACEHOLDERS, default_template, render_review

DIFF = """\
--- a/src/app.py
+++ b/src/app.py
@@ -1,4 +1,5 @@ def f():
 one
-two
--- two
+two changed
+\thost.internal
 four

@@ -20 +21,2 @@
 far
+away
\\ No newline at end of file
"""


class Page(HTMLParser):
    """Collect tags, attributes and the text per element class."""

    def __init__(self, text: str) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.stack: list[tuple[str, str]] = []
        self.texts: list[tuple[tuple[str, ...], str]] = []
        self.feed(text)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Record a start tag."""
        self.tags.append((tag, dict(attrs)))
        if tag not in ("meta", "link", "br", "img"):
            self.stack.append((tag, dict(attrs).get("class") or ""))

    def handle_endtag(self, tag: str) -> None:
        """Leave an element; the page must be balanced."""
        assert self.stack.pop()[0] == tag

    def handle_data(self, data: str) -> None:
        """Record text with the classes and tags around it."""
        path = tuple(name for pair in self.stack for name in (pair[0], *pair[1].split()))
        self.texts.append((path, data))

    def text(self, name: str | None = None) -> str:
        """Return the text inside elements with tag or class *name*."""
        return "".join(data for path, data in self.texts if name is None or name in path)


def _review(**fields: object) -> Review:
    return replace(make_review(), **fields)


def test_the_default_page_is_self_contained() -> None:
    text = render_review(_review(changed=(FileChange("src/app.py", DIFF),)), template=None)
    page = Page(text)
    assert text.startswith("<!doctype html>")
    names = {tag for tag, _ in page.tags}
    assert not names & {"script", "link", "img", "iframe", "object", "form", "base"}
    policies = [
        attrs["content"]
        for tag, attrs in page.tags
        if tag == "meta" and attrs.get("http-equiv") == "Content-Security-Policy"
    ]
    assert len(policies) == 1
    assert "default-src 'none'; style-src 'unsafe-inline'" in str(policies[0])
    assert text.index("Content-Security-Policy") < text.index("<style>")
    assert "url(" not in text
    assert "@import" not in text
    assert "prefers-color-scheme: dark" in text
    assert not any(
        key.startswith("on") or key in ("src", "href") for _, a in page.tags for key in a
    )
    assert "internal" in page.text("notice").lower()
    assert page.stack == []


def test_the_page_names_what_would_be_published() -> None:
    review = make_review(message="Release\n\nbody")
    page = Page(render_review(review, template=None)).text("body")
    for value in (
        "mirror",
        "https://example.com/o/mirror.git",
        "main",
        COMMIT,
        "Release\n\nbody",
        "Ann <ann@example.com>",
        DIGEST,
        "Nothing to decide",
        "empty",
    ):
        assert value in page


def test_decisions_come_first_with_the_finding_marked_in_context() -> None:
    review = _review(
        published=PublishedState("b" * 40),
        new=(FileChange("docs/new.md", "@@ -0,0 +1 @@\n+hello"), FileChange("logo.png", None)),
        changed=(FileChange("src/app.py", DIFF), FileChange("README.md", "@@ -1 +1 @@\n-a\n+b")),
        removed=("src/gone.py", "top.txt"),
        unchecked=("logo.png",),
        findings=(Finding("host", "src/app.py", 3, "\thost.internal", "aaaa000011112222"),),
        excepted=(Finding("host", "docs/x.md", 9, "x.internal", "bbbb", "Setup guide"),),
    )
    page = Page(render_review(review, template=None))
    body = page.text("body")
    order = [
        "Approval needed",
        "Findings (1)",
        "New files (2)",
        "Not checked (1)",
        "Excepted findings (1)",
        "Other changes",
    ]
    places = [body.index(text) for text in order]
    assert places == sorted(places)
    changes = body[places[-1] :]
    assert (
        changes.index("(top level) (2)") < changes.index("src/ (2)") < changes.index("two changed")
    )
    assert page.text("mark") == "\thost.internal" + "x.internal"
    context = page.text("context")
    for line in ("one", "two changed", "four"):
        assert line in context
    assert "far" not in context
    assert "-- two" not in context
    for text in ("src/app.py:3", "aaaa000011112222", "Setup guide", "x.internal", "b" * 40):
        assert text in body
    assert "2 new, 2 changed, 2 removed" in body
    assert "src/gone.py" in body
    assert "top.txt" in body


def test_diff_lines_get_their_kind() -> None:
    page = Page(render_review(_review(changed=(FileChange("src/app.py", DIFF),)), template=None))
    assert page.text("file") == "--- a/src/app.py+++ b/src/app.py"
    assert page.text("del") == "-two--- two"
    assert page.text("add") == "+two changed+\thost.internal+away"
    assert page.text("hunk") == "@@ -1,4 +1,5 @@ def f():@@ -20 +21,2 @@"
    details = [attrs for tag, attrs in page.tags if tag == "details"]
    assert details
    assert all("open" not in attrs for attrs in details)


@pytest.mark.parametrize(
    "finding",
    [
        Finding("host", MESSAGE_PATH, 1, "msg.internal", "f"),
        Finding("host", "src/app.py", 0, "src/app.py", "f"),
        Finding("host", "src/app.py", 12, "between the hunks", "f"),
        Finding("host", "src/app.py", 3, "not what the diff says", "f"),
        Finding("host", "logo.png", 1, "no diff", "f"),
    ],
)
def test_a_finding_outside_the_diff_still_shows_its_line(finding: Finding) -> None:
    changed = (FileChange("src/app.py", DIFF), FileChange("logo.png", None))
    page = Page(render_review(_review(changed=changed, findings=(finding,)), template=None))
    assert page.text("mark") == finding.text
    assert page.text("context").strip().endswith(finding.text)
    assert "two changed" not in page.text("context")


@pytest.mark.parametrize(
    ("line", "shown"), [(1, "1234"), (5, "2345678"), (9, "6789")], ids=["first", "middle", "last"]
)
def test_the_context_is_three_lines_on_either_side(line: int, shown: str) -> None:
    diff = "@@ -0,0 +1,9 @@\n" + "\n".join(f"+{number}" for number in range(1, 10))
    finding = Finding("host", "a", line, str(line), "f")
    review = _review(new=(FileChange("a", diff),), findings=(finding,))
    page = Page(render_review(review, template=None))
    assert page.text("context").replace("\n", "") == shown


HOSTILE = "</pre><script>alert(1)</script>\"'&amp; $digest ${nope} $$ \u202e\x1b[2J\x00\udcff"
HOSTILE_SHOWN = (
    "</pre><script>alert(1)</script>\"'&amp; $digest ${nope} $$ \\u202e\\x1b[2J\\x00\\udcff"
)


def test_hostile_content_stays_text() -> None:
    finding = Finding(HOSTILE, HOSTILE, 1, HOSTILE, HOSTILE)
    review = make_review(message=HOSTILE)
    review = replace(
        review,
        spec=replace(
            review.spec,
            target=HOSTILE,
            remote_url=HOSTILE,
            branch=HOSTILE,
            identity=HOSTILE,
            commit=HOSTILE,
        ),
        published=PublishedState(HOSTILE),
        new=(FileChange(HOSTILE, f"{HOSTILE}\n@@ -0,0 +1 @@ {HOSTILE}\n+{HOSTILE}"),),
        changed=(FileChange(f"{HOSTILE}/x", f"@@ -1 +1 @@\n-{HOSTILE}\n+{HOSTILE}"),),
        removed=(HOSTILE,),
        unchecked=(HOSTILE,),
        findings=(finding,),
        excepted=(replace(finding, reason=HOSTILE),),
        digest=HOSTILE,
    )
    text = render_review(review, template=None)
    text.encode("utf-8")
    page = Page(text)
    assert "<script" not in text
    assert not set(text) & set("\u202e\x1b\x00")
    clean = Page(render_review(_review(), template=None))
    assert {tag for tag, _ in clean.tags} <= {tag for tag, _ in page.tags}
    assert page.text("mark") == HOSTILE_SHOWN * 2
    assert HOSTILE_SHOWN in page.text("title")
    assert DIGEST not in text


def test_quotes_are_escaped_for_attributes_of_a_custom_template() -> None:
    template = "<p title=\"$target\" lang='$branch'>$decisions$digest</p>"
    review = make_review()
    review = replace(review, spec=replace(review.spec, target='" onclick="x', branch="' id='x"))
    (attrs,) = [attrs for tag, attrs in Page(render_review(review, template=template)).tags][:1]
    assert attrs == {"title": '" onclick="x', "lang": "' id='x"}


def test_a_custom_template_may_use_every_placeholder() -> None:
    template = "costs $$5 " + " ".join(
        f"<b class='{name}'>${{{name}}}</b>" for name in PLACEHOLDERS
    )
    page = Page(render_review(make_review(), template=template))
    assert page.text().startswith("costs $5 ")
    assert page.text("digest") == DIGEST
    assert page.text("branch") == "main"
    assert all(page.text(name) for name in PLACEHOLDERS)


@pytest.mark.parametrize(
    ("template", "reason"),
    [
        ("$decisions $digest $nope $other", r"\$nope, \$other"),
        ("$decisions $digest $Target", r"\$Target"),
        ("$decisions", r"\$digest"),
        ("$digest", r"\$decisions"),
        ("$$decisions $digest", r"\$decisions"),
        ("", r"\$decisions, \$digest"),
        ("$decisions $digest costs 5$", r"\$\$"),
        ("$decisions $digest ${", r"\$\$"),
    ],
)
def test_an_unusable_template_is_refused(template: str, reason: str) -> None:
    with pytest.raises(PublishReviewError, match=reason):
        render_review(make_review(), template=template)


def test_the_default_template_can_be_copied_as_a_custom_one() -> None:
    review = make_review()
    copied = render_review(review, template=default_template())
    assert copied == render_review(review, template=None)


def test_approved_files_are_marked_and_folded() -> None:
    review = make_review(
        new=(FileChange("a", "+a"), FileChange("b", None)),
        unchecked=("b",),
        pending={"a": "1", "b": "2"},
    )
    page = render_review(review, template=None)
    assert "<strong>Approval needed</strong>" in page
    page = render_review(review, template=None, approved={"b": "Ann <a@x>"})
    assert "Approval needed, 1 of 2 files approved" in page
    assert "<details open><summary><code>a</code></summary>" in page
    assert "<details><summary><code>b</code> (approved by Ann &lt;a@x&gt;)</summary>" in page
    assert "<li><code>b</code> (approved by Ann &lt;a@x&gt;)</li>" in page
    page = render_review(review, template=None, approved={"a": "Ann", "b": "Ann"})
    assert "Approved file by file" in page

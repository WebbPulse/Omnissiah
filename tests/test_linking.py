"""Tests for linking a pull request and its issue both ways."""

import pytest

from omnissiah.core import (
    Actor,
    ActorKind,
    Issue,
    IssueKey,
    PullRequestDraft,
    Status,
    StatusCategory,
)
from omnissiah.core.linking import link_issue, open_linked_pull_request
from tests.fakes import InMemoryForge, InMemoryTracker

pytestmark = pytest.mark.anyio

BOT = Actor("app-1", "omnissiah", ActorKind.APP)
KEY = IssueKey("OMNI-7")
URL = "https://tracker.invalid/OMNI-7"
TODO = Status("Todo", StatusCategory.UNSTARTED)
ISSUE = Issue(KEY, "Build it", TODO, url=URL)


class RefusingTracker(InMemoryTracker):
    """A tracker that refuses every link, as Standupless did before STUP-879."""

    async def attach_link(self, key: IssueKey, url: str, title: str) -> None:
        """Refuse the link.

        Args:
            key: The issue to attach to.
            url: The link's target.
            title: The link's display text.

        Raises:
            PermissionError: Always.
        """
        del key, url, title
        msg = "403 INSUFFICIENT_SCOPE"
        raise PermissionError(msg)


def _draft(body: str = "Fixes OMNI-7") -> PullRequestDraft:
    """Build a pull request draft for the issue.

    Args:
        body: The draft's body.

    Returns:
        The draft.
    """
    return PullRequestDraft("OMNI-7: Build it", body, "tw/omni-7", "staging")


async def test_opening_links_the_issue_in_the_body_and_the_pull_request_on_the_issue() -> None:
    """The body names the issue's URL and the issue carries the pull request's URL."""
    forge = InMemoryForge(BOT)
    tracker = InMemoryTracker(BOT)
    tracker.add_issue(ISSUE)
    linked = await open_linked_pull_request(forge, tracker, ISSUE, _draft())
    opened = linked.pull_request
    assert forge.bodies[opened.number] == f"Fixes OMNI-7\n\nIssue: {URL}"
    assert tracker.links[KEY] == {opened.url: opened.title}
    assert linked.back_link_error is None


async def test_a_body_that_already_names_the_issue_is_left_alone() -> None:
    """A body naming the issue's URL gains no second line."""
    forge = InMemoryForge(BOT)
    tracker = InMemoryTracker(BOT)
    tracker.add_issue(ISSUE)
    body = f"Fixes {URL}"
    linked = await open_linked_pull_request(forge, tracker, ISSUE, _draft(body))
    assert forge.bodies[linked.pull_request.number] == body


async def test_a_refused_back_link_is_reported_and_the_pull_request_stays_open() -> None:
    """A tracker refusing the back-link leaves the pull request open and says why."""
    forge = InMemoryForge(BOT)
    tracker = RefusingTracker(BOT)
    tracker.add_issue(ISSUE)
    linked = await open_linked_pull_request(forge, tracker, ISSUE, _draft())
    assert list(forge.pull_requests) == [linked.pull_request.number]
    assert linked.back_link_error == "PermissionError: 403 INSUFFICIENT_SCOPE"
    assert tracker.links == {}


def test_link_issue_falls_back_to_the_key_without_a_url() -> None:
    """An issue with no URL is named by its key, and only when the body lacks it."""
    keyed = Issue(KEY, "Build it", TODO)
    assert link_issue("Body", keyed) == "Body\n\nIssue: OMNI-7"
    assert link_issue("Fixes OMNI-7", keyed) == "Fixes OMNI-7"
    assert link_issue("", keyed) == "Issue: OMNI-7"


def test_link_issue_is_idempotent() -> None:
    """Linking a body twice gives the same body as linking it once."""
    once = link_issue("Body\n", ISSUE)
    assert link_issue(once, ISSUE) == once

"""Linking a pull request and the issue it works on, in both directions.

Opening a pull request for an issue names the issue in the pull request's body, then
attaches the pull request to the issue with `Tracker.attach_link`. The body names the
issue's URL, or its key when the tracker gives no URL, and gains nothing when it already
names it, so linking a body twice leaves it unchanged.

The pull request is open before the tracker is asked for the back-link, so a tracker that
refuses the link cannot take the pull request back. `open_linked_pull_request` reports
that refusal in its result instead of raising, so a caller never retries an open that
already succeeded.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from omnissiah.core.interfaces import Forge, Tracker
    from omnissiah.core.models import Issue, PullRequest, PullRequestDraft

ISSUE_LINE_PREFIX = "Issue: "


@dataclass(frozen=True, slots=True)
class LinkedPullRequest:
    """A pull request opened for an issue, and how its back-link went.

    Attributes:
        pull_request: The opened pull request, whose body names the issue.
        back_link_error: Why the tracker refused to attach the pull request to the
            issue, or None when it attached it.
    """

    pull_request: PullRequest
    back_link_error: str | None = None


def issue_reference(issue: Issue) -> str:
    """Name an issue the way a pull request body links it.

    Args:
        issue: The issue to name.

    Returns:
        The issue's URL, or its key when the tracker gave no URL.
    """
    return issue.url or issue.key


def link_issue(body: str, issue: Issue) -> str:
    """Name an issue in a pull request body unless the body already names it.

    Args:
        body: The pull request's body, as Markdown.
        issue: The issue the pull request works on.

    Returns:
        The body, ending with a line naming the issue when it did not name it already.
    """
    reference = issue_reference(issue)
    if reference in body:
        return body
    stripped = body.rstrip()
    line = f"{ISSUE_LINE_PREFIX}{reference}"
    return f"{stripped}\n\n{line}" if stripped else line


async def open_linked_pull_request(
    forge: Forge, tracker: Tracker, issue: Issue, draft: PullRequestDraft
) -> LinkedPullRequest:
    """Open a pull request for an issue and link the two both ways.

    Args:
        forge: The forge to open the pull request on.
        tracker: The tracker holding the issue.
        issue: The issue the pull request works on.
        draft: What to open; its body gains a line naming the issue if it lacks one.

    Returns:
        The opened pull request, and why the back-link failed if it did.
    """
    opened = await forge.open_pull_request(replace(draft, body=link_issue(draft.body, issue)))
    try:
        await tracker.attach_link(issue.key, opened.url, opened.title)
    except Exception as error:  # noqa: BLE001
        return LinkedPullRequest(opened, back_link_error=f"{type(error).__name__}: {error}")
    return LinkedPullRequest(opened)

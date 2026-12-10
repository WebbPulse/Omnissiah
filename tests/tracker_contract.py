"""The behavioural contract every Omnissiah `Tracker` must meet, as a reusable test base.

A tracker's test module subclasses `TrackerContract` and provides a `backend` fixture that
returns a `TrackerBackend`: the tracker under test, a team and project to file into, a
function that tags titles for the run, and a reader for the links on an issue that does not
go through the tracker. The same tests run against `InMemoryTracker` on every PR and
against the live Standupless and Linear e2e workspaces on every staging merge, so a fake
that drifts from the real trackers fails here first.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

import pytest

from omnissiah.core import IssueDraft, IssueKey, Scope, StatusCategory
from omnissiah.core.events import OWN_COMMENT_MARKER, is_own_comment

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from omnissiah.core import Issue, Tracker

OPEN_ON_CREATE: Final = frozenset({StatusCategory.BACKLOG, StatusCategory.UNSTARTED})
WALK: Final = (
    StatusCategory.STARTED,
    StatusCategory.COMPLETED,
    StatusCategory.UNSTARTED,
    StatusCategory.CANCELLED,
    StatusCategory.BACKLOG,
)
LINK_URL: Final = "https://example.com/omnissiah/contract"
UNKNOWN_NUMBER: Final = 987_654_321


@dataclass(frozen=True, slots=True)
class TrackerBackend:
    """One tracker under contract, with the setup its tests need.

    Attributes:
        tracker: The tracker under test.
        team_key: The team key to file issues under, such as "OMNI".
        project_id: A project in that team that the run owns.
        tag: Tags a title so the run's cleanup finds what the test made.
        links: Reads the URLs linked on an issue, without going through `tracker`.
    """

    tracker: Tracker
    team_key: str
    project_id: str
    tag: Callable[[str], str]
    links: Callable[[IssueKey], Awaitable[Sequence[str]]]


async def _file(backend: TrackerBackend, title: str, body: str = "") -> Issue:
    """File a tagged issue in the backend's project.

    Args:
        backend: The tracker under contract.
        title: The untagged title.
        body: The issue body.

    Returns:
        The created issue.
    """
    draft = IssueDraft(
        team_key=backend.team_key,
        title=backend.tag(title),
        body=body,
        project_id=backend.project_id,
    )
    return await backend.tracker.create_issue(draft)


class TrackerContract:
    """Contract tests shared by every `Tracker`; subclass it and add a `backend` fixture."""

    async def test_whoami_names_an_actor(self, backend: TrackerBackend) -> None:
        """The tracker reports a non-empty actor id for the identity it acts as."""
        me = await backend.tracker.whoami()
        assert me.actor_id

    async def test_created_issue_reads_back(self, backend: TrackerBackend) -> None:
        """A created issue reads back with its title, body, team, project and an open status."""
        created = await _file(backend, "Read back", body="The body survives the round trip.")
        read = await backend.tracker.get_issue(created.key)
        assert read.key == created.key
        assert read.team_key == backend.team_key
        assert read.title == backend.tag("Read back")
        assert read.body.strip() == "The body survives the round trip."
        assert read.project_id == backend.project_id
        assert read.status.category in OPEN_ON_CREATE

    async def test_unknown_issue_raises_key_error(self, backend: TrackerBackend) -> None:
        """Reading an issue that does not exist raises `KeyError`."""
        with pytest.raises(KeyError):
            await backend.tracker.get_issue(IssueKey(f"{backend.team_key}-{UNKNOWN_NUMBER}"))

    async def test_open_issue_is_in_its_project_scope_until_closed(
        self, backend: TrackerBackend
    ) -> None:
        """An open issue is listed in its project's scope, and a closed one is not."""
        created = await _file(backend, "Scope")
        scope = Scope(project_ids=frozenset({backend.project_id}))
        assert created.key in {issue.key for issue in await backend.tracker.list_scope(scope)}
        await backend.tracker.set_status(created.key, StatusCategory.COMPLETED)
        assert created.key not in {issue.key for issue in await backend.tracker.list_scope(scope)}

    async def test_comment_is_attributed_and_listed(self, backend: TrackerBackend) -> None:
        """A comment is posted as `whoami`, listed as its own, and a reply keeps its parent."""
        created = await _file(backend, "Comments")
        me = await backend.tracker.whoami()
        top = await backend.tracker.comment(created.key, "Top-level contract comment.")
        reply = await backend.tracker.comment(
            created.key, "Reply contract comment.", parent_id=top.comment_id
        )
        assert top.author.actor_id == me.actor_id
        assert top.issue == created.key
        assert reply.parent_id == top.comment_id
        listed = {
            comment.comment_id: comment
            for comment in await backend.tracker.list_comments(created.key)
        }
        listed_top = listed[top.comment_id]
        visible = listed_top.body.strip().removesuffix(OWN_COMMENT_MARKER).rstrip()
        assert visible == "Top-level contract comment."
        assert is_own_comment(listed_top, me)
        assert listed[top.comment_id].author.actor_id == me.actor_id
        assert listed[reply.comment_id].parent_id == top.comment_id

    async def test_status_walks_every_category(self, backend: TrackerBackend) -> None:
        """Moving an issue through each non-triage category is reflected on every read."""
        created = await _file(backend, "Status walk")
        for category in WALK:
            moved = await backend.tracker.set_status(created.key, category)
            assert moved.status.category is category
            read = await backend.tracker.get_issue(created.key)
            assert read.status.category is category

    async def test_set_status_is_idempotent(self, backend: TrackerBackend) -> None:
        """Setting the status an issue already has leaves it there."""
        created = await _file(backend, "Idempotent status")
        first = await backend.tracker.set_status(created.key, StatusCategory.STARTED)
        second = await backend.tracker.set_status(created.key, StatusCategory.STARTED)
        assert second.status == first.status

    async def test_attach_link_is_visible_once(self, backend: TrackerBackend) -> None:
        """A link attached twice is visible on the issue exactly once."""
        created = await _file(backend, "Link")
        await backend.tracker.attach_link(created.key, LINK_URL, "Contract link")
        await backend.tracker.attach_link(created.key, LINK_URL, "Contract link")
        assert list(await backend.links(created.key)).count(LINK_URL) == 1

    async def test_run_project_is_listed(self, backend: TrackerBackend) -> None:
        """The project the run owns is among the tracker's projects."""
        projects = await backend.tracker.list_projects()
        assert backend.project_id in {project.project_id for project in projects}

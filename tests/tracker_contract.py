"""The behavioural contract every Omnissiah `Tracker` must meet, as a reusable test base.

A tracker's test module subclasses `TrackerContract` and provides a `backend` fixture that
returns a `TrackerBackend`: the tracker under test, a team and project to file into, the
functions that tag titles and names for the run, readers for what the tracker stored that do
not go through the tracker, and setup calls that create tagged documents and initiatives
outside it. The same tests run against `InMemoryTracker` on every PR and
against the live Standupless and Linear e2e workspaces on every staging merge, so a fake
that drifts from the real trackers fails here first.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Final

import pytest

from omnissiah.core import (
    FileUpload,
    IssueDraft,
    IssueKey,
    IssuePriority,
    RelationKind,
    Scope,
    StatusCategory,
)
from omnissiah.core.escalation import (
    DecisionOption,
    DecisionRequest,
    HumanActionQueue,
    HumanActionRequest,
    TrackerNotifier,
    parse_decision,
)
from omnissiah.core.registry import TrackerScopeState
from tests.e2e.settle import await_settled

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
UPLOAD: Final = FileUpload(
    filename="contract-upload.txt",
    content_type="text/plain",
    data=b"Uploaded by the Omnissiah tracker contract.\n",
)
DOCUMENT_CONTENT: Final = "Written by the Omnissiah tracker contract."
DECISION_OPTIONS: Final = (
    DecisionOption("Ship behind a flag (v2)", "Reversible: off by default", recommended=True),
    DecisionOption("Ship to everyone"),
    DecisionOption("Wait for the next release"),
)


@dataclass(frozen=True, slots=True)
class TrackerBackend:
    """One tracker under contract, with the setup its tests need.

    Attributes:
        tracker: The tracker under test.
        team_key: The team key to file issues under, such as "OMNI".
        project_id: A project in that team that the run owns.
        tag: Tags a title so the run's cleanup finds what the test made.
        name: Tags a label, project or initiative name the same way.
        triage_enabled: Whether the team has a triage queue to file into.
        links: Reads the URLs linked on an issue, without going through `tracker`.
        priority: Reads an issue's priority, without going through `tracker`.
        attachments: Reads the titles of the attachments on an issue, without going
            through `tracker`.
        add_document: Creates a document in a project, given the project, a tagged
            title and its content, without going through `tracker`, and returns its id.
        add_initiative: Creates an initiative holding a project, given a tagged name and
            the project, without going through `tracker`, and returns its id.
        relations: Reads the relations an issue holds, read from its own side, without
            going through `tracker`.
        read_lag: How long, in seconds, a read that does not go through `tracker` may lag
            a write before the contract fails it; 0 reads it back once, strictly.
    """

    tracker: Tracker
    team_key: str
    project_id: str
    tag: Callable[[str], str]
    name: Callable[[str], str]
    triage_enabled: bool
    links: Callable[[IssueKey], Awaitable[Sequence[str]]]
    priority: Callable[[IssueKey], Awaitable[IssuePriority]]
    attachments: Callable[[IssueKey], Awaitable[Sequence[str]]]
    add_document: Callable[[str, str, str], Awaitable[str]]
    add_initiative: Callable[[str, str], Awaitable[str]]
    relations: Callable[[IssueKey], Awaitable[Sequence[tuple[RelationKind, IssueKey]]]]
    read_lag: float = 0.0


def _draft(backend: TrackerBackend, title: str, body: str = "") -> IssueDraft:
    """Draft a tagged issue in the backend's project.

    Args:
        backend: The tracker under contract.
        title: The untagged title.
        body: The issue body.

    Returns:
        The draft, with no labels, no priority and no triage.
    """
    return IssueDraft(
        team_key=backend.team_key,
        title=backend.tag(title),
        body=body,
        project_id=backend.project_id,
    )


async def _relations_holding(
    backend: TrackerBackend, key: IssueKey, relation: tuple[RelationKind, IssueKey]
) -> Sequence[tuple[RelationKind, IssueKey]]:
    """Read an issue's relations, waiting up to the backend's read lag for one to show.

    Args:
        backend: The tracker under contract.
        key: The issue whose relations to read.
        relation: The relation the read is waiting for.

    Returns:
        The issue's relations, as first read holding `relation`, or as read once when the
        backend has no read lag.

    Raises:
        TimeoutError: If the relation has not shown by the end of the read lag.
    """
    if not backend.read_lag:
        return await backend.relations(key)
    return await await_settled(
        lambda: backend.relations(key),
        lambda held: relation in held,
        within=backend.read_lag,
        pending=f"{key} still does not read back {relation[0].value} {relation[1]}",
    )


async def _file(backend: TrackerBackend, title: str, body: str = "") -> Issue:
    """File a tagged issue in the backend's project.

    Args:
        backend: The tracker under contract.
        title: The untagged title.
        body: The issue body.

    Returns:
        The created issue.
    """
    return await backend.tracker.create_issue(_draft(backend, title, body))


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
        """A comment is posted as `whoami`, listed on its issue, and a reply keeps its parent."""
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
        assert listed[top.comment_id].body.strip() == "Top-level contract comment."
        assert listed[top.comment_id].author.actor_id == me.actor_id
        assert listed[reply.comment_id].parent_id == top.comment_id

    async def test_comment_is_edited_in_place(self, backend: TrackerBackend) -> None:
        """An edited comment keeps its id and place, and lists with its new body."""
        created = await _file(backend, "Comment edit")
        posted = await backend.tracker.comment(created.key, "Before the contract edit.")
        later = await backend.tracker.comment(created.key, "After the edited comment.")
        edited = await backend.tracker.update_comment(
            created.key, posted.comment_id, "Edited by the contract."
        )
        assert edited.comment_id == posted.comment_id
        assert edited.body.strip() == "Edited by the contract."
        listed = await backend.tracker.list_comments(created.key)
        assert [comment.comment_id for comment in listed] == [
            posted.comment_id,
            later.comment_id,
        ]
        assert listed[0].body.strip() == "Edited by the contract."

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

    async def test_labels_on_create_are_created_once_and_reused(
        self, backend: TrackerBackend
    ) -> None:
        """Missing labels are created on create, repeats collapse, and later issues reuse them."""
        first_label = backend.name("contract-first")
        second_label = backend.name("contract-second")
        created = await backend.tracker.create_issue(
            replace(_draft(backend, "Labels"), labels=(first_label, second_label, first_label))
        )
        assert sorted(created.labels) == sorted((first_label, second_label))
        read = await backend.tracker.get_issue(created.key)
        assert sorted(read.labels) == sorted((first_label, second_label))
        reused = await backend.tracker.create_issue(
            replace(_draft(backend, "Reused label"), labels=(first_label,))
        )
        assert (await backend.tracker.get_issue(reused.key)).labels == (first_label,)

    @pytest.mark.parametrize("priority", list(IssuePriority))
    async def test_priority_on_create_is_kept(
        self, backend: TrackerBackend, priority: IssuePriority
    ) -> None:
        """An issue is created with the draft's priority, as the tracker itself reports it."""
        created = await backend.tracker.create_issue(
            replace(_draft(backend, f"Priority {priority.value}"), priority=priority)
        )
        assert await backend.priority(created.key) is priority

    async def test_triage_draft_follows_the_team_triage_setting(
        self, backend: TrackerBackend
    ) -> None:
        """A triage draft waits in triage where the team has it, and opens normally where not."""
        created = await backend.tracker.create_issue(
            replace(_draft(backend, "Triage"), triage=True)
        )
        read = await backend.tracker.get_issue(created.key)
        if backend.triage_enabled:
            assert created.status.category is StatusCategory.TRIAGE
            assert read.status.category is StatusCategory.TRIAGE
        else:
            assert created.status.category in OPEN_ON_CREATE
            assert read.status.category in OPEN_ON_CREATE

    async def test_uploaded_file_is_attached_to_its_issue(self, backend: TrackerBackend) -> None:
        """An uploaded file returns a URL and is attached to its issue under its filename."""
        created = await _file(backend, "Upload")
        url = await backend.tracker.upload_attachment(created.key, UPLOAD)
        assert url.startswith("https://")
        assert UPLOAD.filename in await backend.attachments(created.key)

    async def test_project_documents_are_listed_with_content(self, backend: TrackerBackend) -> None:
        """A document in a project is listed for that project with its title and content."""
        title = backend.tag("Contract document")
        document_id = await backend.add_document(backend.project_id, title, DOCUMENT_CONTENT)
        documents = {
            document.document_id: document
            for document in await backend.tracker.list_documents(backend.project_id)
        }
        assert documents[document_id].title == title
        assert documents[document_id].content.strip() == DOCUMENT_CONTENT

    async def test_initiative_is_listed_with_its_project(self, backend: TrackerBackend) -> None:
        """An open initiative is listed by name with the project it holds."""
        name = backend.name("contract-initiative")
        initiative_id = await backend.add_initiative(name, backend.project_id)
        initiatives = {
            initiative.initiative_id: initiative
            for initiative in await backend.tracker.list_initiatives()
        }
        listed = initiatives[initiative_id]
        assert listed.name == name
        assert listed.state is TrackerScopeState.OPEN
        assert backend.project_id in listed.project_ids

    async def test_initiative_lead_team_is_set_and_cleared(self, backend: TrackerBackend) -> None:
        """An initiative made led by a team reads back so, and can be made workspace level."""
        tracker = backend.tracker
        created = await tracker.create_initiative(
            backend.name("contract-led-initiative"), lead_team_key=backend.team_key
        )
        assert created.lead_team_key == backend.team_key
        listed = {
            initiative.initiative_id: initiative for initiative in await tracker.list_initiatives()
        }
        assert listed[created.initiative_id].lead_team_key == backend.team_key
        cleared = await tracker.set_initiative_lead_team(created.initiative_id, None)
        assert cleared.lead_team_key is None
        led = await tracker.set_initiative_lead_team(created.initiative_id, backend.team_key)
        assert led.lead_team_key == backend.team_key

    async def test_sub_issue_reads_back_with_its_parent(self, backend: TrackerBackend) -> None:
        """A draft with a parent is filed under it, and reads back naming it."""
        parent = await _file(backend, "Parent")
        child = await backend.tracker.create_issue(
            replace(_draft(backend, "Child"), parent=parent.key)
        )
        assert child.parent == parent.key
        read = await backend.tracker.get_issue(child.key)
        assert read.parent == parent.key
        assert read.project_id == backend.project_id

    async def test_unknown_parent_raises_key_error(self, backend: TrackerBackend) -> None:
        """A draft whose parent does not exist is refused as a KeyError."""
        missing = IssueKey(f"{backend.team_key}-{UNKNOWN_NUMBER}")
        with pytest.raises(KeyError):
            await backend.tracker.create_issue(replace(_draft(backend, "Orphan"), parent=missing))

    @pytest.mark.parametrize("kind", list(RelationKind))
    async def test_relation_reads_back_from_both_sides(
        self, backend: TrackerBackend, kind: RelationKind
    ) -> None:
        """A relation reads from its issue as asked, and from the target as its inverse."""
        issue = await _file(backend, f"Relation {kind.value}")
        target = await _file(backend, f"Relation {kind.value} target")
        await backend.tracker.relate_issues(issue.key, target.key, kind)
        outgoing = (kind, target.key)
        incoming = (kind.inverse, issue.key)
        assert outgoing in await _relations_holding(backend, issue.key, outgoing)
        assert incoming in await _relations_holding(backend, target.key, incoming)

    async def test_relating_twice_keeps_one_relation(self, backend: TrackerBackend) -> None:
        """A relation made twice is held once, read from either side."""
        issue = await _file(backend, "Relate twice")
        target = await _file(backend, "Relate twice target")
        await backend.tracker.relate_issues(issue.key, target.key, RelationKind.BLOCKS)
        await backend.tracker.relate_issues(issue.key, target.key, RelationKind.BLOCKS)
        await backend.tracker.relate_issues(target.key, issue.key, RelationKind.BLOCKED_BY)
        assert list(await backend.relations(issue.key)) == [(RelationKind.BLOCKS, target.key)]

    async def test_relating_an_issue_to_itself_raises_value_error(
        self, backend: TrackerBackend
    ) -> None:
        """An issue cannot be related to itself."""
        issue = await _file(backend, "Self relation")
        with pytest.raises(ValueError, match="itself"):
            await backend.tracker.relate_issues(issue.key, issue.key, RelationKind.RELATES_TO)

    async def test_relating_to_an_unknown_issue_raises_key_error(
        self, backend: TrackerBackend
    ) -> None:
        """A relation to an issue that does not exist is refused as a KeyError."""
        issue = await _file(backend, "Unknown target")
        missing = IssueKey(f"{backend.team_key}-{UNKNOWN_NUMBER}")
        with pytest.raises(KeyError):
            await backend.tracker.relate_issues(issue.key, missing, RelationKind.BLOCKS)

    async def test_decision_comment_reads_back_its_options(self, backend: TrackerBackend) -> None:
        """A decision asked through the tracker reads back with every option intact."""
        created = await _file(backend, "Decision")
        notifier = TrackerNotifier(backend.tracker)
        receipt = await notifier.escalate(
            DecisionRequest(
                issue=created.key,
                question="Which rollout does the contract recommend?",
                options=DECISION_OPTIONS,
                blocked="Nothing; this is a contract test",
                meanwhile="Running the rest of the contract",
            )
        )
        listed = {
            comment.comment_id: comment
            for comment in await backend.tracker.list_comments(created.key)
        }
        assert receipt.comment_id is not None
        assert parse_decision(listed[receipt.comment_id].body) == DECISION_OPTIONS
        await backend.tracker.comment(created.key, "1", parent_id=receipt.comment_id)
        assert await notifier.read_answer(receipt) is None

    async def test_human_action_lands_in_the_queue_blocking_its_issue(
        self, backend: TrackerBackend
    ) -> None:
        """A human action is filed in the configured queue and blocks the issue it unblocks."""
        origin = await _file(backend, "Human action origin")
        queue = HumanActionQueue(
            team_key=backend.team_key, title_prefix="Owner: ", project_id=backend.project_id
        )
        receipt = await TrackerNotifier(backend.tracker, queue).escalate(
            HumanActionRequest(
                origin=origin.key,
                title=backend.tag("Human action"),
                steps=("Read this contract issue", "Close it"),
                why="The tracker contract checks where human actions land.",
                unblocks=(origin.key,),
            )
        )
        filed = await backend.tracker.get_issue(receipt.issue)
        assert filed.title == f"Owner: {backend.tag('Human action')}"
        assert filed.team_key == backend.team_key
        assert filed.project_id == backend.project_id
        assert (RelationKind.BLOCKED_BY, filed.key) in await backend.relations(origin.key)
        assert any(
            filed.key in comment.body for comment in await backend.tracker.list_comments(origin.key)
        )

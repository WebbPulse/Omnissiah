"""The planning methods of `Tracker`, run against `InMemoryTracker`."""

from __future__ import annotations

import pytest

from omnissiah.core import (
    Actor,
    ActorKind,
    IssueDraft,
    IssueKey,
    IssuePriority,
    ProjectDraft,
    ProjectStatus,
    Scope,
)
from omnissiah.core.registry import TrackerInitiative, TrackerProject, TrackerScopeState
from tests.fakes import InMemoryTracker

pytestmark = [pytest.mark.anyio, pytest.mark.component]


@pytest.fixture
def tracker() -> InMemoryTracker:
    """Build an in-memory tracker with two teams, one project and one initiative.

    Returns:
        The tracker.
    """
    tracker = InMemoryTracker(Actor("omnissiah", "Omnissiah", ActorKind.APP))
    tracker.teams = {"OMNI", "CAR"}
    tracker.add_project(TrackerProject(project_id="p1", name="Planning"))
    tracker.add_initiative(TrackerInitiative(initiative_id="i1", name="Launch"))
    return tracker


async def test_move_to_project_records_the_milestone(tracker: InMemoryTracker) -> None:
    """Moving an issue with a milestone puts it in the project and the milestone."""
    issue = await tracker.create_issue(IssueDraft("OMNI", "Plan the work"))
    moved = await tracker.move_to_project(issue.key, "p1", milestone_id="m1")
    assert moved.project_id == "p1"
    assert tracker.milestones[issue.key] == "m1"


async def test_move_to_project_without_a_milestone(tracker: InMemoryTracker) -> None:
    """Moving an issue without a milestone leaves it out of any milestone."""
    issue = await tracker.create_issue(IssueDraft("OMNI", "Plan the work"))
    await tracker.move_to_project(issue.key, "p1")
    assert tracker.milestones[issue.key] is None


async def test_update_issue_changes_only_the_given_fields(tracker: InMemoryTracker) -> None:
    """An edit keeps every field it does not name."""
    issue = await tracker.create_issue(
        IssueDraft("OMNI", "Old title", body="Old body", labels=("bug",))
    )
    edited = await tracker.update_issue(issue.key, title="New title", estimate="M")
    assert edited.title == "New title"
    assert edited.body == "Old body"
    assert edited.labels == ("bug",)
    assert tracker.priorities[issue.key] is IssuePriority.NONE
    assert tracker.estimates[issue.key] == "M"


async def test_update_issue_replaces_labels_and_priority(tracker: InMemoryTracker) -> None:
    """Labels are replaced as a set and the priority is stored."""
    issue = await tracker.create_issue(IssueDraft("OMNI", "Title", labels=("bug",)))
    edited = await tracker.update_issue(
        issue.key, body="Body", priority=IssuePriority.HIGH, labels=["ui", "ui", "chore"]
    )
    assert edited.body == "Body"
    assert edited.labels == ("ui", "chore")
    assert tracker.priorities[issue.key] is IssuePriority.HIGH


async def test_update_issue_rejects_a_blank_estimate(tracker: InMemoryTracker) -> None:
    """A blank estimate is refused."""
    issue = await tracker.create_issue(IssueDraft("OMNI", "Title"))
    with pytest.raises(ValueError, match="estimate"):
        await tracker.update_issue(issue.key, estimate=" ")


async def test_update_issue_unknown_key(tracker: InMemoryTracker) -> None:
    """Editing an issue that does not exist raises KeyError."""
    with pytest.raises(KeyError):
        await tracker.update_issue(IssueKey("OMNI-99"), title="Nope")


async def test_search_issues_matches_every_word_in_one_team(tracker: InMemoryTracker) -> None:
    """Search matches title or body words, ignoring case and other teams."""
    first = await tracker.create_issue(IssueDraft("OMNI", "Add project search"))
    await tracker.create_issue(IssueDraft("OMNI", "Unrelated"))
    second = await tracker.create_issue(
        IssueDraft("OMNI", "Dedupe filing", body="Uses the SEARCH endpoint for project dedupe")
    )
    await tracker.create_issue(IssueDraft("CAR", "Add project search"))
    found = await tracker.search_issues("OMNI", "project search")
    assert [summary.key for summary in found] == [first.key, second.key]
    assert found[0].title == "Add project search"
    assert found[0].status == first.status


async def test_search_issues_ignores_short_queries(tracker: InMemoryTracker) -> None:
    """A query under two characters finds nothing."""
    await tracker.create_issue(IssueDraft("OMNI", "a"))
    assert list(await tracker.search_issues("OMNI", " a ")) == []


async def test_search_issues_unknown_team(tracker: InMemoryTracker) -> None:
    """Searching a team the tracker lacks raises KeyError."""
    with pytest.raises(KeyError):
        await tracker.search_issues("NOPE", "search")


async def test_archive_issue_hides_it_and_unarchive_restores(tracker: InMemoryTracker) -> None:
    """An archived issue leaves scopes and searches until it is restored."""
    issue = await tracker.create_issue(IssueDraft("OMNI", "Archive me"))
    scope = Scope(team_keys=frozenset({"OMNI"}))
    await tracker.archive_issue(issue.key)
    await tracker.archive_issue(issue.key)
    assert list(await tracker.list_scope(scope)) == []
    assert list(await tracker.search_issues("OMNI", "archive")) == []
    assert (await tracker.get_issue(issue.key)).key == issue.key
    await tracker.unarchive_issue(issue.key)
    assert [found.key for found in await tracker.list_scope(scope)] == [issue.key]


async def test_archive_issue_unknown_key(tracker: InMemoryTracker) -> None:
    """Archiving an issue that does not exist raises KeyError."""
    with pytest.raises(KeyError):
        await tracker.archive_issue(IssueKey("OMNI-99"))


async def test_create_project_links_the_initiative(tracker: InMemoryTracker) -> None:
    """A created project carries its stage and joins its initiative."""
    project = await tracker.create_project(
        ProjectDraft(
            "Roadmap",
            ("OMNI",),
            description="The plan",
            status=ProjectStatus.STARTED,
            initiative_id="i1",
        )
    )
    assert project.name == "Roadmap"
    assert project.state is TrackerScopeState.OPEN
    assert tracker.projects[project.project_id] == project
    assert tracker.descriptions[project.project_id] == "The plan"
    assert project.project_id in tracker.initiatives["i1"].project_ids


async def test_create_project_closed_stage(tracker: InMemoryTracker) -> None:
    """A project created in a completed stage is closed."""
    project = await tracker.create_project(
        ProjectDraft("Done", ("OMNI",), status=ProjectStatus.COMPLETED)
    )
    assert project.state is TrackerScopeState.CLOSED


async def test_create_project_unknown_team_or_initiative(tracker: InMemoryTracker) -> None:
    """A draft naming an unknown team or initiative raises KeyError."""
    with pytest.raises(KeyError):
        await tracker.create_project(ProjectDraft("Roadmap", ("NOPE",)))
    with pytest.raises(KeyError):
        await tracker.create_project(ProjectDraft("Roadmap", ("OMNI",), initiative_id="i9"))


def test_project_draft_validates() -> None:
    """A project draft needs a name and non-blank team keys."""
    with pytest.raises(ValueError, match="name"):
        ProjectDraft(" ", ("OMNI",))
    with pytest.raises(ValueError, match="team key"):
        ProjectDraft("Roadmap", ())
    with pytest.raises(ValueError, match="team key"):
        ProjectDraft("Roadmap", ("OMNI", " "))


async def test_update_project_changes_only_the_given_fields(tracker: InMemoryTracker) -> None:
    """An edit renames, restages and links without touching other fields."""
    edited = await tracker.update_project("p1", status=ProjectStatus.CANCELLED, initiative_id="i1")
    assert edited.name == "Planning"
    assert edited.state is TrackerScopeState.CLOSED
    assert "p1" in tracker.initiatives["i1"].project_ids
    renamed = await tracker.update_project("p1", name="Renamed", description="New")
    assert renamed.name == "Renamed"
    assert renamed.state is TrackerScopeState.CLOSED
    assert tracker.descriptions["p1"] == "New"


async def test_update_project_keeps_a_stored_closed_state(tracker: InMemoryTracker) -> None:
    """A project stored closed with no stage stays closed after a rename."""
    tracker.add_project(TrackerProject(project_id="p2", name="Old", state=TrackerScopeState.CLOSED))
    edited = await tracker.update_project("p2", name="Older")
    assert edited.state is TrackerScopeState.CLOSED


async def test_update_project_unknown_ids(tracker: InMemoryTracker) -> None:
    """Editing an unknown project or linking an unknown initiative raises KeyError."""
    with pytest.raises(KeyError):
        await tracker.update_project("p9", name="Nope")
    with pytest.raises(KeyError):
        await tracker.update_project("p1", initiative_id="i9")


async def test_archive_project_round_trip(tracker: InMemoryTracker) -> None:
    """Archiving a project marks it archived and unarchiving restores its state."""
    await tracker.archive_project("p1")
    assert tracker.projects["p1"].state is TrackerScopeState.ARCHIVED
    await tracker.unarchive_project("p1")
    assert tracker.projects["p1"].state is TrackerScopeState.OPEN


async def test_archive_project_unknown_id(tracker: InMemoryTracker) -> None:
    """Archiving or restoring an unknown project raises KeyError."""
    with pytest.raises(KeyError):
        await tracker.archive_project("p9")
    with pytest.raises(KeyError):
        await tracker.unarchive_project("p9")


async def test_create_initiative(tracker: InMemoryTracker) -> None:
    """A created initiative is stored empty with its description."""
    initiative = await tracker.create_initiative("Growth", description="More users")
    assert tracker.initiatives[initiative.initiative_id] == initiative
    assert initiative.project_ids == frozenset()
    assert tracker.descriptions[initiative.initiative_id] == "More users"


async def test_create_initiative_rejects_a_blank_name(tracker: InMemoryTracker) -> None:
    """An initiative needs a name."""
    with pytest.raises(ValueError, match="name"):
        await tracker.create_initiative("  ")

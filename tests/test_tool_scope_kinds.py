"""Tests for the tracker scope a team hub and the workspace hub reach through their tools."""

from __future__ import annotations

import pytest

from omnissiah.core import AgentId, AuditOutcome, Document, Issue, IssueKey, Status
from omnissiah.core.manifest import Autonomy
from omnissiah.core.models import StatusCategory
from omnissiah.core.registry import TrackerProject
from tests.test_tools import HUB, World

pytestmark = [pytest.mark.anyio, pytest.mark.component]

TEAM_HUB = AgentId("team-OMNI")
TODO = Status("Todo", StatusCategory.UNSTARTED)


def _world(agent_id: AgentId = TEAM_HUB) -> World:
    """Build an SME over a tracker with OMNI and WEB projects, issues and documents.

    Args:
        agent_id: The SME.

    Returns:
        The world, with projects `core` (OMNI), `shared` (OMNI and PLAT) and `site` (WEB),
        issues OMNI-170 with no project and WEB-9 in `site`, and documents in each project.
    """
    world = World(Autonomy.PROPOSE, agent_id=agent_id)
    world.tracker.add_project(TrackerProject("core", "Core", team_keys=frozenset({"OMNI"})))
    world.tracker.add_project(
        TrackerProject("shared", "Shared", team_keys=frozenset({"OMNI", "PLAT"}))
    )
    world.tracker.add_project(TrackerProject("site", "Site", team_keys=frozenset({"WEB"})))
    world.tracker.add_issue(Issue(IssueKey("OMNI-170"), "Team level", TODO))
    world.tracker.add_issue(Issue(IssueKey("WEB-9"), "Theirs", TODO, project_id="site"))
    world.tracker.documents["core"] = [Document("d-1", "Core plan", "core plan")]
    world.tracker.documents["site"] = [Document("d-2", "Site plan", "site plan")]
    return world


async def test_a_team_hub_reads_any_issue_of_its_team() -> None:
    """A team hub reads its team's issues, with or without a project, and no other team's."""
    world = _world()
    text, error = await world.call("get_issue", issue="OMNI-170")
    assert not error
    assert '"OMNI-170"' in text
    text, error = await world.call("get_issue", issue="WEB-9")
    assert error
    assert text == "denied: issue WEB-9 is outside this SME's tracker scope"


async def test_a_team_hub_reads_documents_of_its_teams_projects_only() -> None:
    """A team hub reads the documents of a project its team is on, not another team's."""
    world = _world()
    text, error = await world.call("list_documents", project_id="core")
    assert not error
    assert "core plan" in text
    text, error = await world.call("list_documents", project_id="site")
    assert error
    assert "site plan" not in text


async def test_a_team_hub_files_in_any_project_of_its_team() -> None:
    """A team hub files in its team's projects, in its own team when a project has several."""
    world = _world()
    _, error = await world.call(
        "create_issue", project_id="core", title="Core work", estimate="M", priority="low"
    )
    assert not error
    _, error = await world.call(
        "create_issue", project_id="shared", title="Shared work", estimate="M", priority="low"
    )
    assert not error
    assert [(d.project_id, d.team_key) for d in world.tracker.drafts] == [
        ("core", "OMNI"),
        ("shared", "OMNI"),
    ]
    text, error = await world.call("create_issue", project_id="site", title="Sneak")
    assert error
    assert "project site is not one of this SME's projects" in text


async def test_a_team_hub_files_a_team_level_issue_with_no_project() -> None:
    """Omitting project_id files in the team hub's own team, with no project."""
    world = _world()
    text, error = await world.call(
        "create_issue", title="Team chore", estimate="XS", priority="low"
    )
    assert not error
    (draft,) = world.tracker.drafts
    assert draft.team_key == "OMNI"
    assert draft.project_id is None
    created = IssueKey("OMNI-171")
    assert f'"key": "{created}"' in text
    assert await world.ledger.summoned(TEAM_HUB) == frozenset({created})
    text, error = await world.call("create_issue", title="Elsewhere", team="WEB")
    assert error
    assert "team WEB is not this SME's team OMNI" in text


async def test_a_team_level_issue_takes_no_milestone() -> None:
    """A milestone named for a team-level issue is refused, filing nothing."""
    world = _world()
    text, error = await world.call(
        "create_issue", title="Team chore", estimate="S", priority="low", milestone_id="ms-1"
    )
    assert error
    assert "a team-level issue has no project, so omit milestone_id" in text
    assert world.tracker.drafts == []


async def test_a_team_key_as_project_id_points_to_team_level_filing() -> None:
    """Naming the team key as the project is refused with how to file at team level."""
    world = _world()
    text, error = await world.call("create_issue", project_id="OMNI", title="Team chore")
    assert error
    assert "omit project_id to file a team-level issue" in text
    assert world.tracker.drafts == []
    assert world.outcomes == [("create_issue", AuditOutcome.DENIED)]


async def test_a_project_sme_still_needs_its_project_named() -> None:
    """A project SME has no team-level filing and keeps its own project only."""
    world = _world(AgentId("project-core"))
    text, error = await world.call("create_issue", title="Where")
    assert error
    assert "name the project" in text
    text, error = await world.call("get_issue", issue="OMNI-170")
    assert error
    assert "outside this SME's tracker scope" in text
    text, error = await world.call("list_documents", project_id="site")
    assert error
    assert world.tracker.drafts == []


async def test_the_workspace_hub_reads_and_files_across_the_workspace() -> None:
    """The workspace hub reads any team's issues and documents and files follow-ups there."""
    world = _world(HUB)
    for key in ("OMNI-170", "WEB-9"):
        _, error = await world.call("get_issue", issue=key)
        assert not error, key
    text, error = await world.call("list_documents", project_id="site")
    assert not error
    assert "site plan" in text
    _, error = await world.call(
        "file_follow_up", issue="OMNI-170", title="Next", estimate="S", project_id="site"
    )
    assert not error
    (draft,) = world.tracker.drafts
    assert (draft.team_key, draft.project_id) == ("OMNI", "site")


async def test_a_consulted_issue_matches_whatever_case_the_asker_wrote() -> None:
    """An issue the SME was consulted on is reachable however its key was spelled."""
    world = World(Autonomy.PROPOSE, summoned=frozenset({IssueKey("web-9")}))
    world.tracker.add_issue(Issue(IssueKey("WEB-9"), "Theirs", TODO, project_id="WEB"))
    for name, arguments in (
        ("get_issue", {}),
        ("list_comments", {}),
        ("comment_on_issue", {"body": "Advice."}),
    ):
        _, error = await world.call(name, issue="WEB-9", **arguments)
        assert not error, name
    assert [c.body for c in world.tracker.comments[IssueKey("WEB-9")]] == ["Advice."]

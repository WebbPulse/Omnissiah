"""Tests for summons routing: scope SME or ad-hoc SME, and the events a summons wakes."""

from datetime import UTC, datetime

import pytest

from omnissiah.core.events import event_key
from omnissiah.core.models import (
    Actor,
    ActorKind,
    AgentId,
    Event,
    Issue,
    IssueKey,
    Scope,
    Status,
    StatusCategory,
    WakeReason,
)
from omnissiah.core.registry import ADHOC_AGENT_ID
from omnissiah.core.summons import (
    Reroutes,
    Summons,
    SummonsKind,
    route_summons,
    summons_event,
    summons_owner,
    without_scope_entries,
)

WHEN = datetime(2026, 12, 9, 12, tzinfo=UTC)
TODO = Status("Todo", StatusCategory.UNSTARTED)
PERSON = Actor("user-1", "tyler", ActorKind.HUMAN)
WEB_SME = AgentId("project-WEB")
PLATFORM_SME = AgentId("initiative-PLATFORM")
OWNERS = (
    (WEB_SME, Scope(project_ids=frozenset({"WEB"}))),
    (PLATFORM_SME, Scope(project_ids=frozenset({"WEB", "UI"}))),
)


def _issue(key: str, project_id: str | None) -> Issue:
    """Build an issue in a project.

    Args:
        key: The issue key.
        project_id: The project, or None for none.

    Returns:
        The issue.
    """
    return Issue(IssueKey(key), f"{key} title", TODO, project_id=project_id)


def _summons(kind: SummonsKind, issue: Issue, upstream_id: str = "up-1") -> Summons:
    """Build a summons from the tracker.

    Args:
        kind: How the agent was summoned.
        issue: The issue.
        upstream_id: The summoning change's upstream ID.

    Returns:
        The summons.
    """
    return Summons(kind, issue, upstream_id, WHEN, "standupless", actor=PERSON)


@pytest.mark.parametrize("kind", list(SummonsKind))
def test_out_of_scope_summons_routes_to_the_adhoc_sme(kind: SummonsKind) -> None:
    """A delegation, assignment or mention on an issue no scope holds wakes the ad-hoc SME."""
    event = route_summons(_summons(kind, _issue("CAR-1", "CAR")), OWNERS)
    assert event.agent_id == ADHOC_AGENT_ID
    assert event.issue == "CAR-1"


@pytest.mark.parametrize("kind", list(SummonsKind))
def test_in_scope_summons_routes_to_the_scope_sme(kind: SummonsKind) -> None:
    """A summons on an issue an enabled scope holds wakes that scope's SME."""
    event = route_summons(_summons(kind, _issue("UI-3", "UI")), OWNERS)
    assert event.agent_id == PLATFORM_SME


def test_first_owner_whose_scope_holds_the_issue_wins() -> None:
    """When two scopes hold the issue, the earlier, more specific owner gets the summons."""
    assert summons_owner(_issue("WEB-2", "WEB"), OWNERS) == WEB_SME
    assert summons_owner(_issue("WEB-2", "WEB"), OWNERS[::-1]) == PLATFORM_SME


def test_no_owners_routes_everything_to_the_adhoc_sme() -> None:
    """With no enabled scope at all, every summons goes to the ad-hoc SME."""
    assert summons_owner(_issue("WEB-2", "WEB"), ()) == ADHOC_AGENT_ID
    assert summons_owner(_issue("X-1", None), ()) == ADHOC_AGENT_ID


def test_delegation_and_mention_share_the_existing_key_recipes() -> None:
    """A delegation summons is keyed by its agent session and a mention by its comment."""
    issue = _issue("CAR-1", "CAR")
    delegated = summons_event(_summons(SummonsKind.DELEGATION, issue, "session-9"), WEB_SME)
    mentioned = summons_event(_summons(SummonsKind.MENTION, issue, "comment-4"), WEB_SME)
    assert delegated.reason is WakeReason.DELEGATION
    assert delegated.event_id == event_key(WakeReason.DELEGATION, "standupless", "session-9")
    assert mentioned.reason is WakeReason.MENTION
    assert mentioned.event_id == event_key(WakeReason.COMMENT, "standupless", "comment-4")


def test_assignment_wakes_as_delegation_keyed_apart_from_sessions() -> None:
    """An assignment wakes with the delegation reason under its own key."""
    issue = _issue("CAR-1", "CAR")
    event = summons_event(_summons(SummonsKind.ASSIGNMENT, issue, "act-7"), ADHOC_AGENT_ID)
    assert event.reason is WakeReason.DELEGATION
    assert event.event_id == event_key(
        WakeReason.DELEGATION, "standupless", "assigned", "CAR-1", "act-7"
    )
    assert event.event_id != event_key(WakeReason.DELEGATION, "standupless", "act-7")


def test_summons_event_carries_the_issue_actor_and_time() -> None:
    """The event names the issue, who summoned, when, and falls back to the issue title."""
    issue = _issue("CAR-1", "CAR")
    event = summons_event(_summons(SummonsKind.MENTION, issue), ADHOC_AGENT_ID)
    assert event.subject == "CAR-1 title"
    assert event.actor == PERSON
    assert event.occurred_at == WHEN
    assert event.source == "standupless"
    worded = Summons(SummonsKind.MENTION, issue, "c-1", WHEN, "linear", subject="please look")
    assert summons_event(worded, ADHOC_AGENT_ID).subject == "please look"


def test_delegation_keeps_its_agent_session() -> None:
    """A summons that opened an agent session passes the session on to the event."""
    summons = Summons(
        SummonsKind.DELEGATION,
        _issue("CAR-1", "CAR"),
        "session-9",
        WHEN,
        "linear",
        agent_session_id="session-9",
    )
    assert summons_event(summons, ADHOC_AGENT_ID).agent_session_id == "session-9"


@pytest.mark.parametrize(
    ("upstream_id", "source", "occurred_at"),
    [("", "linear", WHEN), ("c-1", "", WHEN), ("c-1", "linear", datetime(2026, 12, 9))],  # noqa: DTZ001
)
def test_summons_rejects_missing_identifiers_and_naive_times(
    upstream_id: str, source: str, occurred_at: datetime
) -> None:
    """A summons needs an upstream ID, a source and an aware time."""
    with pytest.raises(ValueError, match="summons"):
        Summons(SummonsKind.MENTION, _issue("CAR-1", "CAR"), upstream_id, occurred_at, source)


def test_scope_entry_events_are_dropped_and_others_kept_in_order() -> None:
    """An issue entering a scope wakes nothing; every other event passes through."""

    def event(reason: WakeReason, upstream_id: str) -> Event:
        """Build an event.

        Args:
            reason: The wake reason.
            upstream_id: The upstream ID.

        Returns:
            The event.
        """
        return Event(event_key(reason, "s", upstream_id), WEB_SME, reason, WHEN)

    entered = event(WakeReason.ISSUE_ENTERED_SCOPE, "a")
    comment = event(WakeReason.COMMENT, "b")
    delegated = event(WakeReason.DELEGATION, "c")
    assert without_scope_entries([entered, comment, entered, delegated]) == (comment, delegated)
    assert without_scope_entries([entered]) == ()


HUB_SME = AgentId("workspace-acme")


def _comment(upstream_id: str, agent_id: AgentId) -> Event:
    """Build a plain comment event for one SME.

    Args:
        upstream_id: The comment's upstream ID.
        agent_id: The SME it wakes.

    Returns:
        The event.
    """
    return Event(
        event_key(WakeReason.COMMENT, "s", upstream_id), agent_id, WakeReason.COMMENT, WHEN
    )


def test_a_summons_routed_off_scope_keeps_its_comment_from_the_scope_smes() -> None:
    """Only the SME a rerouted summons woke keeps events for its comment."""
    reroutes = Reroutes()
    hub_mention = Event(
        event_key(WakeReason.MENTION, "s", "c-1"), HUB_SME, WakeReason.MENTION, WHEN
    )
    reroutes.note(hub_mention, [WEB_SME, PLATFORM_SME])

    kept = reroutes.keep(
        [_comment("c-1", WEB_SME), _comment("c-1", HUB_SME), _comment("c-2", WEB_SME)]
    )

    assert kept == (_comment("c-1", HUB_SME), _comment("c-2", WEB_SME))


def test_a_summons_routed_to_a_scope_sme_drops_nothing() -> None:
    """A summons that woke one of the issue's scope SMEs leaves the others their comment."""
    reroutes = Reroutes()
    reroutes.note(_comment("c-1", WEB_SME), [WEB_SME, PLATFORM_SME])

    events = [_comment("c-1", WEB_SME), _comment("c-1", PLATFORM_SME)]

    assert reroutes.keep(events) == tuple(events)


def test_reroutes_forget_the_oldest_past_their_limit() -> None:
    """Past its limit the oldest rerouted summons is forgotten."""
    reroutes = Reroutes(limit=1)
    reroutes.note(_comment("c-1", HUB_SME), [WEB_SME])
    reroutes.note(_comment("c-2", HUB_SME), [WEB_SME])

    assert reroutes.keep([_comment("c-1", WEB_SME), _comment("c-2", WEB_SME)]) == (
        _comment("c-1", WEB_SME),
    )


def _in_session(upstream_id: str, agent_id: AgentId, session_id: str = "ses-1") -> Event:
    """Build a prompt event in an agent session for one SME.

    Args:
        upstream_id: The prompt's upstream ID.
        agent_id: The SME it wakes.
        session_id: The agent session it belongs to.

    Returns:
        The event.
    """
    return Event(
        event_key(WakeReason.COMMENT, "s", upstream_id),
        agent_id,
        WakeReason.COMMENT,
        WHEN,
        agent_session_id=session_id,
    )


def _hub_session_mention() -> Event:
    """Build the hub SME's mention event for a session a cross-area @mention opened.

    Returns:
        The event.
    """
    return Event(
        event_key(WakeReason.MENTION, "s", "c-1"),
        HUB_SME,
        WakeReason.MENTION,
        WHEN,
        agent_session_id="ses-1",
    )


def test_a_prompt_in_a_rerouted_session_wakes_only_the_rerouted_sme() -> None:
    """A prompt keyed apart from the summons still goes to the SME the session was routed to."""
    reroutes = Reroutes()
    reroutes.note(_hub_session_mention(), [WEB_SME, PLATFORM_SME])

    kept = reroutes.keep(
        [
            _in_session("act-1", WEB_SME),
            _in_session("act-1", PLATFORM_SME),
            _in_session("act-2", WEB_SME, session_id="ses-other"),
        ]
    )

    assert kept == (
        _in_session("act-1", HUB_SME),
        _in_session("act-2", WEB_SME, session_id="ses-other"),
    )


def test_a_session_answered_by_another_summons_belongs_to_its_sme() -> None:
    """A session opened by a change another summons answered goes to that summons' SME."""
    reroutes = Reroutes()
    inbox_mention = Event(
        event_key(WakeReason.MENTION, "s", "c-1"), HUB_SME, WakeReason.MENTION, WHEN
    )
    reroutes.note(inbox_mention, [WEB_SME])
    reroutes.note_session("ses-1", inbox_mention, [WEB_SME])

    assert reroutes.keep([_in_session("act-1", WEB_SME)]) == (_in_session("act-1", HUB_SME),)


def test_a_session_kept_in_scope_leaves_its_prompts_to_the_scope_smes() -> None:
    """A session its scope SME answered is not redirected."""
    reroutes = Reroutes()
    in_scope = Event(
        event_key(WakeReason.MENTION, "s", "c-1"),
        WEB_SME,
        WakeReason.MENTION,
        WHEN,
        agent_session_id="ses-1",
    )
    reroutes.note(in_scope, [WEB_SME, PLATFORM_SME])
    reroutes.note_session("ses-1", in_scope, [WEB_SME, PLATFORM_SME])
    events = [_in_session("act-1", WEB_SME), _in_session("act-1", PLATFORM_SME)]

    assert reroutes.keep(events) == tuple(events)

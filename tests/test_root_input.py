"""Tests for routing human input to the root SME while machine events keep edge routing."""

from collections.abc import Sequence
from datetime import UTC, datetime

import pytest

from omnissiah.core.delegation import DelegationDirectory, DelegationTarget
from omnissiah.core.events import event_key
from omnissiah.core.manifest import (
    Autonomy,
    Model,
    TrackerScope,
    TrackerScopeKind,
    parse_manifest,
)
from omnissiah.core.models import Actor, ActorKind, AgentId, Event, IssueKey, WakeReason
from omnissiah.core.prompt import build_sme_prompt
from omnissiah.core.registry import Sme, SmeStatus, sme_id
from omnissiah.core.root_input import is_human_input, to_root
from omnissiah.core.sme_tree import NodeKind, NodeState
from omnissiah.core.turn import registry_profiles
from omnissiah.local.app import root_input_sink
from tests.fakes import InMemoryRegistryStore

pytestmark = [pytest.mark.anyio, pytest.mark.component]

NOW = datetime(2026, 12, 11, 12, tzinfo=UTC)
BOT = Actor("app-1", "omnissiah", ActorKind.APP)
PERSON = Actor("user-1", "tyler", ActorKind.HUMAN)
ROOT = sme_id(TrackerScope(TrackerScopeKind.WORKSPACE, "acme"))
ROADMAP = sme_id(TrackerScope(TrackerScopeKind.INITIATIVE, "ROADMAP"))
OMNI = sme_id(TrackerScope(TrackerScopeKind.PROJECT, "OMNI"))
TEAM = sme_id(TrackerScope(TrackerScopeKind.TEAM, "OMNI"))
MANIFEST = parse_manifest(
    """
version: 1
scopes:
  - id: hub
    tracker: {kind: workspace, id: acme}
    repos: []
    checks: []
    model: claude-opus-5-5
  - id: omni
    tracker: {kind: team, id: OMNI}
    repos:
      - repo: acme/omni
        paths: ["**"]
    checks: []
    autonomy: propose
    model: claude-opus-5-5
"""
)


def _event(
    reason: WakeReason,
    agent_id: AgentId = OMNI,
    actor: Actor | None = PERSON,
    upstream_id: str = "a",
    pull_request: int | None = None,
) -> Event:
    """Build a routed event.

    Args:
        reason: The wake reason.
        agent_id: The SME it was routed to.
        actor: Who caused it.
        upstream_id: Its upstream ID.
        pull_request: The pull request it concerns, if any.

    Returns:
        The event.
    """
    return Event(
        event_key(reason, "standupless", upstream_id),
        agent_id,
        reason,
        NOW,
        actor=actor,
        issue=IssueKey("OMNI-1"),
        pull_request=pull_request,
        source="standupless",
    )


def _sme(agent_id: AgentId, kind: TrackerScopeKind, scope_ids: tuple[str, ...] = ()) -> Sme:
    """Build an SME.

    Args:
        agent_id: Its agent ID.
        kind: The kind of tracker scope it owns.
        scope_ids: The manifest scopes it serves.

    Returns:
        The SME.
    """
    return Sme(
        agent_id=agent_id,
        tracker=TrackerScope(kind, agent_id.split("-", 1)[1]),
        name=agent_id,
        status=SmeStatus.DORMANT,
        autonomy=Autonomy.OBSERVE,
        model=Model.OPUS,
        scope_ids=scope_ids,
    )


def _registry(*smes: Sme) -> InMemoryRegistryStore:
    """Build a registry holding the given SMEs.

    Args:
        *smes: The SMEs.

    Returns:
        The registry.
    """
    registry = InMemoryRegistryStore()
    for sme in smes:
        registry.smes[sme.agent_id] = sme
    return registry


def _tree() -> DelegationDirectory:
    """Build a directory of a root, a team hub and an opted-out project.

    Returns:
        The directory, root first.
    """
    return DelegationDirectory(
        (
            DelegationTarget(ROOT, "hub", "Acme", NodeKind.ROOT, NodeState.ACTIVE, None),
            DelegationTarget(TEAM, "omni", "OMNI", NodeKind.TEAM, NodeState.ACTIVE, "hub"),
            DelegationTarget(
                OMNI, "omni-web", "Web", NodeKind.PROJECT, NodeState.OPTED_OUT, "omni"
            ),
        )
    )


@pytest.mark.parametrize(
    "reason", [WakeReason.COMMENT, WakeReason.MENTION, WakeReason.DELEGATION]
)
def test_a_person_talking_wakes_the_root(reason: WakeReason) -> None:
    """A person's comment, mention or delegation is retargeted to the root."""
    (event,) = to_root([_event(reason)], ROOT)
    assert event.agent_id == ROOT
    assert event.reason is reason
    assert event.actor == PERSON


def test_an_unknown_actor_counts_as_a_person() -> None:
    """A comment whose author is unknown is treated as a person's."""
    assert is_human_input(_event(WakeReason.COMMENT, actor=None))
    assert not is_human_input(_event(WakeReason.COMMENT, actor=BOT))


def test_an_app_comment_keeps_its_owner() -> None:
    """A comment an app made stays with the SME it was routed to."""
    event = _event(WakeReason.COMMENT, actor=BOT)
    assert to_root([event], ROOT) == (event,)


def test_without_a_root_nothing_moves() -> None:
    """With no workspace SME, every event keeps its SME."""
    events = [_event(WakeReason.MENTION), _event(WakeReason.CI_FAILED, actor=None)]
    assert to_root(events, None) == tuple(events)


def test_one_change_seen_by_several_smes_reaches_the_root_once() -> None:
    """The same comment routed to a project and its initiative wakes the root once."""
    events = [_event(WakeReason.COMMENT, OMNI), _event(WakeReason.COMMENT, ROADMAP)]
    routed = to_root(events, ROOT)
    assert [event.agent_id for event in routed] == [ROOT]


def test_a_person_stop_reaches_the_owner_and_the_root() -> None:
    """A stop a person sends is kept for its SME and copied to the root."""
    routed = to_root([_event(WakeReason.STOP)], ROOT)
    assert [event.agent_id for event in routed] == [OMNI, ROOT]


@pytest.mark.parametrize(
    "reason",
    [
        WakeReason.CI_PASSED,
        WakeReason.CI_FAILED,
        WakeReason.PR_REVIEW,
        WakeReason.MERGE_CONFLICT,
        WakeReason.PR_MERGED,
        WakeReason.TIMED_REWAKE,
        WakeReason.ADVICE_REQUESTED,
    ],
)
def test_machine_events_keep_their_owner(reason: WakeReason) -> None:
    """CI, pull request state, re-wakes and asks between SMEs never move to the root."""
    event = _event(reason, pull_request=7)
    assert to_root([event], ROOT) == (event,)


async def test_ci_passing_on_a_linked_pr_wakes_that_sme_and_nothing_above_it() -> None:
    """A `ci_passed` on a PR linked to an SME's ticket wakes that SME, not its parents."""
    registry = _registry(
        _sme(ROOT, TrackerScopeKind.WORKSPACE, ("hub",)),
        _sme(ROADMAP, TrackerScopeKind.INITIATIVE, ("roadmap",)),
        _sme(OMNI, TrackerScopeKind.PROJECT, ("omni",)),
    )
    delivered: list[Event] = []

    async def sink(events: Sequence[Event]) -> None:
        """Record what is delivered."""
        delivered.extend(events)

    ci = _event(WakeReason.CI_PASSED, OMNI, actor=None, upstream_id="ci", pull_request=7)
    app_ci = _event(WakeReason.CI_PASSED, OMNI, actor=BOT, upstream_id="ci-app", pull_request=7)
    await root_input_sink(sink, registry)([ci, app_ci])
    assert delivered == [ci, app_ci]
    assert {event.agent_id for event in delivered} == {OMNI}


async def test_root_input_sink_sends_a_person_mention_to_the_root() -> None:
    """The poller sink reads the root from the registry and retargets a person's mention."""
    registry = _registry(
        _sme(ROOT, TrackerScopeKind.WORKSPACE, ("hub",)),
        _sme(OMNI, TrackerScopeKind.PROJECT, ("omni",)),
    )
    delivered: list[Event] = []

    async def sink(events: Sequence[Event]) -> None:
        """Record what is delivered."""
        delivered.extend(events)

    await root_input_sink(sink, registry)([_event(WakeReason.MENTION, pull_request=3)])
    assert [(event.agent_id, event.pull_request) for event in delivered] == [(ROOT, 3)]


async def test_root_input_sink_delivers_an_empty_page_without_reading_the_registry() -> None:
    """An empty page is passed on as is."""
    delivered: list[Sequence[Event]] = []

    async def sink(events: Sequence[Event]) -> None:
        """Record each page."""
        delivered.append(events)

    await root_input_sink(sink, InMemoryRegistryStore())([])
    assert delivered == [()]


def test_the_root_prompt_says_it_is_one_voice_and_lists_the_tree() -> None:
    """The workspace hub's prompt lists its SMEs, indented by depth, and says to delegate."""
    prompt = build_sme_prompt(MANIFEST, "hub", delegates=_tree())
    assert "# You are the one voice" in prompt
    assert "delegate" in prompt
    assert f"- omni ({TEAM}, team: OMNI)" in prompt
    assert f"  - omni-web ({OMNI}, project: Web), opted_out, takes no work" in prompt
    assert f"- hub ({ROOT}" not in prompt


def test_the_root_prompt_with_no_smes_below_says_to_answer_alone() -> None:
    """A tree holding only the root tells it to answer everything itself."""
    tree = DelegationDirectory(_tree().targets[:1])
    prompt = build_sme_prompt(MANIFEST, "hub", delegates=tree)
    assert "None yet: answer everything yourself." in prompt


def test_only_the_workspace_prompt_gets_the_tree() -> None:
    """Other SMEs, and a hub whose tree was not read, have no one-voice section."""
    assert "# You are the one voice" not in build_sme_prompt(MANIFEST, "omni", delegates=_tree())
    assert "# You are the one voice" not in build_sme_prompt(MANIFEST, "hub")


async def test_registry_profiles_read_the_tree_for_the_root_only() -> None:
    """Only the workspace hub's turn reads the tree, and a failed read leaves it out."""
    reads: list[str] = []
    failing = False

    async def tree() -> DelegationDirectory:
        """Read the tree, or fail when told to."""
        reads.append("read")
        if failing:
            msg = "tracker down"
            raise RuntimeError(msg)
        return _tree()

    registry = _registry(
        _sme(ROOT, TrackerScopeKind.WORKSPACE, ("hub",)),
        _sme(TEAM, TrackerScopeKind.TEAM, ("omni",)),
    )
    resolve = registry_profiles(registry, MANIFEST, tree=tree)
    assert "# You are the one voice" not in (await resolve(TEAM)).system_prompt
    assert reads == []
    assert "# You are the one voice" in (await resolve(ROOT)).system_prompt
    failing = True
    assert "# You are the one voice" not in (await resolve(ROOT)).system_prompt
    assert reads == ["read", "read"]

"""Tests for the hub's constraint tools and the merge gate that honours them."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from functools import partial
from typing import TYPE_CHECKING

import pytest

from omnissiah.core import (
    AgentId,
    AuditOutcome,
    CheckConclusion,
    CheckRun,
    CheckStatus,
    MergeState,
)
from omnissiah.core.constraints import ReleaseFreeze
from omnissiah.core.manifest import Autonomy
from omnissiah.core.merging import await_mergeability
from omnissiah.core.ownership import Principal, PrincipalKind
from omnissiah.tools import SmeToolset
from tests.fakes import InMemoryConstraintStore
from tests.test_tools import HEAD, HUB, ISSUE, REPO, SME, World

if TYPE_CHECKING:
    from omnissiah.core.constraints import Constraint, ConstraintStore, Rule

pytestmark = [pytest.mark.anyio, pytest.mark.component]

CONSTRAINT_TOOLS = {"add_constraint", "lift_constraint", "list_constraints"}
OWNER = Principal("alice", PrincipalKind.PERSON)


class UnreadableStore(InMemoryConstraintStore):
    """A constraint store whose reads fail, as a corrupt or locked database would."""

    async def constraints(self) -> tuple[Constraint, ...]:
        """Fail to read.

        Raises:
            OSError: Always.
        """
        msg = "database is locked"
        raise OSError(msg)


def _world(
    autonomy: Autonomy,
    *,
    agent_id: AgentId = HUB,
    store: ConstraintStore | None = None,
) -> tuple[World, InMemoryConstraintStore]:
    """Build an SME's world with a constraint store wired into its tools.

    Args:
        autonomy: The SME's autonomy.
        agent_id: The SME.
        store: The store to wire in, or None for a fresh in-memory one.

    Returns:
        The world and the in-memory store, fresh when `store` was given.
    """
    world = World(autonomy, agent_id=agent_id, summoned=frozenset({ISSUE}))
    memory = InMemoryConstraintStore(world.clock)
    world.context = replace(world.context, constraints=store or memory)
    world.toolset = SmeToolset(
        world.context,
        world.audit,
        clock=world.clock,
        mergeability=partial(
            await_mergeability, sleep=world.stopwatch.sleep, clock=world.stopwatch
        ),
        sleep=world.stopwatch.sleep,
    )
    return world, memory


def _mergeable(world: World, *, head_ref: str = "tw/x", base_ref: str = "staging") -> None:
    """Store the SME's clean pull request #1 with a worktree and passing checks.

    Args:
        world: The world.
        head_ref: The branch it comes from.
        base_ref: The branch it merges into.
    """
    pull_request = replace(
        world.add_pull_request(1),
        head_ref=head_ref,
        base_ref=base_ref,
        merge_state=MergeState.CLEAN,
    )
    world.forge.add_pull_request(pull_request)
    world.check_out(head_ref, HEAD, "src/a.py")
    world.forge.checks[HEAD] = [CheckRun("pytest", CheckStatus.COMPLETED, CheckConclusion.SUCCESS)]


async def _freeze(
    store: InMemoryConstraintStore, branch: str | None, until: timedelta | None = None
) -> Constraint:
    """Record a freeze on the test repository as a person.

    Args:
        store: The store.
        branch: The frozen branch, or None for every branch.
        until: How long from now the freeze lasts, or None to hold until lifted.

    Returns:
        The constraint.
    """
    end = None if until is None else store.clock() + until
    rule: Rule = ReleaseFreeze(REPO, branch, end)
    return await store.add(rule, "release week", OWNER)


def test_only_the_hub_is_offered_the_constraint_tools() -> None:
    """The workspace hub gets the constraint tools; an area SME does not."""
    hub, _ = _world(Autonomy.PROPOSE)
    area, _ = _world(Autonomy.PROPOSE, agent_id=SME)
    assert {tool.name for tool in hub.toolset.tools} >= CONSTRAINT_TOOLS
    assert not {tool.name for tool in area.toolset.tools} & CONSTRAINT_TOOLS


def test_the_hub_is_not_offered_the_tools_without_a_store() -> None:
    """Without a constraint store the hub has nothing to manage."""
    world = World(Autonomy.PROPOSE, agent_id=HUB)
    assert not {tool.name for tool in world.toolset.tools} & CONSTRAINT_TOOLS


async def test_the_hub_records_lists_and_lifts_a_freeze() -> None:
    """Each write is audited with the hub's identity, the constraint and the reason."""
    world, store = _world(Autonomy.PROPOSE)

    added, error = await world.call(
        "add_constraint",
        kind="release_freeze",
        repo=REPO,
        branch="main",
        until="2026-01-08T00:00:00Z",
        reason="do not merge to main until the release ships",
    )
    assert not error, added
    recorded = json.loads(added)
    assert recorded["created_by"] == HUB
    assert recorded["active"] is True
    (constraint,) = await store.constraints()
    assert constraint.created_by == Principal(HUB, PrincipalKind.AGENT)

    listed, error = await world.call("list_constraints")
    assert not error
    assert [item["id"] for item in json.loads(listed)] == [constraint.id]

    lifted, error = await world.call("lift_constraint", constraint=constraint.id)
    assert not error, lifted
    assert json.loads(lifted)["active"] is False
    listed, _ = await world.call("list_constraints")
    assert json.loads(listed) == []
    listed, _ = await world.call("list_constraints", include_inactive=True)
    assert len(json.loads(listed)) == 1

    writes = [event for event in world.audit.events if event.tool != "list_constraints"]
    assert [(event.tool, event.outcome) for event in writes] == [
        ("add_constraint", AuditOutcome.DONE),
        ("lift_constraint", AuditOutcome.DONE),
    ]
    assert all(event.agent_id == HUB for event in writes)
    reason = "do not merge to main until the release ships"
    assert writes[0].detail == f"recorded constraint {constraint.id}: {reason}"
    assert writes[1].detail == f"lifted constraint {constraint.id}: {reason}"


async def test_the_hub_ties_changes_into_one_release() -> None:
    """A same-release constraint names at least two changes."""
    world, store = _world(Autonomy.PROPOSE)
    text, error = await world.call(
        "add_constraint",
        kind="same_release",
        members=[f"{REPO}#1", f"{REPO}#2"],
        reason="the API and its client ship together",
    )
    assert not error, text
    (constraint,) = await store.constraints()
    assert constraint.kind.value == "same_release"


@pytest.mark.parametrize("until", ["2026-01-08T00:00:00", "next tuesday"])
async def test_a_freeze_end_without_an_offset_is_refused(until: str) -> None:
    """A naive or malformed end is refused, so a freeze never ends at a guessed time."""
    world, store = _world(Autonomy.PROPOSE)
    text, error = await world.call(
        "add_constraint", kind="release_freeze", repo=REPO, until=until, reason="freeze"
    )
    assert error
    assert "offset" in text
    assert await store.constraints() == ()


async def test_the_hub_cannot_lift_a_persons_constraint() -> None:
    """An agent lifts only the constraints it recorded itself."""
    world, store = _world(Autonomy.PROPOSE)
    constraint = await _freeze(store, "main")
    text, error = await world.call("lift_constraint", constraint=constraint.id)
    assert error
    assert text.startswith("denied:")
    assert world.outcomes == [("lift_constraint", AuditOutcome.DENIED)]
    (still,) = await store.constraints()
    assert still.lifted_at is None


async def test_a_freeze_expires_on_its_own() -> None:
    """Once `until` passes the freeze no longer lists as active."""
    world, store = _world(Autonomy.PROPOSE)
    await _freeze(store, "main", until=timedelta(hours=1))
    listed, _ = await world.call("list_constraints")
    assert len(json.loads(listed)) == 1
    world.clock.advance(timedelta(hours=2))
    listed, _ = await world.call("list_constraints")
    assert json.loads(listed) == []


async def test_a_freeze_on_the_base_refuses_a_feature_merge() -> None:
    """A feature merge into a frozen branch is denied with the constraint and its reason."""
    world, store = _world(Autonomy.ACT, agent_id=SME)
    constraint = await _freeze(store, "staging")
    _mergeable(world)
    text, error = await world.call("merge_pull_request", repo=REPO, number=1, issue=ISSUE)
    assert error
    assert text.startswith("denied: an active hub constraint forbids this merge")
    assert f"constraint {constraint.id}: {REPO}@staging is frozen: release week" in text
    assert "escalate_decision" in text
    assert world.forge.merges == []
    assert world.outcomes == [("merge_pull_request", AuditOutcome.DENIED)]


async def test_a_freeze_on_another_branch_lets_a_feature_merge_through() -> None:
    """A freeze on main does not stop a feature merging into staging."""
    world, store = _world(Autonomy.ACT, agent_id=SME)
    await _freeze(store, "main")
    _mergeable(world)
    text, error = await world.call("merge_pull_request", repo=REPO, number=1, issue=ISSUE)
    assert not error, text
    assert world.forge.merges


@pytest.mark.parametrize("frozen", ["main", "staging"])
async def test_a_freeze_on_either_end_refuses_a_release(frozen: str) -> None:
    """A release out of staging into main is refused when either branch is frozen."""
    world, store = _world(Autonomy.ACT, agent_id=SME)
    constraint = await _freeze(store, frozen)
    _mergeable(world, head_ref="staging", base_ref="main")
    text, error = await world.call("merge_pull_request", repo=REPO, number=1, issue=ISSUE)
    assert error
    assert f"constraint {constraint.id}: {REPO}@{frozen} is frozen" in text
    assert world.forge.merges == []


async def test_a_freeze_with_an_end_asks_only_for_a_deferral() -> None:
    """A freeze that will expire needs no escalation."""
    world, store = _world(Autonomy.ACT, agent_id=SME)
    await _freeze(store, "staging", until=timedelta(days=1))
    _mergeable(world)
    text, error = await world.call("merge_pull_request", repo=REPO, number=1, issue=ISSUE)
    assert error
    assert "until the constraint expires or is lifted" in text
    assert "escalate_decision" not in text


async def test_a_lifted_freeze_lets_the_merge_through() -> None:
    """Once the freeze is lifted the same merge goes ahead."""
    world, store = _world(Autonomy.ACT, agent_id=SME)
    constraint = await _freeze(store, "staging")
    await store.lift(constraint.id, OWNER)
    _mergeable(world)
    text, error = await world.call("merge_pull_request", repo=REPO, number=1, issue=ISSUE)
    assert not error, text
    assert world.forge.merges


async def test_an_expired_freeze_lets_the_merge_through() -> None:
    """Once the freeze's end passes the same merge goes ahead."""
    world, store = _world(Autonomy.ACT, agent_id=SME)
    await _freeze(store, "staging", until=timedelta(hours=1))
    world.clock.advance(timedelta(hours=2))
    _mergeable(world)
    text, error = await world.call("merge_pull_request", repo=REPO, number=1, issue=ISSUE)
    assert not error, text
    assert world.forge.merges


async def test_an_unreadable_store_refuses_every_merge() -> None:
    """The gate fails closed when the constraints cannot be read."""
    world, _ = _world(Autonomy.ACT, agent_id=SME, store=UnreadableStore())
    _mergeable(world)
    text, error = await world.call("merge_pull_request", repo=REPO, number=1, issue=ISSUE)
    assert error
    assert "the hub's constraints cannot be read" in text
    assert world.forge.merges == []


async def test_merge_context_lists_a_blocking_constraint() -> None:
    """The merge context names the constraint among the blockers."""
    world, store = _world(Autonomy.ACT, agent_id=SME)
    constraint = await _freeze(store, "staging")
    _mergeable(world)
    text, error = await world.call("merge_context", repo=REPO, number=1)
    assert not error, text
    blockers = json.loads(text)["blockers"]
    assert f"constraint {constraint.id}: {REPO}@staging is frozen: release week" in blockers

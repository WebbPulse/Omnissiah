"""Property and example tests for coalescing and the daily ledger."""

from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from omnissiah.core import (
    Actor,
    AgentId,
    DailyLedger,
    Event,
    Wake,
    WakeReason,
    coalesce,
    drop_own_events,
    merge_wakes,
    prefer,
)

EPOCH = datetime(2026, 1, 1, tzinfo=UTC)

events_strategy = st.lists(
    st.builds(
        Event,
        event_id=st.text(alphabet="abcdef0123", min_size=1, max_size=4),
        agent_id=st.sampled_from([AgentId("a"), AgentId("b"), AgentId("c")]),
        reason=st.sampled_from(WakeReason),
        occurred_at=st.integers(min_value=0, max_value=10_000).map(
            lambda s: EPOCH + timedelta(seconds=s)
        ),
        source=st.sampled_from(["github:o/r", "standupless:OMNI", "timer"]),
    ),
    max_size=40,
)


@given(events_strategy)
def test_coalesce_yields_one_wake_per_agent(events: list[Event]) -> None:
    """Coalescing yields exactly one wake for each agent with events."""
    wakes = coalesce(events)
    agents = [wake.agent_id for wake in wakes]
    assert len(agents) == len(set(agents))
    assert set(agents) == {event.agent_id for event in events}


@given(events_strategy)
def test_coalesce_keeps_one_preferred_event_per_id(events: list[Event]) -> None:
    """Coalescing keeps one event per agent and key: the first, unless a later one is preferred."""
    expected: dict[tuple[str, str], Event] = {}
    for event in events:
        key = (event.agent_id, event.event_id)
        expected[key] = prefer(expected[key], event) if key in expected else event
    kept = {(e.agent_id, e.event_id): e for wake in coalesce(events) for e in wake.events}
    assert kept == expected


@given(events_strategy)
def test_coalesce_is_idempotent_and_ordered(events: list[Event]) -> None:
    """Coalescing is idempotent and orders wakes and their events by time."""
    wakes = coalesce(events)
    again = coalesce(e for wake in wakes for e in wake.events)
    assert again == wakes
    assert [w.earliest for w in wakes] == sorted(w.earliest for w in wakes)
    for wake in wakes:
        times = [e.occurred_at for e in wake.events]
        assert times == sorted(times)
        for source in wake.sources:
            source_times = [e.occurred_at for e in wake.from_source(source)]
            assert source_times == sorted(source_times)


@given(
    cap=st.integers(min_value=0, max_value=10_000_000),
    requests=st.lists(st.integers(min_value=0, max_value=5_000_000), max_size=30),
)
def test_ledger_never_commits_past_cap(cap: int, requests: list[int]) -> None:
    """Reservations never commit more than the cap, and the totals stay consistent."""
    ledger = DailyLedger(cap_micro_usd=cap)
    granted = [amount for amount in requests if ledger.try_reserve(amount)]
    assert sum(granted) == ledger.committed_micro_usd
    assert ledger.committed_micro_usd <= cap
    assert ledger.remaining_micro_usd == cap - ledger.committed_micro_usd


def test_ledger_settle_refunds_unspent() -> None:
    """Settling returns the unspent part of a reservation to the ledger."""
    ledger = DailyLedger(cap_micro_usd=100)
    assert ledger.try_reserve(60)
    ledger.settle(reserved_micro_usd=60, spent_micro_usd=25)
    assert ledger.committed_micro_usd == 25
    assert ledger.try_reserve(75)
    assert not ledger.try_reserve(1)


def test_ledger_rejects_negative_amounts() -> None:
    """Reserving a negative amount raises ValueError."""
    ledger = DailyLedger(cap_micro_usd=10)
    with pytest.raises(ValueError, match="non-negative"):
        ledger.try_reserve(-1)


@given(events_strategy, events_strategy)
def test_merge_wakes_matches_coalescing_everything(first: list[Event], second: list[Event]) -> None:
    """Merging two wakes for an agent equals coalescing all their events at once."""
    agent = AgentId("a")
    left = Wake(agent, tuple(e for e in first if e.agent_id == agent))
    right = Wake(agent, tuple(e for e in second if e.agent_id == agent))
    if not left.events and not right.events:
        return
    assert merge_wakes(left, right) == coalesce((*left.events, *right.events))[0]


def test_merge_wakes_rejects_different_agents() -> None:
    """Wakes for different agents cannot merge."""
    event = Event("1", AgentId("a"), WakeReason.TIMED_REWAKE, EPOCH)
    with pytest.raises(ValueError, match="different agents"):
        merge_wakes(Wake(AgentId("a"), (event,)), Wake(AgentId("b"), ()))


def test_drop_own_events_keeps_humans_and_anonymous_events() -> None:
    """Events caused by Omnissiah's own actors are dropped and the rest kept in order."""
    me = Actor("app-1", "omnissiah")
    human = Actor("u-1", "tyler")
    mine = Event("1", AgentId("a"), WakeReason.COMMENT, EPOCH, actor=me)
    theirs = Event("2", AgentId("a"), WakeReason.COMMENT, EPOCH, actor=human)
    anonymous = Event("3", AgentId("a"), WakeReason.TIMED_REWAKE, EPOCH)
    assert drop_own_events([mine, theirs, anonymous], {"app-1"}) == [theirs, anonymous]

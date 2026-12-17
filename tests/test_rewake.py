"""Property and example tests for timed re-wakes and how they merge with other wakes."""

from datetime import UTC, datetime, timedelta, timezone

import pytest
from hypothesis import given
from hypothesis import strategies as st

from omnissiah.core import (
    DEFAULT_REWAKE_DELAY,
    DEFAULT_REWAKE_NOTE,
    DEFAULT_REWAKE_SOURCE,
    MAX_REWAKE_DELAY,
    MIN_REWAKE_DELAY,
    REWAKE_SOURCE,
    AgentId,
    Event,
    Wake,
    WakeReason,
    any_open_work,
    coalesce,
    default_rewake,
    due_time,
    event_key,
    is_default_rewake_only,
    is_due,
    is_rewake_only,
    merged_not_before,
    schedule_rewake,
    split_due,
    wake_me_in,
)
from tests.fakes import InMemoryLockQueue, ManualClock

EPOCH = datetime(2026, 1, 1, tzinfo=UTC)
AGENT = AgentId("sme-omni")
TTL = timedelta(minutes=5)

times = st.integers(min_value=0, max_value=10**9).map(lambda us: EPOCH + timedelta(microseconds=us))
delays = st.integers(
    min_value=int(MIN_REWAKE_DELAY.total_seconds()),
    max_value=int(MAX_REWAKE_DELAY.total_seconds()),
).map(lambda s: timedelta(seconds=s))


def _comment(at: datetime, event_id: str = "c1") -> Wake:
    """Build a one-comment wake for the agent.

    Args:
        at: When the comment was made.
        event_id: The comment event's ID.

    Returns:
        The wake.
    """
    return Wake(AGENT, (Event(event_id, AGENT, WakeReason.COMMENT, at, source="standupless:OMNI"),))


@given(now=times, delay=delays)
def test_due_time_rounds_up_to_the_minute(now: datetime, delay: timedelta) -> None:
    """A due time is the first whole minute at or after now plus the delay."""
    due = due_time(now, delay)
    assert due.tzinfo == UTC
    assert due.second == 0
    assert due.microsecond == 0
    assert now + delay <= due < now + delay + timedelta(minutes=1)


def test_due_time_converts_to_utc() -> None:
    """A due time is reported in UTC whatever zone now is in."""
    now = datetime(2026, 1, 1, 9, 30, 15, tzinfo=timezone(timedelta(hours=-5)))
    assert due_time(now, timedelta(minutes=10)) == datetime(2026, 1, 1, 14, 41, tzinfo=UTC)


def test_due_time_rejects_naive_now() -> None:
    """A naive current time is refused."""
    with pytest.raises(ValueError, match="timezone-aware"):
        due_time(datetime(2026, 1, 1), timedelta(minutes=5))  # noqa: DTZ001


@given(now=times, delay=delays, jitter=st.integers(min_value=0, max_value=59_999_999))
def test_requests_in_the_same_minute_share_a_key(
    now: datetime, delay: timedelta, jitter: int
) -> None:
    """Two requests landing in the same minute are one event, so they deduplicate."""
    first = wake_me_in(AGENT, delay, "check CI", now=now)
    later_now = now + timedelta(microseconds=jitter)
    second = wake_me_in(AGENT, delay, "check CI again", now=later_now)
    assert (first.due_at == second.due_at) == (first.event.event_id == second.event.event_id)
    merged = coalesce((*first.wake.events, *second.wake.events))
    assert len(merged[0].events) == (1 if first.due_at == second.due_at else 2)


def test_rewake_event_follows_the_key_recipe() -> None:
    """A re-wake is a timed_rewake event keyed by agent and due time, due at occurred_at."""
    rewake = wake_me_in(AGENT, timedelta(minutes=30), "check CI", now=EPOCH)
    event = rewake.event
    assert event.reason is WakeReason.TIMED_REWAKE
    assert event.occurred_at == rewake.due_at == EPOCH + timedelta(minutes=30)
    assert event.source == REWAKE_SOURCE
    assert event.subject == "check CI"
    assert event.event_id == event_key(
        WakeReason.TIMED_REWAKE, REWAKE_SOURCE, AGENT, "2026-01-01T00:30:00+00:00"
    )
    assert rewake.wake == Wake(AGENT, (event,))


@pytest.mark.parametrize(
    "delay",
    [
        timedelta(0),
        MIN_REWAKE_DELAY - timedelta(seconds=1),
        MAX_REWAKE_DELAY + timedelta(seconds=1),
    ],
)
def test_wake_me_in_rejects_out_of_range_delays(delay: timedelta) -> None:
    """A delay outside the allowed range is refused."""
    with pytest.raises(ValueError, match="between"):
        wake_me_in(AGENT, delay, "too soon or too late", now=EPOCH)


def test_default_rewake_follows_a_turn_with_open_work() -> None:
    """A turn that left open work and asked for nothing gets the default re-wake."""
    rewake = default_rewake(AGENT, now=EPOCH, open_work=True)
    assert rewake is not None
    assert rewake.due_at == EPOCH + DEFAULT_REWAKE_DELAY
    assert rewake.note == DEFAULT_REWAKE_NOTE


def test_default_rewake_skips_finished_work() -> None:
    """A turn that left nothing open gets no re-wake."""
    assert default_rewake(AGENT, now=EPOCH, open_work=False) is None


def test_default_rewake_defers_to_the_agents_own_request() -> None:
    """An agent's own future re-wake replaces the default."""
    own = wake_me_in(AGENT, timedelta(hours=3), "after the deploy", now=EPOCH)
    assert default_rewake(AGENT, now=EPOCH, open_work=True, requested=[own]) is None


def test_default_rewake_ignores_other_agents_and_past_requests() -> None:
    """Requests for other agents, or already due, do not suppress the default."""
    other = wake_me_in(AgentId("sme-car"), timedelta(hours=3), "elsewhere", now=EPOCH)
    past = wake_me_in(AGENT, timedelta(minutes=5), "earlier", now=EPOCH - timedelta(hours=1))
    rewake = default_rewake(AGENT, now=EPOCH, open_work=True, requested=[other, past])
    assert rewake is not None
    assert rewake.due_at == EPOCH + DEFAULT_REWAKE_DELAY


@pytest.mark.anyio
async def test_scheduled_rewake_is_claimable_only_once_due() -> None:
    """A scheduled re-wake waits on the queue until its due time."""
    clock = ManualClock()
    queue = InMemoryLockQueue(clock)
    rewake = wake_me_in(AGENT, timedelta(minutes=10), "check CI", now=clock())
    await schedule_rewake(queue, rewake)
    assert await queue.claim("worker", TTL) is None
    clock.advance(timedelta(minutes=10))
    lease = await queue.claim("worker", TTL)
    assert lease is not None
    assert lease.wake == rewake.wake


@pytest.mark.anyio
async def test_scheduling_the_same_rewake_twice_delivers_it_once() -> None:
    """A re-wake scheduled twice is deduplicated on the queue."""
    clock = ManualClock()
    queue = InMemoryLockQueue(clock)
    rewake = wake_me_in(AGENT, timedelta(minutes=10), "check CI", now=clock())
    await schedule_rewake(queue, rewake)
    await schedule_rewake(queue, rewake)
    clock.advance(timedelta(minutes=10))
    lease = await queue.claim("worker", TTL)
    assert lease is not None
    assert lease.wake.events == (rewake.event,)


@pytest.mark.anyio
async def test_an_hour_rewake_is_not_delivered_with_an_event_a_minute_later() -> None:
    """Another event waking the agent at +1 min leaves its 1h re-wake pending until due."""
    clock = ManualClock()
    queue = InMemoryLockQueue(clock)
    rewake = wake_me_in(AGENT, timedelta(hours=1), "check CI", now=clock())
    await schedule_rewake(queue, rewake)
    clock.advance(timedelta(minutes=1))
    await queue.enqueue(_comment(clock()))
    lease = await queue.claim("worker", TTL)
    assert lease is not None
    assert rewake.event not in lease.wake.events
    assert [event.reason for event in lease.wake.events] == [WakeReason.COMMENT]
    assert all(event.occurred_at <= clock() for event in lease.wake.events)
    await queue.complete(lease)
    assert await queue.claim("worker", TTL) is None
    assert queue.pending[AGENT].wake == rewake.wake
    assert queue.pending[AGENT].not_before == rewake.due_at


@pytest.mark.anyio
async def test_an_hour_rewake_is_delivered_at_its_due_time() -> None:
    """The held re-wake fires at +1h, stamped no later than the clock."""
    clock = ManualClock()
    queue = InMemoryLockQueue(clock)
    rewake = wake_me_in(AGENT, timedelta(hours=1), "check CI", now=clock())
    await schedule_rewake(queue, rewake)
    clock.advance(timedelta(minutes=1))
    await queue.enqueue(_comment(clock()))
    first = await queue.claim("worker", TTL)
    assert first is not None
    await queue.complete(first)
    while clock() < rewake.due_at:
        assert await queue.claim("worker", TTL) is None
        clock.advance(timedelta(minutes=1))
    lease = await queue.claim("worker", TTL)
    assert lease is not None
    assert lease.wake == rewake.wake
    assert all(event.occurred_at <= clock() for event in lease.wake.events)


@pytest.mark.anyio
async def test_a_rewake_queued_behind_a_running_turn_waits_for_its_due_time() -> None:
    """A re-wake asked for mid-turn does not ride along with the next upstream event."""
    clock = ManualClock()
    queue = InMemoryLockQueue(clock)
    await queue.enqueue(_comment(clock()))
    running = await queue.claim("worker", TTL)
    assert running is not None
    rewake = wake_me_in(AGENT, timedelta(hours=1), "check CI", now=clock())
    await schedule_rewake(queue, rewake)
    clock.advance(timedelta(minutes=1))
    await queue.enqueue(_comment(clock(), "c2"))
    await queue.complete(running)
    lease = await queue.claim("worker", TTL)
    assert lease is not None
    assert [event.event_id for event in lease.wake.events] == ["c2"]
    await queue.complete(lease)
    clock.now = rewake.due_at
    due = await queue.claim("worker", TTL)
    assert due is not None
    assert due.wake == rewake.wake


@given(now=times, delay=delays, offset=st.integers(min_value=-(10**9), max_value=10**9))
def test_split_due_never_hands_out_a_future_rewake(
    now: datetime, delay: timedelta, offset: int
) -> None:
    """Whatever the clock, the due part holds no re-wake stamped after it."""
    rewake = wake_me_in(AGENT, delay, "check CI", now=now)
    comment = _comment(now)
    merged = coalesce((*rewake.wake.events, *comment.events))[0]
    clock = now + timedelta(microseconds=offset)
    due, early = split_due(merged, clock)
    assert due is not None
    assert all(is_due(event, clock) for event in due.events)
    assert all(
        event.occurred_at <= clock
        for event in due.events
        if event.reason is WakeReason.TIMED_REWAKE
    )
    held = () if early is None else early.events
    assert (rewake.event in held) == (rewake.due_at > clock)
    kept = sorted(event.event_id for event in (*due.events, *held))
    assert kept == sorted(event.event_id for event in merged.events)


def test_is_rewake_only() -> None:
    """Only a wake made entirely of re-wakes counts as re-wake-only."""
    rewake = wake_me_in(AGENT, timedelta(minutes=10), "check CI", now=EPOCH)
    assert is_rewake_only(rewake.wake)
    assert not is_rewake_only(_comment(EPOCH))
    assert not is_rewake_only(Wake(AGENT, (*rewake.wake.events, *_comment(EPOCH).events)))


@given(first=times, second=times)
def test_merged_not_before_lets_upstream_events_through(first: datetime, second: datetime) -> None:
    """A re-wake never holds back upstream events; upstream wakes keep the later time."""
    rewake = wake_me_in(AGENT, timedelta(hours=1), "check CI", now=EPOCH).wake
    comment = _comment(EPOCH)
    assert merged_not_before(rewake, first, comment, second) == second
    assert merged_not_before(comment, first, rewake, second) == first
    assert merged_not_before(comment, first, _comment(EPOCH, "c2"), second) == max(first, second)
    assert merged_not_before(rewake, first, rewake, second) == min(first, second)


def test_default_rewake_carries_the_default_source() -> None:
    """A default re-wake is keyed and sourced apart from one the agent asked for."""
    default = default_rewake(AGENT, now=EPOCH, open_work=True)
    assert default is not None
    asked = wake_me_in(AGENT, DEFAULT_REWAKE_DELAY, DEFAULT_REWAKE_NOTE, now=EPOCH)
    assert default.event.source == DEFAULT_REWAKE_SOURCE
    assert asked.event.source == REWAKE_SOURCE
    assert default.event.event_id != asked.event.event_id
    assert is_default_rewake_only(default.wake)
    assert not is_default_rewake_only(asked.wake)
    assert not is_default_rewake_only(Wake(AGENT, (*default.wake.events, *asked.wake.events)))


@given(first=times, second=times)
def test_a_default_rewake_never_pulls_a_requested_one_earlier(
    first: datetime, second: datetime
) -> None:
    """Merged with the agent's own re-wake, a default re-wake takes the agent's time."""
    default = default_rewake(AGENT, now=EPOCH, open_work=True)
    assert default is not None
    asked = wake_me_in(AGENT, timedelta(hours=3), "check CI", now=EPOCH).wake
    assert merged_not_before(default.wake, first, asked, second) == second
    assert merged_not_before(asked, first, default.wake, second) == first
    assert merged_not_before(default.wake, first, default.wake, second) == min(first, second)


async def _has_work(agent_id: AgentId) -> bool:
    """Find open work for any agent."""
    del agent_id
    return True


async def _no_work(agent_id: AgentId) -> bool:
    """Find no open work for any agent."""
    del agent_id
    return False


async def _unreachable(agent_id: AgentId) -> bool:
    """Fail as an unreachable source would."""
    msg = f"source down for {agent_id}"
    raise RuntimeError(msg)


@pytest.mark.anyio
async def test_any_open_work_finds_work_in_any_check() -> None:
    """Open work in either source counts, and none in all of them does not."""
    assert await any_open_work(_no_work, _has_work)(AGENT)
    assert await any_open_work(_has_work, _no_work)(AGENT)
    assert not await any_open_work(_no_work, _no_work)(AGENT)
    assert not await any_open_work()(AGENT)


@pytest.mark.anyio
async def test_any_open_work_looks_past_a_failing_check() -> None:
    """A failing source does not hide open work another source sees."""
    assert await any_open_work(_unreachable, _has_work)(AGENT)


@pytest.mark.anyio
async def test_any_open_work_raises_when_nothing_found_and_a_check_failed() -> None:
    """With no work found, a failure is raised rather than read as no work."""
    with pytest.raises(RuntimeError, match="source down"):
        await any_open_work(_no_work, _unreachable)(AGENT)

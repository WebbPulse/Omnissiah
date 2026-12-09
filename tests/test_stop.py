"""Tests for reading a human's stop off a wake and signalling a running turn."""

import asyncio
from typing import TYPE_CHECKING

import pytest

from omnissiah.core.models import AgentId, Event, Wake, WakeReason
from omnissiah.core.stop import StopBoard, after_last_stop
from tests.fakes import EPOCH

if TYPE_CHECKING:
    from omnissiah.core.interfaces import StopSignal

pytestmark = pytest.mark.anyio

OMNI = AgentId("omni")
OTHER = AgentId("other")


def _event(event_id: str, reason: WakeReason, agent_id: AgentId = OMNI) -> Event:
    """Build an event.

    Args:
        event_id: The event's ID.
        reason: Why it wakes the agent.
        agent_id: Who it is for.

    Returns:
        The event.
    """
    return Event(event_id, agent_id, reason, EPOCH)


def test_a_wake_without_a_stop_is_unchanged() -> None:
    """No stop, nothing dropped."""
    wake = Wake(OMNI, (_event("1", WakeReason.COMMENT),))
    assert after_last_stop(wake) is wake


def test_only_events_after_the_last_stop_remain() -> None:
    """Everything up to and including the last stop is dropped."""
    wake = Wake(
        OMNI,
        (
            _event("1", WakeReason.COMMENT),
            _event("2", WakeReason.STOP),
            _event("3", WakeReason.MENTION),
            _event("4", WakeReason.STOP),
            _event("5", WakeReason.COMMENT),
        ),
    )
    remaining = after_last_stop(wake)
    assert remaining is not None
    assert [event.event_id for event in remaining.events] == ["5"]


def test_a_wake_ending_in_a_stop_has_nothing_left() -> None:
    """A trailing stop leaves no work."""
    wake = Wake(OMNI, (_event("1", WakeReason.COMMENT), _event("2", WakeReason.STOP)))
    assert after_last_stop(wake) is None


async def test_board_wakes_only_the_stopped_agents_waiting_turns() -> None:
    """A stop reaches the agent's waiting turns, not another agent's."""
    board: StopSignal = StopBoard()
    assert isinstance(board, StopBoard)
    mine = asyncio.create_task(board.stopped(OMNI))
    theirs = asyncio.create_task(board.stopped(OTHER))
    await asyncio.sleep(0)
    noticed = board.notice([_event("1", WakeReason.COMMENT), _event("2", WakeReason.STOP)])
    assert noticed == [OMNI]
    await asyncio.wait_for(mine, timeout=5)
    assert not theirs.done()
    theirs.cancel()
    await asyncio.gather(theirs, return_exceptions=True)


async def test_a_stop_with_no_turn_waiting_is_not_kept() -> None:
    """A stop before a turn starts waiting does not stop that later turn."""
    board = StopBoard()
    assert not board.request(OMNI)
    later = asyncio.create_task(board.stopped(OMNI))
    await asyncio.sleep(0)
    assert not later.done()
    assert board.request(OMNI)
    await asyncio.wait_for(later, timeout=5)

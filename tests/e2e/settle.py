"""Poll a live service's read until it settles, with bounded backoff.

Live services settle some state behind their writes: GitHub computes a pull request's
mergeability lazily, and Linear's reads can lag its writes. A test that must read such
state back polls it here, for a bounded time, instead of sleeping a fixed amount.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Final

import anyio

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

FIRST_DELAY_SECONDS: Final = 0.5
MAX_DELAY_SECONDS: Final = 8.0


async def await_settled[T](  # noqa: PLR0913
    read: Callable[[], Awaitable[T]],
    settled: Callable[[T], bool],
    *,
    within: float,
    pending: str,
    sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> T:
    """Read until the value has settled or the deadline passes.

    The delay between reads starts at `FIRST_DELAY_SECONDS` and doubles up to
    `MAX_DELAY_SECONDS`, never sleeping past the deadline.

    Args:
        read: Reads the value.
        settled: Whether a read value has settled.
        within: How long to wait, in seconds, before giving up.
        pending: Describes the unsettled state, as the timeout names it.
        sleep: Sleeps for a number of seconds.
        clock: Returns a monotonic time in seconds.

    Returns:
        The first value read that has settled.

    Raises:
        TimeoutError: If the value still has not settled at the deadline.
    """
    deadline = clock() + within
    delay = FIRST_DELAY_SECONDS
    value = await read()
    while not settled(value):
        remaining = deadline - clock()
        if remaining <= 0:
            msg = f"{pending} after {within:g}s"
            raise TimeoutError(msg)
        await sleep(min(delay, remaining))
        delay = min(delay * 2, MAX_DELAY_SECONDS)
        value = await read()
    return value

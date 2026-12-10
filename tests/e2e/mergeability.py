"""Wait for a live forge to compute a pull request's mergeability.

GitHub computes `mergeable_state` lazily: a pull request it has just opened reads back as
`unknown` until a background job settles it. `GitHubForge.merge` refuses that state, so a
test that merges a fresh pull request waits here first.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Final, Protocol

import anyio

from omnissiah.core import MergeState

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from omnissiah.core import PullRequest

MERGEABILITY_TIMEOUT_SECONDS: Final = 60.0
FIRST_DELAY_SECONDS: Final = 0.5
MAX_DELAY_SECONDS: Final = 8.0


class PullRequestReader(Protocol):
    """Reads one pull request, as every `Forge` does."""

    async def get_pull_request(self, number: int) -> PullRequest:
        """Fetch a single pull request.

        Args:
            number: The pull request number.
        """
        ...


async def await_mergeability(
    forge: PullRequestReader,
    number: int,
    *,
    within: float = MERGEABILITY_TIMEOUT_SECONDS,
    sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> PullRequest:
    """Poll a pull request until the forge reports a computed mergeability.

    The delay between reads starts at `FIRST_DELAY_SECONDS` and doubles up to
    `MAX_DELAY_SECONDS`, never sleeping past the deadline.

    Args:
        forge: The forge to read the pull request from.
        number: The pull request number.
        within: How long to wait, in seconds, before giving up.
        sleep: Sleeps for a number of seconds.
        clock: Returns a monotonic time in seconds.

    Returns:
        The pull request as first read with a merge state other than unknown.

    Raises:
        TimeoutError: If the forge still reports the merge state as unknown at the deadline.
    """
    deadline = clock() + within
    delay = FIRST_DELAY_SECONDS
    pull_request = await forge.get_pull_request(number)
    while pull_request.merge_state is MergeState.UNKNOWN:
        remaining = deadline - clock()
        if remaining <= 0:
            msg = (
                f"the forge still reports pull request {number} mergeability as unknown "
                f"after {within:g}s"
            )
            raise TimeoutError(msg)
        await sleep(min(delay, remaining))
        delay = min(delay * 2, MAX_DELAY_SECONDS)
        pull_request = await forge.get_pull_request(number)
    return pull_request

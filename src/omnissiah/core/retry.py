"""Capped, backed-off retries for wakes whose turns fail.

A turn that fails, or whose runtime raises, has its wake released to run again. A wake
that fails every time must not retry forever, because every attempt spends the account's
usage. `RetryPolicy` waits `base_delay` after the first failure, doubles the wait after
each further failure up to `max_delay`, and gives up once `max_attempts` attempts in a
row have failed.

Only failures of the turn itself count. A usage limit or an auth failure belongs to the
whole account and pauses every claim instead, and a paused or retired SME never ran.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

DEFAULT_MAX_ATTEMPTS = 4
DEFAULT_RETRY_BASE_DELAY = timedelta(minutes=5)
DEFAULT_RETRY_MAX_DELAY = timedelta(hours=1)


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """How often, and how long apart, a failing wake is tried again.

    Attributes:
        max_attempts: The most attempts a wake gets in a row before it is abandoned,
            counting the first.
        base_delay: The wait before the second attempt.
        max_delay: The longest wait between attempts.
    """

    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    base_delay: timedelta = DEFAULT_RETRY_BASE_DELAY
    max_delay: timedelta = DEFAULT_RETRY_MAX_DELAY

    def __post_init__(self) -> None:
        """Validate the policy.

        Raises:
            ValueError: If `max_attempts` is below one, `base_delay` is not positive, or
                `max_delay` is shorter than `base_delay`.
        """
        if self.max_attempts < 1:
            msg = "max_attempts must be at least 1"
            raise ValueError(msg)
        if self.base_delay <= timedelta(0):
            msg = "base_delay must be positive"
            raise ValueError(msg)
        if self.max_delay < self.base_delay:
            msg = "max_delay must not be shorter than base_delay"
            raise ValueError(msg)

    def retry_delay(self, failures: int) -> timedelta | None:
        """Decide how long a wake waits after failing some number of times in a row.

        Args:
            failures: How many attempts in a row have failed, counting the latest.

        Returns:
            The wait before the next attempt, or None if the wake has used every attempt
            and should be abandoned.

        Raises:
            ValueError: If `failures` is below one.
        """
        if failures < 1:
            msg = "failures must be at least 1"
            raise ValueError(msg)
        if failures >= self.max_attempts:
            return None
        delay = self.base_delay
        for _ in range(failures - 1):
            if delay >= self.max_delay / 2:
                return self.max_delay
            delay *= 2
        return delay

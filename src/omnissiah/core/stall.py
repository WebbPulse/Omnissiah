"""The stall guard that stands in for a turn cap on subagents.

Subagents run without a cap on their agentic turns, so a long task is never cut off
halfway. A `StallGuard` stops one that is going nowhere instead: it watches each tool call
the subagent makes, with a fingerprint of its worktree taken as the call is made, and
reports a `Stall` once the subagent makes the same call with the same arguments
`StallLimits.repeats` times in a row, or makes `StallLimits.idle_calls` calls in a row
without the worktree changing.

The guard is pure: the runtime reads the calls from the stream and fingerprints the
worktree.
"""

from __future__ import annotations

import json
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Self

if TYPE_CHECKING:
    from collections.abc import Mapping

STALL_STOP_REASON = "stalled"
DEFAULT_REPEAT_LIMIT = 5
DEFAULT_IDLE_LIMIT = 40
DEFAULT_RECENT_CALLS = 5
CALL_TEXT_LIMIT = 80
TIMES = "\N{MULTIPLICATION SIGN}"


@dataclass(frozen=True, slots=True)
class ToolCall:
    """One tool call, with its arguments in a canonical form so equal calls compare equal.

    Attributes:
        tool: The tool's name.
        arguments: The call's input as JSON with sorted keys.
    """

    tool: str
    arguments: str

    @classmethod
    def of(cls, tool: str, arguments: Mapping[str, object]) -> Self:
        """Build a call from its tool and input.

        Args:
            tool: The tool's name.
            arguments: The call's input.

        Returns:
            The call.
        """
        return cls(tool, json.dumps(arguments, sort_keys=True, default=str, ensure_ascii=False))

    def describe(self) -> str:
        """Describe the call briefly.

        Returns:
            The tool and its arguments, cut to `CALL_TEXT_LIMIT` characters.
        """
        text = f"{self.tool} {self.arguments}"
        if len(text) <= CALL_TEXT_LIMIT:
            return text
        return text[:CALL_TEXT_LIMIT] + "..."


@dataclass(frozen=True, slots=True)
class StallLimits:
    """When the stall guard stops a subagent.

    Attributes:
        repeats: How many identical calls in a row count as a stall.
        idle_calls: How many calls in a row without a worktree change count as a stall.
        recent: How many of the last calls a stall reports.
    """

    repeats: int = DEFAULT_REPEAT_LIMIT
    idle_calls: int = DEFAULT_IDLE_LIMIT
    recent: int = DEFAULT_RECENT_CALLS

    def __post_init__(self) -> None:
        """Check the limits.

        Raises:
            ValueError: If any limit is below 1.
        """
        if min(self.repeats, self.idle_calls, self.recent) < 1:
            msg = "every stall limit must be at least 1"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class Stall:
    """Why the stall guard stopped a subagent.

    Attributes:
        reason: What tripped it: the call repeated, with its count, or the number of
            calls made without a worktree change.
        recent: The last calls the subagent made, oldest first.
    """

    reason: str
    recent: tuple[ToolCall, ...]

    @property
    def errors(self) -> tuple[str, ...]:
        """The reason, then the last calls, as a reply's errors."""
        calls = " | ".join(call.describe() for call in self.recent)
        return (self.reason, f"last calls: {calls}")


class StallGuard:
    """Watch one subagent's tool calls for a stall."""

    def __init__(self, limits: StallLimits | None = None) -> None:
        """Start with no calls seen.

        Args:
            limits: When to report a stall, or None for the defaults.
        """
        self._limits = StallLimits() if limits is None else limits
        self._recent: deque[ToolCall] = deque(maxlen=self._limits.recent)
        self._repeats = 0
        self._idle = 0
        self._fingerprint: str | None = None

    @property
    def limits(self) -> StallLimits:
        """When the guard reports a stall."""
        return self._limits

    def observe(self, call: ToolCall, fingerprint: str) -> Stall | None:
        """Note one tool call.

        Args:
            call: The call.
            fingerprint: The worktree's fingerprint as the call was made. A new value
                means the calls before it changed the worktree.

        Returns:
            The stall, once one is reached, or None.
        """
        last = self._recent[-1] if self._recent else None
        self._repeats = self._repeats + 1 if call == last else 1
        self._recent.append(call)
        if fingerprint == self._fingerprint:
            self._idle += 1
        else:
            self._fingerprint = fingerprint
            self._idle = 1
        if self._repeats >= self._limits.repeats:
            return Stall(f"repeated {call.tool} {self._repeats}{TIMES}", tuple(self._recent))
        if self._idle >= self._limits.idle_calls:
            return Stall(f"no worktree change in {self._idle} tool calls", tuple(self._recent))
        return None

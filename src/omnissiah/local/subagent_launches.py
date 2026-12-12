"""Remember which turn launched each subagent, so its finished wake reports back there.

A subagent outlives the SME turn that spawned it, and its `subagent_finished` wake would
otherwise carry nothing of that turn. `SubagentLaunches` keeps, per running subagent, the
issue the launching turn worked on, the chat asks it was answering and the delegations it
was handling. The finished wake names that issue, so it reports into the issue's agent
session, and the turn that handles it posts into the same chat threads and passes its
reply on to the same delegations. Subagents do not survive a restart, so neither does
this memory.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

    from omnissiah.core.models import AgentId, IssueKey


@dataclass(frozen=True, slots=True)
class SubagentLaunch:
    """What a subagent's launching turn was working on.

    Attributes:
        issue: The issue the turn worked on, or None.
        origins: The chat asks the turn was answering, directly or as a follow-up.
        parents: The delegations the turn was handling, whose callers hear what came of it.
    """

    issue: IssueKey | None = None
    origins: tuple[str, ...] = ()
    parents: tuple[str, ...] = ()


class SubagentLaunches:
    """The launch of each running subagent, then of each finished wake, until taken."""

    def __init__(self) -> None:
        """Start with no launches."""
        self._running: dict[tuple[AgentId, str, str], SubagentLaunch] = {}
        self._finished: dict[str, SubagentLaunch] = {}

    def launched(self, agent_id: AgentId, repo: str, name: str, launch: SubagentLaunch) -> None:
        """Note what a subagent's launching turn was working on.

        Args:
            agent_id: The SME that launched it.
            repo: Its repository, as `owner/name` in any case.
            name: Its name.
            launch: What the turn was working on.
        """
        self._running[agent_id, repo.casefold(), name] = launch

    def finished(self, agent_id: AgentId, repo: str, name: str, event_id: str) -> SubagentLaunch:
        """Move a finished subagent's launch onto the event that wakes its SME.

        Args:
            agent_id: The SME.
            repo: The subagent's repository, as `owner/name` in any case.
            name: The subagent's name.
            event_id: The ID of the `subagent_finished` event.

        Returns:
            Its launch, or an empty one when none was noted.
        """
        launch = self._running.pop((agent_id, repo.casefold(), name), SubagentLaunch())
        self._finished[event_id] = launch
        return launch

    def take(self, event_ids: Iterable[str]) -> tuple[SubagentLaunch, ...]:
        """Take the launches behind a wake's `subagent_finished` events.

        Args:
            event_ids: The wake's event IDs.

        Returns:
            The launches, in event order, each forgotten once taken.
        """
        taken = (self._finished.pop(event_id, None) for event_id in event_ids)
        return tuple(launch for launch in taken if launch is not None)

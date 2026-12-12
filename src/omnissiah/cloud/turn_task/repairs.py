"""Capping a cloud SME's repairs: count each wake, then build its toolset within the cap.

Local mode counts repair attempts in its toolset factory. In the cloud the turn task names
the wake each turn handles with `expect`, and `RepairCappedTools` counts it in the ledger
when the runtime asks for the turn's toolset, then builds the toolset with the pull
requests the SME is past the cap on, whose pushes and rebases its tools refuse.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from omnissiah.core.repair import RepairLimits, RepairPolicy, repair_limits

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from omnissiah.core.models import AgentId, Wake
    from omnissiah.core.repair import RepairLedger
    from omnissiah.tools import SmeToolset

type CappedToolsetFactory = Callable[[AgentId, RepairLimits], Awaitable[SmeToolset]]

NO_LIMITS = RepairLimits(exhausted={}, escalated=frozenset())


class RepairCappedTools:
    """A toolset factory that counts each turn's wake against the repair attempt cap."""

    def __init__(
        self,
        tools: CappedToolsetFactory,
        ledger: RepairLedger | None,
        policy: RepairPolicy | None = None,
    ) -> None:
        """Wrap a factory that builds a toolset within given repair limits.

        Args:
            tools: Builds one turn's toolset within the limits it is given.
            ledger: Counts each SME's capped repair attempts, or None to cap none.
            policy: The repair attempt cap, or None for the default.
        """
        self._tools = tools
        self._ledger = ledger
        self._policy = policy if policy is not None else RepairPolicy()
        self._wakes: dict[AgentId, Wake] = {}

    def expect(self, wake: Wake) -> None:
        """Note the wake an SME's next turn handles.

        Args:
            wake: The wake.
        """
        self._wakes[wake.agent_id] = wake

    async def __call__(self, agent_id: AgentId) -> SmeToolset:
        """Count the turn's wake once, then build its toolset within the cap.

        Args:
            agent_id: The SME.

        Returns:
            The toolset.
        """
        wake = self._wakes.pop(agent_id, None)
        limits = NO_LIMITS
        if self._ledger is not None:
            limits = await repair_limits(self._ledger, agent_id, wake, self._policy)
        return await self._tools(agent_id, limits)

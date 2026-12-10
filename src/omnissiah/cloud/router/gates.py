"""The router's cloud turn gates: one `TurnGate` per org that may run turns here.

Each org's gate reads its turn leases and keeps its agents' shaping state in the locks
table, in the org's own partition, `pk = queue#<org_id>`, beside its lock queue and leases.
An agent's shaping state is one item, `sk = traffic#<agent_id>`, which expires a day after
its last write, well after every window shaping looks back over. The kill switch is the
org's, in the registry table. Wakes for an org that may not run turns here start nothing,
as in an environment with no turn runtime deployed.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Final, cast

from omnissiah.cloud.ingress.aws import StoreError
from omnissiah.cloud.lock_queue import QUEUE_PREFIX
from omnissiah.cloud.router.turns import UndeployedRuntime
from omnissiah.core.models import Reservation
from omnissiah.core.traffic import TrafficState

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from types_boto3_dynamodb.type_defs import AttributeValueTypeDef

    from omnissiah.cloud.lock_queue import LockTableClient
    from omnissiah.cloud.router.turns import TurnStarter, WakeResult
    from omnissiah.core.models import AgentId, BudgetRefusal

TRAFFIC_PREFIX: Final = "traffic#"
TRAFFIC_RETENTION: Final = timedelta(days=1)
TRAFFIC_VERSION: Final = 1
UNMETERED_MICRO_USD: Final = 1


def traffic_key(agent_id: AgentId) -> str:
    """Name an agent's shaping item within its org's partition.

    Args:
        agent_id: The agent.

    Returns:
        `traffic#<agent_id>`.
    """
    return TRAFFIC_PREFIX + agent_id


def parse_org_ids(value: str) -> frozenset[str]:
    """Read the orgs that may run turns from a comma-separated list.

    Args:
        value: The list, such as `TURN_ORG_IDS`. Blank entries are ignored.

    Returns:
        The org IDs.
    """
    return frozenset(org_id.strip() for org_id in value.split(",") if org_id.strip())


def encode_traffic(state: TrafficState) -> str:
    """Encode an agent's shaping state as versioned JSON.

    Args:
        state: The state.

    Returns:
        The JSON.
    """
    return json.dumps(
        {
            "version": TRAFFIC_VERSION,
            "burst_started_at": _moment(state.burst_started_at),
            "recent_wakes": [moment.isoformat() for moment in state.recent_wakes],
            "last_capped_at": _moment(state.last_capped_at),
        },
        sort_keys=True,
    )


def decode_traffic(text: str) -> TrafficState:
    """Decode an agent's shaping state.

    Args:
        text: JSON written by `encode_traffic`.

    Returns:
        The state.

    Raises:
        TypeError: If the JSON is not shaped like a shaping state.
        ValueError: If it was written by another version.
    """
    body: object = json.loads(text)
    if not isinstance(body, dict):
        msg = "a traffic item's body must be a JSON object"
        raise TypeError(msg)
    fields = cast("dict[str, object]", body)
    if fields.get("version") != TRAFFIC_VERSION:
        msg = f"unsupported traffic item version {fields.get('version')!r}"
        raise ValueError(msg)
    wakes = fields.get("recent_wakes")
    if not isinstance(wakes, list):
        msg = "a traffic item's recent_wakes must be a list"
        raise TypeError(msg)
    moments = cast("list[object]", wakes)
    return TrafficState(
        burst_started_at=_parse(fields.get("burst_started_at")),
        recent_wakes=tuple(datetime.fromisoformat(str(moment)) for moment in moments),
        last_capped_at=_parse(fields.get("last_capped_at")),
    )


def _moment(moment: datetime | None) -> str | None:
    """Encode an optional moment.

    Args:
        moment: The moment, or None.

    Returns:
        Its ISO 8601 form, or None.
    """
    return None if moment is None else moment.isoformat()


def _parse(value: object) -> datetime | None:
    """Decode an optional moment.

    Args:
        value: Its ISO 8601 form, or None.

    Returns:
        The moment, or None.
    """
    return None if value is None else datetime.fromisoformat(str(value))


@dataclass(frozen=True, slots=True)
class DynamoTrafficStore:
    """A `TrafficStore` for one org's agents, in the locks table.

    Attributes:
        client: A DynamoDB client.
        table: The locks table's name.
        org_id: The org.
        clock: The current time, for each item's expiry.
    """

    client: LockTableClient
    table: str
    org_id: str
    clock: Callable[[], datetime]

    def _key(self, agent_id: AgentId) -> dict[str, AttributeValueTypeDef]:
        """Build an agent's item key.

        Args:
            agent_id: The agent.

        Returns:
            The key.
        """
        return {"pk": {"S": QUEUE_PREFIX + self.org_id}, "sk": {"S": traffic_key(agent_id)}}

    def _load(self, agent_id: AgentId) -> TrafficState:
        """Read an agent's state.

        Args:
            agent_id: The agent.

        Returns:
            The stored state, or a fresh one.

        Raises:
            StoreError: If the read fails.
        """
        try:
            response = self.client.get_item(
                TableName=self.table, Key=self._key(agent_id), ConsistentRead=True
            )
        except Exception as error:  # noqa: BLE001
            msg = f"reading {traffic_key(agent_id)} failed with {type(error).__name__}"
            raise StoreError(msg) from None
        item = response.get("Item")
        if item is None:
            return TrafficState()
        return decode_traffic(item.get("body", {}).get("S", ""))

    def _save(self, agent_id: AgentId, state: TrafficState) -> None:
        """Replace an agent's state.

        Args:
            agent_id: The agent.
            state: The state.

        Raises:
            StoreError: If the write fails.
        """
        expires_at = int((self.clock() + TRAFFIC_RETENTION).timestamp())
        try:
            self.client.put_item(
                TableName=self.table,
                Item={
                    **self._key(agent_id),
                    "body": {"S": encode_traffic(state)},
                    "expires_at": {"N": str(expires_at)},
                },
            )
        except Exception as error:  # noqa: BLE001
            msg = f"writing {traffic_key(agent_id)} failed with {type(error).__name__}"
            raise StoreError(msg) from None

    async def load(self, agent_id: AgentId) -> TrafficState:
        """Read an agent's state.

        Args:
            agent_id: The agent.

        Returns:
            The stored state, or a fresh `TrafficState` if none was saved.
        """
        return await asyncio.to_thread(self._load, agent_id)

    async def save(self, agent_id: AgentId, state: TrafficState) -> None:
        """Store an agent's state, replacing the old one.

        Args:
            agent_id: The agent.
            state: The state.
        """
        await asyncio.to_thread(self._save, agent_id, state)


@dataclass(frozen=True, slots=True)
class UnmeteredBudget:
    """A `Budget` that never runs out, until the cloud deployment has a spend ledger.

    The cloud has no budget store yet, so the router's budget gate always passes and
    spend is bounded by each turn's own limits and by which orgs may run turns at all.
    """

    async def reserve(
        self, agent_id: AgentId, micro_usd: int, scope_ids: Sequence[str] = ()
    ) -> Reservation | BudgetRefusal:
        """Hold an amount, which always succeeds.

        Args:
            agent_id: The agent.
            micro_usd: The amount.
            scope_ids: The agent's scopes, unused since nothing is metered.

        Returns:
            The reservation.
        """
        del scope_ids
        return Reservation(str(uuid.uuid4()), agent_id, micro_usd)

    async def settle(self, reservation: Reservation, spent_micro_usd: int) -> None:
        """Record nothing.

        Args:
            reservation: The reservation, unused.
            spent_micro_usd: The amount spent, unused.
        """
        del reservation, spent_micro_usd

    async def remaining_micro_usd(self) -> int:
        """Report room in the budget.

        Returns:
            A positive amount, so the gate always passes.
        """
        return UNMETERED_MICRO_USD


def _no_gates() -> dict[str, TurnStarter]:
    """Start the gate cache empty.

    Returns:
        An empty cache.
    """
    return {}


@dataclass(slots=True)
class OrgTurnGates:
    """A `TurnStarter` that sends each org's wakes to that org's own gate.

    Attributes:
        orgs: The orgs that may run turns here.
        gate: Builds an org's gate.
        fallback: What wakes for any other org go to.
    """

    orgs: frozenset[str]
    gate: Callable[[str], TurnStarter]
    fallback: TurnStarter = field(default_factory=UndeployedRuntime)
    _gates: dict[str, TurnStarter] = field(default_factory=_no_gates)

    @classmethod
    def of(cls, orgs: Iterable[str], gate: Callable[[str], TurnStarter]) -> OrgTurnGates:
        """Build the gates for some orgs.

        Args:
            orgs: The orgs that may run turns here.
            gate: Builds an org's gate.

        Returns:
            The gates.
        """
        return cls(frozenset(orgs), gate)

    def _for(self, org_id: str) -> TurnStarter:
        """Find an org's gate, building it on first use.

        Args:
            org_id: The org.

        Returns:
            The org's gate, or the fallback for an org that may not run turns here.
        """
        if org_id not in self.orgs:
            return self.fallback
        gate = self._gates.get(org_id)
        if gate is None:
            gate = self.gate(org_id)
            self._gates[org_id] = gate
        return gate

    async def wake(self, org_id: str, agent_id: AgentId) -> WakeResult:
        """Wake an agent through its org's gate.

        Args:
            org_id: The org.
            agent_id: The agent.

        Returns:
            What the request did.
        """
        return await self._for(org_id).wake(org_id, agent_id)

    async def due(self, org_id: str, agent_id: AgentId) -> WakeResult:
        """Deliver an agent's due wake through its org's gate.

        Args:
            org_id: The org.
            agent_id: The agent.

        Returns:
            What the request did.
        """
        return await self._for(org_id).due(org_id, agent_id)

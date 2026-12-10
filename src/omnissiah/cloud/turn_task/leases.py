"""Each agent's turn lease in the locks table, so at most one turn of an agent runs at a time.

The leases share the locks table and its per-org partition, `pk = queue#<org>`, with
`DynamoLockQueue`. Each agent's lease is one item, `sk = lease#<agent_id>`, and its fencing
token comes from the partition's fence counter, `sk = fence`, which never expires, so every
lease's token is larger than any issued before it in the org.

Every change is a read followed by a `PutItem` conditioned on the version read, as in
`DynamoLockQueue`. A held lease lapses at `lease_until`; only an ended lease carries
`expires_at`, the table's TTL attribute, so the table never drops a lease while it is held.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final

from omnissiah.cloud.ingress.aws import StoreError, error_code
from omnissiah.cloud.lock_queue import FENCE_KEY, IDLE_RETENTION, QUEUE_PREFIX
from omnissiah.core.models import Lease

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from types_boto3_dynamodb.type_defs import AttributeValueTypeDef

    from omnissiah.cloud.lock_queue import LockTableClient
    from omnissiah.core.models import AgentId, Wake

LEASE_TTL: Final = timedelta(minutes=10)
LEASE_PREFIX: Final = "lease#"
CONDITION_FAILED: Final = "ConditionalCheckFailedException"
_NEW_ITEM: Final = "attribute_not_exists(pk)"
_SAME_VERSION: Final = "#version = :version"

type Item = Mapping[str, AttributeValueTypeDef]


def lease_key(agent_id: AgentId) -> str:
    """Name an agent's lease item within its org's partition.

    Args:
        agent_id: The agent.

    Returns:
        `lease#<agent_id>`.
    """
    return LEASE_PREFIX + agent_id


@dataclass(frozen=True, slots=True)
class TurnLease:
    """A held turn lease.

    Attributes:
        agent_id: The agent.
        holder: Who holds it.
        token: Its fencing token, larger than every earlier lease's in the org.
        expires_at: When it lapses unless renewed.
    """

    agent_id: AgentId
    holder: str
    token: int
    expires_at: datetime

    def for_wake(self, wake: Wake) -> Lease:
        """Describe the lease as the core lease a fenced turn runs under.

        Args:
            wake: The wake the turn answers.

        Returns:
            The core lease.
        """
        return Lease(
            agent_id=self.agent_id,
            wake=wake,
            token=str(self.token),
            holder=self.holder,
            expires_at=self.expires_at,
        )


@dataclass(frozen=True, slots=True)
class _Stored:
    """An agent's lease item as read.

    Attributes:
        version: The item's version, 0 if it does not exist.
        holder: Who last held the lease, if anyone.
        token: The last lease's fencing token, if any.
        until: When the last lease lapses, in Unix seconds; 0 once ended.
    """

    version: int = 0
    holder: str | None = None
    token: int | None = None
    until: int = 0

    def holds(self, lease: TurnLease) -> bool:
        """Tell whether the item still records a lease.

        Args:
            lease: The lease.

        Returns:
            Whether the item names the lease's holder and token.
        """
        return self.holder == lease.holder and self.token == lease.token


def _number(item: Item, name: str) -> int | None:
    """Read a number attribute from a DynamoDB item.

    Args:
        item: The item.
        name: The attribute.

    Returns:
        The number, or None if the attribute is missing or not an integer.
    """
    number = item.get(name, {}).get("N")
    if number is None or not number.isdecimal():
        return None
    return int(number)


@dataclass(frozen=True, slots=True)
class DynamoLeases:
    """The turn leases of one org's agents.

    A lease names its holder and lapses at `lease_until`, so a task that dies without
    giving its lease up blocks the agent for at most one TTL. It also serves the router
    as a `LeaseProbe`.

    Attributes:
        client: A DynamoDB client.
        table: The locks table.
        org_id: The org, whose partition holds its agents' leases.
        clock: The current time.
        ttl: How long a lease lasts unless renewed.
    """

    client: LockTableClient
    table: str
    org_id: str
    clock: Callable[[], datetime]
    ttl: timedelta = LEASE_TTL

    def _key(self, sort_key: str) -> dict[str, AttributeValueTypeDef]:
        """Key an item in the org's partition.

        Args:
            sort_key: The item's sort key.

        Returns:
            The key.
        """
        return {"pk": {"S": QUEUE_PREFIX + self.org_id}, "sk": {"S": sort_key}}

    def _now(self) -> int:
        """Read the clock in Unix seconds.

        Returns:
            The current time.
        """
        return int(self.clock().timestamp())

    def _read(self, agent_id: AgentId) -> _Stored:
        """Read an agent's lease item.

        Args:
            agent_id: The agent.

        Returns:
            The item, or an empty one if the agent has never been leased.

        Raises:
            StoreError: If the table cannot be read.
        """
        try:
            response = self.client.get_item(
                TableName=self.table, Key=self._key(lease_key(agent_id)), ConsistentRead=True
            )
        except Exception as error:  # noqa: BLE001
            msg = f"reading {agent_id}'s lease failed with {type(error).__name__}"
            raise StoreError(msg) from None
        item = response.get("Item")
        if item is None:
            return _Stored()
        holder = item.get("holder", {}).get("S")
        return _Stored(
            version=_number(item, "version") or 0,
            holder=holder,
            token=_number(item, "fence"),
            until=_number(item, "lease_until") or 0,
        )

    def _next_fence(self) -> int:
        """Raise the org's fence counter.

        Returns:
            A fencing token larger than any issued before in the org.

        Raises:
            StoreError: If the counter cannot be raised or is not a number.
        """
        try:
            response = self.client.update_item(
                TableName=self.table,
                Key=self._key(FENCE_KEY),
                UpdateExpression="ADD #fence :one",
                ExpressionAttributeNames={"#fence": "fence"},
                ExpressionAttributeValues={":one": {"N": "1"}},
                ReturnValues="UPDATED_NEW",
            )
        except Exception as error:  # noqa: BLE001
            msg = f"raising the fence counter failed with {type(error).__name__}"
            raise StoreError(msg) from None
        fence = _number(response.get("Attributes", {}), "fence")
        if fence is None:
            msg = f"the fence counter of {self.org_id} is not a number"
            raise StoreError(msg)
        return fence

    def _write(
        self, agent_id: AgentId, read: _Stored, item: dict[str, AttributeValueTypeDef]
    ) -> bool:
        """Store an agent's lease item if it is still at the version it was read at.

        Args:
            agent_id: The agent.
            read: The item as read.
            item: The item's attributes, without its key or version.

        Returns:
            Whether the write landed; False if another writer changed the item first.

        Raises:
            StoreError: If the table cannot be written.
        """
        stored = {**self._key(lease_key(agent_id)), **item}
        stored["version"] = {"N": str(read.version + 1)}
        try:
            if read.version == 0:
                self.client.put_item(
                    TableName=self.table, Item=stored, ConditionExpression=_NEW_ITEM
                )
            else:
                self.client.put_item(
                    TableName=self.table,
                    Item=stored,
                    ConditionExpression=_SAME_VERSION,
                    ExpressionAttributeNames={"#version": "version"},
                    ExpressionAttributeValues={":version": {"N": str(read.version)}},
                )
        except Exception as error:  # noqa: BLE001
            if error_code(error) == CONDITION_FAILED:
                return False
            msg = f"writing {agent_id}'s lease failed with {type(error).__name__}"
            raise StoreError(msg) from None
        return True

    def _held(self, lease: TurnLease, until: int) -> dict[str, AttributeValueTypeDef]:
        """Encode a lease's attributes.

        Args:
            lease: The lease.
            until: When it lapses, in Unix seconds.

        Returns:
            The attributes.
        """
        return {
            "holder": {"S": lease.holder},
            "fence": {"N": str(lease.token)},
            "lease_until": {"N": str(until)},
        }

    def _acquire(self, agent_id: AgentId, holder: str) -> TurnLease | None:
        """Take an agent's lease, blocking on the table.

        Args:
            agent_id: The agent.
            holder: Who takes it.

        Returns:
            The lease, or None if another lease on the agent has not lapsed.
        """
        now = self._now()
        read = self._read(agent_id)
        if read.until > now:
            return None
        until = now + int(self.ttl.total_seconds())
        lease = TurnLease(agent_id, holder, self._next_fence(), datetime.fromtimestamp(until, UTC))
        return lease if self._write(agent_id, read, self._held(lease, until)) else None

    def _renew(self, lease: TurnLease) -> TurnLease | None:
        """Extend a lease, blocking on the table.

        Args:
            lease: The lease.

        Returns:
            The extended lease, or None if a later lease superseded it.
        """
        read = self._read(lease.agent_id)
        if not read.holds(lease):
            return None
        until = self._now() + int(self.ttl.total_seconds())
        if not self._write(lease.agent_id, read, self._held(lease, until)):
            return None
        return replace(lease, expires_at=datetime.fromtimestamp(until, UTC))

    def _release(self, lease: TurnLease) -> None:
        """End a lease, blocking on the table.

        Args:
            lease: The lease.
        """
        read = self._read(lease.agent_id)
        if not read.holds(lease):
            return
        ended = self._held(lease, 0)
        idle_until = self.clock() + IDLE_RETENTION
        ended["expires_at"] = {"N": str(int(idle_until.timestamp()))}
        self._write(lease.agent_id, read, ended)

    async def acquire(self, agent_id: AgentId, holder: str) -> TurnLease | None:
        """Take an agent's lease with a new fencing token, unless it is held unexpired.

        Args:
            agent_id: The agent.
            holder: Who takes it, such as the task's ID.

        Returns:
            The lease, or None if another lease on the agent has not lapsed.

        Raises:
            StoreError: If the table cannot be read or written.
        """
        return await asyncio.to_thread(self._acquire, agent_id, holder)

    async def renew(self, lease: TurnLease) -> TurnLease | None:
        """Extend a lease the holder still has.

        Args:
            lease: The lease.

        Returns:
            The extended lease, or None if it lapsed and another lease superseded it.

        Raises:
            StoreError: If the table cannot be read or written.
        """
        return await asyncio.to_thread(self._renew, lease)

    async def release(self, lease: TurnLease) -> None:
        """End a lease, if no later lease superseded it.

        The ended item expires after `IDLE_RETENTION`; the org's fence counter does not, so
        a later lease still gets a larger token.

        Args:
            lease: The lease.

        Raises:
            StoreError: If the table cannot be read or written.
        """
        await asyncio.to_thread(self._release, lease)

    async def held(self, agent_id: AgentId) -> bool:
        """Tell whether an agent's lease is held and unexpired.

        Args:
            agent_id: The agent.

        Returns:
            Whether a turn holds it.

        Raises:
            StoreError: If the table cannot be read.
        """
        read = await asyncio.to_thread(self._read, agent_id)
        return read.until > self._now()

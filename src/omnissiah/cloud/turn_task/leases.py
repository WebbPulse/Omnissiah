"""Each agent's turn lease in DynamoDB, so at most one turn of an agent runs at a time.

Every lease carries a fencing token, the item's `fence` counter, which each new lease
increments. The token fences the agent's session writes (OMNI-17), so the item is never
deleted: giving a lease up only ends it, and its expiry is not the table's TTL attribute.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final, Protocol, cast

from omnissiah.cloud.ingress.aws import StoreError, error_code
from omnissiah.core.models import Lease

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from omnissiah.core.models import AgentId, Wake

LEASE_TTL: Final = timedelta(minutes=10)
CONDITION_FAILED: Final = "ConditionalCheckFailedException"

type AttributeValue = Mapping[str, str]


class LeaseClient(Protocol):
    """The slice of a boto3 DynamoDB client the leases use."""

    def update_item(  # noqa: PLR0913
        self,
        *,
        TableName: str,  # noqa: N803
        Key: Mapping[str, AttributeValue],  # noqa: N803
        UpdateExpression: str,  # noqa: N803
        ConditionExpression: str,  # noqa: N803
        ExpressionAttributeValues: Mapping[str, AttributeValue],  # noqa: N803
        ReturnValues: str,  # noqa: N803
    ) -> Mapping[str, object]:
        """Update an item if a condition holds.

        Args:
            TableName: The table.
            Key: The item's key.
            UpdateExpression: The update.
            ConditionExpression: The condition.
            ExpressionAttributeValues: The expressions' values.
            ReturnValues: Which attributes to return.

        Returns:
            The response, holding `Attributes` as `ReturnValues` asked.
        """
        ...

    def get_item(
        self,
        *,
        TableName: str,  # noqa: N803
        Key: Mapping[str, AttributeValue],  # noqa: N803
        ConsistentRead: bool,  # noqa: N803
    ) -> Mapping[str, object]:
        """Read an item.

        Args:
            TableName: The table.
            Key: The item's key.
            ConsistentRead: Whether the read sees every earlier write.

        Returns:
            The response, holding `Item` if it exists.
        """
        ...


def lease_key(org_id: str, agent_id: AgentId) -> str:
    """Key an agent's lease.

    The org leads the key, so each org's task role can reach only its own leases.

    Args:
        org_id: The org.
        agent_id: The agent.

    Returns:
        `<org_id>#lease#<agent_id>`.
    """
    return f"{org_id}#lease#{agent_id}"


@dataclass(frozen=True, slots=True)
class TurnLease:
    """A held turn lease.

    Attributes:
        agent_id: The agent.
        holder: Who holds it.
        token: Its fencing token, larger than every earlier lease's on the agent.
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


def _number(item: object, name: str) -> int | None:
    """Read a number attribute from a DynamoDB item.

    Args:
        item: The item, as boto3 returned it.
        name: The attribute.

    Returns:
        The number, or None if the item or attribute is missing or not an integer.
    """
    if not isinstance(item, dict):
        return None
    value = cast("dict[str, object]", item).get(name)
    if not isinstance(value, dict):
        return None
    number = cast("dict[str, object]", value).get("N")
    if not isinstance(number, str) or not number.isdecimal():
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
        table: The lease table.
        org_id: The org.
        clock: The current time.
        ttl: How long a lease lasts unless renewed.
    """

    client: LeaseClient
    table: str
    org_id: str
    clock: Callable[[], datetime]
    ttl: timedelta = LEASE_TTL

    def _key(self, agent_id: AgentId) -> dict[str, AttributeValue]:
        """Build an agent's item key.

        Args:
            agent_id: The agent.

        Returns:
            The key.
        """
        return {"pk": {"S": lease_key(self.org_id, agent_id)}}

    def _now(self) -> int:
        """Read the clock in Unix seconds.

        Returns:
            The current time.
        """
        return int(self.clock().timestamp())

    async def _update(
        self,
        agent_id: AgentId,
        update: str,
        condition: str,
        values: Mapping[str, AttributeValue],
    ) -> Mapping[str, object] | None:
        """Update an agent's lease item if a condition holds.

        Args:
            agent_id: The agent.
            update: The update expression.
            condition: The condition expression.
            values: The expressions' values.

        Returns:
            The item after the update, or None if the condition failed.

        Raises:
            StoreError: If the table cannot be written.
        """
        try:
            response = await asyncio.to_thread(
                self.client.update_item,
                TableName=self.table,
                Key=self._key(agent_id),
                UpdateExpression=update,
                ConditionExpression=condition,
                ExpressionAttributeValues=values,
                ReturnValues="ALL_NEW",
            )
        except Exception as error:  # noqa: BLE001
            if error_code(error) == CONDITION_FAILED:
                return None
            msg = f"writing {agent_id}'s lease failed with {type(error).__name__}"
            raise StoreError(msg) from None
        attributes = response.get("Attributes")
        return cast("Mapping[str, object]", attributes) if isinstance(attributes, dict) else {}

    async def acquire(self, agent_id: AgentId, holder: str) -> TurnLease | None:
        """Take an agent's lease with a new fencing token, unless it is held unexpired.

        Args:
            agent_id: The agent.
            holder: Who takes it, such as the task's ID.

        Returns:
            The lease, or None if another lease on the agent has not lapsed.

        Raises:
            StoreError: If the table cannot be written or answers without a token.
        """
        now = self._now()
        until = now + int(self.ttl.total_seconds())
        item = await self._update(
            agent_id,
            "SET holder = :holder, lease_until = :until ADD fence :one",
            "attribute_not_exists(pk) OR lease_until <= :now",
            {
                ":holder": {"S": holder},
                ":until": {"N": str(until)},
                ":one": {"N": "1"},
                ":now": {"N": str(now)},
            },
        )
        if item is None:
            return None
        token = _number(item, "fence")
        if token is None:
            msg = f"{agent_id}'s lease came back without a fencing token"
            raise StoreError(msg)
        return TurnLease(agent_id, holder, token, datetime.fromtimestamp(until, UTC))

    async def renew(self, lease: TurnLease) -> TurnLease | None:
        """Extend a lease the holder still has.

        Args:
            lease: The lease.

        Returns:
            The extended lease, or None if it lapsed and another lease superseded it.

        Raises:
            StoreError: If the table cannot be written.
        """
        until = self._now() + int(self.ttl.total_seconds())
        item = await self._update(
            lease.agent_id,
            "SET lease_until = :until",
            "holder = :holder AND fence = :fence",
            {
                ":holder": {"S": lease.holder},
                ":fence": {"N": str(lease.token)},
                ":until": {"N": str(until)},
            },
        )
        if item is None:
            return None
        return replace(lease, expires_at=datetime.fromtimestamp(until, UTC))

    async def release(self, lease: TurnLease) -> None:
        """End a lease, if no later lease superseded it, keeping its fencing token.

        Args:
            lease: The lease.

        Raises:
            StoreError: If the table cannot be written.
        """
        await self._update(
            lease.agent_id,
            "SET lease_until = :zero",
            "holder = :holder AND fence = :fence",
            {
                ":holder": {"S": lease.holder},
                ":fence": {"N": str(lease.token)},
                ":zero": {"N": "0"},
            },
        )

    async def held(self, agent_id: AgentId) -> bool:
        """Tell whether an agent's lease is held and unexpired.

        Args:
            agent_id: The agent.

        Returns:
            Whether a turn holds it.

        Raises:
            StoreError: If the table cannot be read.
        """
        try:
            response = await asyncio.to_thread(
                self.client.get_item,
                TableName=self.table,
                Key=self._key(agent_id),
                ConsistentRead=True,
            )
        except Exception as error:  # noqa: BLE001
            msg = f"reading {agent_id}'s lease failed with {type(error).__name__}"
            raise StoreError(msg) from None
        until = _number(response.get("Item"), "lease_until")
        return until is not None and until > self._now()

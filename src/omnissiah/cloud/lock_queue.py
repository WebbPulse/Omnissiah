"""A `LockQueue` kept in the DynamoDB locks table, for the cloud deployment.

Every queue lives in one partition of the table, `pk = queue#<namespace>`, so several
deployments or orgs can share a table without seeing each other's agents. The partition
holds two kinds of item:

- one item per agent, `sk = agent#<agent_id>`, holding the agent's pending wake and its
  `not_before`, and while the agent is leased, the lease's fence, holder, expiry and wake.
  Wakes are stored as a JSON list of core's versioned event envelopes, so the item never
  tracks the shape of the event model. Each item carries a `version` that every write
  bumps.
- one fence counter, `sk = fence`, which an atomic `ADD` raises for every claim, so each
  lease gets a fencing token larger than any issued before it in the queue.

Every change is a read followed by a `PutItem` conditioned on the version read, or on the
item not existing yet. A write that loses a race is refused by DynamoDB and the operation
starts over from a fresh read, so two holders can never both lease an agent, and a stale
holder's renew, complete or release can never land after a successor's claim: the check
that the lease is still live and the write that acts on it are one conditional write.

An agent with nothing pending and no lease gets an `expires_at` attribute, which the
table's TTL uses to delete the idle item after `IDLE_RETENTION`. The fence counter never
expires, so a recreated item still gets larger tokens than every earlier lease.

An expired lease is returned to the queue lazily: the next claim sees it as pending, and
the next write to the agent stores it that way.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final, Protocol, Unpack, cast

from omnissiah.cloud.ingress.aws import error_code
from omnissiah.core import (
    AgentId,
    Lease,
    LeaseLostError,
    Wake,
    decode_event,
    encode_event,
    lease_fence,
    merge_wakes,
    merged_not_before,
    split_due,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from types_boto3_dynamodb.type_defs import (
        AttributeValueTypeDef,
        GetItemInputTypeDef,
        GetItemOutputTypeDef,
        PutItemInputTypeDef,
        PutItemOutputTypeDef,
        QueryInputTypeDef,
        QueryOutputTypeDef,
        UpdateItemInputTypeDef,
        UpdateItemOutputTypeDef,
    )

QUEUE_PREFIX: Final = "queue#"
AGENT_PREFIX: Final = "agent#"
FENCE_KEY: Final = "fence"
IDLE_RETENTION: Final = timedelta(days=7)
MAX_ATTEMPTS: Final = 64
UNIX_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)
MICROSECOND: Final = timedelta(microseconds=1)
_CONDITION_FAILED: Final = "ConditionalCheckFailedException"
_NEW_ITEM: Final = "attribute_not_exists(pk)"
_SAME_VERSION: Final = "#version = :version"


class LockTableClient(Protocol):
    """The slice of a boto3 DynamoDB client the queue uses.

    The signatures are the boto3 stubs' own, so `boto3.client("dynamodb")` fits as is.
    """

    def get_item(self, **kwargs: Unpack[GetItemInputTypeDef]) -> GetItemOutputTypeDef:
        """Read one item.

        Args:
            **kwargs: The `GetItem` request.

        Returns:
            The response.
        """
        ...

    def put_item(self, **kwargs: Unpack[PutItemInputTypeDef]) -> PutItemOutputTypeDef:
        """Write one item, if its condition holds.

        Args:
            **kwargs: The `PutItem` request.

        Returns:
            The response.
        """
        ...

    def query(self, **kwargs: Unpack[QueryInputTypeDef]) -> QueryOutputTypeDef:
        """Read one page of a partition.

        Args:
            **kwargs: The `Query` request.

        Returns:
            The response.
        """
        ...

    def update_item(self, **kwargs: Unpack[UpdateItemInputTypeDef]) -> UpdateItemOutputTypeDef:
        """Change one item's attributes in place.

        Args:
            **kwargs: The `UpdateItem` request.

        Returns:
            The response.
        """
        ...


class LockContentionError(Exception):
    """An operation lost the race for an agent's item on every attempt."""


class CorruptLockItemError(Exception):
    """An item in the locks table is not one this queue wrote."""


class _WriteConflictError(Exception):
    """A conditional write found the item changed since it was read."""


def _system_clock() -> datetime:
    """Read the system clock.

    Returns:
        The current time in UTC.
    """
    return datetime.now(UTC)


def _micros(moment: datetime) -> int:
    """Turn an aware datetime into whole microseconds since the Unix epoch.

    Args:
        moment: The time, which must carry a time zone.

    Returns:
        The time as an integer that orders the same way as the datetime.
    """
    return (moment - UNIX_EPOCH) // MICROSECOND


def _from_micros(micros: int) -> datetime:
    """Turn microseconds since the Unix epoch back into an aware datetime.

    Args:
        micros: The time, as `_micros` produced it.

    Returns:
        The time in UTC.
    """
    return UNIX_EPOCH + micros * MICROSECOND


def _encode_wake(wake: Wake) -> str:
    """Serialize a wake's events as a JSON list of event envelopes.

    Args:
        wake: The wake.

    Returns:
        The JSON text.
    """
    return json.dumps([encode_event(event) for event in wake.events])


def _decode_wake(agent_id: AgentId, text: str) -> Wake:
    """Parse a wake that `_encode_wake` serialized.

    Args:
        agent_id: The agent the wake is for.
        text: The JSON text.

    Returns:
        The wake, with its events in the stored order.

    Raises:
        CorruptLockItemError: If the text is not a non-empty JSON list of strings.
    """
    loaded: object = json.loads(text)
    if not isinstance(loaded, list) or not loaded:
        msg = f"stored wake for {agent_id} is not a list of events"
        raise CorruptLockItemError(msg)
    envelopes: list[str] = []
    for envelope in cast("list[object]", loaded):
        if not isinstance(envelope, str):
            msg = f"stored wake for {agent_id} holds a non-string event"
            raise CorruptLockItemError(msg)
        envelopes.append(envelope)
    return Wake(agent_id, tuple(decode_event(envelope) for envelope in envelopes))


def _string(item: Mapping[str, AttributeValueTypeDef], name: str) -> str | None:
    """Read a string attribute.

    Args:
        item: The item.
        name: The attribute.

    Returns:
        The value, or None if the item has no such string attribute.
    """
    value = item.get(name)
    return None if value is None else value.get("S")


def _number(item: Mapping[str, AttributeValueTypeDef], name: str) -> int | None:
    """Read an integer attribute.

    Args:
        item: The item.
        name: The attribute.

    Returns:
        The value, or None if the item has no such number attribute.
    """
    value = item.get(name)
    number = None if value is None else value.get("N")
    return None if number is None else int(number)


@dataclass(frozen=True, slots=True)
class _HeldLease:
    """A lease as the agent's item stores it.

    Attributes:
        fence: The fencing token.
        holder: Who holds the lease.
        expires_at: When it lapses, in microseconds since the Unix epoch.
        wake: The wake the holder is handling.
    """

    fence: int
    holder: str
    expires_at: int
    wake: Wake


@dataclass(frozen=True, slots=True)
class _AgentState:
    """One agent's item, decoded.

    Attributes:
        agent_id: The agent.
        version: The item's version, or 0 if the item does not exist.
        pending: The pending wake, or None if nothing is pending.
        not_before: When the pending wake may be claimed, in microseconds.
        lease: The stored lease, live or expired, or None.
    """

    agent_id: AgentId
    version: int
    pending: Wake | None = None
    not_before: int = 0
    lease: _HeldLease | None = None

    def merged(self, incoming: Wake, not_before: int) -> _AgentState:
        """Merge a wake into the pending wake, as the in-memory queue does.

        Args:
            incoming: The wake to add.
            not_before: Its earliest claim time, in microseconds.

        Returns:
            The state with the merged pending wake and its claim time.
        """
        if self.pending is None:
            return replace(self, pending=incoming, not_before=not_before)
        merged_at = merged_not_before(
            self.pending, _from_micros(self.not_before), incoming, _from_micros(not_before)
        )
        return replace(
            self, pending=merge_wakes(self.pending, incoming), not_before=_micros(merged_at)
        )

    def settled(self, now: int) -> _AgentState:
        """Return an expired lease's wake to the pending wake.

        Args:
            now: The current time, in microseconds.

        Returns:
            The state with no lease if the stored one has expired, otherwise unchanged.
        """
        if self.lease is None or self.lease.expires_at > now:
            return self
        return replace(self, lease=None).merged(self.lease.wake, now)

    def live(self, lease: Lease, now: int) -> _HeldLease:
        """Find the stored lease a caller's lease must match.

        Args:
            lease: The caller's lease.
            now: The current time, in microseconds.

        Returns:
            The stored lease.

        Raises:
            LeaseLostError: If the stored lease expired, was ended or reclaimed, or the
                caller's token is not the stored one.
        """
        try:
            fence = lease_fence(lease)
        except ValueError:
            fence = None
        stored = self.lease
        if stored is None or stored.fence != fence or stored.expires_at <= now:
            msg = f"lease for {lease.agent_id} was lost"
            raise LeaseLostError(msg)
        return stored


class DynamoLockQueue:
    """A `LockQueue` backed by the DynamoDB locks table.

    Safe for concurrent use from many tasks, and from any number of processes that share
    the table and namespace.
    """

    def __init__(
        self,
        client: LockTableClient,
        table: str,
        *,
        namespace: str,
        clock: Callable[[], datetime] = _system_clock,
        max_attempts: int = MAX_ATTEMPTS,
    ) -> None:
        """Open the queue held under a namespace of the locks table.

        Args:
            client: A DynamoDB client, such as `boto3.client("dynamodb")`.
            table: The locks table's name, the `lock_table_name` Terraform output.
            namespace: The queue's partition within the table, such as an org ID.
            clock: Returns the current time, which decides claimability and lease expiry.
            max_attempts: How many times an operation races for an item before it fails.

        Raises:
            ValueError: If the namespace is empty or `max_attempts` is below one.
        """
        if not namespace:
            msg = "namespace must not be empty"
            raise ValueError(msg)
        if max_attempts < 1:
            msg = "max_attempts must be at least 1"
            raise ValueError(msg)
        self.client = client
        self.table = table
        self.partition = QUEUE_PREFIX + namespace
        self._clock = clock
        self._max_attempts = max_attempts

    def _now(self) -> int:
        """Read the clock.

        Returns:
            The current time, in microseconds.
        """
        return _micros(self._clock())

    def _key(self, sort_key: str) -> dict[str, AttributeValueTypeDef]:
        """Build an item key in the queue's partition.

        Args:
            sort_key: The item's sort key.

        Returns:
            The key.
        """
        return {"pk": {"S": self.partition}, "sk": {"S": sort_key}}

    def _decode(self, item: Mapping[str, AttributeValueTypeDef]) -> _AgentState:
        """Decode an agent's item.

        Args:
            item: The item, as DynamoDB returned it.

        Returns:
            The agent's state.

        Raises:
            CorruptLockItemError: If a required attribute is missing.
        """
        sort_key = _string(item, "sk")
        version = _number(item, "version")
        if sort_key is None or not sort_key.startswith(AGENT_PREFIX) or version is None:
            msg = f"item {sort_key!r} in {self.partition} is not an agent item"
            raise CorruptLockItemError(msg)
        agent_id = AgentId(sort_key.removeprefix(AGENT_PREFIX))
        pending = _string(item, "pending")
        lease: _HeldLease | None = None
        fence = _number(item, "fence")
        holder = _string(item, "holder")
        expires_at = _number(item, "lease_expires_at")
        leased = _string(item, "leased")
        if fence is not None and holder is not None and expires_at is not None and leased:
            lease = _HeldLease(fence, holder, expires_at, _decode_wake(agent_id, leased))
        return _AgentState(
            agent_id=agent_id,
            version=version,
            pending=None if pending is None else _decode_wake(agent_id, pending),
            not_before=_number(item, "not_before") or 0,
            lease=lease,
        )

    def _encode(self, state: _AgentState, now: int) -> dict[str, AttributeValueTypeDef]:
        """Encode an agent's state as its next item version.

        Args:
            state: The state to store, carrying the version it was read at.
            now: The current time, in microseconds, which starts an idle item's TTL.

        Returns:
            The item.
        """
        item = self._key(AGENT_PREFIX + state.agent_id)
        item["version"] = {"N": str(state.version + 1)}
        if state.pending is not None:
            item["pending"] = {"S": _encode_wake(state.pending)}
            item["not_before"] = {"N": str(state.not_before)}
        if state.lease is not None:
            item["fence"] = {"N": str(state.lease.fence)}
            item["holder"] = {"S": state.lease.holder}
            item["lease_expires_at"] = {"N": str(state.lease.expires_at)}
            item["leased"] = {"S": _encode_wake(state.lease.wake)}
        if state.pending is None and state.lease is None:
            idle_until = _from_micros(now) + IDLE_RETENTION
            item["expires_at"] = {"N": str(int(idle_until.timestamp()))}
        return item

    def _read(self, agent_id: AgentId) -> _AgentState:
        """Read an agent's item with a strongly consistent read.

        Args:
            agent_id: The agent.

        Returns:
            The agent's state, at version 0 if it has no item.
        """
        response = self.client.get_item(
            TableName=self.table, Key=self._key(AGENT_PREFIX + agent_id), ConsistentRead=True
        )
        item = response.get("Item")
        return _AgentState(agent_id, 0) if item is None else self._decode(item)

    def _agents(self) -> list[_AgentState]:
        """Read every agent item in the partition with strongly consistent reads.

        Returns:
            The agents' states.
        """
        states: list[_AgentState] = []
        request: QueryInputTypeDef = {
            "TableName": self.table,
            "KeyConditionExpression": "pk = :pk AND begins_with(sk, :agents)",
            "ExpressionAttributeValues": {
                ":pk": {"S": self.partition},
                ":agents": {"S": AGENT_PREFIX},
            },
            "ConsistentRead": True,
        }
        while True:
            page = self.client.query(**request)
            states.extend(self._decode(item) for item in page["Items"])
            start = page.get("LastEvaluatedKey")
            if start is None:
                return states
            request["ExclusiveStartKey"] = start

    def _write(self, state: _AgentState, now: int) -> None:
        """Store an agent's state if its item is still at the version it was read at.

        Args:
            state: The state to store, carrying the version it was read at.
            now: The current time, in microseconds.

        Raises:
            _WriteConflictError: If the item changed since it was read.
        """
        item = self._encode(state, now)
        try:
            if state.version == 0:
                self.client.put_item(TableName=self.table, Item=item, ConditionExpression=_NEW_ITEM)
            else:
                self.client.put_item(
                    TableName=self.table,
                    Item=item,
                    ConditionExpression=_SAME_VERSION,
                    ExpressionAttributeNames={"#version": "version"},
                    ExpressionAttributeValues={":version": {"N": str(state.version)}},
                )
        except Exception as error:
            if error_code(error) == _CONDITION_FAILED:
                raise _WriteConflictError from None
            raise

    def _next_fence(self) -> int:
        """Raise the queue's fence counter.

        Returns:
            A fencing token larger than any issued before in this queue.

        Raises:
            CorruptLockItemError: If the counter is not a number.
        """
        response = self.client.update_item(
            TableName=self.table,
            Key=self._key(FENCE_KEY),
            UpdateExpression="ADD #fence :one",
            ExpressionAttributeNames={"#fence": "fence"},
            ExpressionAttributeValues={":one": {"N": "1"}},
            ReturnValues="UPDATED_NEW",
        )
        fence = _number(response["Attributes"], "fence")
        if fence is None:
            msg = f"fence counter in {self.partition} is not a number"
            raise CorruptLockItemError(msg)
        return fence

    def _retrying[T](self, attempt: Callable[[], T]) -> T:
        """Run an operation until its conditional write lands.

        Args:
            attempt: Reads, decides and writes once, raising `_WriteConflictError` if
                its write lost a race.

        Returns:
            What the winning attempt returned.

        Raises:
            LockContentionError: If every attempt lost its race.
        """
        for _ in range(self._max_attempts):
            try:
                return attempt()
            except _WriteConflictError:
                continue
        msg = f"lost the race for {self.partition} {self._max_attempts} times"
        raise LockContentionError(msg)

    def _enqueue(self, wake: Wake, not_before: datetime | None) -> None:
        """Merge a wake into the agent's pending wake.

        Args:
            wake: The wake to add.
            not_before: Its earliest claim time, or None for now.
        """

        def attempt() -> None:
            """Read the agent, merge the wake and write it back."""
            now = self._now()
            at = now if not_before is None else _micros(not_before)
            self._write(self._read(wake.agent_id).merged(wake, at), now)

        self._retrying(attempt)

    def _claim(self, holder: str, ttl: timedelta) -> Lease | None:
        """Lease the oldest claimable wake of an unleased agent.

        Args:
            holder: Who is claiming.
            ttl: How long the lease lasts.

        Returns:
            The lease, or None if nothing is claimable.
        """

        def attempt() -> Lease | None:
            """Pick the next wake and move it under a new lease.

            Returns:
                The lease, or None.
            """
            now = self._now()
            ready: list[tuple[datetime, AgentId, _AgentState, Wake, Wake | None]] = []
            for stored in self._agents():
                state = stored.settled(now)
                if state.lease is None and state.pending is not None and state.not_before <= now:
                    due, early = split_due(state.pending, _from_micros(now))
                    if due is not None:
                        ready.append((due.earliest, state.agent_id, state, due, early))
            if not ready:
                return None
            _, agent_id, state, wake, early = min(ready, key=lambda entry: (entry[0], entry[1]))
            held = _HeldLease(self._next_fence(), holder, now + ttl // MICROSECOND, wake)
            not_before = state.not_before if early is None else _micros(early.earliest)
            self._write(replace(state, pending=early, not_before=not_before, lease=held), now)
            return Lease(
                agent_id=agent_id,
                wake=wake,
                token=str(held.fence),
                holder=holder,
                expires_at=_from_micros(held.expires_at),
            )

        return self._retrying(attempt)

    def _renew(self, lease: Lease, ttl: timedelta) -> Lease:
        """Move a live lease's expiry.

        Args:
            lease: The lease to extend.
            ttl: How long the lease lasts from now.

        Returns:
            The extended lease.
        """

        def attempt() -> Lease:
            """Check the lease is live and write its new expiry.

            Returns:
                The extended lease.
            """
            now = self._now()
            state = self._read(lease.agent_id)
            held = replace(state.live(lease, now), expires_at=now + ttl // MICROSECOND)
            self._write(replace(state, lease=held), now)
            return replace(lease, expires_at=_from_micros(held.expires_at))

        return self._retrying(attempt)

    def _end(self, lease: Lease, retry_at: datetime | None, *, handled: bool) -> None:
        """End a live lease, dropping its wake or returning it to the queue.

        Args:
            lease: The lease to end.
            retry_at: When a returned wake may be claimed again, or None for now.
            handled: Whether the wake was handled and is dropped.
        """

        def attempt() -> None:
            """Check the lease is live, then clear it."""
            now = self._now()
            state = self._read(lease.agent_id)
            held = state.live(lease, now)
            ended = replace(state, lease=None)
            if not handled:
                ended = ended.merged(held.wake, now if retry_at is None else _micros(retry_at))
            self._write(ended, now)

        self._retrying(attempt)

    async def enqueue(self, wake: Wake, *, not_before: datetime | None = None) -> None:
        """Add a wake, merging it into the agent's pending wake.

        Args:
            wake: The wake to add.
            not_before: The earliest time it may be claimed, or None for now. When merging,
                `merged_not_before` chooses the merged wake's time.

        Raises:
            LockContentionError: If the write lost its race on every attempt.
        """
        await asyncio.to_thread(self._enqueue, wake, not_before)

    async def claim(self, holder: str, ttl: timedelta) -> Lease | None:
        """Lease the oldest claimable wake of an unleased agent.

        Wakes are ordered by their earliest event, then by agent ID. An expired lease's
        wake counts as pending again. Re-wakes not yet due stay pending until their due
        time, as `split_due` decides.

        Args:
            holder: Who is claiming.
            ttl: How long the lease lasts.

        Returns:
            The lease, whose token is a fence larger than any issued before, or None if
            nothing is claimable.

        Raises:
            LockContentionError: If the write lost its race on every attempt.
        """
        return await asyncio.to_thread(self._claim, holder, ttl)

    async def renew(self, lease: Lease, ttl: timedelta) -> Lease:
        """Extend a live lease.

        Args:
            lease: The lease to extend.
            ttl: How long the lease lasts from now.

        Returns:
            The extended lease.

        Raises:
            LeaseLostError: If the lease expired or was reclaimed.
            LockContentionError: If the write lost its race on every attempt.
        """
        return await asyncio.to_thread(self._renew, lease, ttl)

    async def complete(self, lease: Lease) -> None:
        """End a handled lease, dropping its wake.

        Events enqueued during the lease stay pending.

        Args:
            lease: The lease to end.

        Raises:
            LeaseLostError: If the lease expired or was reclaimed.
            LockContentionError: If the write lost its race on every attempt.
        """
        await asyncio.to_thread(self._end, lease, None, handled=True)

    async def release(self, lease: Lease, *, retry_at: datetime | None = None) -> None:
        """End a lease without handling it, returning its wake to the queue.

        Args:
            lease: The lease to end.
            retry_at: The earliest time the wake may be claimed again, or None for now.

        Raises:
            LeaseLostError: If the lease expired or was reclaimed.
            LockContentionError: If the write lost its race on every attempt.
        """
        await asyncio.to_thread(self._end, lease, retry_at, handled=False)

    async def defer(self, lease: Lease, *, retry_at: datetime) -> None:
        """End a failed lease, returning its wake to the queue to retry at a time.

        Each agent item holds one pending wake, so this parks the whole pending wake,
        as `release` does, rather than the lease's events alone.

        Args:
            lease: The lease to end.
            retry_at: The earliest time the wake may be claimed again.

        Raises:
            LeaseLostError: If the lease expired or was reclaimed.
            LockContentionError: If the write lost its race on every attempt.
        """
        await asyncio.to_thread(self._end, lease, retry_at, handled=False)

"""The SME registry, kill switch and autonomy overrides kept in the DynamoDB registry table.

Each org's registry lives in one partition of the table, `pk = registry#<org_id>`, so
several orgs share a table without seeing each other's SMEs. The partition holds:

- one item per SME, `sk = sme#<agent_id>`, whose `body` is the entry as the local
  registry encodes it, so both deployment modes read and write one format;
- the global kill switch, `sk = kill-switch`, whose `body` is its state as JSON, or
  `null` while it is released;
- the autonomy overrides, `sk = autonomy-overrides`, whose `body` maps scope ids to
  levels.

Every item carries a `version` that every write bumps. A change is a consistent read
followed by a `PutItem` conditioned on the version read, or on the item not existing
yet; a write that loses a race starts over from a fresh read, so an operator's pause
and a turn's wake never clobber each other's fields. Items are never deleted.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import TYPE_CHECKING, Final, cast

from omnissiah.cloud.ingress.aws import StoreError, error_code
from omnissiah.core.manifest import Autonomy
from omnissiah.core.registry import (
    KillSwitchState,
    Sme,
    SmeStatus,
    merge_change,
    with_status,
    with_wake,
)
from omnissiah.local.registry_store import decode_sme, encode_sme

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from types_boto3_dynamodb.type_defs import AttributeValueTypeDef

    from omnissiah.cloud.lock_queue import LockTableClient
    from omnissiah.core.models import AgentId, SessionRef
    from omnissiah.core.registry import SmeChange

PARTITION_PREFIX: Final = "registry#"
SME_PREFIX: Final = "sme#"
KILL_SWITCH_KEY: Final = "kill-switch"
OVERRIDES_KEY: Final = "autonomy-overrides"
MAX_ATTEMPTS: Final = 64
_CONDITION_FAILED: Final = "ConditionalCheckFailedException"
_NEW_ITEM: Final = "attribute_not_exists(pk)"
_SAME_VERSION: Final = "#version = :version"
_PREFIX_QUERY: Final = "pk = :pk AND begins_with(sk, :agents)"

type RegistryTableClient = LockTableClient


class RegistryContentionError(Exception):
    """A change lost the race for its item on every attempt."""


class CorruptRegistryItemError(Exception):
    """An item in the registry partition is not one this store wrote."""


class _LostRaceError(Exception):
    """A conditional write lost its race."""


def _attribute(item: Mapping[str, AttributeValueTypeDef], name: str, kind: str) -> str | None:
    """Read a string or number attribute's text.

    Args:
        item: The item.
        name: The attribute.
        kind: `S` or `N`.

    Returns:
        The text, or None if the item has no such attribute of that kind.
    """
    value = item.get(name)
    if value is None:
        return None
    return cast("str | None", value.get(kind))


def _load(body: str, what: str) -> object:
    """Parse a stored JSON body.

    Args:
        body: The stored text.
        what: What the item is, for the error.

    Returns:
        The parsed value.

    Raises:
        CorruptRegistryItemError: If the text is not JSON.
    """
    try:
        return json.loads(body)
    except ValueError:
        msg = f"the {what} item is not JSON"
        raise CorruptRegistryItemError(msg) from None


def _decode_entry(body: str) -> Sme:
    """Decode a stored SME.

    Args:
        body: The stored text.

    Returns:
        The SME.

    Raises:
        CorruptRegistryItemError: If the text is not an SME entry of a known version.
    """
    try:
        return decode_sme(body)
    except (ValueError, KeyError, TypeError) as error:
        msg = f"an SME item cannot be decoded: {type(error).__name__}"
        raise CorruptRegistryItemError(msg) from None


def _encode_kill_switch(state: KillSwitchState | None) -> str:
    """Encode the kill switch's state.

    Args:
        state: The engaged state, or None for released.

    Returns:
        The JSON text.
    """
    if state is None:
        return "null"
    return json.dumps({"engaged_at": state.engaged_at.isoformat(), "reason": state.reason})


def _decode_kill_switch(body: str | None) -> KillSwitchState | None:
    """Decode the kill switch's state.

    Args:
        body: The stored JSON text, or None if the item does not exist.

    Returns:
        The engaged state, or None if it is released or was never engaged.

    Raises:
        CorruptRegistryItemError: If the text is not a kill switch state.
    """
    if body is None:
        return None
    loaded = _load(body, "kill switch")
    if loaded is None:
        return None
    if not isinstance(loaded, dict):
        msg = "the kill switch item is not an object"
        raise CorruptRegistryItemError(msg)
    fields = cast("dict[str, object]", loaded)
    engaged_at, reason = fields.get("engaged_at"), fields.get("reason")
    if not isinstance(engaged_at, str) or not isinstance(reason, str):
        msg = "the kill switch item lacks engaged_at or reason"
        raise CorruptRegistryItemError(msg)
    try:
        moment = datetime.fromisoformat(engaged_at)
    except ValueError:
        msg = "the kill switch item's engaged_at is not a time"
        raise CorruptRegistryItemError(msg) from None
    return KillSwitchState(engaged_at=moment, reason=reason)


def _decode_overrides(body: str | None) -> dict[str, Autonomy]:
    """Decode the autonomy overrides.

    Args:
        body: The stored JSON text, or None if the item does not exist.

    Returns:
        The overriding level by scope id.

    Raises:
        CorruptRegistryItemError: If the text is not a map of scope ids to levels.
    """
    if body is None:
        return {}
    loaded = _load(body, "autonomy overrides")
    if not isinstance(loaded, dict):
        msg = "the autonomy overrides item is not an object"
        raise CorruptRegistryItemError(msg)
    try:
        return {
            str(scope): Autonomy(cast("str", level))
            for scope, level in cast("dict[str, object]", loaded).items()
        }
    except ValueError:
        msg = "the autonomy overrides item holds an unknown level"
        raise CorruptRegistryItemError(msg) from None


class DynamoRegistry:
    """A `RegistryStore`, `KillSwitch` and `AutonomyOverrides` over the registry table.

    Safe for concurrent use from many tasks, and from any number of processes that share
    the table and org.
    """

    def __init__(
        self,
        client: RegistryTableClient,
        table: str,
        *,
        org_id: str,
        max_attempts: int = MAX_ATTEMPTS,
    ) -> None:
        """Open one org's registry.

        Args:
            client: A DynamoDB client, such as `boto3.client("dynamodb")`.
            table: The registry table's name, the `registry_table_name` Terraform output.
            org_id: The org whose partition this is.
            max_attempts: How many times a change races for its item before it fails.

        Raises:
            ValueError: If the org is empty or `max_attempts` is below one.
        """
        if not org_id:
            msg = "org_id must not be empty"
            raise ValueError(msg)
        if max_attempts < 1:
            msg = "max_attempts must be at least 1"
            raise ValueError(msg)
        self.client = client
        self.table = table
        self.partition = PARTITION_PREFIX + org_id
        self._max_attempts = max_attempts

    def _key(self, sort_key: str) -> dict[str, AttributeValueTypeDef]:
        """Build an item key in the org's partition.

        Args:
            sort_key: The item's sort key.

        Returns:
            The key.
        """
        return {"pk": {"S": self.partition}, "sk": {"S": sort_key}}

    def _read(self, sort_key: str) -> tuple[str | None, int]:
        """Read one item's body and version with a consistent read.

        Args:
            sort_key: The item's sort key.

        Returns:
            The body, or None if the item does not exist, and its version, 0 if so.

        Raises:
            StoreError: If the read fails.
            CorruptRegistryItemError: If the item lacks its body or version.
        """
        try:
            response = self.client.get_item(
                TableName=self.table, Key=self._key(sort_key), ConsistentRead=True
            )
        except Exception as error:  # noqa: BLE001
            msg = f"reading the registry failed with {type(error).__name__}"
            raise StoreError(msg) from None
        item = response.get("Item")
        if item is None:
            return None, 0
        body = _attribute(item, "body", "S")
        version = _attribute(item, "version", "N")
        if body is None or version is None:
            msg = f"registry item {sort_key!r} lacks its body or version"
            raise CorruptRegistryItemError(msg)
        return body, int(version)

    def _write(self, sort_key: str, body: str, version: int) -> None:
        """Store an item's body if its version is still the one read.

        Args:
            sort_key: The item's sort key.
            body: The new body.
            version: The version read, or 0 if the item did not exist.

        Raises:
            _LostRaceError: If another writer changed the item first.
            StoreError: If the write fails for another reason.
        """
        item: dict[str, AttributeValueTypeDef] = {
            **self._key(sort_key),
            "version": {"N": str(version + 1)},
            "body": {"S": body},
        }
        try:
            if version == 0:
                self.client.put_item(TableName=self.table, Item=item, ConditionExpression=_NEW_ITEM)
            else:
                self.client.put_item(
                    TableName=self.table,
                    Item=item,
                    ConditionExpression=_SAME_VERSION,
                    ExpressionAttributeNames={"#version": "version"},
                    ExpressionAttributeValues={":version": {"N": str(version)}},
                )
        except Exception as error:  # noqa: BLE001
            if error_code(error) == _CONDITION_FAILED:
                raise _LostRaceError from None
            msg = f"writing the registry failed with {type(error).__name__}"
            raise StoreError(msg) from None

    def _change[T](self, sort_key: str, change: Callable[[str | None], tuple[str | None, T]]) -> T:
        """Read an item, work out its new body, and write it, retrying lost races.

        Args:
            sort_key: The item's sort key.
            change: Maps the stored body, or None, to the new body, or None to write
                nothing, and the result to return.

        Returns:
            The result of the attempt whose write landed, or that wrote nothing.

        Raises:
            RegistryContentionError: If every attempt lost its race.
        """
        for _ in range(self._max_attempts):
            body, version = self._read(sort_key)
            new_body, result = change(body)
            if new_body is None or new_body == body:
                return result
            try:
                self._write(sort_key, new_body, version)
            except _LostRaceError:
                continue
            return result
        msg = f"registry item {sort_key!r} changed under every one of {self._max_attempts} tries"
        raise RegistryContentionError(msg)

    def _list(self) -> list[Sme]:
        """Read every SME in the org's partition.

        Returns:
            The SMEs, sorted by agent ID.

        Raises:
            StoreError: If a query fails.
            CorruptRegistryItemError: If an SME item lacks its body.
        """
        smes: list[Sme] = []
        start: dict[str, AttributeValueTypeDef] | None = None
        while True:
            values: dict[str, AttributeValueTypeDef] = {
                ":pk": {"S": self.partition},
                ":agents": {"S": SME_PREFIX},
            }
            try:
                if start is None:
                    page = self.client.query(
                        TableName=self.table,
                        KeyConditionExpression=_PREFIX_QUERY,
                        ExpressionAttributeValues=values,
                        ConsistentRead=True,
                    )
                else:
                    page = self.client.query(
                        TableName=self.table,
                        KeyConditionExpression=_PREFIX_QUERY,
                        ExpressionAttributeValues=values,
                        ConsistentRead=True,
                        ExclusiveStartKey=start,
                    )
            except Exception as error:  # noqa: BLE001
                msg = f"listing the registry failed with {type(error).__name__}"
                raise StoreError(msg) from None
            for item in page.get("Items", []):
                body = _attribute(item, "body", "S")
                if body is None:
                    msg = f"registry item {_attribute(item, 'sk', 'S')!r} lacks its body"
                    raise CorruptRegistryItemError(msg)
                smes.append(_decode_entry(body))
            last = page.get("LastEvaluatedKey")
            if not last:
                return sorted(smes, key=lambda sme: sme.agent_id)
            start = dict(last)

    def _require(self, agent_id: AgentId, move: Callable[[Sme], Sme]) -> Sme:
        """Move one stored SME that must exist.

        Args:
            agent_id: The SME.
            move: Maps the stored entry to the new one.

        Returns:
            The entry after the move.
        """

        def change(body: str | None) -> tuple[str | None, Sme]:
            """Apply the move to the stored entry.

            Args:
                body: The stored entry, or None.

            Returns:
                The new entry, encoded and decoded.

            Raises:
                KeyError: If the registry has no such SME.
            """
            if body is None:
                raise KeyError(agent_id)
            moved = move(_decode_entry(body))
            return encode_sme(moved), moved

        return self._change(SME_PREFIX + agent_id, change)

    async def list_smes(self) -> list[Sme]:
        """List every SME, retired ones included.

        Returns:
            The SMEs, sorted by agent ID.
        """
        return await asyncio.to_thread(self._list)

    async def get(self, agent_id: AgentId) -> Sme:
        """Fetch one SME.

        Args:
            agent_id: The SME's agent ID.

        Returns:
            The SME.

        Raises:
            KeyError: If the registry has no such SME.
        """
        body, _ = await asyncio.to_thread(self._read, SME_PREFIX + agent_id)
        if body is None:
            raise KeyError(agent_id)
        return _decode_entry(body)

    async def apply(self, changes: Sequence[SmeChange]) -> None:
        """Apply a sync's changes, each merged by `merge_change` in its own conditional write.

        A sync that fails partway is applied again in full by the next sync, which
        `merge_change` makes safe.

        Args:
            changes: The changes to apply. An empty sequence is a no-op.
        """

        def apply_one(change: SmeChange) -> None:
            """Merge and store one change.

            Args:
                change: The change.
            """

            def merged(body: str | None) -> tuple[str | None, None]:
                """Merge the change into the stored entry.

                Args:
                    body: The stored entry, or None.

                Returns:
                    The merged entry, encoded.
                """
                stored = None if body is None else _decode_entry(body)
                return encode_sme(merge_change(stored, change)), None

            self._change(SME_PREFIX + change.agent_id, merged)

        for change in changes:
            await asyncio.to_thread(apply_one, change)

    async def set_status(self, agent_id: AgentId, status: SmeStatus) -> Sme:
        """Move a live SME between dormant, running and paused, as `with_status` does.

        Args:
            agent_id: The SME's agent ID.
            status: The status to move it to.

        Returns:
            The SME after the move.
        """
        return await asyncio.to_thread(
            self._require, agent_id, lambda sme: with_status(sme, status)
        )

    async def record_wake(self, agent_id: AgentId, at: datetime, session: SessionRef | None) -> Sme:
        """Record a wake and the session to resume next, as `with_wake` does.

        Args:
            agent_id: The SME's agent ID.
            at: When it woke. Must be timezone-aware.
            session: The session to resume next time, or None to keep the current one.

        Returns:
            The SME after the update.
        """
        return await asyncio.to_thread(
            self._require, agent_id, lambda sme: with_wake(sme, at, session)
        )

    async def kill_switch(self) -> KillSwitchState | None:
        """Read the global kill switch.

        Returns:
            The switch's state if it is engaged, or None if it is not.
        """
        body, _ = await asyncio.to_thread(self._read, KILL_SWITCH_KEY)
        return _decode_kill_switch(body)

    async def engage_kill_switch(self, reason: str, at: datetime) -> KillSwitchState:
        """Engage the global kill switch, keeping the first time and reason if engaged.

        Args:
            reason: Why, as the operator gave it.
            at: When. Must be timezone-aware.

        Returns:
            The switch's state after the call.

        Raises:
            ValueError: If `at` is naive.
        """
        if at.tzinfo is None:
            msg = "the kill switch's time must be timezone-aware"
            raise ValueError(msg)

        def engage(body: str | None) -> tuple[str | None, KillSwitchState]:
            """Engage the switch unless it already is.

            Args:
                body: The stored state, or None.

            Returns:
                The new state, encoded, and the state in force.
            """
            engaged = _decode_kill_switch(body)
            if engaged is not None:
                return None, engaged
            state = KillSwitchState(engaged_at=at, reason=reason)
            return _encode_kill_switch(state), state

        return await asyncio.to_thread(self._change, KILL_SWITCH_KEY, engage)

    async def release_kill_switch(self) -> KillSwitchState | None:
        """Release the global kill switch.

        Returns:
            The state it was released from, or None if it was not engaged.
        """

        def release(body: str | None) -> tuple[str | None, KillSwitchState | None]:
            """Release the switch if it is engaged.

            Args:
                body: The stored state, or None.

            Returns:
                The released state, encoded, and the state it was released from.
            """
            engaged = _decode_kill_switch(body)
            if engaged is None:
                return None, None
            return _encode_kill_switch(None), engaged

        return await asyncio.to_thread(self._change, KILL_SWITCH_KEY, release)

    async def levels(self) -> Mapping[str, Autonomy]:
        """Read every autonomy override in force.

        Returns:
            The overriding level by scope id.
        """
        body, _ = await asyncio.to_thread(self._read, OVERRIDES_KEY)
        return _decode_overrides(body)

    async def set_level(self, scope_id: str, level: Autonomy | None) -> None:
        """Override one scope's autonomy, or clear its override.

        Args:
            scope_id: The manifest scope id.
            level: The level to enforce, or None to return to the manifest's level.
        """

        def override(body: str | None) -> tuple[str | None, None]:
            """Set or clear the scope's entry.

            Args:
                body: The stored overrides, or None.

            Returns:
                The new overrides, encoded.
            """
            current = _decode_overrides(body)
            if level is None:
                current.pop(scope_id, None)
            else:
                current[scope_id] = level
            encoded = {scope: value.value for scope, value in sorted(current.items())}
            return json.dumps(encoded, sort_keys=True), None

        await asyncio.to_thread(self._change, OVERRIDES_KEY, override)

"""A `RepairLedger` in the locks table, so cloud turns count repair attempts across tasks.

Each turn task runs one wake and exits, so the attempts an SME made on a pull request
must outlive it. They share the locks table and its per-org partition, `pk = queue#<org>`,
with the turn leases, whose task role already reads and writes that partition. Each SME,
pull request and repair kind is one item,
`sk = repair#<agent_id>#<owner/name, case-folded>#<number>#<kind>`, whose `attempts` an
atomic `ADD` raises.

Clearing an item sets its count to zero and gives it an `expires_at`, the table's TTL
attribute, so a settled pull request's items are dropped after `IDLE_RETENTION`. Counting
another attempt removes `expires_at` again, so an item is never dropped while it counts.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from omnissiah.cloud.ingress.aws import StoreError, error_code
from omnissiah.cloud.lock_queue import IDLE_RETENTION, QUEUE_PREFIX

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping
    from datetime import datetime

    from types_boto3_dynamodb.type_defs import AttributeValueTypeDef, QueryInputTypeDef

    from omnissiah.cloud.lock_queue import LockTableClient
    from omnissiah.core.models import AgentId
    from omnissiah.core.repair import Repair, RepairKind

REPAIR_PREFIX: Final = "repair#"
CONDITION_FAILED: Final = "ConditionalCheckFailedException"
_EXISTING: Final = "attribute_exists(pk)"
_KEY_PARTS: Final = 3

type Item = Mapping[str, AttributeValueTypeDef]


def agent_prefix(agent_id: AgentId) -> str:
    """Name the sort key prefix of an SME's repair items.

    Args:
        agent_id: The SME.

    Returns:
        `repair#<agent_id>#`.
    """
    return f"{REPAIR_PREFIX}{agent_id}#"


def repair_key(agent_id: AgentId, repo: str, number: int, kind: RepairKind) -> str:
    """Name the item counting one kind of repair on one pull request.

    Args:
        agent_id: The SME.
        repo: The repository, as `owner/name`.
        number: The pull request number.
        kind: The repair kind.

    Returns:
        The item's sort key, with the repository case-folded.
    """
    return f"{agent_prefix(agent_id)}{repo.casefold()}#{number}#{kind.value}"


def _count(item: Item, prefix: str) -> tuple[tuple[str, int], int] | None:
    """Read one repair item's pull request, from its sort key, and its attempts.

    A repository name cannot hold `#`, so the key splits from the right.

    Args:
        item: The item.
        prefix: The SME's sort key prefix.

    Returns:
        The pull request, by repository and number, and its attempts, or None for an
        item that does not hold them.
    """
    sort_key = item.get("sk", {}).get("S", "")
    attempts = item.get("attempts", {}).get("N")
    parts = sort_key.removeprefix(prefix).rsplit("#", 2)
    if attempts is None or not attempts.isdecimal() or len(parts) != _KEY_PARTS:
        return None
    repo, number, _ = parts
    if not repo or not number.isdecimal():
        return None
    return (repo, int(number)), int(attempts)


@dataclass(frozen=True, slots=True)
class DynamoRepairLedger:
    """The repair attempts of one org's SMEs, in the locks table.

    Attributes:
        client: A DynamoDB client.
        table: The locks table.
        org_id: The org, whose partition holds its SMEs' repair items.
        clock: The current time.
    """

    client: LockTableClient
    table: str
    org_id: str
    clock: Callable[[], datetime]

    def _key(self, sort_key: str) -> dict[str, AttributeValueTypeDef]:
        """Key an item in the org's partition.

        Args:
            sort_key: The item's sort key.

        Returns:
            The key.
        """
        return {"pk": {"S": QUEUE_PREFIX + self.org_id}, "sk": {"S": sort_key}}

    def _record(self, agent_id: AgentId, repair: Repair) -> int:
        """Raise one repair item's count, blocking on the table.

        Args:
            agent_id: The SME.
            repair: The repair.

        Returns:
            The new count.

        Raises:
            StoreError: If the table cannot be written or the count is not a number.
        """
        key = self._key(repair_key(agent_id, repair.repo, repair.number, repair.kind))
        try:
            response = self.client.update_item(
                TableName=self.table,
                Key=key,
                UpdateExpression="ADD #attempts :one REMOVE #expires",
                ExpressionAttributeNames={"#attempts": "attempts", "#expires": "expires_at"},
                ExpressionAttributeValues={":one": {"N": "1"}},
                ReturnValues="UPDATED_NEW",
            )
        except Exception as error:  # noqa: BLE001
            msg = f"counting {agent_id}'s repair attempt failed with {type(error).__name__}"
            raise StoreError(msg) from None
        attempts = response.get("Attributes", {}).get("attempts", {}).get("N")
        if attempts is None or not attempts.isdecimal():
            msg = f"{agent_id}'s repair attempts on {repair.repo}#{repair.number} are not a number"
            raise StoreError(msg)
        return int(attempts)

    def _clear(self, agent_id: AgentId, repo: str, number: int, kind: RepairKind) -> None:
        """Zero one repair item, if it exists, and let it expire, blocking on the table.

        Args:
            agent_id: The SME.
            repo: The repository, as `owner/name`.
            number: The pull request number.
            kind: The repair kind.

        Raises:
            StoreError: If the table cannot be written.
        """
        expires = int((self.clock() + IDLE_RETENTION).timestamp())
        item: dict[str, AttributeValueTypeDef] = {
            **self._key(repair_key(agent_id, repo, number, kind)),
            "attempts": {"N": "0"},
            "expires_at": {"N": str(expires)},
        }
        try:
            self.client.put_item(TableName=self.table, Item=item, ConditionExpression=_EXISTING)
        except Exception as error:  # noqa: BLE001
            if error_code(error) == CONDITION_FAILED:
                return
            msg = f"clearing {agent_id}'s repair attempts failed with {type(error).__name__}"
            raise StoreError(msg) from None

    def _attempts(self, agent_id: AgentId) -> dict[tuple[str, int], int]:
        """Read every repair item of an SME, blocking on the table.

        Args:
            agent_id: The SME.

        Returns:
            The highest count on each pull request, leaving out cleared ones.

        Raises:
            StoreError: If the table cannot be read.
        """
        request: QueryInputTypeDef = {
            "TableName": self.table,
            "KeyConditionExpression": "pk = :pk AND begins_with(sk, :prefix)",
            "ExpressionAttributeValues": {
                ":pk": {"S": QUEUE_PREFIX + self.org_id},
                ":prefix": {"S": agent_prefix(agent_id)},
            },
            "ConsistentRead": True,
        }
        counts: dict[tuple[str, int], int] = {}
        while True:
            try:
                page = self.client.query(**request)
            except Exception as error:  # noqa: BLE001
                msg = f"reading {agent_id}'s repair attempts failed with {type(error).__name__}"
                raise StoreError(msg) from None
            for item in page.get("Items", []):
                counted = _count(item, agent_prefix(agent_id))
                if counted is not None and counted[1] > 0:
                    key, attempts = counted
                    counts[key] = max(counts.get(key, 0), attempts)
            last = page.get("LastEvaluatedKey")
            if last is None:
                return counts
            request["ExclusiveStartKey"] = last

    async def record(self, agent_id: AgentId, repair: Repair) -> int:
        """Count one more attempt at a repair.

        Args:
            agent_id: The SME.
            repair: The repair.

        Returns:
            The attempts at this kind of repair on the pull request, this one included.

        Raises:
            StoreError: If the table cannot be read or written.
        """
        return await asyncio.to_thread(self._record, agent_id, repair)

    async def clear(
        self, agent_id: AgentId, repo: str, number: int, kinds: Iterable[RepairKind]
    ) -> None:
        """Forget the attempts at some kinds of repair on a pull request.

        Args:
            agent_id: The SME.
            repo: The repository, as `owner/name`.
            number: The pull request number.
            kinds: The repair kinds to forget.

        Raises:
            StoreError: If the table cannot be written.
        """
        for kind in kinds:
            await asyncio.to_thread(self._clear, agent_id, repo, number, kind)

    async def attempts(self, agent_id: AgentId) -> Mapping[tuple[str, int], int]:
        """Read the attempts an SME has made on each pull request.

        Args:
            agent_id: The SME.

        Returns:
            The highest count among the repair kinds on each pull request, by repository
            (case-folded) and number.

        Raises:
            StoreError: If the table cannot be read.
        """
        return await asyncio.to_thread(self._attempts, agent_id)

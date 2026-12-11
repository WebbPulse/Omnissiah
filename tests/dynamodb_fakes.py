"""An in-memory stand-in for the slice of a boto3 DynamoDB client the lock table's users use.

It keeps DynamoDB's semantics where `DynamoLockQueue`, the turn leases and the session
manifests depend on them: a `PutItem` whose condition fails changes nothing and raises
`ConditionalCheckFailedException`, `ADD` is atomic, a transaction lands whole or not at all
and names each item's cancellation reason, and a query returns its partition sorted by sort
key in pages joined by `LastEvaluatedKey`. It understands only the expressions those users
send and refuses any other, so a caller that drifts from them fails its tests instead of
passing against semantics nobody checked.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, Unpack, cast

from tests.s3_fakes import FakeClientError

if TYPE_CHECKING:
    from collections.abc import Mapping

    from types_boto3_dynamodb.type_defs import (
        AttributeValueTypeDef,
        GetItemInputTypeDef,
        GetItemOutputTypeDef,
        PutItemInputTypeDef,
        PutItemOutputTypeDef,
        PutTypeDef,
        QueryInputTypeDef,
        QueryOutputTypeDef,
        ResponseMetadataTypeDef,
        TransactWriteItemsInputTypeDef,
        TransactWriteItemsOutputTypeDef,
        UniversalAttributeValueTypeDef,
        UpdateItemInputTypeDef,
        UpdateItemOutputTypeDef,
    )

    Item = dict[str, AttributeValueTypeDef]

CONDITION_FAILED: Final = "ConditionalCheckFailedException"
TRANSACTION_CANCELED: Final = "TransactionCanceledException"
VALIDATION: Final = "ValidationException"
TRANSACTION_LIMIT: Final = 100
NOT_EXISTS: Final = re.compile(r"attribute_not_exists\((\w+)\)")
EXISTS: Final = re.compile(r"attribute_exists\((\w+)\)")
EQUALS: Final = re.compile(r"(#\w+) = (:\w+)")
AT_MOST: Final = re.compile(r"(#\w+) <= (:\w+)")
ADD: Final = re.compile(r"ADD (#\w+) (:\w+)(?: REMOVE (#\w+))?")
PARTITION_AND_PREFIX: Final = re.compile(r"pk = :pk AND begins_with\(sk, (:\w+)\)")


def _metadata() -> ResponseMetadataTypeDef:
    """Build the response metadata every boto3 response carries.

    Returns:
        Metadata for a successful request.
    """
    return {"RequestId": "fake", "HTTPStatusCode": 200, "HTTPHeaders": {}, "RetryAttempts": 0}


def _typed(value: UniversalAttributeValueTypeDef) -> AttributeValueTypeDef:
    """Narrow a request attribute to the typed form the queue sends.

    Args:
        value: The attribute, as the request carried it.

    Returns:
        The attribute in DynamoDB's typed form.

    Raises:
        TypeError: If the attribute is not a typed `S` or `N` value.
    """
    if not isinstance(value, dict):
        msg = f"expected a typed attribute, got {value!r}"
        raise TypeError(msg)
    typed = cast("AttributeValueTypeDef", value)
    if set(typed) - {"S", "N"} or len(typed) != 1:
        msg = f"expected one S or N value, got {typed!r}"
        raise TypeError(msg)
    return typed


def _item(attributes: Mapping[str, UniversalAttributeValueTypeDef]) -> Item:
    """Copy a request's item or key into the typed form.

    Args:
        attributes: The attributes.

    Returns:
        The typed copy.
    """
    return {name: _typed(value) for name, value in attributes.items()}


def _key_of(attributes: Mapping[str, AttributeValueTypeDef]) -> tuple[str, str]:
    """Read an item's partition and sort key.

    Args:
        attributes: The item or key.

    Returns:
        The partition key and sort key.

    Raises:
        KeyError: If either key is missing or not a string.
    """
    partition = attributes["pk"].get("S")
    sort = attributes["sk"].get("S")
    if partition is None or sort is None:
        msg = "pk and sk must be strings"
        raise KeyError(msg)
    return partition, sort


def _no_tables() -> dict[str, dict[tuple[str, str], Item]]:
    """Start with no tables.

    Returns:
        An empty mapping of tables.
    """
    return {}


@dataclass
class FakeDynamoDB:
    """A thread-safe, in-memory DynamoDB holding any number of `pk`/`sk` tables.

    Attributes:
        tables: Every stored item, by table and then by partition and sort key.
        page_size: How many items one query page holds.
        conflicts: How many upcoming conditional writes to fail as if another writer won.
        put_error: A code every `put_item` fails with, when set.
        puts: How many `put_item` calls were made.
        transactions: How many `transact_write_items` calls were made.
    """

    tables: dict[str, dict[tuple[str, str], Item]] = field(default_factory=_no_tables)
    page_size: int = 2
    conflicts: int = 0
    put_error: str | None = None
    puts: int = 0
    transactions: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def _table(self, name: str) -> dict[tuple[str, str], Item]:
        """Find or create a table.

        Args:
            name: The table's name.

        Returns:
            The table's items.
        """
        return self.tables.setdefault(name, {})

    def get_item(self, **kwargs: Unpack[GetItemInputTypeDef]) -> GetItemOutputTypeDef:
        """Read one item.

        Args:
            **kwargs: The request; `ConsistentRead` must be set.

        Returns:
            The response, with `Item` when the item exists.

        Raises:
            AssertionError: If the read is not strongly consistent.
        """
        assert kwargs.get("ConsistentRead") is True
        with self._lock:
            stored = self._table(kwargs["TableName"]).get(_key_of(_item(kwargs["Key"])))
            if stored is None:
                return {"ConsumedCapacity": {}, "ResponseMetadata": _metadata()}
            return {"Item": dict(stored), "ConsumedCapacity": {}, "ResponseMetadata": _metadata()}

    def _check(self, stored: Item | None, request: PutTypeDef | PutItemInputTypeDef) -> bool:
        """Evaluate a put's condition against the stored item.

        Args:
            stored: The item now stored, or None.
            request: The put request.

        Returns:
            Whether the condition holds.
        """
        condition = request.get("ConditionExpression")
        if condition is None:
            return True
        names = request.get("ExpressionAttributeNames", {})
        values = request.get("ExpressionAttributeValues", {})
        return any(self._holds(stored, clause, names, values) for clause in condition.split(" OR "))

    @staticmethod
    def _holds(
        stored: Item | None,
        clause: str,
        names: Mapping[str, str],
        values: Mapping[str, UniversalAttributeValueTypeDef],
    ) -> bool:
        """Evaluate one clause of a condition.

        Args:
            stored: The item now stored, or None.
            clause: The clause.
            names: The request's attribute name placeholders.
            values: The request's attribute value placeholders.

        Returns:
            Whether the clause holds.

        Raises:
            ValueError: If the clause is not one a caller sends.
        """
        if match := NOT_EXISTS.fullmatch(clause):
            return stored is None or match[1] not in stored
        if match := EXISTS.fullmatch(clause):
            return stored is not None and match[1] in stored
        if match := EQUALS.fullmatch(clause):
            return stored is not None and stored.get(names[match[1]]) == _typed(values[match[2]])
        if match := AT_MOST.fullmatch(clause):
            current = None if stored is None else stored.get(names[match[1]], {}).get("N")
            limit = _typed(values[match[2]]).get("N")
            return current is not None and limit is not None and int(current) <= int(limit)
        msg = f"unsupported condition {clause!r}"
        raise ValueError(msg)

    def put_item(self, **kwargs: Unpack[PutItemInputTypeDef]) -> PutItemOutputTypeDef:
        """Write one item if its condition holds.

        Args:
            **kwargs: The request.

        Returns:
            The response.

        Raises:
            FakeClientError: `ConditionalCheckFailedException` when the condition fails or a
                conflict is scheduled, or `put_error` when set.
        """
        with self._lock:
            self.puts += 1
            if self.put_error is not None:
                raise FakeClientError(self.put_error)
            item = _item(kwargs["Item"])
            table = self._table(kwargs["TableName"])
            key = _key_of(item)
            if self.conflicts > 0:
                self.conflicts -= 1
                raise FakeClientError(CONDITION_FAILED)
            if not self._check(table.get(key), kwargs):
                raise FakeClientError(CONDITION_FAILED)
            table[key] = item
            return {
                "Attributes": {},
                "ConsumedCapacity": {},
                "ItemCollectionMetrics": {},
                "ResponseMetadata": _metadata(),
            }

    def update_item(self, **kwargs: Unpack[UpdateItemInputTypeDef]) -> UpdateItemOutputTypeDef:
        """Add to one number attribute atomically, creating the item if needed.

        Args:
            **kwargs: The request; its update must be `ADD #name :value`, optionally
                followed by `REMOVE #other`.

        Returns:
            The response, holding the attribute's new value.

        Raises:
            ValueError: If the update is not one the queue sends.
            FakeClientError: `ValidationException` if the attribute is not a number.
        """
        match = ADD.fullmatch(kwargs.get("UpdateExpression", ""))
        if match is None or kwargs.get("ReturnValues") != "UPDATED_NEW":
            msg = f"unsupported update {kwargs.get('UpdateExpression')!r}"
            raise ValueError(msg)
        name = kwargs.get("ExpressionAttributeNames", {})[match[1]]
        step = int(_typed(kwargs.get("ExpressionAttributeValues", {})[match[2]]).get("N", "0"))
        with self._lock:
            key = _item(kwargs["Key"])
            item = self._table(kwargs["TableName"]).setdefault(_key_of(key), key)
            current = item.get(name, {"N": "0"}).get("N")
            if current is None:
                raise FakeClientError(VALIDATION)
            total = int(current) + step
            item[name] = {"N": str(total)}
            if match[3] is not None:
                item.pop(kwargs.get("ExpressionAttributeNames", {})[match[3]], None)
            return {
                "Attributes": {name: {"N": str(total)}},
                "ConsumedCapacity": {},
                "ItemCollectionMetrics": {},
                "ResponseMetadata": _metadata(),
            }

    def query(self, **kwargs: Unpack[QueryInputTypeDef]) -> QueryOutputTypeDef:
        """Read one page of a partition's items whose sort key has a prefix.

        Args:
            **kwargs: The request; its key condition must match a partition and a sort key
                prefix.

        Returns:
            The page, with `LastEvaluatedKey` when more items follow.

        Raises:
            ValueError: If the key condition is not a partition and sort key prefix.
            AssertionError: If the read is not strongly consistent.
        """
        condition = PARTITION_AND_PREFIX.fullmatch(kwargs.get("KeyConditionExpression", ""))
        if condition is None:
            msg = f"unsupported key condition {kwargs.get('KeyConditionExpression')!r}"
            raise ValueError(msg)
        assert kwargs.get("ConsistentRead") is True
        values = kwargs.get("ExpressionAttributeValues", {})
        partition = _typed(values[":pk"]).get("S")
        prefix = _typed(values[condition[1]]).get("S", "")
        start = kwargs.get("ExclusiveStartKey")
        after = None if start is None else _key_of(_item(start))[1]
        with self._lock:
            matching = sorted(
                (key, item)
                for key, item in self._table(kwargs["TableName"]).items()
                if key[0] == partition and key[1].startswith(prefix)
            )
        remaining = [item for key, item in matching if after is None or key[1] > after]
        page = remaining[: self.page_size]
        response: QueryOutputTypeDef = {
            "Items": [dict(item) for item in page],
            "Count": len(page),
            "ScannedCount": len(page),
            "ConsumedCapacity": {},
            "ResponseMetadata": _metadata(),
        }
        if len(remaining) > len(page):
            last = page[-1]
            response["LastEvaluatedKey"] = {"pk": last["pk"], "sk": last["sk"]}
        return response

    def transact_write_items(
        self, **kwargs: Unpack[TransactWriteItemsInputTypeDef]
    ) -> TransactWriteItemsOutputTypeDef:
        """Write several puts atomically, if every condition holds.

        Args:
            **kwargs: The request; every item must be a `Put`.

        Returns:
            The response.

        Raises:
            ValueError: If an item is not a `Put`.
            FakeClientError: `ValidationException` for more than 100 items,
                `TransactionCanceledException`, with one cancellation reason per item, when
                a condition fails or a conflict is scheduled, or `put_error` when set.
        """
        if len(kwargs["TransactItems"]) > TRANSACTION_LIMIT:
            raise FakeClientError(VALIDATION)
        puts: list[PutTypeDef] = []
        for action in kwargs["TransactItems"]:
            put = action.get("Put")
            if put is None or len(action) != 1:
                msg = f"unsupported transaction item {action!r}"
                raise ValueError(msg)
            puts.append(put)
        with self._lock:
            self.transactions += 1
            if self.put_error is not None:
                raise FakeClientError(self.put_error)
            if self.conflicts > 0:
                self.conflicts -= 1
                raise _canceled(["TransactionConflict"] * len(puts))
            staged = [(put, _item(put["Item"])) for put in puts]
            reasons = [
                "None"
                if self._check(self._table(put["TableName"]).get(_key_of(item)), put)
                else "ConditionalCheckFailed"
                for put, item in staged
            ]
            if any(reason != "None" for reason in reasons):
                raise _canceled(reasons)
            for put, item in staged:
                self._table(put["TableName"])[_key_of(item)] = item
            return {
                "ConsumedCapacity": [],
                "ItemCollectionMetrics": {},
                "ResponseMetadata": _metadata(),
            }


def _canceled(reasons: list[str]) -> FakeClientError:
    """Build the error DynamoDB raises for a cancelled transaction.

    Args:
        reasons: One cancellation code per item, in request order.

    Returns:
        The error.
    """
    error = FakeClientError(TRANSACTION_CANCELED)
    error.response["CancellationReasons"] = [{"Code": reason} for reason in reasons]
    return error

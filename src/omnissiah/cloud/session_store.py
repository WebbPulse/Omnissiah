"""A Claude Agent SDK `SessionStore` that keeps transcripts in S3, for resume on any host.

A hosted SME turn runs in a fresh task on whichever host the router picks, so its session
must live off the host. `S3SessionStore` keeps every transcript as a run of write-once
segment objects, one per append, under the org's prefix:

```
orgs/<org_id>/sessions/<sme>/<session_id>/main/<seq>-<nonce>.jsonl
orgs/<org_id>/sessions/<sme>/<session_id>/sub/<quoted subpath>/<seq>-<nonce>.jsonl
```

`<seq>` is a zero-padded 20-digit counter, so key order is append order, and `<nonce>` is
random, so two writers racing for the same `<seq>` never write the same key. Each key
segment is percent-quoted, so a `/` in an SME name, session ID or subpath can never move a
key out of its place.

Manifests: an uploaded segment is invisible until it is committed. Each transcript has one
manifest item in the DynamoDB locks table, in the org's partition `pk = queue#<org_id>`, at
`sk = session#<sme>/<session_id>/main/` or `.../sub/<quoted subpath>/`. It lists the nonces
of the transcript's committed segments in order and carries a `version` that every commit
bumps. Readers follow only the segments a manifest lists. A writer uploads its segment,
then commits it with a `PutItem` conditioned on the version it read, so two hosts racing
for the same `<seq>` get exactly one winner. The loser deletes its upload, reads the
segments it missed, drops entries whose `uuid` they already hold, and retries at the next
`<seq>`. No append is ever lost or applied twice.

Fencing: an SME's fence is one item in the same partition, `sk = session#<sme>/!fence`,
holding the largest lease token raised for the SME. `!` is always percent-quoted in a key
part, so the fence can never be mistaken for a session. A fenced commit is one
`TransactWriteItems` that puts the fence item on the condition `fence <= token` and the
manifest on the condition that its version is unchanged. Both hold or neither write lands,
so a writer whose lease a successor reclaimed can never make a segment visible, however
late its upload finishes. The transaction uses only `PutItem`, so it needs no permission
beyond what the turn task already holds on the table.

Deletes write the manifest back empty, as a tombstone that the table's TTL removes after
`IDLE_RETENTION`, and then delete the segments the manifest listed.

Manifest items carry no `expires_at` while they list segments, so the TTL never drops a
live transcript. A manifest lists every segment of its transcript in one item, so a
transcript holds at most about twenty thousand appends before DynamoDB's item size limit.

Sealing: each segment's bytes pass through a `SegmentCodec` before upload and after
download. The default is the identity, and the org's envelope encryption plugs in there
without changing the layout.
"""

from __future__ import annotations

import asyncio
import json
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final, Protocol, Unpack, cast, runtime_checkable
from urllib.parse import quote, unquote

from claude_agent_sdk import SessionStore

from omnissiah.cloud.lock_queue import IDLE_RETENTION, QUEUE_PREFIX, LockTableClient
from omnissiah.core import LeaseLostError

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from claude_agent_sdk import (
        SessionKey,
        SessionListSubkeysKey,
        SessionStoreEntry,
        SessionStoreListEntry,
    )
    from types_boto3_dynamodb.type_defs import (
        AttributeValueTypeDef,
        PutTypeDef,
        QueryInputTypeDef,
        TransactWriteItemsInputTypeDef,
        TransactWriteItemsOutputTypeDef,
        TransactWriteItemTypeDef,
    )

ORGS_PREFIX: Final = "orgs"
SESSIONS_DIR: Final = "sessions"
MAIN_DIR: Final = "main"
SUBKEYS_DIR: Final = "sub"
FENCE_DIR: Final = "!fence"
MANIFEST_PREFIX: Final = "session#"
SEGMENT_SUFFIX: Final = ".jsonl"
SEQ_WIDTH: Final = 20
NONCE_BYTES: Final = 8
DEFAULT_MAX_ATTEMPTS: Final = 8
DEFAULT_READ_CONCURRENCY: Final = 16
DELETE_BATCH: Final = 1000
TRANSACTION_LIMIT: Final = 100
CONFLICT_CODES: Final = frozenset({"PreconditionFailed", "ConditionalRequestConflict"})
TRANSACTION_CANCELED: Final = "TransactionCanceledException"
CONDITION_FAILED: Final = "ConditionalCheckFailedException"
TRANSACTION_CONFLICT: Final = "TransactionConflictException"
RETRYABLE_REASONS: Final = frozenset({"ConditionalCheckFailed", "TransactionConflict"})
SEGMENT_CONTENT_TYPE: Final = "application/octet-stream"
NEWLINE: Final = b"\n"
_NEW_ITEM: Final = "attribute_not_exists(pk)"
_SAME_VERSION: Final = "#version = :version"
_FENCE_HOLDS: Final = "attribute_not_exists(pk) OR #fence <= :token"


class InvalidSessionKeyError(ValueError):
    """An org ID or session key part is empty, so it cannot name an S3 key segment."""


class CorruptTranscriptError(Exception):
    """A stored segment or manifest cannot be read back."""


class SessionWriteConflictError(Exception):
    """A write lost the race for its manifest on every attempt."""


@dataclass(frozen=True, slots=True)
class SealContext:
    """What a segment is bound to when it is sealed or opened.

    Attributes:
        org_id: The org that owns the segment.
        object_key: The segment's full S3 key, so a sealed segment cannot be replayed at
            another key.
    """

    org_id: str
    object_key: str


class SegmentCodec(Protocol):
    """Turns a segment's plaintext into the bytes stored in S3, and back."""

    async def seal(self, plaintext: bytes, context: SealContext) -> bytes:
        """Seal a segment before upload.

        Args:
            plaintext: The segment's JSONL bytes.
            context: The org and key the segment is written to.

        Returns:
            The bytes to store.
        """
        ...

    async def open(self, sealed: bytes, context: SealContext) -> bytes:
        """Open a segment after download.

        Args:
            sealed: The stored bytes.
            context: The org and key the segment was read from.

        Returns:
            The segment's JSONL bytes.
        """
        ...


class IdentityCodec:
    """Stores segments as plaintext, relying on the bucket's server-side encryption."""

    async def seal(self, plaintext: bytes, context: SealContext) -> bytes:  # noqa: ARG002
        """Return the plaintext unchanged.

        Args:
            plaintext: The segment's JSONL bytes.
            context: Ignored.

        Returns:
            The plaintext.
        """
        return plaintext

    async def open(self, sealed: bytes, context: SealContext) -> bytes:  # noqa: ARG002
        """Return the stored bytes unchanged.

        Args:
            sealed: The stored bytes.
            context: Ignored.

        Returns:
            The stored bytes.
        """
        return sealed


class S3Client(Protocol):
    """The slice of a boto3 S3 client the session store uses."""

    def put_object(
        self,
        *,
        Bucket: str,  # noqa: N803
        Key: str,  # noqa: N803
        Body: bytes,  # noqa: N803
        IfNoneMatch: str,  # noqa: N803
        ContentType: str,  # noqa: N803
    ) -> Mapping[str, object]:
        """Create an object, failing if the condition does not hold.

        Args:
            Bucket: The bucket.
            Key: The object key.
            Body: The object's bytes.
            IfNoneMatch: `*`, so the write fails if the key already exists.
            ContentType: The object's media type.

        Returns:
            The response.
        """
        ...

    def get_object(self, *, Bucket: str, Key: str) -> Mapping[str, object]:  # noqa: N803
        """Read an object.

        Args:
            Bucket: The bucket.
            Key: The object key.

        Returns:
            The response, holding a readable stream under `Body`.
        """
        ...

    def delete_objects(
        self,
        *,
        Bucket: str,  # noqa: N803
        Delete: Mapping[str, object],  # noqa: N803
    ) -> Mapping[str, object]:
        """Delete up to 1000 keys.

        Args:
            Bucket: The bucket.
            Delete: `Objects`, a list of `{"Key": ...}`, and `Quiet`.

        Returns:
            The response, listing any keys it could not delete under `Errors`.
        """
        ...


class SessionTableClient(LockTableClient, Protocol):
    """The slice of a boto3 DynamoDB client the leases and the session manifests use.

    The signatures are the boto3 stubs' own, so `boto3.client("dynamodb")` fits as is.
    """

    def transact_write_items(
        self, **kwargs: Unpack[TransactWriteItemsInputTypeDef]
    ) -> TransactWriteItemsOutputTypeDef:
        """Write several items atomically, if every condition holds.

        Args:
            **kwargs: The `TransactWriteItems` request.

        Returns:
            The response.
        """
        ...


@runtime_checkable
class _Readable(Protocol):
    """A response body stream."""

    def read(self) -> bytes:
        """Read the whole stream.

        Returns:
            The bytes.
        """
        ...


@dataclass(frozen=True, slots=True)
class _Manifest:
    """A transcript's manifest as read.

    Attributes:
        version: The item's version, 0 if it does not exist.
        nonces: The committed segments' nonces, in sequence order.
        mtime: When it was last committed, in Unix epoch milliseconds.
    """

    version: int = 0
    nonces: tuple[str, ...] = ()
    mtime: int = 0


@dataclass(slots=True)
class _Tail:
    """What a store knows about the end of a transcript it has read or written.

    Attributes:
        version: The manifest version the tail was read or written at.
        nonces: The committed segments' nonces, in sequence order.
        uuids: Every `uuid` in those segments.
    """

    version: int = 0
    nonces: list[str] = field(default_factory=list[str])
    uuids: set[str] = field(default_factory=set[str])


def _system_clock() -> datetime:
    """Read the current time.

    Returns:
        The current UTC time.
    """
    return datetime.now(UTC)


def _quote(part: str, value: str) -> str:
    """Percent-quote one key part into a single S3 key segment.

    Args:
        part: Which field the value came from, for the error message.
        value: The value.

    Returns:
        The value with every reserved character, `/` included, percent-quoted.

    Raises:
        InvalidSessionKeyError: If the value is empty.
    """
    if not value:
        msg = f"{part} must not be empty"
        raise InvalidSessionKeyError(msg)
    return quote(value, safe="")


def _segment_name(seq: int, nonce: str) -> str:
    """Name a segment by its sequence number and nonce.

    Args:
        seq: The sequence number.
        nonce: The segment's random nonce.

    Returns:
        The name, which sorts in sequence order.
    """
    return f"{seq:0{SEQ_WIDTH}d}-{nonce}{SEGMENT_SUFFIX}"


def _encode(entries: Sequence[SessionStoreEntry]) -> bytes:
    """Serialize entries as JSONL.

    Args:
        entries: The entries.

    Returns:
        One compact, ASCII-only JSON object per line, each ending in a newline.
    """
    return b"".join(
        json.dumps(entry, separators=(",", ":"), allow_nan=False).encode("ascii") + NEWLINE
        for entry in entries
    )


def _decode(data: bytes, key: str) -> list[SessionStoreEntry]:
    """Parse a segment's JSONL.

    Args:
        data: The opened segment bytes.
        key: The segment's key, for the error message.

    Returns:
        The entries, in order.

    Raises:
        CorruptTranscriptError: If a line is not a JSON object.
    """
    decoded: list[SessionStoreEntry] = []
    for line in data.split(NEWLINE):
        if not line.strip():
            continue
        try:
            value: object = json.loads(line)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            msg = f"{key}: unparsable transcript line: {error}"
            raise CorruptTranscriptError(msg) from None
        if not isinstance(value, dict):
            msg = f"{key}: transcript line is not a JSON object"
            raise CorruptTranscriptError(msg)
        decoded.append(cast("SessionStoreEntry", value))
    return decoded


def _error_code(error: Exception) -> str | None:
    """Read the AWS error code from a boto3 client error without importing botocore.

    Args:
        error: The raised error.

    Returns:
        The code, such as `PreconditionFailed`, or None if the error carries none.
    """
    response: object = getattr(error, "response", None)
    if not isinstance(response, dict):
        return None
    details = cast("dict[str, object]", response).get("Error")
    if not isinstance(details, dict):
        return None
    code = cast("dict[str, object]", details).get("Code")
    return code if isinstance(code, str) else None


def _cancellation_reasons(error: Exception) -> list[str]:
    """Read why DynamoDB cancelled a transaction, one code per item in request order.

    Args:
        error: The raised `TransactionCanceledException`.

    Returns:
        Each item's code, such as `ConditionalCheckFailed` or `None`.
    """
    response: object = getattr(error, "response", None)
    if not isinstance(response, dict):
        return []
    reasons = cast("dict[str, object]", response).get("CancellationReasons")
    if not isinstance(reasons, list):
        return []
    codes: list[str] = []
    for raw in cast("list[object]", reasons):
        code = cast("dict[str, object]", raw).get("Code") if isinstance(raw, dict) else None
        codes.append(code if isinstance(code, str) else "")
    return codes


def _number(item: Mapping[str, AttributeValueTypeDef], name: str) -> int:
    """Read a whole-number attribute from a manifest item.

    Args:
        item: The item.
        name: The attribute.

    Returns:
        The number, or 0 if the attribute is missing.

    Raises:
        CorruptTranscriptError: If the attribute is present but not a whole number.
    """
    attribute = item.get(name)
    if attribute is None:
        return 0
    number = attribute.get("N")
    if number is None or not number.isdecimal():
        msg = f"manifest attribute {name} is not a whole number"
        raise CorruptTranscriptError(msg)
    return int(number)


def _read_manifest(item: Mapping[str, AttributeValueTypeDef]) -> _Manifest:
    """Decode a manifest item.

    Args:
        item: The item.

    Returns:
        The manifest.

    Raises:
        CorruptTranscriptError: If an attribute has the wrong type.
    """
    segments = item.get("segments", {"S": ""}).get("S")
    if segments is None:
        msg = "manifest attribute segments is not a string"
        raise CorruptTranscriptError(msg)
    return _Manifest(_number(item, "version"), tuple(segments.split()), _number(item, "mtime"))


class S3SessionStore(SessionStore):
    """Session transcripts for one org as S3 segments committed through DynamoDB manifests.

    Safe across hosts through conditional manifest writes, and within one process writes
    to one transcript are serialized in call order. A fenced write lands only while the
    SME's fence is at most its token, checked in the same transaction that commits it.

    `list_session_summaries` is the protocol's own default, bound unchanged, so the SDK's
    identity check sees it as unimplemented and falls back to `list_sessions` and `load`.
    """

    list_session_summaries = SessionStore.list_session_summaries

    def __init__(  # noqa: PLR0913
        self,
        client: S3Client,
        bucket: str,
        org_id: str,
        *,
        table_client: SessionTableClient,
        table: str,
        codec: SegmentCodec | None = None,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        read_concurrency: int = DEFAULT_READ_CONCURRENCY,
        clock: Callable[[], datetime] = _system_clock,
    ) -> None:
        """Create a store for one org's sessions.

        Args:
            client: An S3 client, such as `boto3.client("s3")`.
            bucket: The sessions bucket.
            org_id: The org whose sessions this store reads and writes.
            table_client: A DynamoDB client, such as `boto3.client("dynamodb")`.
            table: The locks table, which holds the manifests and fences.
            codec: How segments are sealed at rest; the identity when omitted.
            max_attempts: How many times a write races for a manifest before it fails.
            read_concurrency: How many segments a load downloads at once.
            clock: The current time, stamped on each commit.

        Raises:
            InvalidSessionKeyError: If `org_id` is empty.
            ValueError: If `max_attempts` or `read_concurrency` is below 1.
        """
        if max_attempts < 1 or read_concurrency < 1:
            msg = "max_attempts and read_concurrency must be at least 1"
            raise ValueError(msg)
        self.client = client
        self.bucket = bucket
        self.org_id = org_id
        self.table_client = table_client
        self.table = table
        self.codec: SegmentCodec = codec if codec is not None else IdentityCodec()
        self.max_attempts = max_attempts
        self.root = f"{ORGS_PREFIX}/{_quote('org_id', org_id)}/{SESSIONS_DIR}/"
        self.partition = QUEUE_PREFIX + org_id
        self._clock = clock
        self._reads = asyncio.Semaphore(read_concurrency)
        self._tails: dict[str, _Tail] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def _project_prefix(self, project_key: str) -> str:
        """Find the prefix that holds one SME's sessions.

        Args:
            project_key: The SME name.

        Returns:
            The prefix, ending in `/`.
        """
        return f"{self.root}{_quote('project_key', project_key)}/"

    def _session_prefix(self, key: SessionKey | SessionListSubkeysKey) -> str:
        """Find the prefix that holds a session's main and subkey transcripts.

        Args:
            key: The session.

        Returns:
            The prefix, ending in `/`.
        """
        project = self._project_prefix(key["project_key"])
        return f"{project}{_quote('session_id', key['session_id'])}/"

    def prefix_for(self, key: SessionKey) -> str:
        """Find the prefix that holds one transcript's segments.

        Args:
            key: The main transcript or subkey.

        Returns:
            The prefix, ending in `/`.

        Raises:
            InvalidSessionKeyError: If any part of the key is empty.
        """
        session = self._session_prefix(key)
        subpath = key.get("subpath")
        if subpath is None:
            return f"{session}{MAIN_DIR}/"
        return f"{session}{SUBKEYS_DIR}/{_quote('subpath', subpath)}/"

    def manifest_key(self, prefix: str) -> str:
        """Name the manifest item of the transcript or transcripts under an S3 prefix.

        Args:
            prefix: A prefix under this store's root, such as one `prefix_for` returns.

        Returns:
            The manifest's sort key, `session#` and the prefix below the org's root.
        """
        return MANIFEST_PREFIX + prefix.removeprefix(self.root)

    def fence_key(self, project_key: str) -> str:
        """Name the item that holds one SME's fence.

        Args:
            project_key: The SME name.

        Returns:
            The fence's sort key.

        Raises:
            InvalidSessionKeyError: If the name is empty.
        """
        return self.manifest_key(self._project_prefix(project_key)) + FENCE_DIR

    def _key(self, sort_key: str) -> dict[str, AttributeValueTypeDef]:
        """Key an item in the org's partition.

        Args:
            sort_key: The item's sort key.

        Returns:
            The primary key.
        """
        return {"pk": {"S": self.partition}, "sk": {"S": sort_key}}

    def _lock(self, prefix: str) -> asyncio.Lock:
        """Get the lock that orders this store's writes to one transcript.

        Args:
            prefix: The transcript prefix.

        Returns:
            The lock, which wakes waiters first-in first-out.
        """
        return self._locks.setdefault(prefix, asyncio.Lock())

    def _segment_keys(self, prefix: str, nonces: Sequence[str], start: int = 0) -> list[str]:
        """Name the segments a manifest lists.

        Args:
            prefix: The transcript prefix.
            nonces: The nonces, in sequence order.
            start: The sequence number of the first nonce.

        Returns:
            The segment keys, in sequence order.
        """
        return [prefix + _segment_name(seq, nonce) for seq, nonce in enumerate(nonces, start)]

    async def _manifest(self, prefix: str) -> _Manifest:
        """Read a transcript's manifest.

        Args:
            prefix: The transcript prefix.

        Returns:
            The manifest; an empty one at version 0 if it does not exist.
        """
        response = await asyncio.to_thread(
            self.table_client.get_item,
            TableName=self.table,
            Key=self._key(self.manifest_key(prefix)),
            ConsistentRead=True,
        )
        item = response.get("Item")
        return _Manifest() if item is None else _read_manifest(item)

    async def _manifests(self, prefix: str) -> list[tuple[str, _Manifest]]:
        """Read every manifest item whose sort key starts with a prefix's.

        Args:
            prefix: A prefix under this store's root.

        Returns:
            Each item's sort key below the prefix's, and its manifest, in key order.
        """
        start = self.manifest_key(prefix)
        request: QueryInputTypeDef = {
            "TableName": self.table,
            "KeyConditionExpression": "pk = :pk AND begins_with(sk, :prefix)",
            "ExpressionAttributeValues": {":pk": {"S": self.partition}, ":prefix": {"S": start}},
            "ConsistentRead": True,
        }
        found: list[tuple[str, _Manifest]] = []
        while True:
            page = await asyncio.to_thread(self.table_client.query, **request)
            for item in page.get("Items", []):
                sort_key = item.get("sk", {}).get("S", "")
                if not sort_key.endswith(FENCE_DIR):
                    found.append((sort_key.removeprefix(start), _read_manifest(item)))
            last = page.get("LastEvaluatedKey")
            if not last:
                return found
            request["ExclusiveStartKey"] = last

    def _manifest_put(
        self, prefix: str, version: int, nonces: Sequence[str]
    ) -> TransactWriteItemTypeDef:
        """Build the conditional put that moves a manifest on from the version read.

        An empty manifest is a tombstone, which the table's TTL removes after
        `IDLE_RETENTION`.

        Args:
            prefix: The transcript prefix.
            version: The version read, 0 if the manifest did not exist.
            nonces: Every committed segment's nonce after the write.

        Returns:
            The transaction item.
        """
        now = self._clock()
        item: dict[str, AttributeValueTypeDef] = {
            **self._key(self.manifest_key(prefix)),
            "version": {"N": str(version + 1)},
            "segments": {"S": " ".join(nonces)},
            "mtime": {"N": str(int(now.timestamp() * 1000))},
        }
        if not nonces:
            item["expires_at"] = {"N": str(int((now + IDLE_RETENTION).timestamp()))}
        if version == 0:
            return {
                "Put": {"TableName": self.table, "Item": item, "ConditionExpression": _NEW_ITEM}
            }
        return {
            "Put": {
                "TableName": self.table,
                "Item": item,
                "ConditionExpression": _SAME_VERSION,
                "ExpressionAttributeNames": {"#version": "version"},
                "ExpressionAttributeValues": {":version": {"N": str(version)}},
            }
        }

    def _fence_item(self, project_key: str, token: int) -> PutTypeDef:
        """Build the put that raises an SME's fence to a token, unless it is already larger.

        Args:
            project_key: The SME name.
            token: The writer's fencing token.

        Returns:
            The put.
        """
        return {
            "TableName": self.table,
            "Item": {**self._key(self.fence_key(project_key)), "fence": {"N": str(token)}},
            "ConditionExpression": _FENCE_HOLDS,
            "ExpressionAttributeNames": {"#fence": "fence"},
            "ExpressionAttributeValues": {":token": {"N": str(token)}},
        }

    async def _commit(
        self, project_key: str, token: int | None, puts: Sequence[TransactWriteItemTypeDef]
    ) -> bool:
        """Write manifest puts atomically, behind the SME's fence when a token is given.

        Args:
            project_key: The SME the manifests belong to.
            token: The writer's fencing token, or None for an unfenced write.
            puts: The manifest puts.

        Returns:
            True if every put landed, False if another writer changed a manifest first.

        Raises:
            LeaseLostError: If the SME's fence is larger than the token. Nothing landed.
            Exception: Any other client error, unchanged.
        """
        fence: list[TransactWriteItemTypeDef] = (
            [] if token is None else [{"Put": self._fence_item(project_key, token)}]
        )
        try:
            await asyncio.to_thread(
                self.table_client.transact_write_items, TransactItems=[*fence, *puts]
            )
        except Exception as error:
            if _error_code(error) != TRANSACTION_CANCELED:
                raise
            reasons = _cancellation_reasons(error)
            if token is not None and reasons[:1] == ["ConditionalCheckFailed"]:
                msg = f"{project_key}: fencing token {token} is superseded"
                raise LeaseLostError(msg) from None
            if RETRYABLE_REASONS.intersection(reasons):
                return False
            raise
        return True

    async def _read_segment(self, key: str) -> list[SessionStoreEntry]:
        """Download, open and parse one segment.

        Args:
            key: The segment key.

        Returns:
            Its entries, in order.

        Raises:
            CorruptTranscriptError: If the response has no body or the body is not JSONL.
        """
        async with self._reads:
            response = await asyncio.to_thread(self.client.get_object, Bucket=self.bucket, Key=key)
            body = response.get("Body")
            if not isinstance(body, _Readable):
                msg = f"{key}: get_object answered without a body"
                raise CorruptTranscriptError(msg)
            sealed = await asyncio.to_thread(body.read)
        plaintext = await self.codec.open(sealed, SealContext(self.org_id, key))
        return _decode(plaintext, key)

    async def _read_segments(self, keys: Sequence[str]) -> list[SessionStoreEntry]:
        """Read several segments concurrently and join them in the given order.

        Args:
            keys: The segment keys, in sequence order.

        Returns:
            Every entry, in order.
        """
        batches = await asyncio.gather(*(self._read_segment(key) for key in keys))
        return [entry for batch in batches for entry in batch]

    async def _catch_up(self, prefix: str, tail: _Tail) -> None:
        """Read the segments committed after the cached tail and fold them into it.

        A manifest that no longer extends the tail, because the transcript was deleted
        and rewritten, replaces the tail whole.

        Args:
            prefix: The transcript prefix.
            tail: The cached tail, updated in place.
        """
        manifest = await self._manifest(prefix)
        known = len(tail.nonces)
        if list(manifest.nonces[:known]) != tail.nonces:
            known = 0
            tail.uuids.clear()
        missed = manifest.nonces[known:]
        for entry in await self._read_segments(self._segment_keys(prefix, missed, known)):
            uuid = entry.get("uuid")
            if isinstance(uuid, str):
                tail.uuids.add(uuid)
        tail.version = manifest.version
        tail.nonces = list(manifest.nonces)

    async def _discard(self, keys: Sequence[str]) -> bool:
        """Delete segment objects.

        Args:
            keys: The keys.

        Returns:
            Whether S3 deleted every key.
        """
        deleted = True
        for start in range(0, len(keys), DELETE_BATCH):
            batch = keys[start : start + DELETE_BATCH]
            response = await asyncio.to_thread(
                self.client.delete_objects,
                Bucket=self.bucket,
                Delete={"Objects": [{"Key": item} for item in batch], "Quiet": True},
            )
            deleted = deleted and not response.get("Errors")
        return deleted

    async def append(self, key: SessionKey, entries: list[SessionStoreEntry]) -> None:
        """Append a batch as one new segment, skipping entries whose `uuid` is stored.

        Args:
            key: The transcript to append to.
            entries: The entries, in order. Entries without a `uuid` are always appended.

        Raises:
            InvalidSessionKeyError: If any part of the key is empty.
            CorruptTranscriptError: If an existing segment cannot be read back.
            SessionWriteConflictError: If every attempt lost its manifest to another writer.
        """
        await self._append(key, entries, None)

    async def append_fenced(
        self, key: SessionKey, entries: list[SessionStoreEntry], token: int
    ) -> None:
        """Append like `append`, committed only while the SME's fence is at most the token.

        Args:
            key: The transcript to append to.
            entries: The entries, in order.
            token: The writer's fencing token.

        Raises:
            InvalidSessionKeyError: If any part of the key is empty.
            CorruptTranscriptError: If an existing segment cannot be read back.
            SessionWriteConflictError: If every attempt lost its manifest to another writer.
            LeaseLostError: If the SME's fence is larger than the token. Nothing became
                visible.
        """
        await self._append(key, entries, token)

    async def _append(
        self, key: SessionKey, entries: list[SessionStoreEntry], token: int | None
    ) -> None:
        """Upload a batch as one segment and commit it to the transcript's manifest.

        Args:
            key: The transcript to append to.
            entries: The entries, in order.
            token: The writer's fencing token, or None for an unfenced append.

        Raises:
            SessionWriteConflictError: If every attempt lost its manifest to another writer.
            LeaseLostError: If the SME's fence is larger than the token.
        """
        prefix = self.prefix_for(key)
        if not entries:
            return
        project_key = key["project_key"]
        async with self._lock(prefix):
            tail = self._tails.get(prefix)
            current = tail is None
            if tail is None:
                tail = _Tail()
                await self._catch_up(prefix, tail)
                self._tails[prefix] = tail
            for _ in range(self.max_attempts):
                fresh = self._fresh(tail, entries)
                if not fresh and not current:
                    await self._catch_up(prefix, tail)
                    current = True
                    fresh = self._fresh(tail, entries)
                if not fresh:
                    if token is not None:
                        await self.fence(project_key, token)
                    return
                if await self._commit_segment(prefix, project_key, token, tail, fresh):
                    return
                await self._catch_up(prefix, tail)
                current = True
            msg = f"{prefix}: append lost the manifest race {self.max_attempts} times"
            raise SessionWriteConflictError(msg)

    async def _commit_segment(
        self,
        prefix: str,
        project_key: str,
        token: int | None,
        tail: _Tail,
        entries: Sequence[SessionStoreEntry],
    ) -> bool:
        """Upload one segment and commit it, deleting the upload if the commit fails.

        Args:
            prefix: The transcript prefix.
            project_key: The SME the transcript belongs to.
            token: The writer's fencing token, or None for an unfenced append.
            tail: The cached tail the segment extends, updated in place on success.
            entries: The entries the segment holds.

        Returns:
            True if the segment was committed, False if another writer got there first.

        Raises:
            LeaseLostError: If the SME's fence is larger than the token.
        """
        nonce = secrets.token_hex(NONCE_BYTES)
        segment = prefix + _segment_name(len(tail.nonces), nonce)
        if not await self._put_segment(segment, entries):
            return False
        nonces = [*tail.nonces, nonce]
        try:
            committed = await self._commit(
                project_key, token, [self._manifest_put(prefix, tail.version, nonces)]
            )
        except LeaseLostError:
            await self._discard([segment])
            raise
        if not committed:
            await self._discard([segment])
            return False
        tail.version += 1
        tail.nonces = nonces
        tail.uuids.update(uuid for entry in entries if isinstance(uuid := entry.get("uuid"), str))
        return True

    @staticmethod
    def _fresh(tail: _Tail, entries: Sequence[SessionStoreEntry]) -> list[SessionStoreEntry]:
        """Drop entries whose `uuid` is already stored or repeated earlier in the batch.

        Args:
            tail: The transcript's cached tail.
            entries: The batch.

        Returns:
            The entries to write, in order.
        """
        batch: set[str] = set()
        fresh: list[SessionStoreEntry] = []
        for entry in entries:
            uuid = entry.get("uuid")
            if isinstance(uuid, str):
                if uuid in tail.uuids or uuid in batch:
                    continue
                batch.add(uuid)
            fresh.append(entry)
        return fresh

    async def _put_segment(self, key: str, entries: Sequence[SessionStoreEntry]) -> bool:
        """Upload one segment, unless an object already holds its key.

        Args:
            key: The segment key.
            entries: The entries it holds.

        Returns:
            True if the segment was created, False if the key already existed.

        Raises:
            Exception: Any client error other than a failed write condition, unchanged.
        """
        body = await self.codec.seal(_encode(entries), SealContext(self.org_id, key))
        try:
            await asyncio.to_thread(
                self.client.put_object,
                Bucket=self.bucket,
                Key=key,
                Body=body,
                IfNoneMatch="*",
                ContentType=SEGMENT_CONTENT_TYPE,
            )
        except Exception as error:
            if _error_code(error) in CONFLICT_CODES:
                return False
            raise
        return True

    async def fence(self, project_key: str, token: int) -> None:
        """Raise an SME's fence to a lease token.

        Args:
            project_key: The SME name.
            token: The writer's fencing token.

        Raises:
            InvalidSessionKeyError: If the name is empty.
            LeaseLostError: If the fence is already larger than the token.
            SessionWriteConflictError: If every attempt collided with a transaction.
        """
        put = self._fence_item(project_key, token)
        for _ in range(self.max_attempts):
            try:
                await asyncio.to_thread(self.table_client.put_item, **put)
            except Exception as error:
                code = _error_code(error)
                if code == CONDITION_FAILED:
                    msg = f"{project_key}: fencing token {token} is superseded"
                    raise LeaseLostError(msg) from None
                if code != TRANSACTION_CONFLICT:
                    raise
                continue
            return
        msg = f"{project_key}: raising the fence collided {self.max_attempts} times"
        raise SessionWriteConflictError(msg)

    async def delete_fenced(self, key: SessionKey, token: int) -> None:
        """Delete like `delete`, only while the SME's fence is at most the token.

        Args:
            key: The transcript to delete.
            token: The writer's fencing token.

        Raises:
            InvalidSessionKeyError: If any part of the key is empty.
            RuntimeError: If S3 reports a key it could not delete.
            SessionWriteConflictError: If every attempt lost a manifest to another writer.
            LeaseLostError: If the SME's fence is larger than the token. Nothing was
                deleted.
        """
        await self._delete(key, token)

    async def load(self, key: SessionKey) -> list[SessionStoreEntry] | None:
        """Load every committed entry of a transcript, in append order.

        Args:
            key: The transcript to load.

        Returns:
            The entries, or None if the manifest lists no segments.

        Raises:
            InvalidSessionKeyError: If any part of the key is empty.
            CorruptTranscriptError: If a segment or the manifest cannot be read back.
        """
        prefix = self.prefix_for(key)
        manifest = await self._manifest(prefix)
        if not manifest.nonces:
            return None
        return await self._read_segments(self._segment_keys(prefix, manifest.nonces))

    async def list_sessions(self, project_key: str) -> list[SessionStoreListEntry]:
        """List an SME's main transcripts.

        Args:
            project_key: The SME name.

        Returns:
            Each session's ID and its last commit time in Unix epoch milliseconds, in key
            order. Subkeys and deleted sessions are not listed.

        Raises:
            InvalidSessionKeyError: If the name is empty.
        """
        listed: list[SessionStoreListEntry] = []
        for below, manifest in await self._manifests(self._project_prefix(project_key)):
            session, _, rest = below.partition("/")
            if rest == f"{MAIN_DIR}/" and manifest.nonces:
                listed.append({"session_id": unquote(session), "mtime": manifest.mtime})
        return listed

    async def delete(self, key: SessionKey) -> None:
        """Delete a transcript. Deleting a main transcript also deletes all its subkeys.

        Deleting a key that was never written does nothing.

        Args:
            key: The transcript to delete.

        Raises:
            InvalidSessionKeyError: If any part of the key is empty.
            RuntimeError: If S3 reports a key it could not delete.
            SessionWriteConflictError: If every attempt lost a manifest to another writer.
        """
        await self._delete(key, None)

    async def _delete(self, key: SessionKey, token: int | None) -> None:
        """Tombstone a transcript's manifests, then delete the segments they listed.

        Args:
            key: The transcript to delete; a main transcript takes its subkeys with it.
            token: The writer's fencing token, or None for an unfenced delete.

        Raises:
            RuntimeError: If S3 reports a key it could not delete.
            SessionWriteConflictError: If every attempt lost a manifest to another writer.
            LeaseLostError: If the SME's fence is larger than the token.
        """
        prefix = self.prefix_for(key)
        scope = prefix if "subpath" in key else self._session_prefix(key)
        project_key = key["project_key"]
        room = TRANSACTION_LIMIT - (token is not None)
        async with self._lock(prefix):
            for stale in [cached for cached in self._tails if cached.startswith(scope)]:
                del self._tails[stale]
            conflicts = 0
            deleted_any = False
            while True:
                live = [
                    (scope + below, manifest)
                    for below, manifest in await self._manifests(scope)
                    if manifest.nonces
                ][:room]
                if not live:
                    if token is not None and not deleted_any:
                        await self.fence(project_key, token)
                    return
                puts = [self._manifest_put(path, found.version, ()) for path, found in live]
                if not await self._commit(project_key, token, puts):
                    conflicts += 1
                    if conflicts >= self.max_attempts:
                        msg = f"{scope}: delete lost the manifest race {conflicts} times"
                        raise SessionWriteConflictError(msg)
                    continue
                deleted_any = True
                segments = [
                    segment
                    for path, found in live
                    for segment in self._segment_keys(path, found.nonces)
                ]
                if not await self._discard(segments):
                    msg = f"{scope}: S3 could not delete every segment"
                    raise RuntimeError(msg)

    async def list_subkeys(self, key: SessionListSubkeysKey) -> list[str]:
        """List the subpaths stored under a session, such as subagent transcripts.

        Args:
            key: The session.

        Returns:
            The subpaths, in key order. The main transcript and deleted subkeys are not
            included.

        Raises:
            InvalidSessionKeyError: If any part of the key is empty.
        """
        subkeys = f"{self._session_prefix(key)}{SUBKEYS_DIR}/"
        return [
            unquote(below.removesuffix("/"))
            for below, manifest in await self._manifests(subkeys)
            if manifest.nonces and below.count("/") == 1 and below.endswith("/")
        ]

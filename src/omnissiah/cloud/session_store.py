"""A Claude Agent SDK `SessionStore` that keeps transcripts in S3, for resume on any host.

A hosted SME turn runs in a fresh task on whichever host the router picks, so its session
must live off the host. `S3SessionStore` keeps every transcript as a run of write-once
segment objects, one per append, under the org's prefix:

```
orgs/<org_id>/sessions/<sme>/<session_id>/main/<seq>.jsonl
orgs/<org_id>/sessions/<sme>/<session_id>/sub/<quoted subpath>/<seq>.jsonl
```

`<seq>` is a zero-padded 20-digit counter, so key order is append order. Each key segment
is percent-quoted, so a `/` in an SME name, session ID or subpath can never move a key out
of its place.

Concurrency: a segment is created with `If-None-Match: *`, so S3 refuses to overwrite one
that already exists. Two hosts racing for the same `<seq>` get exactly one winner; the
loser reads the segments it missed, drops entries whose `uuid` they already hold, and
retries at the next `<seq>`. No append is ever lost or applied twice, and nothing needs a
lock outside S3. Write-once segments also keep a versioned bucket free of a full copy of
the transcript per append.

Fencing: an SME's fence is the largest lease token among its empty, write-once fence
objects, `orgs/<org_id>/sessions/<sme>/!fence/<token>`, with the token zero-padded like
`<seq>` so key order is token order. `!` is always percent-quoted in a key segment, so the
fence directory can never be mistaken for a session. A fenced write first lists the fence
objects after its own token, refuses with `LeaseLostError` if there is one, and writes its
own token's object when it is new to this store. S3 has no condition that spans two keys,
so a write whose check passed just before a successor raised the fence can still land; the
window is one listing round trip, and the successor raises the fence before its turn reads
or writes anything.

Sealing: each segment's bytes pass through a `SegmentCodec` before upload and after
download. The default is the identity, and the org's envelope encryption plugs in there
without changing the layout.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Final, Protocol, cast, runtime_checkable
from urllib.parse import quote, unquote

from claude_agent_sdk import SessionStore

from omnissiah.core import LeaseLostError

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from claude_agent_sdk import (
        SessionKey,
        SessionListSubkeysKey,
        SessionStoreEntry,
        SessionStoreListEntry,
    )

ORGS_PREFIX: Final = "orgs"
SESSIONS_DIR: Final = "sessions"
MAIN_DIR: Final = "main"
SUBKEYS_DIR: Final = "sub"
FENCE_DIR: Final = "!fence"
SEGMENT_SUFFIX: Final = ".jsonl"
SEQ_WIDTH: Final = 20
DEFAULT_MAX_ATTEMPTS: Final = 8
DEFAULT_READ_CONCURRENCY: Final = 16
DELETE_BATCH: Final = 1000
CONFLICT_CODES: Final = frozenset({"PreconditionFailed", "ConditionalRequestConflict"})
SEGMENT_CONTENT_TYPE: Final = "application/octet-stream"
NEWLINE: Final = b"\n"


class InvalidSessionKeyError(ValueError):
    """An org ID or session key part is empty, so it cannot name an S3 key segment."""


class CorruptTranscriptError(Exception):
    """A stored segment does not decode to JSON object lines."""


class SessionWriteConflictError(Exception):
    """An append lost the race for its segment on every attempt."""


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

    def list_objects_v2(self, **kwargs: str) -> Mapping[str, object]:
        """List one page of keys.

        Args:
            **kwargs: `Bucket`, `Prefix`, and optionally `Delimiter`, `StartAfter` and
                `ContinuationToken`.

        Returns:
            The page, with `Contents`, `CommonPrefixes`, `IsTruncated` and
            `NextContinuationToken` as S3 returns them.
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
class _Listed:
    """One object from a listing.

    Attributes:
        key: The object key.
        last_modified: When it was written, if the listing said.
    """

    key: str
    last_modified: datetime | None


@dataclass(slots=True)
class _Tail:
    """What a store knows about the end of a transcript it has read or written.

    Attributes:
        next_seq: The sequence number the next segment takes.
        uuids: Every `uuid` in the segments before `next_seq`.
    """

    next_seq: int = 0
    uuids: set[str] = field(default_factory=set[str])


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


def _segment_name(seq: int) -> str:
    """Name a segment by its sequence number.

    Args:
        seq: The sequence number.

    Returns:
        The zero-padded name, which sorts in sequence order.
    """
    return f"{seq:0{SEQ_WIDTH}d}{SEGMENT_SUFFIX}"


def _segment_seq(name: str) -> int | None:
    """Read a segment's sequence number from its name.

    Args:
        name: The last part of the object key.

    Returns:
        The sequence number, or None if the name is not a segment name.
    """
    digits = name.removesuffix(SEGMENT_SUFFIX)
    if digits == name or len(digits) != SEQ_WIDTH or not digits.isdigit():
        return None
    return int(digits)


def _fence_name(token: int) -> str:
    """Name a fence object by its token.

    Args:
        token: The fencing token.

    Returns:
        The zero-padded name, which sorts in token order.
    """
    return f"{token:0{SEQ_WIDTH}d}"


def _fence_in(key: str, prefix: str) -> int | None:
    """Read a fence object's token when the key sits directly under the fence prefix.

    Args:
        key: The object key.
        prefix: The SME's fence prefix.

    Returns:
        The token, or None if the key is not a fence object under the prefix.
    """
    name = key.removeprefix(prefix)
    if name == key or len(name) != SEQ_WIDTH or not name.isdigit():
        return None
    return int(name)


def _segment_in(key: str, prefix: str) -> int | None:
    """Read a segment's sequence number when the key sits directly under a prefix.

    Args:
        key: The object key.
        prefix: The transcript prefix.

    Returns:
        The sequence number, or None if the key is not a segment of that transcript.
    """
    if not key.startswith(prefix):
        return None
    return _segment_seq(key.removeprefix(prefix))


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
    """Read the S3 error code from a boto3 client error without importing botocore.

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


def _page_objects(page: Mapping[str, object]) -> list[_Listed]:
    """Read the objects from one listing page.

    Args:
        page: The `ListObjectsV2` response.

    Returns:
        Each listed object's key and last write time.
    """
    contents = page.get("Contents")
    if not isinstance(contents, list):
        return []
    listed: list[_Listed] = []
    for raw in cast("list[object]", contents):
        if not isinstance(raw, dict):
            continue
        item = cast("dict[str, object]", raw)
        key = item.get("Key")
        modified = item.get("LastModified")
        if isinstance(key, str):
            listed.append(_Listed(key, modified if isinstance(modified, datetime) else None))
    return listed


def _page_prefixes(page: Mapping[str, object]) -> list[str]:
    """Read the common prefixes from one delimited listing page.

    Args:
        page: The `ListObjectsV2` response.

    Returns:
        The prefixes.
    """
    prefixes = page.get("CommonPrefixes")
    if not isinstance(prefixes, list):
        return []
    found: list[str] = []
    for raw in cast("list[object]", prefixes):
        if isinstance(raw, dict):
            prefix = cast("dict[str, object]", raw).get("Prefix")
            if isinstance(prefix, str):
                found.append(prefix)
    return found


class S3SessionStore(SessionStore):
    """Session transcripts for one org as write-once segment objects in an S3 bucket.

    Safe across hosts through S3 conditional writes, and within one process appends to one
    transcript are serialized in call order. Only the agent's lease holder writes or
    deletes its sessions; a delete racing another host's append may leave that append's
    segment behind.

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
        codec: SegmentCodec | None = None,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        read_concurrency: int = DEFAULT_READ_CONCURRENCY,
    ) -> None:
        """Create a store for one org's sessions.

        Args:
            client: An S3 client, such as `boto3.client("s3")`.
            bucket: The sessions bucket.
            org_id: The org whose sessions this store reads and writes.
            codec: How segments are sealed at rest; the identity when omitted.
            max_attempts: How many times an append races for a segment before it fails.
            read_concurrency: How many segments a load downloads at once.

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
        self.codec: SegmentCodec = codec if codec is not None else IdentityCodec()
        self.max_attempts = max_attempts
        self.root = f"{ORGS_PREFIX}/{_quote('org_id', org_id)}/{SESSIONS_DIR}/"
        self._reads = asyncio.Semaphore(read_concurrency)
        self._tails: dict[str, _Tail] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._fenced: dict[str, int] = {}

    def _project_prefix(self, project_key: str) -> str:
        """Find the prefix that holds one SME's sessions.

        Args:
            project_key: The SME name.

        Returns:
            The prefix, ending in `/`.
        """
        return f"{self.root}{_quote('project_key', project_key)}/"

    def fence_prefix(self, project_key: str) -> str:
        """Find the prefix that holds one SME's fence objects.

        Args:
            project_key: The SME name.

        Returns:
            The prefix, ending in `/`.

        Raises:
            InvalidSessionKeyError: If the name is empty.
        """
        return f"{self._project_prefix(project_key)}{FENCE_DIR}/"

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

    def _lock(self, prefix: str) -> asyncio.Lock:
        """Get the lock that orders this store's writes to one transcript.

        Args:
            prefix: The transcript prefix.

        Returns:
            The lock, which wakes waiters first-in first-out.
        """
        return self._locks.setdefault(prefix, asyncio.Lock())

    async def _list(self, prefix: str, **extra: str) -> list[Mapping[str, object]]:
        """Read every page of a listing.

        Args:
            prefix: The prefix to list.
            **extra: Further `ListObjectsV2` arguments, such as `Delimiter`.

        Returns:
            The pages, in order.
        """
        pages: list[Mapping[str, object]] = []
        arguments = {"Bucket": self.bucket, "Prefix": prefix, **extra}
        while True:
            page = await asyncio.to_thread(self.client.list_objects_v2, **arguments)
            pages.append(page)
            token = page.get("NextContinuationToken")
            if page.get("IsTruncated") is not True or not isinstance(token, str):
                return pages
            arguments["ContinuationToken"] = token

    async def _segments(self, prefix: str, after: int | None = None) -> list[str]:
        """List a transcript's segment keys in sequence order.

        Args:
            prefix: The transcript prefix.
            after: Only list segments with a higher sequence number than this.

        Returns:
            The segment keys.
        """
        extra = {} if after is None else {"StartAfter": prefix + _segment_name(after)}
        pages = await self._list(prefix, **extra)
        keys = [
            listed.key
            for page in pages
            for listed in _page_objects(page)
            if _segment_in(listed.key, prefix) is not None
        ]
        return sorted(keys)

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
        """Read the segments written after the cached tail and fold them into it.

        Args:
            prefix: The transcript prefix.
            tail: The cached tail, updated in place.
        """
        after = tail.next_seq - 1 if tail.next_seq else None
        keys = await self._segments(prefix, after)
        if not keys:
            return
        for entry in await self._read_segments(keys):
            uuid = entry.get("uuid")
            if isinstance(uuid, str):
                tail.uuids.add(uuid)
        last = _segment_in(keys[-1], prefix)
        if last is not None:
            tail.next_seq = last + 1

    async def append(self, key: SessionKey, entries: list[SessionStoreEntry]) -> None:
        """Append a batch as one new segment, skipping entries whose `uuid` is stored.

        Args:
            key: The transcript to append to.
            entries: The entries, in order. Entries without a `uuid` are always appended.

        Raises:
            InvalidSessionKeyError: If any part of the key is empty.
            CorruptTranscriptError: If an existing segment cannot be read back.
            SessionWriteConflictError: If every attempt lost its segment to another writer.
        """
        prefix = self.prefix_for(key)
        if not entries:
            return
        async with self._lock(prefix):
            tail = self._tails.get(prefix)
            if tail is None:
                tail = _Tail()
                await self._catch_up(prefix, tail)
                self._tails[prefix] = tail
            for _ in range(self.max_attempts):
                fresh = self._fresh(tail, entries)
                if not fresh:
                    return
                if await self._put_segment(prefix, tail.next_seq, fresh):
                    tail.uuids.update(
                        uuid for entry in fresh if isinstance(uuid := entry.get("uuid"), str)
                    )
                    tail.next_seq += 1
                    return
                await self._catch_up(prefix, tail)
            msg = f"{prefix}: append lost the segment race {self.max_attempts} times"
            raise SessionWriteConflictError(msg)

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

    async def _put_segment(
        self, prefix: str, seq: int, entries: Sequence[SessionStoreEntry]
    ) -> bool:
        """Create one segment, unless another writer already holds its sequence number.

        Args:
            prefix: The transcript prefix.
            seq: The segment's sequence number.
            entries: The entries it holds.

        Returns:
            True if the segment was created, False if the key already existed.

        Raises:
            Exception: Any client error other than a failed write condition, unchanged.
        """
        key = prefix + _segment_name(seq)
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

    async def _check_fence(self, project_key: str, token: int) -> None:
        """Refuse a token that a larger fence object already supersedes.

        Args:
            project_key: The SME name.
            token: The writer's fencing token.

        Raises:
            LeaseLostError: If the SME has a fence object with a larger token.
        """
        prefix = self.fence_prefix(project_key)
        pages = await self._list(prefix, StartAfter=prefix + _fence_name(token))
        newer = [
            found
            for page in pages
            for listed in _page_objects(page)
            if (found := _fence_in(listed.key, prefix)) is not None and found > token
        ]
        if newer:
            msg = f"{project_key}: fencing token {token} is superseded by {max(newer)}"
            raise LeaseLostError(msg)

    async def fence(self, project_key: str, token: int) -> None:
        """Raise an SME's fence to a lease token.

        Args:
            project_key: The SME name.
            token: The writer's fencing token.

        Raises:
            InvalidSessionKeyError: If the name is empty.
            LeaseLostError: If the fence is already larger than the token.
        """
        await self._check_fence(project_key, token)
        if self._fenced.get(project_key, -1) >= token:
            return
        key = self.fence_prefix(project_key) + _fence_name(token)
        try:
            await asyncio.to_thread(
                self.client.put_object,
                Bucket=self.bucket,
                Key=key,
                Body=b"",
                IfNoneMatch="*",
                ContentType=SEGMENT_CONTENT_TYPE,
            )
        except Exception as error:
            if _error_code(error) not in CONFLICT_CODES:
                raise
        self._fenced[project_key] = max(self._fenced.get(project_key, -1), token)

    async def append_fenced(
        self, key: SessionKey, entries: list[SessionStoreEntry], token: int
    ) -> None:
        """Append like `append`, unless a larger lease token has been seen for the SME.

        Args:
            key: The transcript to append to.
            entries: The entries, in order.
            token: The writer's fencing token.

        Raises:
            InvalidSessionKeyError: If any part of the key is empty.
            CorruptTranscriptError: If an existing segment cannot be read back.
            SessionWriteConflictError: If every attempt lost its segment to another writer.
            LeaseLostError: If the SME's fence is larger than the token. Nothing was stored.
        """
        if not entries:
            return
        await self.fence(key["project_key"], token)
        await self.append(key, entries)

    async def delete_fenced(self, key: SessionKey, token: int) -> None:
        """Delete like `delete`, unless a larger lease token has been seen for the SME.

        Args:
            key: The transcript to delete.
            token: The writer's fencing token.

        Raises:
            InvalidSessionKeyError: If any part of the key is empty.
            RuntimeError: If S3 reports a key it could not delete.
            LeaseLostError: If the SME's fence is larger than the token. Nothing was
                deleted.
        """
        await self.fence(key["project_key"], token)
        await self.delete(key)

    async def load(self, key: SessionKey) -> list[SessionStoreEntry] | None:
        """Load every entry of a transcript, in append order.

        Args:
            key: The transcript to load.

        Returns:
            The entries, or None if the key holds no segments.

        Raises:
            InvalidSessionKeyError: If any part of the key is empty.
            CorruptTranscriptError: If a segment cannot be read back.
        """
        keys = await self._segments(self.prefix_for(key))
        if not keys:
            return None
        return await self._read_segments(keys)

    async def list_sessions(self, project_key: str) -> list[SessionStoreListEntry]:
        """List an SME's main transcripts.

        Args:
            project_key: The SME name.

        Returns:
            Each session's ID and the write time of its newest main segment in Unix epoch
            milliseconds, in no particular order. Subkeys are not listed.

        Raises:
            InvalidSessionKeyError: If the name is empty.
        """
        project = self._project_prefix(project_key)
        newest: dict[str, int] = {}
        for page in await self._list(project):
            for listed in _page_objects(page):
                parts = listed.key.removeprefix(project).split("/")
                main_segment = len(parts) == 3 and parts[1] == MAIN_DIR  # noqa: PLR2004
                if not main_segment or _segment_seq(parts[2]) is None:
                    continue
                millis = int(listed.last_modified.timestamp() * 1000) if listed.last_modified else 0
                session_id = unquote(parts[0])
                newest[session_id] = max(newest.get(session_id, 0), millis)
        return [{"session_id": session, "mtime": mtime} for session, mtime in newest.items()]

    async def delete(self, key: SessionKey) -> None:
        """Delete a transcript. Deleting a main transcript also deletes all its subkeys.

        Deleting a key that was never written does nothing.

        Args:
            key: The transcript to delete.

        Raises:
            InvalidSessionKeyError: If any part of the key is empty.
            RuntimeError: If S3 reports a key it could not delete.
        """
        prefix = self.prefix_for(key)
        scope = prefix if "subpath" in key else self._session_prefix(key)
        async with self._lock(prefix):
            for stale in [cached for cached in self._tails if cached.startswith(scope)]:
                del self._tails[stale]
            keys = [
                listed.key for page in await self._list(scope) for listed in _page_objects(page)
            ]
            for start in range(0, len(keys), DELETE_BATCH):
                batch = keys[start : start + DELETE_BATCH]
                response = await asyncio.to_thread(
                    self.client.delete_objects,
                    Bucket=self.bucket,
                    Delete={"Objects": [{"Key": item} for item in batch], "Quiet": True},
                )
                if response.get("Errors"):
                    msg = f"{scope}: S3 could not delete every segment"
                    raise RuntimeError(msg)

    async def list_subkeys(self, key: SessionListSubkeysKey) -> list[str]:
        """List the subpaths stored under a session, such as subagent transcripts.

        Args:
            key: The session.

        Returns:
            The subpaths, in no particular order. The main transcript is not included.

        Raises:
            InvalidSessionKeyError: If any part of the key is empty.
        """
        subkeys = f"{self._session_prefix(key)}{SUBKEYS_DIR}/"
        pages = await self._list(subkeys, Delimiter="/")
        return [
            unquote(prefix.removeprefix(subkeys).removesuffix("/"))
            for page in pages
            for prefix in _page_prefixes(page)
        ]

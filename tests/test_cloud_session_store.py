"""Tests for `S3SessionStore`: the shared contract, manifest commits, races, layout and sealing."""

from __future__ import annotations

import asyncio
import re
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest

from omnissiah.cloud.session_store import (
    CorruptTranscriptError,
    InvalidSessionKeyError,
    S3SessionStore,
    SealContext,
    SessionWriteConflictError,
)
from omnissiah.core import LeaseLostError
from tests.dynamodb_fakes import FakeDynamoDB
from tests.fakes import EPOCH, ManualClock
from tests.s3_fakes import FakeClientError, FakeS3
from tests.session_store_contract import (
    KEY,
    FencedSessionStoreContract,
    SessionStoreContract,
    entry,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from claude_agent_sdk import SessionKey, SessionStore, SessionStoreEntry
    from types_boto3_dynamodb.type_defs import AttributeValueTypeDef

    from omnissiah.core import FencedSessionStore

pytestmark = pytest.mark.component

BUCKET = "sessions"
TABLE = "locks"
ORG = "org-1"
PARTITION = "queue#org-1"
MAIN_PREFIX = "orgs/org-1/sessions/sme/session-1/main/"
MAIN_MANIFEST = "session#sme/session-1/main/"
SUBKEY: SessionKey = {**KEY, "subpath": "subagents/agent-1"}
SEGMENT = re.compile(r"(\d{20})-[0-9a-f]{16}\.jsonl")
EPOCH_MILLIS = int(EPOCH.timestamp() * 1000)


def _store(  # noqa: PLR0913
    s3: FakeS3,
    table: FakeDynamoDB,
    org_id: str = ORG,
    *,
    max_attempts: int = 8,
    read_concurrency: int = 16,
    clock: ManualClock | None = None,
) -> S3SessionStore:
    """Make a store over a fake bucket and manifest table.

    Args:
        s3: The fake S3.
        table: The fake DynamoDB.
        org_id: The org.
        max_attempts: How many times a write races for a manifest.
        read_concurrency: How many segments a load reads at once.
        clock: The clock commits are stamped with.

    Returns:
        The store.
    """
    return S3SessionStore(
        s3,
        BUCKET,
        org_id,
        table_client=table,
        table=TABLE,
        max_attempts=max_attempts,
        read_concurrency=read_concurrency,
        clock=clock or ManualClock(),
    )


class TestS3SessionStoreContract(SessionStoreContract):
    """The shared `SessionStore` contract, run against `S3SessionStore`."""

    @pytest.fixture
    def store_factory(self) -> Callable[[], SessionStore]:
        """Make stores, each over its own empty fake bucket and table.

        Returns:
            A callable that makes an empty store on each call.
        """
        return lambda: _store(FakeS3(), FakeDynamoDB())


class TestS3SessionStoreFencing(FencedSessionStoreContract):
    """The shared fencing contract, run against `S3SessionStore`."""

    @pytest.fixture
    def fenced_stores(self) -> Callable[[], FencedSessionStore]:
        """Make stores that share one fake bucket and table, as separate hosts do.

        Returns:
            A callable that makes a new store over the shared bucket on each call.
        """
        s3, table = FakeS3(), FakeDynamoDB()
        return lambda: _store(s3, table)


class ReversingCodec:
    """A codec that reverses bytes and records each context it was given.

    Attributes:
        contexts: Every context passed to `seal` or `open`, in call order.
    """

    def __init__(self) -> None:
        """Start with no recorded contexts."""
        self.contexts: list[SealContext] = []

    async def seal(self, plaintext: bytes, context: SealContext) -> bytes:
        """Reverse the plaintext.

        Args:
            plaintext: The bytes.
            context: Recorded.

        Returns:
            The reversed bytes.
        """
        self.contexts.append(context)
        return plaintext[::-1]

    async def open(self, sealed: bytes, context: SealContext) -> bytes:
        """Reverse the stored bytes back.

        Args:
            sealed: The bytes.
            context: Recorded.

        Returns:
            The original bytes.
        """
        self.contexts.append(context)
        return sealed[::-1]


def _append(store: S3SessionStore, batch: list[SessionStoreEntry], key: SessionKey = KEY) -> None:
    """Append a batch synchronously.

    Args:
        store: The store.
        batch: The entries.
        key: The transcript.
    """
    asyncio.run(store.append(key, batch))


def _load(store: S3SessionStore, key: SessionKey = KEY) -> list[SessionStoreEntry] | None:
    """Load a transcript synchronously.

    Args:
        store: The store.
        key: The transcript.

    Returns:
        The entries, or None.
    """
    return asyncio.run(store.load(key))


def _item(table: FakeDynamoDB, sort_key: str) -> Mapping[str, AttributeValueTypeDef]:
    """Read one stored item of the org's partition.

    Args:
        table: The fake DynamoDB.
        sort_key: The item's sort key.

    Returns:
        The item.
    """
    return table.tables[TABLE][PARTITION, sort_key]


def _segments(s3: FakeS3, prefix: str = MAIN_PREFIX) -> list[str]:
    """List the segment names stored directly under a transcript prefix.

    Args:
        s3: The fake S3.
        prefix: The transcript prefix.

    Returns:
        The names, in key order.
    """
    return sorted(
        key.removeprefix(prefix)
        for key in s3.objects
        if key.startswith(prefix) and "/" not in key.removeprefix(prefix)
    )


def test_layout_is_org_prefixed_segments_listed_by_a_manifest() -> None:
    """Each append is one nonce-named segment, committed to the transcript's manifest."""
    s3, table = FakeS3(), FakeDynamoDB()
    store = _store(s3, table)
    _append(store, [entry(uuid="a")])
    _append(store, [entry(uuid="b")])
    _append(store, [entry(uuid="c")], SUBKEY)
    names = _segments(s3)
    assert [SEGMENT.fullmatch(name) is not None for name in names] == [True, True]
    assert [name[:20] for name in names] == ["0" * 20, "0" * 19 + "1"]
    assert _segments(s3, "orgs/org-1/sessions/sme/session-1/sub/subagents%2Fagent-1/")[0][:20] == (
        "0" * 20
    )
    assert s3.objects[MAIN_PREFIX + names[0]][0] == b'{"type":"x","uuid":"a"}\n'
    manifest = _item(table, MAIN_MANIFEST)
    assert manifest["version"] == {"N": "2"}
    assert manifest["segments"] == {"S": " ".join(name[21:37] for name in names)}
    assert "expires_at" not in manifest
    assert (PARTITION, "session#sme/session-1/sub/subagents%2Fagent-1/") in table.tables[TABLE]


def test_key_parts_are_quoted_into_single_segments() -> None:
    """A `/` in an SME name or session ID cannot move a transcript out of its place."""
    s3, table = FakeS3(), FakeDynamoDB()
    store = _store(s3, table, org_id="org/x")
    key: SessionKey = {"project_key": "a/b", "session_id": "../c"}
    _append(store, [entry(uuid="a")], key)
    [name] = _segments(s3, "orgs/org%2Fx/sessions/a%2Fb/..%2Fc/main/")
    assert SEGMENT.fullmatch(name)
    assert list(table.tables[TABLE]) == [("queue#org/x", "session#a%2Fb/..%2Fc/main/")]
    assert asyncio.run(store.list_sessions("a/b")) == [
        {"session_id": "../c", "mtime": EPOCH_MILLIS}
    ]


@pytest.mark.parametrize(
    "key",
    [
        {"project_key": "", "session_id": "s"},
        {"project_key": "p", "session_id": ""},
        {"project_key": "p", "session_id": "s", "subpath": ""},
    ],
)
def test_empty_key_parts_are_rejected(key: SessionKey) -> None:
    """An empty key part is refused before anything reaches S3 or DynamoDB."""
    s3, table = FakeS3(), FakeDynamoDB()
    with pytest.raises(InvalidSessionKeyError):
        _append(_store(s3, table), [entry()], key)
    assert (s3.puts, table.transactions) == (0, 0)


def test_empty_org_is_rejected() -> None:
    """A store cannot be made without an org."""
    with pytest.raises(InvalidSessionKeyError):
        _store(FakeS3(), FakeDynamoDB(), org_id="")


def test_attempts_must_be_positive() -> None:
    """An attempt limit below one is refused."""
    with pytest.raises(ValueError, match="at least 1"):
        _store(FakeS3(), FakeDynamoDB(), max_attempts=0)


def test_read_concurrency_must_be_positive() -> None:
    """A read concurrency below one is refused."""
    with pytest.raises(ValueError, match="at least 1"):
        _store(FakeS3(), FakeDynamoDB(), read_concurrency=0)


def test_orgs_are_isolated_in_one_bucket_and_table() -> None:
    """Two orgs sharing a bucket and a table never see each other's sessions."""
    s3, table = FakeS3(), FakeDynamoDB()
    first, second = _store(s3, table, "org-1"), _store(s3, table, "org-2")
    _append(first, [entry(uuid="a")])
    assert _load(second) is None
    assert asyncio.run(second.list_sessions("sme")) == []
    _append(second, [entry(uuid="a")])
    assert _load(first) == [entry(uuid="a")]
    assert _load(second) == [entry(uuid="a")]


def test_a_second_host_resumes_the_first_hosts_session() -> None:
    """A store on another host loads and extends a transcript, deduplicating retries."""
    s3, table = FakeS3(), FakeDynamoDB()
    _append(_store(s3, table), [entry(uuid="a"), entry(uuid="b")])
    resumed = _store(s3, table)
    assert _load(resumed) == [entry(uuid="a"), entry(uuid="b")]
    _append(resumed, [entry(uuid="b"), entry(uuid="c")])
    assert _load(_store(s3, table)) == [entry(uuid="a"), entry(uuid="b"), entry(uuid="c")]


def test_a_host_that_loses_the_race_catches_up_and_retries() -> None:
    """A stale writer's commit is refused, so it drops its upload, rereads and appends."""
    s3, table = FakeS3(), FakeDynamoDB()
    stale, other = _store(s3, table), _store(s3, table)
    _append(stale, [entry(uuid="a")])
    _append(other, [entry(uuid="b"), entry(uuid="c")])
    puts_before, commits_before = s3.puts, table.transactions
    _append(stale, [entry(uuid="c"), entry(uuid="d")])
    assert (s3.puts, table.transactions) == (puts_before + 2, commits_before + 2)
    assert _load(_store(s3, table)) == [
        entry(uuid="a"),
        entry(uuid="b"),
        entry(uuid="c"),
        entry(uuid="d"),
    ]
    assert len(_segments(s3)) == 3


def test_a_retry_that_turns_out_fully_stored_writes_nothing() -> None:
    """If the segments a loser missed already hold its whole batch, it stops there."""
    s3, table = FakeS3(), FakeDynamoDB()
    stale, other = _store(s3, table), _store(s3, table)
    _append(stale, [entry(uuid="a")])
    _append(other, [entry(uuid="b")])
    _append(stale, [entry(uuid="b")])
    assert _load(_store(s3, table)) == [entry(uuid="a"), entry(uuid="b")]
    assert len(s3.objects) == 2


def test_a_host_whose_transcript_was_rewritten_starts_its_tail_over() -> None:
    """After another host deletes and rewrites a transcript, earlier uuids are fresh again."""
    s3, table = FakeS3(), FakeDynamoDB()
    stale, other = _store(s3, table), _store(s3, table)
    _append(stale, [entry(uuid="a")])
    asyncio.run(other.delete(KEY))
    _append(other, [entry(uuid="x")])
    _append(stale, [entry(uuid="a")])
    assert _load(other) == [entry(uuid="x"), entry(uuid="a")]


def test_concurrent_hosts_never_lose_an_append() -> None:
    """Many stores appending to one transcript at once each land exactly once."""
    s3, table = FakeS3(), FakeDynamoDB()
    stores = [_store(s3, table, max_attempts=50) for _ in range(8)]

    async def scenario() -> list[SessionStoreEntry] | None:
        """Append from every store concurrently.

        Returns:
            The stored transcript.
        """
        await asyncio.gather(
            *(
                store.append(KEY, [entry(uuid=f"{i}-{j}")])
                for i, store in enumerate(stores)
                for j in range(5)
            )
        )
        return await _store(s3, table).load(KEY)

    loaded = asyncio.run(scenario()) or []
    assert sorted(item.get("uuid", "") for item in loaded) == sorted(
        f"{i}-{j}" for i in range(8) for j in range(5)
    )
    assert len(_segments(s3)) == 40


def test_an_append_that_always_loses_its_commit_fails_and_leaves_no_upload() -> None:
    """Every refused commit is retried until the attempts run out, uploads discarded."""
    s3, table = FakeS3(), FakeDynamoDB(conflicts=99)
    with pytest.raises(SessionWriteConflictError):
        _append(_store(s3, table, max_attempts=3), [entry(uuid="a")])
    assert (s3.puts, table.transactions) == (3, 3)
    assert s3.objects == {}


@pytest.mark.parametrize("code", ["PreconditionFailed", "ConditionalRequestConflict"])
def test_an_upload_that_always_collides_fails_after_its_attempts(code: str) -> None:
    """A segment key that already exists is retried under a new nonce, never committed."""
    s3, table = FakeS3(put_error=code), FakeDynamoDB()
    with pytest.raises(SessionWriteConflictError):
        _append(_store(s3, table, max_attempts=3), [entry(uuid="a")])
    assert (s3.puts, table.transactions) == (3, 0)


def test_other_put_errors_are_raised_unchanged() -> None:
    """An upload error that is not a write-condition failure is not retried."""
    s3 = FakeS3(put_error="AccessDenied")
    with pytest.raises(Exception, match="AccessDenied"):
        _append(_store(s3, FakeDynamoDB()), [entry(uuid="a")])
    assert s3.puts == 1


def test_other_commit_errors_are_raised_unchanged() -> None:
    """A commit error that is not a cancelled transaction is not retried."""
    table = FakeDynamoDB(put_error="AccessDeniedException")
    with pytest.raises(FakeClientError, match="AccessDeniedException"):
        _append(_store(FakeS3(), table), [entry(uuid="a")])
    assert table.transactions == 1


@pytest.mark.parametrize("reasons", [["ValidationError"], None, ["junk"]])
def test_a_cancellation_without_a_conflict_is_raised(reasons: list[object] | None) -> None:
    """A cancelled transaction whose reasons name no conflict is not retried."""

    class Cancelling(FakeDynamoDB):
        """A table that cancels every transaction for a reason that is not a conflict."""

        def transact_write_items(self, **kwargs: object) -> object:  # type: ignore[override]
            """Refuse the transaction.

            Args:
                **kwargs: Ignored.

            Raises:
                FakeClientError: Always.
            """
            del kwargs
            self.transactions += 1
            error = FakeClientError("TransactionCanceledException")
            if reasons is not None:
                error.response["CancellationReasons"] = [
                    {"Code": reason} if reason != "junk" else reason for reason in reasons
                ]
            raise error

    table = Cancelling()
    with pytest.raises(FakeClientError, match="TransactionCanceled"):
        _append(_store(FakeS3(), table), [entry(uuid="a")])
    assert table.transactions == 1


def test_errors_without_a_response_are_raised_unchanged() -> None:
    """An upload that fails with a plain error is not mistaken for a lost race."""
    with pytest.raises(OSError, match="down"):
        _append(_store(FakeS3(put_raises=OSError("down")), FakeDynamoDB()), [entry()])


def test_malformed_error_responses_are_not_conflicts() -> None:
    """An error whose response has no usable code is raised, not retried."""
    error = FakeClientError("odd")
    error.response = {"Error": "odd"}
    s3 = FakeS3(put_raises=error)
    with pytest.raises(FakeClientError, match="odd"):
        _append(_store(s3, FakeDynamoDB()), [entry()])
    assert s3.puts == 1


def test_codec_seals_every_segment_bound_to_its_org_and_key() -> None:
    """Segments are stored sealed, opened on load, and bound to the org and object key."""
    s3, codec = FakeS3(), ReversingCodec()
    store = S3SessionStore(s3, BUCKET, ORG, table_client=FakeDynamoDB(), table=TABLE, codec=codec)
    _append(store, [entry(uuid="a")])
    [name] = _segments(s3)
    segment = MAIN_PREFIX + name
    assert s3.objects[segment][0] == b'{"type":"x","uuid":"a"}\n'[::-1]
    assert _load(store) == [entry(uuid="a")]
    assert codec.contexts == [SealContext(ORG, segment), SealContext(ORG, segment)]


def test_load_reads_many_segments_in_order() -> None:
    """A transcript of many segments loads whole and in order."""
    s3, table = FakeS3(), FakeDynamoDB()
    store = _store(s3, table, read_concurrency=2)
    for i in range(7):
        _append(store, [entry(uuid=str(i))])
    assert _load(_store(s3, table)) == [entry(uuid=str(i)) for i in range(7)]


def test_load_follows_only_the_segments_the_manifest_lists() -> None:
    """An uploaded segment no manifest lists is invisible to readers."""
    s3, table = FakeS3(), FakeDynamoDB()
    store = _store(s3, table)
    _append(store, [entry(uuid="a")])
    s3.objects[MAIN_PREFIX + "00000000000000000001-00000000000000ff.jsonl"] = (
        b'{"uuid":"ghost"}\n',
        EPOCH,
    )
    assert _load(_store(s3, table)) == [entry(uuid="a")]


@pytest.mark.parametrize("body", [b"not json\n", b"[1]\n"])
def test_a_corrupt_segment_is_reported(body: bytes) -> None:
    """A segment that is not JSON object lines raises instead of loading partially."""
    s3, table = FakeS3(), FakeDynamoDB()
    _append(_store(s3, table), [entry(uuid="a")])
    [name] = _segments(s3)
    s3.objects[MAIN_PREFIX + name] = (body, EPOCH)
    with pytest.raises(CorruptTranscriptError):
        _load(_store(s3, table))


@pytest.mark.parametrize(
    "attributes",
    [{"segments": {"N": "1"}}, {"version": {"S": "1"}}, {"mtime": {"N": "-1"}}],
)
def test_a_corrupt_manifest_is_reported(attributes: dict[str, AttributeValueTypeDef]) -> None:
    """A manifest attribute of the wrong type raises instead of being guessed at."""
    s3, table = FakeS3(), FakeDynamoDB()
    _append(_store(s3, table), [entry(uuid="a")])
    table.tables[TABLE][PARTITION, MAIN_MANIFEST].update(attributes)
    with pytest.raises(CorruptTranscriptError, match="manifest attribute"):
        _load(_store(s3, table))


def test_a_response_without_a_body_is_reported() -> None:
    """A `get_object` answer with no body is treated as corruption."""
    s3, table = FakeS3(), FakeDynamoDB()
    _append(_store(s3, table), [entry()])
    s3.bodiless = True
    with pytest.raises(CorruptTranscriptError, match="without a body"):
        _load(_store(s3, table))


def test_list_sessions_reports_main_sessions_with_their_last_commit() -> None:
    """Sessions are listed once each, at their last main commit, without subkeys or fences."""
    s3, table, clock = FakeS3(), FakeDynamoDB(page_size=2), ManualClock()
    store = _store(s3, table, clock=clock)
    second: SessionKey = {"project_key": "sme", "session_id": "session-2"}
    _append(store, [entry(uuid="a")])
    clock.advance(_seconds(1))
    _append(store, [entry(uuid="b")], second)
    clock.advance(_seconds(1))
    _append(store, [entry(uuid="c")])
    _append(
        store, [entry(uuid="d")], {"project_key": "sme", "session_id": "only-sub", "subpath": "s"}
    )
    asyncio.run(store.fence("sme", 4))
    assert asyncio.run(store.list_sessions("sme")) == [
        {"session_id": "session-1", "mtime": EPOCH_MILLIS + 2000},
        {"session_id": "session-2", "mtime": EPOCH_MILLIS + 1000},
    ]
    assert asyncio.run(store.list_sessions("other")) == []


def _seconds(count: int) -> timedelta:
    """Build a duration in seconds.

    Args:
        count: How many seconds.

    Returns:
        The duration.
    """
    return timedelta(seconds=count)


def test_deleting_a_main_transcript_deletes_its_subkeys_only() -> None:
    """Deleting a session tombstones its main and subkey manifests and drops their segments."""
    s3, table = FakeS3(), FakeDynamoDB()
    store = _store(s3, table)
    other: SessionKey = {"project_key": "sme", "session_id": "session-2"}
    _append(store, [entry(uuid="a")])
    _append(store, [entry(uuid="b")], SUBKEY)
    _append(store, [entry(uuid="c")], other)
    asyncio.run(store.delete(KEY))
    assert _load(store) is None
    assert _load(store, SUBKEY) is None
    assert _load(store, other) == [entry(uuid="c")]
    assert [key for key in s3.objects if "/session-1/" in key] == []
    assert [item["session_id"] for item in asyncio.run(store.list_sessions("sme"))] == ["session-2"]
    tombstone = _item(table, MAIN_MANIFEST)
    assert tombstone["segments"] == {"S": ""}
    assert tombstone["expires_at"] == {"N": str(int((EPOCH + timedelta(days=7)).timestamp()))}
    _append(store, [entry(uuid="a")])
    assert _load(store) == [entry(uuid="a")]
    assert "expires_at" not in _item(table, MAIN_MANIFEST)


def test_deleting_a_subkey_keeps_the_main_transcript() -> None:
    """Deleting a subkey removes only that subkey."""
    s3, table = FakeS3(), FakeDynamoDB()
    store = _store(s3, table)
    _append(store, [entry(uuid="a")])
    _append(store, [entry(uuid="b")], SUBKEY)
    asyncio.run(store.delete(SUBKEY))
    assert _load(store) == [entry(uuid="a")]
    assert asyncio.run(store.list_subkeys(KEY)) == []


def test_deleting_what_was_never_written_does_nothing() -> None:
    """A delete with no live manifest writes nothing."""
    s3, table = FakeS3(), FakeDynamoDB()
    asyncio.run(_store(s3, table).delete(KEY))
    assert (table.transactions, table.tables) == (0, {TABLE: {}})


def test_deleting_more_subkeys_than_one_transaction_holds_takes_several() -> None:
    """A session with more transcripts than a transaction's limit is deleted in rounds."""
    s3, table = FakeS3(), FakeDynamoDB(page_size=1000)
    store = _store(s3, table)
    _append(store, [entry(uuid="a")])
    for i in range(120):
        _append(store, [entry(uuid=str(i))], {**KEY, "subpath": f"s{i}"})
    commits_before = table.transactions
    asyncio.run(store.delete_fenced(KEY, 1))
    assert table.transactions == commits_before + 2
    assert asyncio.run(store.list_subkeys(KEY)) == []
    assert s3.objects == {}


def test_a_delete_that_loses_its_commit_retries_then_gives_up() -> None:
    """A refused tombstone is retried from a fresh read until the attempts run out."""
    s3, table = FakeS3(), FakeDynamoDB()
    store = _store(s3, table, max_attempts=3)
    _append(store, [entry(uuid="a")])
    table.conflicts = 1
    asyncio.run(store.delete(KEY))
    assert _load(store) is None
    _append(store, [entry(uuid="b")])
    table.conflicts = 99
    with pytest.raises(SessionWriteConflictError, match="delete lost"):
        asyncio.run(store.delete(KEY))
    assert _load(store) == [entry(uuid="b")]


def test_delete_reports_segments_s3_could_not_delete() -> None:
    """Segments S3 refuses to delete raise once the manifest is tombstoned."""
    s3, table = FakeS3(), FakeDynamoDB()
    store = _store(s3, table)
    for i in range(3):
        _append(store, [entry(uuid=str(i))])
    s3.delete_errors = True
    with pytest.raises(RuntimeError, match="could not delete"):
        asyncio.run(store.delete(KEY))
    assert _load(store) is None


def test_list_subkeys_unquotes_subpaths() -> None:
    """Subpaths come back as they were written, `/` included."""
    store = _store(FakeS3(), FakeDynamoDB())
    _append(store, [entry()], SUBKEY)
    _append(store, [entry()], {**KEY, "subpath": "subagents/agent-2"})
    assert asyncio.run(store.list_subkeys(KEY)) == ["subagents/agent-1", "subagents/agent-2"]


class ReclaimingS3(FakeS3):
    """A bucket in which a successor reclaims the lease while a segment uploads.

    Attributes:
        successor: The store that raises the fence during the next upload, then is cleared.
        token: The token the successor fences with.
    """

    successor: S3SessionStore | None = None
    token: int = 0

    def put_object(
        self,
        *,
        Bucket: str,  # noqa: N803
        Key: str,  # noqa: N803
        Body: bytes,  # noqa: N803
        IfNoneMatch: str,  # noqa: N803
        ContentType: str,  # noqa: N803
    ) -> Mapping[str, object]:
        """Store the object, after letting the successor raise the fence.

        Args:
            Bucket: The bucket.
            Key: The object key.
            Body: The bytes.
            IfNoneMatch: `*` to refuse an existing key.
            ContentType: The media type.

        Returns:
            The response.
        """
        successor, self.successor = self.successor, None
        if successor is not None:
            asyncio.run(successor.fence(KEY["project_key"], self.token))
        return super().put_object(
            Bucket=Bucket, Key=Key, Body=Body, IfNoneMatch=IfNoneMatch, ContentType=ContentType
        )


def test_a_fence_raised_between_upload_and_commit_keeps_the_write_invisible() -> None:
    """A stale holder whose upload outlives its lease never makes the segment visible."""
    s3, table = ReclaimingS3(), FakeDynamoDB()
    stale, successor = _store(s3, table), _store(s3, table)
    asyncio.run(stale.append_fenced(KEY, [entry(uuid="a")], 1))
    s3.successor, s3.token = successor, 2

    with pytest.raises(LeaseLostError):
        asyncio.run(stale.append_fenced(KEY, [entry(uuid="b")], 1))
    assert _load(successor) == [entry(uuid="a")]
    assert len(_segments(s3)) == 1
    assert _item(table, "session#sme/!fence")["fence"] == {"N": "2"}


def test_a_stale_append_of_stored_entries_is_still_refused() -> None:
    """A fenced append that would write nothing still reports a superseded token."""
    s3, table = FakeS3(), FakeDynamoDB()
    store = _store(s3, table)
    asyncio.run(store.append_fenced(KEY, [entry(uuid="a")], 1))
    asyncio.run(store.fence(KEY["project_key"], 2))
    with pytest.raises(LeaseLostError):
        asyncio.run(store.append_fenced(KEY, [entry(uuid="a")], 1))


def test_a_stale_delete_of_nothing_is_still_refused() -> None:
    """A fenced delete of a transcript that does not exist still checks the fence."""
    store = _store(FakeS3(), FakeDynamoDB())
    asyncio.run(store.fence(KEY["project_key"], 2))
    with pytest.raises(LeaseLostError):
        asyncio.run(store.delete_fenced(KEY, 1))
    asyncio.run(store.delete_fenced(KEY, 2))


def test_raising_the_fence_retries_a_colliding_transaction() -> None:
    """A fence write that collides with a transaction is retried, then gives up."""

    class Colliding(FakeDynamoDB):
        """A table whose next `collisions` puts collide with a transaction.

        Attributes:
            collisions: How many upcoming puts to refuse.
        """

        collisions: int = 0

        def put_item(self, **kwargs: object) -> object:  # type: ignore[override]
            """Refuse while collisions remain, then store.

            Args:
                **kwargs: The request.

            Returns:
                The response.

            Raises:
                FakeClientError: `TransactionConflictException` while collisions remain.
            """
            if self.collisions > 0:
                self.collisions -= 1
                code = "TransactionConflictException"
                raise FakeClientError(code)
            return super().put_item(**kwargs)  # type: ignore[arg-type]

    table = Colliding()
    store = _store(FakeS3(), table, max_attempts=3)
    table.collisions = 2
    asyncio.run(store.fence("sme", 1))
    assert _item(table, "session#sme/!fence")["fence"] == {"N": "1"}
    table.collisions = 3
    with pytest.raises(SessionWriteConflictError, match="collided"):
        asyncio.run(store.fence("sme", 2))


def test_other_fence_errors_are_raised_unchanged() -> None:
    """A fence write error that is neither a superseded token nor a collision is raised."""
    table = FakeDynamoDB(put_error="AccessDeniedException")
    with pytest.raises(FakeClientError, match="AccessDenied"):
        asyncio.run(_store(FakeS3(), table).fence("sme", 1))

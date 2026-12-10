"""Tests for `S3SessionStore`: the shared contract, cross-host races, layout and sealing."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from omnissiah.cloud.session_store import (
    CorruptTranscriptError,
    InvalidSessionKeyError,
    S3SessionStore,
    SealContext,
    SessionWriteConflictError,
)
from tests.s3_fakes import EPOCH, FakeClientError, FakeS3
from tests.session_store_contract import (
    KEY,
    FencedSessionStoreContract,
    SessionStoreContract,
    entry,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from claude_agent_sdk import SessionKey, SessionStore, SessionStoreEntry

    from omnissiah.core import FencedSessionStore

pytestmark = pytest.mark.component

BUCKET = "sessions"
ORG = "org-1"
MAIN_PREFIX = "orgs/org-1/sessions/sme/session-1/main/"
SUBKEY: SessionKey = {**KEY, "subpath": "subagents/agent-1"}


def _store(
    s3: FakeS3, org_id: str = ORG, *, max_attempts: int = 8, read_concurrency: int = 16
) -> S3SessionStore:
    """Make a store over a fake bucket.

    Args:
        s3: The fake S3.
        org_id: The org.
        max_attempts: How many times an append races for a segment.
        read_concurrency: How many segments a load reads at once.

    Returns:
        The store.
    """
    return S3SessionStore(
        s3, BUCKET, org_id, max_attempts=max_attempts, read_concurrency=read_concurrency
    )


class TestS3SessionStoreContract(SessionStoreContract):
    """The shared `SessionStore` contract, run against `S3SessionStore`."""

    @pytest.fixture
    def store_factory(self) -> Callable[[], SessionStore]:
        """Make stores, each over its own empty fake bucket.

        Returns:
            A callable that makes an empty store on each call.
        """
        return lambda: _store(FakeS3(page_size=3))


class TestS3SessionStoreFencing(FencedSessionStoreContract):
    """The shared fencing contract, run against `S3SessionStore`."""

    @pytest.fixture
    def fenced_stores(self) -> Callable[[], FencedSessionStore]:
        """Make stores that share one fake bucket, as separate hosts do.

        Returns:
            A callable that makes a new store over the shared bucket on each call.
        """
        s3 = FakeS3(page_size=3)
        return lambda: _store(s3)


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


def test_layout_is_org_prefixed_write_once_segments() -> None:
    """Each append is one segment under `orgs/<org_id>/sessions/<sme>/<session>/`."""
    s3 = FakeS3()
    store = _store(s3)
    _append(store, [entry(uuid="a")])
    _append(store, [entry(uuid="b")])
    _append(store, [entry(uuid="c")], SUBKEY)
    assert sorted(s3.objects) == [
        MAIN_PREFIX + "00000000000000000000.jsonl",
        MAIN_PREFIX + "00000000000000000001.jsonl",
        "orgs/org-1/sessions/sme/session-1/sub/subagents%2Fagent-1/00000000000000000000.jsonl",
    ]
    assert s3.objects[MAIN_PREFIX + "00000000000000000000.jsonl"][0] == b'{"type":"x","uuid":"a"}\n'


def test_key_parts_are_quoted_into_single_segments() -> None:
    """A `/` in an SME name or session ID cannot move a transcript out of its place."""
    s3 = FakeS3()
    store = _store(s3, org_id="org/x")
    key: SessionKey = {"project_key": "a/b", "session_id": "../c"}
    _append(store, [entry(uuid="a")], key)
    assert list(s3.objects) == [
        "orgs/org%2Fx/sessions/a%2Fb/..%2Fc/main/00000000000000000000.jsonl"
    ]
    assert asyncio.run(store.list_sessions("a/b")) == [
        {"session_id": "../c", "mtime": int(EPOCH.timestamp() * 1000) + 1000}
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
    """An empty key part is refused before anything reaches S3."""
    s3 = FakeS3()
    with pytest.raises(InvalidSessionKeyError):
        _append(_store(s3), [entry()], key)
    assert s3.puts == 0


def test_empty_org_is_rejected() -> None:
    """A store cannot be made without an org."""
    with pytest.raises(InvalidSessionKeyError):
        _store(FakeS3(), org_id="")


def test_attempts_must_be_positive() -> None:
    """An attempt limit below one is refused."""
    with pytest.raises(ValueError, match="at least 1"):
        _store(FakeS3(), max_attempts=0)


def test_read_concurrency_must_be_positive() -> None:
    """A read concurrency below one is refused."""
    with pytest.raises(ValueError, match="at least 1"):
        _store(FakeS3(), read_concurrency=0)


def test_orgs_are_isolated_in_one_bucket() -> None:
    """Two orgs sharing a bucket never see each other's sessions."""
    s3 = FakeS3()
    first, second = _store(s3, "org-1"), _store(s3, "org-2")
    _append(first, [entry(uuid="a")])
    assert _load(second) is None
    assert asyncio.run(second.list_sessions("sme")) == []
    _append(second, [entry(uuid="a")])
    assert _load(first) == [entry(uuid="a")]
    assert _load(second) == [entry(uuid="a")]


def test_a_second_host_resumes_the_first_hosts_session() -> None:
    """A store on another host loads and extends a transcript, deduplicating retries."""
    s3 = FakeS3()
    _append(_store(s3), [entry(uuid="a"), entry(uuid="b")])
    resumed = _store(s3)
    assert _load(resumed) == [entry(uuid="a"), entry(uuid="b")]
    _append(resumed, [entry(uuid="b"), entry(uuid="c")])
    assert _load(_store(s3)) == [entry(uuid="a"), entry(uuid="b"), entry(uuid="c")]


def test_a_host_that_loses_the_race_catches_up_and_retries() -> None:
    """A stale writer's segment is refused, so it rereads, drops duplicates and appends."""
    s3 = FakeS3()
    stale, other = _store(s3), _store(s3)
    _append(stale, [entry(uuid="a")])
    _append(other, [entry(uuid="b"), entry(uuid="c")])
    puts_before = s3.puts
    _append(stale, [entry(uuid="c"), entry(uuid="d")])
    assert s3.puts == puts_before + 2
    assert _load(_store(s3)) == [
        entry(uuid="a"),
        entry(uuid="b"),
        entry(uuid="c"),
        entry(uuid="d"),
    ]


def test_a_retry_that_turns_out_fully_stored_writes_nothing() -> None:
    """If the segments a loser missed already hold its whole batch, it stops there."""
    s3 = FakeS3()
    stale, other = _store(s3), _store(s3)
    _append(stale, [entry(uuid="a")])
    _append(other, [entry(uuid="b")])
    _append(stale, [entry(uuid="b")])
    assert _load(_store(s3)) == [entry(uuid="a"), entry(uuid="b")]
    assert len(s3.objects) == 2


def test_concurrent_hosts_never_lose_an_append() -> None:
    """Many stores appending to one transcript at once each land exactly once."""
    s3 = FakeS3()
    stores = [_store(s3, max_attempts=50) for _ in range(8)]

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
        return await _store(s3).load(KEY)

    loaded = asyncio.run(scenario()) or []
    assert sorted(item.get("uuid", "") for item in loaded) == sorted(
        f"{i}-{j}" for i in range(8) for j in range(5)
    )


@pytest.mark.parametrize("code", ["PreconditionFailed", "ConditionalRequestConflict"])
def test_an_append_that_always_loses_fails_after_its_attempts(code: str) -> None:
    """Every conditional-write refusal is retried until the attempts run out."""
    s3 = FakeS3(put_error=code)
    with pytest.raises(SessionWriteConflictError):
        _append(_store(s3, max_attempts=3), [entry(uuid="a")])
    assert s3.puts == 3


def test_other_put_errors_are_raised_unchanged() -> None:
    """An error that is not a write-condition failure is not retried."""
    s3 = FakeS3(put_error="AccessDenied")
    with pytest.raises(Exception, match="AccessDenied"):
        _append(_store(s3), [entry(uuid="a")])
    assert s3.puts == 1


def test_errors_without_a_response_are_raised_unchanged() -> None:
    """A put that fails with a plain error is not mistaken for a lost race."""
    with pytest.raises(OSError, match="down"):
        _append(_store(FakeS3(put_raises=OSError("down"))), [entry()])


def test_codec_seals_every_segment_bound_to_its_org_and_key() -> None:
    """Segments are stored sealed, opened on load, and bound to the org and object key."""
    s3 = FakeS3()
    codec = ReversingCodec()
    store = S3SessionStore(s3, BUCKET, ORG, codec=codec)
    _append(store, [entry(uuid="a")])
    segment = MAIN_PREFIX + "00000000000000000000.jsonl"
    assert s3.objects[segment][0] == b'{"type":"x","uuid":"a"}\n'[::-1]
    assert _load(store) == [entry(uuid="a")]
    assert codec.contexts == [SealContext(ORG, segment), SealContext(ORG, segment)]


def test_load_reads_across_listing_pages() -> None:
    """A transcript longer than one listing page loads whole and in order."""
    s3 = FakeS3(page_size=2)
    store = _store(s3)
    for i in range(7):
        _append(store, [entry(uuid=str(i))])
    assert _load(_store(s3)) == [entry(uuid=str(i)) for i in range(7)]


def test_load_ignores_foreign_keys_under_the_prefix() -> None:
    """Objects that are not segments are left out of a transcript."""
    s3 = FakeS3()
    store = _store(s3)
    _append(store, [entry(uuid="a")])
    s3.objects[MAIN_PREFIX + "notes.txt"] = (b"junk", EPOCH)
    s3.objects[MAIN_PREFIX + "1.jsonl"] = (b"junk", EPOCH)
    assert _load(store) == [entry(uuid="a")]


@pytest.mark.parametrize("body", [b"not json\n", b"[1]\n"])
def test_a_corrupt_segment_is_reported(body: bytes) -> None:
    """A segment that is not JSON object lines raises instead of loading partially."""
    s3 = FakeS3()
    s3.objects[MAIN_PREFIX + "00000000000000000000.jsonl"] = (body, EPOCH)
    with pytest.raises(CorruptTranscriptError):
        _load(_store(s3))


def test_a_response_without_a_body_is_reported() -> None:
    """A `get_object` answer with no body is treated as corruption."""
    s3 = FakeS3()
    _append(_store(s3), [entry()])
    s3.bodiless = True
    with pytest.raises(CorruptTranscriptError, match="without a body"):
        _load(_store(s3))


def test_list_sessions_reports_main_sessions_with_their_newest_write() -> None:
    """Sessions are listed once each, at their newest main segment, without subkeys."""
    s3 = FakeS3(page_size=2)
    store = _store(s3)
    _append(store, [entry(uuid="a")])
    _append(store, [entry(uuid="b")], {"project_key": "sme", "session_id": "session-2"})
    _append(store, [entry(uuid="c")])
    _append(
        store, [entry(uuid="d")], {"project_key": "sme", "session_id": "only-sub", "subpath": "s"}
    )
    base = int(EPOCH.timestamp() * 1000)
    assert sorted(asyncio.run(store.list_sessions("sme")), key=lambda item: item["session_id"]) == [
        {"session_id": "session-1", "mtime": base + 3000},
        {"session_id": "session-2", "mtime": base + 2000},
    ]
    assert asyncio.run(store.list_sessions("other")) == []


def test_deleting_a_main_transcript_deletes_its_subkeys_only() -> None:
    """Deleting a session removes its main and subkey segments and nothing else."""
    s3 = FakeS3()
    store = _store(s3)
    other: SessionKey = {"project_key": "sme", "session_id": "session-2"}
    _append(store, [entry(uuid="a")])
    _append(store, [entry(uuid="b")], SUBKEY)
    _append(store, [entry(uuid="c")], other)
    asyncio.run(store.delete(KEY))
    assert _load(store) is None
    assert _load(store, SUBKEY) is None
    assert _load(store, other) == [entry(uuid="c")]
    _append(store, [entry(uuid="a")])
    assert _load(store) == [entry(uuid="a")]


def test_deleting_a_subkey_keeps_the_main_transcript() -> None:
    """Deleting a subkey removes only that subkey."""
    s3 = FakeS3()
    store = _store(s3)
    _append(store, [entry(uuid="a")])
    _append(store, [entry(uuid="b")], SUBKEY)
    asyncio.run(store.delete(SUBKEY))
    assert _load(store) == [entry(uuid="a")]
    assert asyncio.run(store.list_subkeys(KEY)) == []


def test_delete_batches_and_reports_failures() -> None:
    """Deletes go in batches, and keys S3 refuses to delete raise."""
    s3 = FakeS3()
    store = _store(s3)
    for i in range(3):
        _append(store, [entry(uuid=str(i))])
    s3.delete_errors = True
    with pytest.raises(RuntimeError, match="could not delete"):
        asyncio.run(store.delete(KEY))


def test_list_subkeys_unquotes_subpaths() -> None:
    """Subpaths come back as they were written, `/` included."""
    store = _store(FakeS3())
    _append(store, [entry()], SUBKEY)
    _append(store, [entry()], {**KEY, "subpath": "subagents/agent-2"})
    assert sorted(asyncio.run(store.list_subkeys(KEY))) == [
        "subagents/agent-1",
        "subagents/agent-2",
    ]


class OddListing(FakeS3):
    """A fake whose listings carry malformed items alongside one good main segment."""

    def list_objects_v2(self, **kwargs: str) -> Mapping[str, object]:
        """Answer with malformed contents and prefixes.

        Args:
            **kwargs: Ignored.

        Returns:
            A page mixing malformed items with one segment that has no write time.
        """
        del kwargs
        return {
            "Contents": [
                "junk",
                {"Key": 1},
                {"Key": MAIN_PREFIX + "00000000000000000000.jsonl", "LastModified": "?"},
            ],
            "CommonPrefixes": ["junk", {"Prefix": 2}],
        }


def test_malformed_listing_items_are_skipped() -> None:
    """Listing items without a usable key, prefix or time are ignored or zeroed."""
    store = _store(OddListing())
    assert asyncio.run(store.list_sessions("sme")) == [{"session_id": "session-1", "mtime": 0}]
    assert asyncio.run(store.list_subkeys(KEY)) == []


def test_malformed_error_responses_are_not_conflicts() -> None:
    """An error whose response has no usable code is raised, not retried."""
    error = FakeClientError("odd")
    error.response = {"Error": "odd"}
    s3 = FakeS3(put_raises=error)
    with pytest.raises(FakeClientError, match="odd"):
        _append(_store(s3), [entry()])
    assert s3.puts == 1


def test_fence_objects_sit_beside_sessions_without_listing_as_one() -> None:
    """Fence objects live under the SME's prefix and never show up as a session."""
    s3 = FakeS3()
    store = _store(s3)

    async def scenario() -> list[str]:
        """Fence twice and write once.

        Returns:
            The session IDs the SME lists.
        """
        await store.fence(KEY["project_key"], 3)
        await store.append_fenced(KEY, [entry(uuid="a")], 12)
        return [item["session_id"] for item in await store.list_sessions(KEY["project_key"])]

    assert asyncio.run(scenario()) == ["session-1"]
    assert [key for key in s3.objects if "/!fence/" in key] == [
        "orgs/org-1/sessions/sme/!fence/00000000000000000003",
        "orgs/org-1/sessions/sme/!fence/00000000000000000012",
    ]

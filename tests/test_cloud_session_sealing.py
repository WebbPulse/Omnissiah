"""Tests for `EnvelopeCodec`: org-bound, key-bound sealing of S3 session segments."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from omnissiah.cloud.session_sealing import (
    PRODUCT,
    SESSION_SEGMENT_PURPOSE,
    EnvelopeCodec,
    segment_aad,
)
from omnissiah.cloud.session_store import S3SessionStore, SealContext
from omnissiah.tenancy.sealed import Envelope, EnvelopeOpenFailed, InvalidEnvelope, LocalKeyProvider
from tests.dynamodb_fakes import FakeDynamoDB
from tests.s3_fakes import FakeS3
from tests.session_store_contract import KEY, SessionStoreContract, entry

if TYPE_CHECKING:
    from collections.abc import Callable

    from claude_agent_sdk import SessionStore

pytestmark = pytest.mark.component

BUCKET = "sessions"
ORG = "01JF0000000000000000000000"
OTHER_ORG = "01JF0000000000000000000001"
SEGMENT = f"orgs/{ORG}/sessions/sme/session-1/main/00000000000000000000.jsonl"
OTHER_SEGMENT = f"orgs/{ORG}/sessions/sme/session-1/main/00000000000000000001.jsonl"
PLAINTEXT = b'{"type":"x","uuid":"a"}\n'
TABLE = "locks"


def _store(s3: FakeS3, codec: EnvelopeCodec) -> S3SessionStore:
    """Make a sealing store over a fake bucket and its own fake manifest table.

    Args:
        s3: The fake S3.
        codec: The codec.

    Returns:
        The store.
    """
    return S3SessionStore(s3, BUCKET, ORG, table_client=FakeDynamoDB(), table=TABLE, codec=codec)


def _seal(codec: EnvelopeCodec, context: SealContext, plaintext: bytes = PLAINTEXT) -> bytes:
    """Seal synchronously.

    Args:
        codec: The codec.
        context: The org and key.
        plaintext: The bytes.

    Returns:
        The stored bytes.
    """
    return asyncio.run(codec.seal(plaintext, context))


def _open(codec: EnvelopeCodec, sealed: bytes, context: SealContext) -> bytes:
    """Open synchronously.

    Args:
        codec: The codec.
        sealed: The stored bytes.
        context: The org and key.

    Returns:
        The plaintext.
    """
    return asyncio.run(codec.open(sealed, context))


@pytest.fixture
def codec() -> EnvelopeCodec:
    """A codec over a fresh local key."""
    return EnvelopeCodec(LocalKeyProvider.random())


class TestSealedS3SessionStoreContract(SessionStoreContract):
    """The shared `SessionStore` contract, run against `S3SessionStore` sealing every segment."""

    @pytest.fixture
    def store_factory(self) -> Callable[[], SessionStore]:
        """Make sealing stores, each over its own empty fake bucket and key.

        Returns:
            A callable that makes an empty store on each call.
        """
        return lambda: _store(FakeS3(), EnvelopeCodec(LocalKeyProvider.random()))


def test_the_store_keeps_only_envelopes_at_rest(codec: EnvelopeCodec) -> None:
    """Segments are stored as Envelope v1 strings with no plaintext, and load back whole."""
    s3 = FakeS3()
    store = _store(s3, codec)
    asyncio.run(store.append(KEY, [entry(uuid="a")]))
    [(stored, _)] = s3.objects.values()
    assert stored.startswith(b"v1.")
    assert b"uuid" not in stored
    assert Envelope.from_attribute(stored.decode("ascii")).key_id == "local"
    assert asyncio.run(store.load(KEY)) == [entry(uuid="a")]


def test_the_aad_names_product_purpose_and_object_key() -> None:
    """The org is bound by the envelope; the codec adds product, purpose and the S3 key."""
    assert segment_aad(SealContext(ORG, SEGMENT)) == {
        "product": PRODUCT,
        "purpose": SESSION_SEGMENT_PURPOSE,
        "object_key": SEGMENT,
    }
    assert PRODUCT == "omnissiah"


def test_a_segment_round_trips_for_its_own_org_and_key(codec: EnvelopeCodec) -> None:
    """A sealed segment opens for the org and key it was sealed for."""
    context = SealContext(ORG, SEGMENT)
    assert _open(codec, _seal(codec, context), context) == PLAINTEXT


def test_each_seal_uses_a_fresh_data_key(codec: EnvelopeCodec) -> None:
    """Sealing the same segment twice gives different ciphertexts."""
    context = SealContext(ORG, SEGMENT)
    assert _seal(codec, context) != _seal(codec, context)


def test_a_segment_moved_to_another_org_does_not_open(codec: EnvelopeCodec) -> None:
    """A segment copied under another org's prefix fails to authenticate."""
    sealed = _seal(codec, SealContext(ORG, SEGMENT))
    with pytest.raises(EnvelopeOpenFailed):
        _open(codec, sealed, SealContext(OTHER_ORG, SEGMENT.replace(ORG, OTHER_ORG)))


def test_a_segment_replayed_at_another_key_does_not_open(codec: EnvelopeCodec) -> None:
    """A segment copied to another key in the same org fails to authenticate."""
    sealed = _seal(codec, SealContext(ORG, SEGMENT))
    with pytest.raises(EnvelopeOpenFailed):
        _open(codec, sealed, SealContext(ORG, OTHER_SEGMENT))


def test_a_segment_does_not_open_once_the_key_is_gone(codec: EnvelopeCodec) -> None:
    """Without the original key material the segment is unrecoverable, which is the shred."""
    context = SealContext(ORG, SEGMENT)
    sealed = _seal(codec, context)
    with pytest.raises(EnvelopeOpenFailed):
        _open(EnvelopeCodec(LocalKeyProvider.random()), sealed, context)


@pytest.mark.parametrize("stored", [b"\xff\xfe", PLAINTEXT, b"v1.local.AA.AA"])
def test_bytes_that_are_not_an_envelope_are_refused(codec: EnvelopeCodec, stored: bytes) -> None:
    """Non-ASCII bytes, plaintext and truncated envelopes are refused as invalid."""
    with pytest.raises(InvalidEnvelope):
        _open(codec, stored, SealContext(ORG, SEGMENT))

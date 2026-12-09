"""Seal session transcript segments under the owning org's key before they reach S3.

`EnvelopeCodec` is the `SegmentCodec` hosted mode plugs into `S3SessionStore`. Each segment
is sealed with the vendored Envelope v1: a fresh AES-256-GCM data key per segment, wrapped
by the org's `KeyProvider`, and additional data binding the ciphertext to the org, the
product, the purpose and the segment's full S3 key. A segment copied to another org's
prefix, or to another key in the same org, no longer opens. Deleting the org's key
material leaves every segment unreadable, so client-side sealing is what makes session
objects shreddable; S3 Bucket Keys would hide `org_id` from KMS.

The stored bytes are the envelope's `v1.<key_id>.<wrapped>.<nonce>.<ciphertext>` string in
ASCII. Providers are synchronous and may call KMS, so sealing and opening run off the event
loop.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Final

from omnissiah.tenancy.sealed import Envelope, InvalidEnvelope, open_, seal

if TYPE_CHECKING:
    from omnissiah.cloud.session_store import SealContext
    from omnissiah.tenancy.sealed import KeyProvider

PRODUCT: Final = "omnissiah"
"""The `product` every Omnissiah encryption context carries."""

SESSION_SEGMENT_PURPOSE: Final = "session_segment"
"""The `purpose` of a sealed transcript segment."""

OBJECT_KEY_FIELD: Final = "object_key"
"""The additional-data field binding a segment to its S3 key."""


def segment_aad(context: SealContext) -> dict[str, str]:
    """Build the additional data a segment is sealed with, beside the org the envelope binds.

    Args:
        context: The org and key the segment is written to or read from.

    Returns:
        `product`, `purpose` and `object_key`.
    """
    return {
        "product": PRODUCT,
        "purpose": SESSION_SEGMENT_PURPOSE,
        OBJECT_KEY_FIELD: context.object_key,
    }


class EnvelopeCodec:
    """Seals each segment as an org-bound Envelope v1 under a `KeyProvider`."""

    def __init__(self, provider: KeyProvider) -> None:
        """Seal under one provider.

        Args:
            provider: Issues and unwraps the org's data keys.
        """
        self.provider = provider

    async def seal(self, plaintext: bytes, context: SealContext) -> bytes:
        """Seal a segment for its org and key.

        Args:
            plaintext: The segment's JSONL bytes.
            context: The org and key the segment is written to.

        Returns:
            The envelope's attribute string, ASCII-encoded.
        """
        envelope = await asyncio.to_thread(
            seal, self.provider, context.org_id, plaintext, aad=segment_aad(context)
        )
        return envelope.to_attribute().encode("ascii")

    async def open(self, sealed: bytes, context: SealContext) -> bytes:
        """Open a segment read back from its org and key.

        Args:
            sealed: The stored bytes.
            context: The org and key the segment was read from.

        Returns:
            The segment's JSONL bytes.

        Raises:
            InvalidEnvelope: When the stored bytes are not an Envelope v1 string.
            EnvelopeOpenFailed: When the segment does not authenticate for this org and key.
        """
        try:
            text = sealed.decode("ascii")
        except UnicodeDecodeError as exc:
            msg = "a sealed segment is not an ASCII envelope string"
            raise InvalidEnvelope(msg) from exc
        envelope = Envelope.from_attribute(text)
        return await asyncio.to_thread(
            open_, self.provider, context.org_id, envelope, aad=segment_aad(context)
        )

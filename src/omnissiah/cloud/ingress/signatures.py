"""Webhook signature verification, run before anything reads the body.

Each provider signs with HMAC-SHA256 under a secret shared with the receiver:

- GitHub: `X-Hub-Signature-256` is `sha256=<hex>` over the raw body.
- Linear: `Linear-Signature` is `<hex>` over the raw body, and the signed body's
  `webhookTimestamp`, in milliseconds, must be fresh.
- Standupless: `X-Webhook-Signature` is `sha256=<hex>` over `"<X-Webhook-Timestamp>.<body>"`,
  and that timestamp, in seconds, must be fresh.

A verifier compares in constant time and accepts only a well-formed header: exactly one
value of 64 lowercase hex digits with the provider's prefix. Only after the signature
holds does it decode the body as JSON, so an unauthenticated byte never reaches a parser.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Final, Protocol, cast

if TYPE_CHECKING:
    from collections.abc import Mapping

MIN_SECRET_BYTES: Final = 32
LINEAR_WINDOW: Final = timedelta(seconds=60)
STANDUPLESS_WINDOW: Final = timedelta(seconds=300)

_HEX: Final = re.compile(r"[0-9a-f]{64}")
_SECONDS: Final = re.compile(r"[0-9]{1,12}")
_DELIVERY_ID: Final = re.compile(r"[A-Za-z0-9._:-]{1,128}")


class Provider(StrEnum):
    """A webhook sender."""

    GITHUB = "github"
    LINEAR = "linear"
    STANDUPLESS = "standupless"


class SignatureError(Exception):
    """The request is unsigned, wrongly signed, stale or not a JSON object.

    The message says which check failed and never echoes a header value or the secret.
    """


@dataclass(frozen=True, slots=True)
class VerifiedDelivery:
    """A delivery whose signature held, with its body decoded.

    Attributes:
        provider: Who sent it.
        signature: The verified signature as lowercase hex, unique per signed request,
            which the replay guard claims.
        payload: The authenticated body, a JSON object.
        event_name: The provider's event name from the `X-GitHub-Event` header, or an
            empty string for providers that name the event in the body.
        delivery_id: The provider's delivery ID header, or an empty string when absent or
            malformed. It is not signed, so it is for logs only.
        signed_at: The signed timestamp, or None for a provider that signs none.
    """

    provider: Provider
    signature: str
    payload: Mapping[str, object]
    event_name: str = ""
    delivery_id: str = ""
    signed_at: datetime | None = None


class Verifier(Protocol):
    """Verify one provider's signed request."""

    def __call__(
        self, secret: bytes, headers: Mapping[str, str], body: bytes, now: datetime
    ) -> VerifiedDelivery:
        """Verify a request and decode its body.

        Args:
            secret: The org's signing secret for the provider.
            headers: The request headers, names lowercased.
            body: The raw body, exactly as received.
            now: The current time, timezone-aware.

        Returns:
            The verified delivery.

        Raises:
            SignatureError: If any check fails.
        """
        ...


def verify_github(
    secret: bytes, headers: Mapping[str, str], body: bytes, now: datetime
) -> VerifiedDelivery:
    """Verify a GitHub delivery.

    Args:
        secret: The webhook secret.
        headers: The request headers, names lowercased.
        body: The raw body.
        now: The current time; GitHub signs no timestamp, so it is unused.

    Returns:
        The verified delivery.

    Raises:
        SignatureError: If the signature is missing, malformed or wrong, or the body is
            not a JSON object.
    """
    del now
    signature = _signature(headers, "x-hub-signature-256", "sha256=")
    _check(secret, body, signature)
    return VerifiedDelivery(
        provider=Provider.GITHUB,
        signature=signature,
        payload=_decode(body),
        event_name=_token(headers.get("x-github-event", "")),
        delivery_id=_token(headers.get("x-github-delivery", "")),
    )


def verify_linear(
    secret: bytes, headers: Mapping[str, str], body: bytes, now: datetime
) -> VerifiedDelivery:
    """Verify a Linear delivery and its signed `webhookTimestamp`.

    Args:
        secret: The webhook signing secret.
        headers: The request headers, names lowercased.
        body: The raw body.
        now: The current time.

    Returns:
        The verified delivery.

    Raises:
        SignatureError: If the signature is missing, malformed or wrong, the body is not a
            JSON object, or its `webhookTimestamp` is missing or outside the window.
    """
    signature = _signature(headers, "linear-signature", "")
    _check(secret, body, signature)
    payload = _decode(body)
    raw = payload.get("webhookTimestamp")
    if isinstance(raw, bool) or not isinstance(raw, int) or not 0 <= raw < 10**15:
        msg = "the signed body carries no webhookTimestamp"
        raise SignatureError(msg)
    signed_at = datetime.fromtimestamp(raw / 1000, UTC)
    _fresh(signed_at, now, LINEAR_WINDOW)
    return VerifiedDelivery(
        provider=Provider.LINEAR,
        signature=signature,
        payload=payload,
        delivery_id=_token(headers.get("linear-delivery", "")),
        signed_at=signed_at,
    )


def verify_standupless(
    secret: bytes, headers: Mapping[str, str], body: bytes, now: datetime
) -> VerifiedDelivery:
    """Verify a Standupless delivery and its signed timestamp header.

    Args:
        secret: The webhook endpoint's secret.
        headers: The request headers, names lowercased.
        body: The raw body.
        now: The current time.

    Returns:
        The verified delivery.

    Raises:
        SignatureError: If the signature or timestamp is missing, malformed or wrong, the
            timestamp is outside the window, or the body is not a JSON object.
    """
    signature = _signature(headers, "x-webhook-signature", "sha256=")
    stamp = headers.get("x-webhook-timestamp", "")
    if not _SECONDS.fullmatch(stamp):
        msg = "the request carries no well-formed X-Webhook-Timestamp"
        raise SignatureError(msg)
    _check(secret, f"{stamp}.".encode() + body, signature)
    signed_at = datetime.fromtimestamp(int(stamp), UTC)
    _fresh(signed_at, now, STANDUPLESS_WINDOW)
    return VerifiedDelivery(
        provider=Provider.STANDUPLESS,
        signature=signature,
        payload=_decode(body),
        delivery_id=_token(headers.get("x-webhook-delivery", "")),
        signed_at=signed_at,
    )


VERIFIERS: Final[Mapping[Provider, Verifier]] = {
    Provider.GITHUB: verify_github,
    Provider.LINEAR: verify_linear,
    Provider.STANDUPLESS: verify_standupless,
}


def _signature(headers: Mapping[str, str], name: str, prefix: str) -> str:
    """Read a signature header that must be the prefix and 64 lowercase hex digits.

    Args:
        headers: The request headers, names lowercased.
        name: The header's name.
        prefix: What precedes the hex digest, such as `sha256=`.

    Returns:
        The hex digest.

    Raises:
        SignatureError: If the header is missing or malformed.
    """
    value = headers.get(name, "")
    digest = value.removeprefix(prefix) if prefix else value
    if (prefix and not value.startswith(prefix)) or not _HEX.fullmatch(digest):
        msg = f"the request carries no well-formed {name} header"
        raise SignatureError(msg)
    return digest


def _check(secret: bytes, message: bytes, signature: str) -> None:
    """Compare a signature with the expected HMAC-SHA256, in constant time.

    Args:
        secret: The signing secret.
        message: The signed bytes.
        signature: The claimed digest, as lowercase hex.

    Raises:
        SignatureError: If the secret is too short to trust or the digests differ.
    """
    if len(secret) < MIN_SECRET_BYTES:
        msg = "no usable signing secret is configured"
        raise SignatureError(msg)
    expected = hmac.new(secret, message, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        msg = "the signature does not match"
        raise SignatureError(msg)


def _fresh(signed_at: datetime, now: datetime, window: timedelta) -> None:
    """Check that a signed timestamp is within a window of now, either way.

    Args:
        signed_at: The signed timestamp.
        now: The current time.
        window: How far either side of now is accepted.

    Raises:
        SignatureError: If the timestamp is outside the window.
    """
    if abs(now - signed_at) > window:
        msg = "the signed timestamp is outside the freshness window"
        raise SignatureError(msg)


def _decode(body: bytes) -> Mapping[str, object]:
    """Decode an authenticated body, which must be a JSON object.

    Args:
        body: The raw body.

    Returns:
        The object.

    Raises:
        SignatureError: If the body is not UTF-8 JSON or not an object.
    """
    try:
        value: object = json.loads(body)
    except (ValueError, RecursionError):
        msg = "the body is not JSON"
        raise SignatureError(msg) from None
    if not isinstance(value, dict):
        msg = "the body is not a JSON object"
        raise SignatureError(msg)
    return cast("dict[str, object]", value)


def _token(value: str) -> str:
    """Keep an unsigned header value only when it is a short, plain token.

    Args:
        value: The header value.

    Returns:
        The value, or an empty string when it is empty or holds anything else.
    """
    return value if _DELIVERY_ID.fullmatch(value) else ""

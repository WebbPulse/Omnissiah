"""Property and fuzz tests for the webhook signature verifiers.

Every verifier accepts exactly a request signed with the org's secret over the bytes
received, and refuses with `SignatureError` a missing, malformed, truncated, extended or
wrong signature, a payload swapped after signing, a stale signed timestamp and a secret
too short to trust.
"""

from __future__ import annotations

import string
from datetime import timedelta
from typing import Final

import pytest
from hypothesis import given
from hypothesis import strategies as st

from omnissiah.cloud.ingress.signatures import (
    LINEAR_WINDOW,
    MIN_SECRET_BYTES,
    STANDUPLESS_WINDOW,
    VERIFIERS,
    Provider,
    SignatureError,
)
from tests.adapters.test_normalizer_fuzz import FUZZ
from tests.ingress.support import (
    NOW,
    SECRET,
    SIGNATURE_HEADERS,
    digest,
    encode,
    github_payload,
    linear_payload,
    signed_headers,
    standupless_payload,
)

PROVIDERS: Final = tuple(Provider)
BODIES: Final[dict[Provider, bytes]] = {
    Provider.GITHUB: encode(github_payload("issue_comment")),
    Provider.LINEAR: encode(linear_payload("comment")),
    Provider.STANDUPLESS: encode(standupless_payload("comment")),
}


def verify(
    provider: Provider, headers: dict[str, str], body: bytes, secret: bytes = SECRET
) -> object:
    """Run a provider's verifier at `NOW`.

    Args:
        provider: The provider.
        headers: The request headers.
        body: The raw body.
        secret: The org's secret.

    Returns:
        The verified delivery.
    """
    return VERIFIERS[provider](secret, headers, body, NOW)


def with_signature(
    provider: Provider, headers: dict[str, str], value: str | None
) -> dict[str, str]:
    """Replace or drop a request's signature header.

    Args:
        provider: The provider.
        headers: The signed headers.
        value: The new value, or None to drop the header.

    Returns:
        The changed headers.
    """
    name = SIGNATURE_HEADERS[provider]
    rest = {key: item for key, item in headers.items() if key != name}
    return rest if value is None else {**rest, name: value}


def prefix(provider: Provider) -> str:
    """Name the text a provider puts before its hex digest.

    Args:
        provider: The provider.

    Returns:
        `sha256=` or an empty string.
    """
    return "" if provider is Provider.LINEAR else "sha256="


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_correctly_signed_request_is_verified(provider: Provider) -> None:
    """A body signed with the org's secret verifies and decodes."""
    body = BODIES[provider]
    delivery = VERIFIERS[provider](SECRET, signed_headers(provider, body), body, NOW)
    assert delivery.provider is provider
    assert delivery.delivery_id == "d-1"
    assert dict(delivery.payload)


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_missing_signature_is_refused(provider: Provider) -> None:
    """A request without its signature header is refused."""
    body = BODIES[provider]
    with pytest.raises(SignatureError):
        verify(provider, with_signature(provider, signed_headers(provider, body), None), body)


@pytest.mark.parametrize("provider", PROVIDERS)
@FUZZ
@given(data=st.data())
def test_a_truncated_or_extended_signature_is_refused(
    provider: Provider, data: st.DataObject
) -> None:
    """Cutting the digest short or adding to it is refused, whatever the length."""
    body = BODIES[provider]
    headers = signed_headers(provider, body)
    good = headers[SIGNATURE_HEADERS[provider]].removeprefix(prefix(provider))
    length = data.draw(st.integers(min_value=0, max_value=200).filter(lambda n: n != len(good)))
    extra = data.draw(st.text(alphabet="0123456789abcdef", min_size=length, max_size=length))
    changed = (good + extra)[:length]
    with pytest.raises(SignatureError):
        verify(provider, with_signature(provider, headers, prefix(provider) + changed), body)


@pytest.mark.parametrize("provider", PROVIDERS)
@FUZZ
@given(value=st.text(alphabet=string.printable + "\u00e9\u2028", max_size=120))
def test_a_malformed_signature_is_refused(provider: Provider, value: str) -> None:
    """Any header value but the exact signature is refused."""
    body = BODIES[provider]
    headers = signed_headers(provider, body)
    if value == headers[SIGNATURE_HEADERS[provider]]:
        return
    with pytest.raises(SignatureError):
        verify(provider, with_signature(provider, headers, value), body)


MALFORMED: Final = (
    "{pre}{upper}",
    "{pre}{good} ",
    " {pre}{good}",
    "{pre}{good},{pre}{good}",
    "sha1={good}",
    "{pre}{cut}g",
    "{pre}",
    "{pre}{good}\n",
)


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("template", MALFORMED)
def test_a_near_miss_signature_is_refused(provider: Provider, template: str) -> None:
    """Case, whitespace, a second value, another algorithm or a stray digit is refused."""
    body = BODIES[provider]
    headers = signed_headers(provider, body)
    good = headers[SIGNATURE_HEADERS[provider]].removeprefix(prefix(provider))
    with pytest.raises(SignatureError):
        verify(
            provider,
            with_signature(
                provider,
                headers,
                template.format(pre=prefix(provider), good=good, upper=good.upper(), cut=good[:-1]),
            ),
            body,
        )


@pytest.mark.parametrize("provider", PROVIDERS)
@FUZZ
@given(data=st.data())
def test_a_payload_swapped_after_signing_is_refused(
    provider: Provider, data: st.DataObject
) -> None:
    """Any change to the signed body, even one byte, breaks the signature."""
    body = BODIES[provider]
    headers = signed_headers(provider, body)
    swapped = data.draw(st.binary(max_size=len(body) + 8).filter(lambda raw: raw != body))
    with pytest.raises(SignatureError):
        verify(provider, headers, swapped)


@pytest.mark.parametrize("provider", PROVIDERS)
@FUZZ
@given(secret=st.binary(min_size=MIN_SECRET_BYTES, max_size=64).filter(lambda key: key != SECRET))
def test_a_request_signed_with_another_secret_is_refused(provider: Provider, secret: bytes) -> None:
    """A signature made with any other secret is refused."""
    body = BODIES[provider]
    with pytest.raises(SignatureError):
        verify(provider, signed_headers(provider, body, secret=secret), body)


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("length", [0, 1, MIN_SECRET_BYTES - 1])
def test_a_short_secret_fails_closed(provider: Provider, length: int) -> None:
    """A secret too short to trust refuses even a request it signed."""
    secret = b"k" * length
    body = BODIES[provider]
    with pytest.raises(SignatureError):
        verify(provider, signed_headers(provider, body, secret=secret), body, secret)


def test_standupless_signs_its_timestamp() -> None:
    """Changing the Standupless timestamp header after signing is refused."""
    body = BODIES[Provider.STANDUPLESS]
    headers = signed_headers(Provider.STANDUPLESS, body)
    later = str(int(headers["x-webhook-timestamp"]) + 1)
    with pytest.raises(SignatureError):
        verify(Provider.STANDUPLESS, {**headers, "x-webhook-timestamp": later}, body)


@pytest.mark.parametrize("stamp", ["", "abc", "-5", "1.5", "1" * 13, " 1"])
def test_a_malformed_standupless_timestamp_is_refused(stamp: str) -> None:
    """A Standupless timestamp that is not whole seconds is refused."""
    body = BODIES[Provider.STANDUPLESS]
    headers = signed_headers(Provider.STANDUPLESS, body)
    signature = f"sha256={digest(SECRET, f'{stamp}.'.encode() + body)}"
    with pytest.raises(SignatureError):
        verify(
            Provider.STANDUPLESS,
            {**headers, "x-webhook-timestamp": stamp, "x-webhook-signature": signature},
            body,
        )


@pytest.mark.parametrize("skew", [-1, 1])
def test_a_stale_standupless_timestamp_is_refused(skew: int) -> None:
    """A Standupless request signed outside the window, either way, is refused."""
    body = BODIES[Provider.STANDUPLESS]
    at = NOW + skew * (STANDUPLESS_WINDOW + timedelta(seconds=1))
    with pytest.raises(SignatureError):
        verify(Provider.STANDUPLESS, signed_headers(Provider.STANDUPLESS, body, at=at), body)


@pytest.mark.parametrize(
    "stamp",
    [
        int((NOW - LINEAR_WINDOW - timedelta(seconds=1)).timestamp() * 1000),
        int((NOW + LINEAR_WINDOW + timedelta(seconds=1)).timestamp() * 1000),
        None,
        "1767225600000",
        True,
        -1,
        10**15,
    ],
)
def test_a_stale_or_missing_linear_timestamp_is_refused(stamp: object) -> None:
    """A Linear body whose signed `webhookTimestamp` is stale, absent or not ms is refused."""
    payload = {**linear_payload("comment"), "webhookTimestamp": stamp}
    body = encode(payload)
    with pytest.raises(SignatureError):
        verify(Provider.LINEAR, signed_headers(Provider.LINEAR, body), body)


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("body", [b"", b"[]", b"null", b"not json", b"\xff\xfe", b"[" * 5000])
def test_a_signed_body_that_is_not_an_object_is_refused(provider: Provider, body: bytes) -> None:
    """A correctly signed body must still be a JSON object."""
    with pytest.raises(SignatureError):
        verify(provider, signed_headers(provider, body), body)


@pytest.mark.parametrize("provider", PROVIDERS)
def test_an_unsigned_delivery_id_is_dropped_when_odd(provider: Provider) -> None:
    """A delivery ID header with odd characters is kept out of logs."""
    body = BODIES[provider]
    headers = signed_headers(provider, body)
    name = next(key for key in headers if key.endswith("delivery"))
    delivery = VERIFIERS[provider](SECRET, {**headers, name: "a\nb"}, body, NOW)
    assert delivery.delivery_id == ""

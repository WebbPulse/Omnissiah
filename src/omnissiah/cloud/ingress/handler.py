"""The webhook ingress's request handler, for an API Gateway HTTP API (payload 2.0).

A request runs through fixed steps and stops at the first that fails:

1. Route: `POST /webhooks/<provider>/<org_id>` with a known provider and a well-formed
   org ID, else 404 (405 for another method).
2. Size: a body over `MAX_BODY_BYTES` is 413.
3. Signature: the org's secret for the provider must verify the raw body, and a signed
   timestamp must be fresh, else 401. Nothing parses the body before this.
4. Normalize: a payload malformed for its event is 400.
5. Age: from a provider that signs no timestamp, a change older than `MAX_AGE` is 401,
   because its replay record may have expired.
6. Replay: a signature already claimed is 409.
7. Enqueue: each change is sent to the FIFO queue. If any send fails the claim is
   released and the answer is 503, so the sender's retry is accepted.

Success is 202, with nothing done but the enqueue.

Each request runs in a SERVER span, `SpanName.WEBHOOK`, that every enqueue joins as a
child, so the router's work on each change continues the request's trace.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import re
from dataclasses import dataclass
from datetime import timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Final, Protocol, TypedDict, cast

from opentelemetry.trace import SpanKind

from omnissiah.cloud.ingress.aws import StoreError
from omnissiah.cloud.ingress.normalize import PayloadError, normalize
from omnissiah.cloud.ingress.signatures import VERIFIERS, Provider, SignatureError
from omnissiah.cloud.telemetry import change_fields
from omnissiah.observability import SpanName, span_attributes, traced

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from datetime import datetime

    from opentelemetry.trace import Span

    from omnissiah.cloud.ingress.changes import IngressChange

logger = logging.getLogger(__name__)

STATUS_ATTRIBUTE: Final = "http.response.status_code"
MAX_BODY_BYTES: Final = 1024 * 1024
MAX_AGE: Final = timedelta(hours=24)
ORG_ID: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


class Response(TypedDict):
    """An API Gateway HTTP API response.

    Attributes:
        statusCode: The HTTP status.
        headers: The response headers.
        body: The JSON body.
    """

    statusCode: int
    headers: dict[str, str]
    body: str


class SecretSource(Protocol):
    """Reads an org's webhook signing secret."""

    def secret(self, org_id: str, provider: Provider) -> bytes | None:
        """Read a secret.

        Args:
            org_id: The org.
            provider: The provider.

        Returns:
            The secret, or None when none is configured.
        """
        ...


class ReplayGuard(Protocol):
    """Refuses a signature seen before."""

    def claim(self, org_id: str, provider: Provider, signature: str, now: datetime) -> bool:
        """Claim a signature.

        Args:
            org_id: The org.
            provider: The provider.
            signature: The verified signature.
            now: The current time.

        Returns:
            True for the first claim, False for a replay.
        """
        ...

    def release(self, org_id: str, provider: Provider, signature: str) -> None:
        """Drop a claim.

        Args:
            org_id: The org.
            provider: The provider.
            signature: The claimed signature.
        """
        ...


class ChangeSink(Protocol):
    """Takes changes for the router."""

    def send(self, change: IngressChange) -> None:
        """Enqueue a change.

        Args:
            change: The change.
        """
        ...


@dataclass(frozen=True, slots=True)
class IngressHandler:
    """Verifies, normalizes and enqueues webhook deliveries.

    Attributes:
        secrets: Where each org's signing secrets live.
        replay: The replay guard.
        sink: Where accepted changes go.
        clock: The current time, timezone-aware.
        trusted_logins: GitHub logins whose comments and reviews wake an agent beside the
            repository's owner, members and collaborators.
    """

    secrets: SecretSource
    replay: ReplayGuard
    sink: ChangeSink
    clock: Callable[[], datetime]
    trusted_logins: frozenset[str] = frozenset()

    def handle(self, event: Mapping[str, object]) -> Response:
        """Answer one API Gateway request inside a `SpanName.WEBHOOK` SERVER span.

        Args:
            event: The HTTP API payload 2.0 event.

        Returns:
            The response, whose status the span also records.
        """
        with traced(SpanName.WEBHOOK, kind=SpanKind.SERVER) as span:
            response = self._handle(event, span)
            span.set_attribute(STATUS_ATTRIBUTE, response["statusCode"])
            return response

    def _handle(self, event: Mapping[str, object], span: Span) -> Response:
        """Route, size-check and accept one request.

        Args:
            event: The HTTP API payload 2.0 event.
            span: The request's span.

        Returns:
            The response.
        """
        route = _route(event)
        if isinstance(route, HTTPStatus):
            return _answer(route, route.phrase.lower())
        provider, org_id = route
        body = _body(event)
        if body is None:
            return _answer(HTTPStatus.BAD_REQUEST, "unreadable body")
        if len(body) > MAX_BODY_BYTES:
            return _answer(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "body too large")
        try:
            return self._accept(provider, org_id, _headers(event), body, span)
        except StoreError as error:
            logger.warning("webhook %s/%s not accepted: %s", provider.value, org_id, error)
            return _answer(HTTPStatus.SERVICE_UNAVAILABLE, "try again")

    def _accept(
        self,
        provider: Provider,
        org_id: str,
        headers: Mapping[str, str],
        body: bytes,
        span: Span,
    ) -> Response:
        """Verify, normalize, claim and enqueue a routed request.

        Args:
            provider: The provider from the path.
            org_id: The org from the path.
            headers: The request headers, names lowercased.
            body: The raw body.
            span: The request's span, tagged with the change's fields when the delivery
                holds exactly one.

        Returns:
            The response.

        Raises:
            StoreError: If reading the secret or claiming the replay record fails.
        """
        now = self.clock()
        secret = self.secrets.secret(org_id, provider)
        if secret is None:
            return _answer(HTTPStatus.UNAUTHORIZED, "unauthorized")
        try:
            delivery = VERIFIERS[provider](secret, headers, body, now)
        except SignatureError as error:
            logger.info("webhook %s/%s refused: %s", provider.value, org_id, error)
            return _answer(HTTPStatus.UNAUTHORIZED, "unauthorized")
        try:
            changes = normalize(delivery, org_id, now, trusted_logins=self.trusted_logins)
        except PayloadError as error:
            logger.info("webhook %s/%s malformed: %s", provider.value, org_id, error)
            return _answer(HTTPStatus.BAD_REQUEST, "malformed payload")
        if len(changes) == 1:
            span.set_attributes(span_attributes(**change_fields(changes[0])))
        if delivery.signed_at is None and any(now - c.occurred_at > MAX_AGE for c in changes):
            return _answer(HTTPStatus.UNAUTHORIZED, "unauthorized")
        if not self.replay.claim(org_id, provider, delivery.signature, now):
            return _answer(HTTPStatus.CONFLICT, "already received")
        try:
            for change in changes:
                self.sink.send(change)
        except StoreError:
            self.replay.release(org_id, provider, delivery.signature)
            raise
        logger.info(
            "webhook %s/%s delivery %s queued %d change(s)",
            provider.value,
            org_id,
            delivery.delivery_id or "-",
            len(changes),
        )
        return _answer(HTTPStatus.ACCEPTED, "accepted", queued=len(changes))


def _route(event: Mapping[str, object]) -> tuple[Provider, str] | HTTPStatus:
    """Read the provider and org from the request path.

    Args:
        event: The API Gateway event.

    Returns:
        The provider and org, or the status to answer with: 405 for a method other than
        POST, 404 for an unknown provider or malformed org.
    """
    context = _mapping(event.get("requestContext"))
    method = _mapping(context.get("http")).get("method")
    if method != "POST":
        return HTTPStatus.METHOD_NOT_ALLOWED
    params = _mapping(event.get("pathParameters"))
    raw_provider, org_id = params.get("provider"), params.get("org_id")
    if not isinstance(raw_provider, str) or not isinstance(org_id, str):
        return HTTPStatus.NOT_FOUND
    try:
        provider = Provider(raw_provider)
    except ValueError:
        return HTTPStatus.NOT_FOUND
    if not ORG_ID.fullmatch(org_id):
        return HTTPStatus.NOT_FOUND
    return provider, org_id


def _headers(event: Mapping[str, object]) -> dict[str, str]:
    """Read the request headers with lowercased names.

    Args:
        event: The API Gateway event.

    Returns:
        The string-valued headers.
    """
    return {
        str(name).lower(): value
        for name, value in _mapping(event.get("headers")).items()
        if isinstance(value, str)
    }


def _body(event: Mapping[str, object]) -> bytes | None:
    """Read the raw body, decoding API Gateway's base64 when it applied it.

    Args:
        event: The API Gateway event.

    Returns:
        The body, empty when there is none, or None when it cannot be decoded.
    """
    raw = event.get("body")
    if raw is None:
        return b""
    if not isinstance(raw, str):
        return None
    if event.get("isBase64Encoded") is True:
        try:
            return base64.b64decode(raw, validate=True)
        except (binascii.Error, ValueError):
            return None
    return raw.encode()


def _mapping(value: object) -> Mapping[str, object]:
    """Treat a value as an object, or an empty one when it is not.

    Args:
        value: The value.

    Returns:
        The object.
    """
    return cast("dict[str, object]", value) if isinstance(value, dict) else {}


def _answer(status: HTTPStatus, message: str, *, queued: int | None = None) -> Response:
    """Build a JSON response.

    Args:
        status: The HTTP status.
        message: A short, fixed description that reveals nothing about secrets.
        queued: How many changes were queued, on success.

    Returns:
        The response.
    """
    body: dict[str, object] = {"message": message}
    if queued is not None:
        body["queued"] = queued
    return {
        "statusCode": status.value,
        "headers": {"content-type": "application/json"},
        "body": json.dumps(body),
    }

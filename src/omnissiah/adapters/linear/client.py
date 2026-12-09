"""A minimal async client for Linear's GraphQL API that honors its rate limits."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping
from enum import StrEnum
from http import HTTPStatus
from typing import TYPE_CHECKING, Final

import httpx

from omnissiah.adapters.linear.parse import LinearResponseError, as_list, as_object
from omnissiah.observability import SpanName, api_span

if TYPE_CHECKING:
    from omnissiah.core.models import Secret

LINEAR_API_URL: Final = "https://api.linear.app/graphql"
RATE_LIMITED_CODE: Final = "RATELIMITED"
NOT_FOUND_CODES: Final = frozenset({"ENTITY_NOT_FOUND", "NOT_FOUND"})
DEFAULT_TIMEOUT_SECONDS: Final = 30.0
MAX_BACKOFF_SECONDS: Final = 60.0

type Sleep = Callable[[float], Awaitable[None]]
type Clock = Callable[[], float]


class LinearTokenKind(StrEnum):
    """How a Linear credential is presented in the Authorization header."""

    OAUTH = "oauth"
    API_KEY = "api_key"


class LinearError(Exception):
    """A request to Linear failed."""


class LinearNotFoundError(LinearError, KeyError):
    """Linear has no entity with the requested identifier."""

    def __str__(self) -> str:
        """Return the message without KeyError's quoting.

        Returns:
            The error message.
        """
        return str(self.args[0]) if self.args else "not found"


class LinearRateLimitedError(LinearError):
    """Linear kept rate limiting the request after every retry.

    Attributes:
        retry_after: The seconds Linear last asked the caller to wait.
    """

    def __init__(self, retry_after: float) -> None:
        """Record how long Linear asked the caller to wait.

        Args:
            retry_after: The seconds Linear last asked the caller to wait.
        """
        super().__init__(f"Linear rate limited the request; retry after {retry_after:.0f}s")
        self.retry_after = retry_after


class LinearClient:
    """Posts GraphQL operations to Linear and returns their `data` object.

    Rate-limited requests are retried after the delay Linear asks for, up to a bound.
    The credential is sent only in the Authorization header and never appears in an
    error message.
    """

    def __init__(  # noqa: PLR0913
        self,
        token: Secret,
        *,
        token_kind: LinearTokenKind = LinearTokenKind.OAUTH,
        http: httpx.AsyncClient | None = None,
        endpoint: str = LINEAR_API_URL,
        max_retries: int = 3,
        sleep: Sleep = asyncio.sleep,
        clock: Clock = time.time,
    ) -> None:
        """Create a client.

        Args:
            token: The OAuth access token or personal API key.
            token_kind: Whether the token is an OAuth token, sent as a bearer token, or a
                personal API key, sent bare.
            http: The HTTP client to send requests with, or None for a new one.
            endpoint: The GraphQL endpoint.
            max_retries: How many times to retry a rate-limited request.
            sleep: Waits the given number of seconds before a retry.
            clock: Returns the current Unix time in seconds.
        """
        self._token = token
        self._token_kind = token_kind
        self._http = http or httpx.AsyncClient(timeout=DEFAULT_TIMEOUT_SECONDS)
        self._endpoint = endpoint
        self._max_retries = max_retries
        self._sleep = sleep
        self._clock = clock

    async def aclose(self) -> None:
        """Close the underlying HTTP client."""
        await self._http.aclose()

    async def execute(
        self, operation: str, query: str, variables: Mapping[str, object] | None = None
    ) -> Mapping[str, object]:
        """Run a GraphQL operation.

        Args:
            operation: The operation's name, as declared in the query.
            query: The GraphQL document.
            variables: The operation's variables.

        Returns:
            The response's `data` object.

        Raises:
            LinearNotFoundError: If Linear reports that a referenced entity does not exist.
            LinearRateLimitedError: If Linear still rate limits after every retry.
            LinearError: If the request fails for any other reason.
        """
        payload = {"operationName": operation, "query": query, "variables": dict(variables or {})}
        attempt = 0
        while True:
            try:
                with api_span(SpanName.TRACKER_API):
                    response = await self._http.post(
                        self._endpoint, json=payload, headers=self._headers()
                    )
            except httpx.HTTPError as error:
                msg = f"Linear {operation} request failed: {type(error).__name__}"
                raise LinearError(msg) from error
            body = _json_body(response)
            if _is_rate_limited(response, body):
                delay = self._retry_delay(response, attempt)
                if attempt >= self._max_retries:
                    raise LinearRateLimitedError(delay)
                attempt += 1
                await self._sleep(delay)
                continue
            return _data(operation, response, body)

    async def put_file(self, url: str, data: bytes, headers: Mapping[str, str]) -> None:
        """Upload bytes to a signed upload URL that `fileUpload` returned.

        The URL carries its own signature, so the request sends the given headers and
        never the Linear credential.

        Args:
            url: The signed upload URL.
            data: The bytes to store.
            headers: The headers to send, including those Linear signed into the URL.

        Raises:
            LinearError: If the upload fails.
        """
        try:
            response = await self._http.put(url, content=data, headers=dict(headers))
        except httpx.HTTPError as error:
            msg = f"Linear file upload failed: {type(error).__name__}"
            raise LinearError(msg) from error
        if response.is_error:
            msg = f"Linear file upload answered {response.status_code}"
            raise LinearError(msg)

    def _headers(self) -> dict[str, str]:
        """Build the request headers.

        Returns:
            The headers, including the Authorization header.
        """
        secret = self._token.reveal()
        authorization = (
            secret if self._token_kind is LinearTokenKind.API_KEY else f"Bearer {secret}"
        )
        return {"Authorization": authorization, "Content-Type": "application/json"}

    def _retry_delay(self, response: httpx.Response, attempt: int) -> float:
        """Work out how long to wait before retrying a rate-limited request.

        Args:
            response: The rate-limited response.
            attempt: How many retries have already been made.

        Returns:
            Linear's Retry-After value, else the time until its reset header, else an
            exponential backoff, capped at a minute.
        """
        retry_after = _float_header(response, "Retry-After")
        if retry_after is not None:
            return min(max(retry_after, 0.0), MAX_BACKOFF_SECONDS)
        reset_ms = _float_header(response, "X-RateLimit-Requests-Reset")
        if reset_ms is not None:
            return min(max(reset_ms / 1000 - self._clock(), 0.0), MAX_BACKOFF_SECONDS)
        return min(float(2**attempt), MAX_BACKOFF_SECONDS)


def _float_header(response: httpx.Response, name: str) -> float | None:
    """Read a numeric response header.

    Args:
        response: The response to read.
        name: The header's name.

    Returns:
        The header's value, or None if it is missing or not a number.
    """
    raw = response.headers.get(name)
    if raw is None:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _json_body(response: httpx.Response) -> Mapping[str, object] | None:
    """Decode a response body as a JSON object.

    Args:
        response: The response to decode.

    Returns:
        The body, or None if it is not a JSON object.
    """
    try:
        decoded: object = response.json()
    except ValueError:
        return None
    try:
        return as_object(decoded, "response")
    except LinearResponseError:
        return None


def _error_codes(body: Mapping[str, object] | None) -> list[tuple[str, str]]:
    """List the code and message of each GraphQL error in a response body.

    Args:
        body: The decoded response body.

    Returns:
        A (code, message) pair per error, with empty strings for missing parts.
    """
    if body is None or body.get("errors") is None:
        return []
    pairs: list[tuple[str, str]] = []
    for raw in as_list(body.get("errors"), "errors"):
        error = as_object(raw, "error")
        message = error.get("message")
        extensions = error.get("extensions")
        code = as_object(extensions, "extensions").get("code") if extensions is not None else None
        pairs.append(
            (code if isinstance(code, str) else "", message if isinstance(message, str) else "")
        )
    return pairs


def _is_rate_limited(response: httpx.Response, body: Mapping[str, object] | None) -> bool:
    """Report whether Linear rate limited a request.

    Args:
        response: The response.
        body: The decoded response body.

    Returns:
        True for HTTP 429 or a RATELIMITED GraphQL error.
    """
    if response.status_code == HTTPStatus.TOO_MANY_REQUESTS:
        return True
    return any(code == RATE_LIMITED_CODE for code, _ in _error_codes(body))


def _data(
    operation: str, response: httpx.Response, body: Mapping[str, object] | None
) -> Mapping[str, object]:
    """Extract the data object from a response that was not rate limited.

    Args:
        operation: The operation's name, for error messages.
        response: The response.
        body: The decoded response body.

    Returns:
        The response's `data` object.

    Raises:
        LinearNotFoundError: If Linear reports that a referenced entity does not exist.
        LinearError: If the response carries errors or no data.
    """
    errors = _error_codes(body)
    for code, message in errors:
        if code in NOT_FOUND_CODES or "not found" in message.lower():
            msg = f"Linear {operation}: {message or code}"
            raise LinearNotFoundError(msg)
    if errors:
        summary = "; ".join(message or code for code, message in errors)
        msg = f"Linear {operation} failed: {summary}"
        raise LinearError(msg)
    if not response.is_success:
        msg = f"Linear {operation} failed with HTTP {response.status_code}"
        raise LinearError(msg)
    if body is None or body.get("data") is None:
        msg = f"Linear {operation} returned no data"
        raise LinearError(msg)
    return as_object(body.get("data"), "data")

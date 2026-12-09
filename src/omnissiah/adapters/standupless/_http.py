"""The authenticated HTTP client that the Standupless tracker and poller share.

The API key is resolved from a `CredentialProvider` before every request, so a rotated
key is picked up without a restart. It travels only in the request's `Authorization`
header and never appears in a log, error or repr.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from http import HTTPStatus
from typing import TYPE_CHECKING
from urllib.parse import quote

import httpx

from omnissiah.adapters.standupless._wire import (
    JsonObject,
    StanduplessAPIError,
    StanduplessError,
    as_object,
    error_code,
    objects,
    optional_string,
)
from omnissiah.observability import SpanName, api_span

if TYPE_CHECKING:
    from collections.abc import Mapping

    from omnissiah.core.interfaces import CredentialProvider

type QueryValue = str | int | bool | list[str]
type Query = Mapping[str, QueryValue]


class MissingCredentialError(StanduplessError):
    """The credential provider returned no Standupless API key."""


class StanduplessRateLimitError(StanduplessAPIError):
    """The API answered 429 Too Many Requests.

    Attributes:
        retry_after: How long the API asked the client to wait, from a `Retry-After`
            header given in seconds, or None.
        retry_at: When the API said the client may retry, from a `Retry-After` header
            given as an HTTP date, or None.
    """

    def __init__(
        self,
        error_code: str | None,
        message: str,
        *,
        retry_after: timedelta | None = None,
        retry_at: datetime | None = None,
    ) -> None:
        """Describe a rate-limited request.

        Args:
            error_code: The `error_code` from the API's error envelope, if any.
            message: A human-readable description of the failure.
            retry_after: The wait the API asked for, if it gave one in seconds.
            retry_at: The time the API named, if it gave one as an HTTP date.
        """
        super().__init__(HTTPStatus.TOO_MANY_REQUESTS, error_code, message)
        self.retry_after = retry_after
        self.retry_at = retry_at


class StanduplessHttp:
    """Sends authenticated requests to one Standupless workspace's API.

    Attributes:
        workspace_path: The path of the workspace's API, under the base URL.
    """

    def __init__(
        self,
        api_url: str,
        workspace_id: str,
        credentials: CredentialProvider,
        *,
        timeout_seconds: float,
    ) -> None:
        """Create a client for one workspace.

        Args:
            api_url: The API's base URL.
            workspace_id: The workspace the API key belongs to.
            credentials: Resolves the Standupless API key before every request.
            timeout_seconds: The timeout applied to every request.
        """
        self._credentials = credentials
        self._client = httpx.AsyncClient(base_url=api_url, timeout=timeout_seconds)
        self.workspace_path = f"/api/workspaces/{quote(workspace_id, safe='')}"

    async def aclose(self) -> None:
        """Release the client's HTTP connections."""
        await self._client.aclose()

    async def pages(self, path: str, field: str, query: Query) -> list[JsonObject]:
        """Read every page of a cursor-paged listing.

        Args:
            path: The listing's path.
            field: The field that holds each page's items.
            query: The query parameters for every page.

        Returns:
            The items of every page, in order.
        """
        items: list[JsonObject] = []
        cursor: str | None = None
        while True:
            params: dict[str, QueryValue] = dict(query)
            if cursor is not None:
                params["cursor"] = cursor
            body = await self.request("GET", path, params=params, missing=path)
            items.extend(objects(body, field))
            cursor = optional_string(body, "next_cursor")
            if cursor is None:
                return items

    async def request(
        self,
        method: str,
        path: str,
        *,
        missing: str,
        params: Query | None = None,
        json: JsonObject | None = None,
    ) -> JsonObject:
        """Send an authenticated request and decode its JSON object body.

        Args:
            method: The HTTP method.
            path: The path under the API's base URL.
            missing: What to name in the `KeyError` when the API answers 404.
            params: The query parameters, if any.
            json: The JSON body, if any.

        Returns:
            The response's JSON object.

        Raises:
            KeyError: If the API answers 404.
            MissingCredentialError: If the credential provider returns no key.
            StanduplessRateLimitError: If the API answers 429.
            StanduplessAPIError: If the API answers any other non-success status.
        """
        secret = await self._credentials.resolve()
        if secret is None:
            msg = "the credential provider returned no Standupless API key"
            raise MissingCredentialError(msg)
        with api_span(SpanName.TRACKER_API):
            response = await self._client.request(
                method,
                path,
                params=encode_query(params) if params else None,
                json=json,
                headers={"Authorization": f"Bearer {secret.reveal()}"},
            )
        if response.status_code == HTTPStatus.NOT_FOUND:
            raise KeyError(missing)
        if response.is_error:
            code = error_code(_decode(response))
            msg = f"Standupless answered {method} {path} with {response.status_code}"
            if code:
                msg = f"{msg} ({code})"
            if response.status_code == HTTPStatus.TOO_MANY_REQUESTS:
                retry_after, retry_at = parse_retry_after(response.headers.get("Retry-After"))
                raise StanduplessRateLimitError(
                    code, msg, retry_after=retry_after, retry_at=retry_at
                )
            raise StanduplessAPIError(response.status_code, code, msg)
        return as_object(_decode(response), f"the body of {method} {path}")

    async def put_object(self, url: str, data: bytes, headers: Mapping[str, str]) -> None:
        """Upload bytes to a presigned URL, without the API key.

        The URL carries its own signature, so the request sends exactly the headers the
        API signed into it and no `Authorization` header.

        Args:
            url: The presigned URL.
            data: The bytes to store.
            headers: The headers the URL was signed with.

        Raises:
            StanduplessAPIError: If the storage service refuses the upload.
        """
        response = await self._client.put(url, content=data, headers=dict(headers))
        if response.is_error:
            msg = f"the attachment store answered PUT with {response.status_code}"
            raise StanduplessAPIError(response.status_code, None, msg)


def parse_retry_after(value: str | None) -> tuple[timedelta | None, datetime | None]:
    """Parse a `Retry-After` header.

    Args:
        value: The header's value, or None when the response had none.

    Returns:
        The wait it asks for when given in seconds, and the time it names when given as
        an HTTP date. Both are None when the header is missing or unreadable.
    """
    if value is None:
        return None, None
    text = value.strip()
    if text.isdigit():
        return timedelta(seconds=int(text)), None
    try:
        moment = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None, None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return None, moment


def encode_query(params: Query) -> tuple[tuple[str, str], ...]:
    """Encode query parameters, repeating a key once per value of a list.

    Args:
        params: The parameters to encode.

    Returns:
        The parameters as key and value pairs.
    """
    pairs: list[tuple[str, str]] = []
    for name, value in params.items():
        if isinstance(value, list):
            pairs.extend((name, item) for item in value)
        elif isinstance(value, bool):
            pairs.append((name, "true" if value else "false"))
        else:
            pairs.append((name, str(value)))
    return tuple(pairs)


def _decode(response: httpx.Response) -> object:
    """Decode a response body as JSON, or None when it is not JSON.

    Args:
        response: The response to decode.

    Returns:
        The decoded body, or None.
    """
    try:
        decoded: object = response.json()
    except ValueError:
        return None
    return decoded

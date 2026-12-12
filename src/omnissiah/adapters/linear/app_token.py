"""Mint a Linear app-actor access token with the OAuth client credentials grant.

A client-credentials token acts as the app actor, lasts 30 days and has no refresh
token, so each caller mints a fresh one instead of storing and rotating a refresh token.
Linear replaces an app's existing app-actor credentials when a grant asks for a
different scope set, so callers should keep to `APP_ACTOR_SCOPES`, and a consumer that
needs a different set, such as the e2e suite, mints from its own OAuth app. Mints with the
same scope set coexist. A long-running caller
authenticates through `AppActorAuth`, which mints again before the token expires and
once whenever Linear rejects it.
"""

from __future__ import annotations

import asyncio
import time
from http import HTTPStatus
from typing import TYPE_CHECKING, Final

import httpx

from omnissiah.adapters.linear.client import DEFAULT_TIMEOUT_SECONDS, LinearError
from omnissiah.adapters.linear.parse import LinearResponseError, as_list, as_object
from omnissiah.core.models import Secret

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Generator, Mapping

LINEAR_OAUTH_URL: Final = "https://api.linear.app/oauth/token"
APP_ACTOR_SCOPES: Final = (
    "read",
    "write",
    "app:assignable",
    "app:mentionable",
    "initiative:read",
    "initiative:write",
)
TOKEN_MAX_AGE_SECONDS: Final = 29 * 24 * 60 * 60
AUTHENTICATION_ERROR: Final = "AUTHENTICATION_ERROR"


class LinearTokenError(LinearError):
    """Linear refused to mint an access token, or answered with something unusable."""


async def mint_app_token(
    client_id: str,
    client_secret: Secret,
    *,
    scopes: tuple[str, ...] = APP_ACTOR_SCOPES,
    http: httpx.AsyncClient | None = None,
    endpoint: str = LINEAR_OAUTH_URL,
) -> Secret:
    """Mint an app-actor access token for a Linear OAuth app.

    The client secret is sent only in the Authorization header, and neither it nor the
    minted token appears in an error message.

    Args:
        client_id: The OAuth app's client ID.
        client_secret: The OAuth app's client secret.
        scopes: The scopes to grant the token.
        http: The HTTP client to send the request with, or None for a new one.
        endpoint: Linear's OAuth token endpoint.

    Returns:
        The access token.

    Raises:
        LinearTokenError: If the request fails, Linear refuses the grant, or the
            response carries no access token.
    """
    owned = http is None
    client = http or httpx.AsyncClient(timeout=DEFAULT_TIMEOUT_SECONDS)
    try:
        response = await client.post(
            endpoint,
            data={"grant_type": "client_credentials", "scope": ",".join(scopes)},
            auth=httpx.BasicAuth(client_id, client_secret.reveal()),
        )
    except httpx.HTTPError as error:
        msg = f"Linear token request failed: {type(error).__name__}"
        raise LinearTokenError(msg) from None
    finally:
        if owned:
            await client.aclose()
    return _access_token(response)


def _access_token(response: httpx.Response) -> Secret:
    """Read the access token out of a token endpoint response.

    Args:
        response: The token endpoint's response.

    Returns:
        The access token.

    Raises:
        LinearTokenError: If the response is an error or carries no access token.
    """
    fields: Mapping[str, object]
    try:
        fields = as_object(response.json(), "the token response")
    except (ValueError, LinearResponseError):
        fields = {}
    if response.status_code != HTTPStatus.OK:
        code = fields.get("error")
        reason = code if isinstance(code, str) else "no error code"
        msg = f"Linear refused the client credentials grant ({response.status_code}: {reason})"
        raise LinearTokenError(msg)
    token = fields.get("access_token")
    if not isinstance(token, str) or not token:
        msg = "Linear's token response carried no access token"
        raise LinearTokenError(msg)
    return Secret(token)


class AppActorAuth(httpx.Auth):
    """Authenticates requests to Linear as the app actor, minting its token as needed.

    The token is minted on first use, again once it is older than `max_age_seconds`, and
    again once when Linear rejects a request as unauthenticated, after which the request
    is retried with the new token. Only async clients are supported.
    """

    def __init__(  # noqa: PLR0913
        self,
        client_id: str,
        client_secret: Secret,
        *,
        http: httpx.AsyncClient,
        endpoint: str = LINEAR_OAUTH_URL,
        max_age_seconds: float = TOKEN_MAX_AGE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        on_mint: Callable[[Secret], None] | None = None,
    ) -> None:
        """Configure the minting.

        Args:
            client_id: The OAuth app's client ID.
            client_secret: The OAuth app's client secret.
            http: The HTTP client to mint with. It must not itself use this auth.
            endpoint: Linear's OAuth token endpoint.
            max_age_seconds: How old a token may get before it is minted again.
            clock: Returns a monotonic time in seconds.
            on_mint: Called with each newly minted token, such as to redact it.
        """
        self._client_id = client_id
        self._client_secret = client_secret
        self._http = http
        self._endpoint = endpoint
        self._max_age = max_age_seconds
        self._clock = clock
        self._on_mint = on_mint
        self._token: Secret | None = None
        self._minted_at = 0.0
        self._lock = asyncio.Lock()

    async def token(self) -> Secret:
        """Return the current token, minting one if there is none or it is too old.

        Returns:
            The access token.

        Raises:
            LinearTokenError: If Linear refuses to mint a token.
        """
        async with self._lock:
            if self._token is None or self._clock() - self._minted_at >= self._max_age:
                return await self._mint()
            return self._token

    async def renew(self, rejected: Secret) -> Secret:
        """Mint a new token in place of one Linear rejected, unless that already happened.

        Args:
            rejected: The token Linear rejected.

        Returns:
            The access token.

        Raises:
            LinearTokenError: If Linear refuses to mint a token.
        """
        async with self._lock:
            if self._token is None or self._token.reveal() == rejected.reveal():
                return await self._mint()
            return self._token

    async def _mint(self) -> Secret:
        """Mint a token and record when.

        Returns:
            The new access token.

        Raises:
            LinearTokenError: If Linear refuses to mint a token.
        """
        token = await mint_app_token(
            self._client_id, self._client_secret, http=self._http, endpoint=self._endpoint
        )
        if self._on_mint is not None:
            self._on_mint(token)
        self._token = token
        self._minted_at = self._clock()
        return token

    def sync_auth_flow(
        self,
        request: httpx.Request,  # noqa: ARG002
    ) -> Generator[httpx.Request, httpx.Response]:
        """Refuse synchronous clients, which cannot mint without blocking.

        Args:
            request: The request.

        Raises:
            TypeError: Always.
        """
        msg = "AppActorAuth needs an httpx.AsyncClient"
        raise TypeError(msg)

    async def async_auth_flow(
        self, request: httpx.Request
    ) -> AsyncGenerator[httpx.Request, httpx.Response]:
        """Send a request with the app actor's token, renewing it once if rejected.

        Args:
            request: The request.

        Yields:
            The request, and once more after a rejection with a renewed token.
        """
        token = await self.token()
        request.headers["Authorization"] = f"Bearer {token.reveal()}"
        response = yield request
        await response.aread()
        if not _unauthenticated(response):
            return
        token = await self.renew(token)
        request.headers["Authorization"] = f"Bearer {token.reveal()}"
        yield request


def _unauthenticated(response: httpx.Response) -> bool:
    """Report whether Linear rejected a request's credential.

    Linear answers a GraphQL request with a bad token either with a 401 or with an error
    whose extension code is `AUTHENTICATION_ERROR`.

    Args:
        response: Linear's response, already read.

    Returns:
        True if the credential was rejected.
    """
    if response.status_code == HTTPStatus.UNAUTHORIZED:
        return True
    try:
        errors = as_list(as_object(response.json(), "the response").get("errors", []), "errors")
        codes = [
            as_object(as_object(error, "an error").get("extensions", {}), "extensions").get("code")
            for error in errors
        ]
    except (ValueError, LinearResponseError):
        return False
    return AUTHENTICATION_ERROR in codes

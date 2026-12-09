"""Mint a Linear app-actor access token with the OAuth client credentials grant.

A client-credentials token acts as the app actor, lasts 30 days and has no refresh
token, so each caller mints a fresh one instead of storing and rotating a refresh token.
Linear replaces an app's existing app-actor credentials when a grant asks for a
different scope set, so callers should keep to `APP_ACTOR_SCOPES`.
"""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING, Final

import httpx

from omnissiah.adapters.linear.client import DEFAULT_TIMEOUT_SECONDS, LinearError
from omnissiah.adapters.linear.parse import LinearResponseError, as_object
from omnissiah.core.models import Secret

if TYPE_CHECKING:
    from collections.abc import Mapping

LINEAR_OAUTH_URL: Final = "https://api.linear.app/oauth/token"
APP_ACTOR_SCOPES: Final = ("read", "write", "app:assignable", "app:mentionable", "initiative:read")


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

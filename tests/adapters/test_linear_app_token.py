"""Tests for minting a Linear app-actor token against a token endpoint served by respx."""

from __future__ import annotations

import base64
from urllib.parse import parse_qs

import httpx
import pytest
import respx

from omnissiah.adapters.linear.app_token import (
    APP_ACTOR_SCOPES,
    LINEAR_OAUTH_URL,
    LinearTokenError,
    mint_app_token,
)
from omnissiah.core.models import Secret

pytestmark = [pytest.mark.anyio, pytest.mark.component]

CLIENT_ID = "client-id-1"
CLIENT_SECRET = "client-secret-value"  # noqa: S105
ACCESS_TOKEN = "lin_oauth_minted_token_value"  # noqa: S105


async def test_mints_an_app_actor_token_with_the_client_credentials_grant() -> None:
    """The grant posts the app-actor scopes with the client authenticated by basic auth."""
    with respx.mock(assert_all_called=True) as router:
        route = router.post(LINEAR_OAUTH_URL).respond(
            200, json={"access_token": ACCESS_TOKEN, "token_type": "Bearer", "expires_in": 2591999}
        )
        token = await mint_app_token(CLIENT_ID, Secret(CLIENT_SECRET))

    assert token.reveal() == ACCESS_TOKEN
    request = route.calls.last.request
    form = parse_qs(request.content.decode())
    assert form == {"grant_type": ["client_credentials"], "scope": [",".join(APP_ACTOR_SCOPES)]}
    expected = base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
    assert request.headers["Authorization"] == f"Basic {expected}"


async def test_uses_the_given_client_and_scopes() -> None:
    """A caller-supplied HTTP client and scope set are used and the client is left open."""
    with respx.mock(assert_all_called=True) as router:
        route = router.post(LINEAR_OAUTH_URL).respond(200, json={"access_token": ACCESS_TOKEN})
        async with httpx.AsyncClient() as http:
            await mint_app_token(CLIENT_ID, Secret(CLIENT_SECRET), scopes=("read",), http=http)
            assert not http.is_closed

    assert parse_qs(route.calls.last.request.content.decode())["scope"] == ["read"]


async def test_a_refused_grant_names_linears_error_code_but_no_secret() -> None:
    """A refusal reports Linear's error code and never the client secret."""
    with respx.mock() as router:
        router.post(LINEAR_OAUTH_URL).respond(
            400,
            json={
                "error": "unauthorized_client",
                "error_description": "Client does not support the client_credentials grant type",
            },
        )
        with pytest.raises(LinearTokenError, match="400: unauthorized_client") as caught:
            await mint_app_token(CLIENT_ID, Secret(CLIENT_SECRET))

    assert CLIENT_SECRET not in str(caught.value)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(502, text="bad gateway"),
        httpx.Response(500, json=["not", "an", "object"]),
    ],
)
async def test_a_refusal_without_an_error_code_still_raises(response: httpx.Response) -> None:
    """An error response that is not a JSON object is reported without an error code."""
    with respx.mock() as router:
        router.post(LINEAR_OAUTH_URL).mock(return_value=response)
        with pytest.raises(LinearTokenError, match="no error code"):
            await mint_app_token(CLIENT_ID, Secret(CLIENT_SECRET))


@pytest.mark.parametrize("body", [{}, {"access_token": ""}, {"access_token": 7}])
async def test_a_response_without_an_access_token_raises(body: dict[str, object]) -> None:
    """A successful response that carries no usable access token is an error."""
    with respx.mock() as router:
        router.post(LINEAR_OAUTH_URL).respond(200, json=body)
        with pytest.raises(LinearTokenError, match="no access token"):
            await mint_app_token(CLIENT_ID, Secret(CLIENT_SECRET))


async def test_a_transport_failure_raises_without_the_secret() -> None:
    """A network failure becomes a token error that names only the failure's type."""
    with respx.mock() as router:
        router.post(LINEAR_OAUTH_URL).mock(side_effect=httpx.ConnectError(CLIENT_SECRET))
        with pytest.raises(LinearTokenError, match="ConnectError") as caught:
            await mint_app_token(CLIENT_ID, Secret(CLIENT_SECRET))

    assert CLIENT_SECRET not in str(caught.value)
    assert caught.value.__cause__ is None

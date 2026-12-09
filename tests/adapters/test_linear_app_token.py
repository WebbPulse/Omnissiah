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
    AppActorAuth,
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


GRAPHQL = "https://api.linear.app/graphql"
SECOND_TOKEN = "lin_oauth_second_token_value"  # noqa: S105
UNAUTHENTICATED = {
    "errors": [
        {"message": "Authentication required", "extensions": {"code": "AUTHENTICATION_ERROR"}}
    ]
}


class _Clock:
    """A monotonic clock the test moves by hand."""

    def __init__(self) -> None:
        """Start at zero."""
        self.now = 0.0

    def __call__(self) -> float:
        """Read the time.

        Returns:
            The current time in seconds.
        """
        return self.now


def _minting(router: respx.MockRouter) -> respx.Route:
    """Serve a first and then a second minted token.

    Args:
        router: The respx router.

    Returns:
        The token endpoint's route.
    """
    return router.post(LINEAR_OAUTH_URL).mock(
        side_effect=[
            httpx.Response(200, json={"access_token": ACCESS_TOKEN}),
            httpx.Response(200, json={"access_token": SECOND_TOKEN}),
        ]
    )


def _api(router: respx.MockRouter, *responses: httpx.Response) -> tuple[respx.Route, list[str]]:
    """Serve the GraphQL endpoint, recording each request's Authorization header.

    Args:
        router: The respx router.
        responses: The responses to give in order; the last repeats once they run out.

    Returns:
        The route, and the headers it has seen so far.
    """
    seen: list[str] = []
    remaining = list(responses)

    def answer(request: httpx.Request) -> httpx.Response:
        """Record the request's credential and answer it.

        Args:
            request: The request.

        Returns:
            The next response.
        """
        seen.append(request.headers["Authorization"])
        return remaining.pop(0) if len(remaining) > 1 else remaining[0]

    return router.post(GRAPHQL).mock(side_effect=answer), seen


async def test_app_actor_auth_mints_once_and_reuses_the_token() -> None:
    """Requests share one minted token, sent as a bearer token, and each is redacted once."""
    minted: list[str] = []
    with respx.mock(assert_all_called=True) as router:
        mint = _minting(router)
        _, seen = _api(router, httpx.Response(200, json={"data": {}}))
        async with httpx.AsyncClient() as minting:
            auth = AppActorAuth(
                CLIENT_ID,
                Secret(CLIENT_SECRET),
                http=minting,
                on_mint=lambda token: minted.append(token.reveal()),
            )
            async with httpx.AsyncClient(auth=auth) as http:
                await http.post(GRAPHQL, json={})
                await http.post(GRAPHQL, json={})

    assert mint.call_count == 1
    assert seen == [f"Bearer {ACCESS_TOKEN}"] * 2
    assert minted == [ACCESS_TOKEN]


async def test_app_actor_auth_mints_again_before_the_token_expires() -> None:
    """A token older than the maximum age is replaced before the next request."""
    clock = _Clock()
    with respx.mock(assert_all_called=True) as router:
        mint = _minting(router)
        _, seen = _api(router, httpx.Response(200, json={"data": {}}))
        async with httpx.AsyncClient() as minting:
            auth = AppActorAuth(
                CLIENT_ID, Secret(CLIENT_SECRET), http=minting, max_age_seconds=60, clock=clock
            )
            async with httpx.AsyncClient(auth=auth) as http:
                await http.post(GRAPHQL, json={})
                clock.now = 60
                await http.post(GRAPHQL, json={})

    assert mint.call_count == 2
    assert seen == [f"Bearer {ACCESS_TOKEN}", f"Bearer {SECOND_TOKEN}"]


@pytest.mark.parametrize(
    "rejection",
    [httpx.Response(401), httpx.Response(400, json=UNAUTHENTICATED)],
    ids=["status", "graphql-error"],
)
async def test_app_actor_auth_renews_a_rejected_token_once_and_retries(
    rejection: httpx.Response,
) -> None:
    """A rejected request is retried once with a newly minted token."""
    with respx.mock(assert_all_called=True) as router:
        mint = _minting(router)
        _, seen = _api(router, rejection, httpx.Response(200, json={"data": {"ok": True}}))
        async with httpx.AsyncClient() as minting:
            auth = AppActorAuth(CLIENT_ID, Secret(CLIENT_SECRET), http=minting)
            async with httpx.AsyncClient(auth=auth) as http:
                response = await http.post(GRAPHQL, json={})

    assert response.json() == {"data": {"ok": True}}
    assert mint.call_count == 2
    assert seen == [f"Bearer {ACCESS_TOKEN}", f"Bearer {SECOND_TOKEN}"]


async def test_app_actor_auth_gives_up_after_one_renewal() -> None:
    """A request rejected again after renewal returns the rejection instead of looping."""
    with respx.mock(assert_all_called=True) as router:
        mint = _minting(router)
        api, _ = _api(router, httpx.Response(401))
        async with httpx.AsyncClient() as minting:
            auth = AppActorAuth(CLIENT_ID, Secret(CLIENT_SECRET), http=minting)
            async with httpx.AsyncClient(auth=auth) as http:
                response = await http.post(GRAPHQL, json={})

    assert response.status_code == 401
    assert mint.call_count == 2
    assert api.call_count == 2


def test_app_actor_auth_refuses_a_synchronous_client() -> None:
    """A synchronous client cannot mint without blocking, so the auth refuses it."""
    auth = AppActorAuth(CLIENT_ID, Secret(CLIENT_SECRET), http=httpx.AsyncClient())
    with httpx.Client(auth=auth) as http, pytest.raises(TypeError):
        http.get(GRAPHQL)

"""Tests for the e2e Linear app actor and the delegator app that summons it."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final
from urllib.parse import parse_qs

import httpx
import pytest

from omnissiah.adapters.linear import LinearClient
from omnissiah.adapters.linear.app_token import APP_ACTOR_SCOPES
from omnissiah.adapters.linear.parse import as_object
from omnissiah.core import IssueKey
from omnissiah.core.models import Secret
from tests.e2e.live import (
    LINEAR_DELEGATOR_CLIENT_ID,
    LINEAR_DELEGATOR_CLIENT_SECRET,
    LINEAR_E2E_APP_NAME,
    LINEAR_E2E_APP_USER_ID,
    LINEAR_E2E_DELEGATOR_APP_NAME,
    LINEAR_E2E_SCOPES,
    foreign_app_problem,
    linear_delegator,
)
from tests.e2e.tenant_api import linear_delegate

PRODUCT_APP_USER_ID: Final = "00000000-0000-4000-8000-000000000000"
DELEGATOR_USER_ID: Final = "11111111-1111-4111-8111-111111111111"
E2E_WORKFLOW: Final = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "e2e.yml"
pytestmark = pytest.mark.anyio

DELEGATOR_ENVIRON: Final = {
    LINEAR_DELEGATOR_CLIENT_ID: "delegator-cid",
    LINEAR_DELEGATOR_CLIENT_SECRET: "delegator-secret",
}


def test_the_dedicated_e2e_app_actor_has_no_problem() -> None:
    """The e2e app's own app user is accepted."""
    viewer = {"id": LINEAR_E2E_APP_USER_ID, "displayName": "omnissiahci", "app": True}

    assert foreign_app_problem(viewer) is None


def test_another_apps_actor_is_named_as_a_shared_app() -> None:
    """Credentials for any other app are reported, naming the expected e2e app."""
    viewer = {"id": PRODUCT_APP_USER_ID, "displayName": "omnissiah", "app": True}

    problem = foreign_app_problem(viewer)

    assert problem is not None
    assert PRODUCT_APP_USER_ID in problem
    assert LINEAR_E2E_APP_NAME in problem
    assert "different scope set" in problem


def test_a_user_token_is_reported_as_not_an_app() -> None:
    """A token that acts as a person rather than an app is reported."""
    viewer = {"id": LINEAR_E2E_APP_USER_ID, "displayName": "tyler", "app": False}

    assert foreign_app_problem(viewer) == "the e2e Linear token does not act as an app"


@pytest.mark.parametrize(
    "environ",
    [
        {},
        {LINEAR_DELEGATOR_CLIENT_ID: "delegator-cid"},
        {LINEAR_DELEGATOR_CLIENT_SECRET: "delegator-secret"},
        {LINEAR_DELEGATOR_CLIENT_ID: "", LINEAR_DELEGATOR_CLIENT_SECRET: "delegator-secret"},
    ],
)
def test_a_missing_delegator_credential_fails_naming_both_secrets(
    environ: dict[str, str],
) -> None:
    """Without both delegator credentials the scenario fails rather than self-delegating."""
    with pytest.raises(AssertionError) as raised:
        linear_delegator(environ)

    message = str(raised.value)
    assert LINEAR_DELEGATOR_CLIENT_ID in message
    assert LINEAR_DELEGATOR_CLIENT_SECRET in message
    assert LINEAR_E2E_DELEGATOR_APP_NAME in message


def test_the_delegator_reads_its_own_credentials() -> None:
    """Both delegator credentials configure the delegator app."""
    delegator = linear_delegator(DELEGATOR_ENVIRON)

    assert delegator.client_id == "delegator-cid"
    assert delegator.client_secret.reveal() == "delegator-secret"


async def test_every_delegator_mint_asks_for_exactly_read_and_write() -> None:
    """The delegator always mints with its own fixed scope set, never the agent's."""
    scopes: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        """Record the requested scope and grant a token.

        Args:
            request: The token request.

        Returns:
            A token response.
        """
        scopes.extend(parse_qs(request.content.decode())["scope"])
        return httpx.Response(200, json={"access_token": "delegator-token"})

    delegator = linear_delegator(DELEGATOR_ENVIRON)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        first = await delegator.token(http)
        second = await delegator.token(http)

    assert scopes == ["read,write", "read,write"]
    assert first.reveal() == second.reveal() == "delegator-token"
    assert ",".join(LINEAR_E2E_SCOPES) != "read,write"
    assert ",".join(APP_ACTOR_SCOPES) != "read,write"


@dataclass(slots=True)
class DelegationServer:
    """A Linear GraphQL API that answers the delegator's viewer and issue update.

    Attributes:
        viewer_id: The user the delegator's token acts as.
        errors: GraphQL errors to answer the issue update with, if any.
        success: The issue update's success flag.
        updates: The variables of every issue update received.
    """

    viewer_id: str
    errors: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    success: bool = True
    updates: list[Mapping[str, object]] = field(default_factory=list[Mapping[str, object]])

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Answer one GraphQL request.

        Args:
            request: The request.

        Returns:
            The response.
        """
        body = as_object(json.loads(request.content), "request")
        if body.get("operationName") == "E2eViewerId":
            return httpx.Response(200, json={"data": {"viewer": {"id": self.viewer_id}}})
        self.updates.append(as_object(body.get("variables"), "variables"))
        if self.errors:
            return httpx.Response(200, json={"data": None, "errors": self.errors})
        return httpx.Response(200, json={"data": {"issueUpdate": {"success": self.success}}})


async def _delegate(server: DelegationServer) -> None:
    """Delegate E2E-1 to the agent's app through a client backed by the server.

    Args:
        server: The fake Linear API.
    """
    http = httpx.AsyncClient(transport=httpx.MockTransport(server.handle))
    client = LinearClient(Secret("delegator-token"), http=http)
    try:
        await linear_delegate(client, IssueKey("E2E-1"), LINEAR_E2E_APP_USER_ID)
    finally:
        await client.aclose()


async def test_the_delegator_delegates_the_issue_to_the_agent_app_user() -> None:
    """The delegator sets the issue's delegate to the agent's app user, not to itself."""
    server = DelegationServer(viewer_id=DELEGATOR_USER_ID)

    await _delegate(server)

    assert server.updates == [{"id": "E2E-1", "delegate": LINEAR_E2E_APP_USER_ID}]


async def test_a_delegator_acting_as_the_agent_app_is_refused_before_any_update() -> None:
    """Credentials that would make the agent delegate to itself fail without an update."""
    server = DelegationServer(viewer_id=LINEAR_E2E_APP_USER_ID)

    with pytest.raises(AssertionError, match="different app"):
        await _delegate(server)

    assert server.updates == []


async def test_a_refused_delegation_names_the_team_membership_fix() -> None:
    """When Linear refuses the update, the failure says to add the delegator to the team."""
    server = DelegationServer(
        viewer_id=DELEGATOR_USER_ID,
        errors=[{"message": "Forbidden", "extensions": {"code": "FORBIDDEN"}}],
    )

    with pytest.raises(AssertionError) as raised:
        await _delegate(server)

    message = str(raised.value)
    assert LINEAR_E2E_DELEGATOR_APP_NAME in message
    assert "e2e team" in message


async def test_an_unsuccessful_delegation_names_the_team_membership_fix() -> None:
    """An update Linear reports as unsuccessful fails with the same fix."""
    server = DelegationServer(viewer_id=DELEGATOR_USER_ID, success=False)

    with pytest.raises(AssertionError, match=LINEAR_E2E_DELEGATOR_APP_NAME):
        await _delegate(server)


def test_the_e2e_workflow_passes_the_delegator_secrets() -> None:
    """The e2e job receives both delegator credentials from the e2e environment."""
    workflow = E2E_WORKFLOW.read_text()

    for name in (LINEAR_DELEGATOR_CLIENT_ID, LINEAR_DELEGATOR_CLIENT_SECRET):
        assert f"{name}: ${{{{ secrets.{name} }}}}" in workflow

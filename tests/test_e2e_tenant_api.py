"""Tests for the Standupless e2e tenant calls: the delegator, and the relations reader."""

from __future__ import annotations

import json
from typing import Final

import pytest
import respx

from omnissiah.core import IssueKey, RelationKind
from omnissiah.core.models import Secret
from tests.e2e.live import (
    STANDUPLESS_DELEGATOR_API_KEY,
    StanduplessTenant,
    standupless_delegator_key,
)
from tests.e2e.tenant_api import standupless_delegate, standupless_relations

pytestmark = pytest.mark.anyio

API: Final = "https://api.staging.example.test"
AGENT_ID: Final = "user-agent"
PERSON_ID: Final = "user-person"
ISSUE_PATH: Final = "/api/workspaces/ws-e2e/issues/issue-1"
TENANT: Final = StanduplessTenant(API, "ws-e2e", "team-e2e", Secret("agent-key"))
KEY: Final = IssueKey("OMNI-1")


def _workspace(api: respx.MockRouter, me: str, patched: int = 200) -> respx.Route:
    """Serve the delegator's identity, the issue, and its patch.

    Args:
        api: The mock router.
        me: The user id the delegator's key acts as.
        patched: The status the issue patch answers with.

    Returns:
        The issue patch route.
    """
    api.get("/api/users/me").respond(json={"id": me, "display_name": "someone"})
    api.get("/api/workspaces/ws-e2e/issues/by-key/OMNI-1").respond(
        json={"id": "issue-1", "key": "OMNI-1"}
    )
    return api.patch(ISSUE_PATH).respond(patched, json={})


def test_the_delegator_key_is_read_from_its_own_variable() -> None:
    """The delegator's key comes from its own variable, never the agent's."""
    key = standupless_delegator_key({STANDUPLESS_DELEGATOR_API_KEY: "person-key"})

    assert key is not None
    assert key.reveal() == "person-key"


@pytest.mark.parametrize("environ", [{}, {STANDUPLESS_DELEGATOR_API_KEY: ""}])
def test_a_missing_delegator_key_is_none(environ: dict[str, str]) -> None:
    """An unset or empty delegator variable gives no key, rather than the agent's.

    Args:
        environ: The environment.
    """
    assert standupless_delegator_key({"STANDUPLESS_E2E_API_KEY": "agent-key", **environ}) is None


async def test_a_person_delegates_the_issue_to_the_agent_with_their_own_key() -> None:
    """The delegation is a patch of the issue's delegate, sent with the delegator's key."""
    with respx.mock(base_url=API) as api:
        patch = _workspace(api, PERSON_ID)
        async with TENANT.client(Secret("person-key")) as delegator:
            await standupless_delegate(delegator, TENANT, KEY, AGENT_ID)

    sent = patch.calls.last.request
    assert json.loads(sent.content) == {"delegate_id": AGENT_ID}
    assert sent.headers["Authorization"] == "Bearer person-key"


async def test_the_agent_cannot_delegate_to_itself() -> None:
    """A delegator key that acts as the agent is refused before anything is changed."""
    with respx.mock(base_url=API, assert_all_called=False) as api:
        patch = _workspace(api, AGENT_ID)
        async with TENANT.client(Secret("agent-key")) as delegator:
            with pytest.raises(AssertionError, match=STANDUPLESS_DELEGATOR_API_KEY):
                await standupless_delegate(delegator, TENANT, KEY, AGENT_ID)

    assert not patch.called


async def test_a_refused_delegation_fails_with_its_status() -> None:
    """Standupless refusing the delegate, such as a non-member, fails the step."""
    with respx.mock(base_url=API) as api:
        _workspace(api, PERSON_ID, patched=422)
        async with TENANT.client(Secret("person-key")) as delegator:
            with pytest.raises(AssertionError, match="422"):
                await standupless_delegate(delegator, TENANT, KEY, AGENT_ID)


async def test_the_workspace_client_still_sends_the_agent_key() -> None:
    """Without a key, the tenant's client keeps sending the workspace key."""
    with respx.mock(base_url=API) as api:
        route = api.get("/api/users/me").respond(json={"id": AGENT_ID})
        async with TENANT.client() as http:
            await http.get("/api/users/me")

    assert route.calls.last.request.headers["Authorization"] == "Bearer agent-key"


async def test_the_relations_reader_keeps_every_link_sorted() -> None:
    """Links read back sorted by kind and target key, duplicate links included."""
    links = [
        {"type": "relates_to", "target_key": "OMNI-3"},
        {"type": "duplicated_by", "target_key": "OMNI-4"},
        {"type": "blocked_by", "target_key": "OMNI-2"},
    ]
    with respx.mock(base_url=API) as api:
        api.get("/api/workspaces/ws-e2e/issues/by-key/OMNI-1").respond(
            json={"id": "issue-1", "key": "OMNI-1"}
        )
        api.get(f"{ISSUE_PATH}/links").respond(json={"links": links})
        async with TENANT.client() as http:
            relations = await standupless_relations(http, TENANT, KEY)

    assert relations == [
        (RelationKind.BLOCKED_BY, IssueKey("OMNI-2")),
        (RelationKind.DUPLICATED_BY, IssueKey("OMNI-4")),
        (RelationKind.RELATES_TO, IssueKey("OMNI-3")),
    ]

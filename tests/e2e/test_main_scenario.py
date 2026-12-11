"""The main scenario against the live trackers: a ticket in scope ends Done and merged.

Each test creates two tagged projects in its tracker's e2e workspace, runs the whole
local process with that tracker's real poller, files a tagged ticket in the worker's
project, and reads the outcome back from the tracker. Only a summons wakes the agent, so
the ticket is then delegated to it by someone else: on Linear a separate delegator app, on
Standupless a member other than the agent.
The repository is the in-memory forge and the model is the scripted runtime in
`tests.e2e.scenario`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

import pytest

from omnissiah.adapters.linear import LinearClient, LinearEventSource, LinearTracker
from omnissiah.adapters.standupless.poller import StanduplessPoller
from omnissiah.adapters.standupless.tracker import StanduplessConfig, StanduplessTracker
from omnissiah.core import AuthMode, IssueDraft, IssueKey, WakeReason
from tests.e2e.live import linear_delegator, linear_tenant
from tests.e2e.scenario import ScenarioInputs, check_outcome, run_main_scenario
from tests.e2e.tenant_api import (
    linear_delegate,
    linear_links,
    linear_project,
    linear_team_key,
    linear_viewer_id,
    standupless_delegate,
    standupless_links,
    standupless_project,
    standupless_team_key,
)
from tests.fakes import StaticCredentialProvider

if TYPE_CHECKING:
    from pathlib import Path

    from omnissiah.core import EventSource, Tracker
    from omnissiah.core.models import Secret
    from tests.e2e.conftest import E2eRun
    from tests.e2e.live import StanduplessTenant
    from tests.e2e.scenario import ScenarioTrace, ScopeReader

pytestmark = pytest.mark.anyio

TIMEOUT_SECONDS: Final = 240.0
TICKET_TITLE: Final = "Change the shared path"
AGENT_KEY_QUARANTINE: Final = (
    "OMNI-276, STUP-965: the Standupless e2e agent key is a workspace key, so delegating to "
    "it answers 422 until an agent-acting key can be minted; remove this quarantine once the "
    "key is swapped"
)


async def _comments(tracker: Tracker, trace: ScenarioTrace) -> tuple[IssueKey, list[str]]:
    """Read the ticket's comments back from the tracker.

    Args:
        tracker: The live tracker.
        trace: The run's trace.

    Returns:
        The ticket and its comment bodies.
    """
    ticket = trace.ticket
    assert ticket is not None, trace.dump()
    return ticket, [comment.body for comment in await tracker.list_comments(ticket)]


@pytest.mark.xfail(reason=AGENT_KEY_QUARANTINE, strict=True)
async def test_standupless_ticket_ends_done_with_a_merged_signed_off_pull_request(
    standupless: StanduplessTenant, standupless_delegator: Secret, e2e_run: E2eRun, tmp_path: Path
) -> None:
    """A tagged Standupless ticket delegated by a person wakes its SME once and ends Done."""
    namespace = e2e_run.namespace
    config = StanduplessConfig(workspace_id=standupless.workspace_id, api_url=standupless.api_url)
    credentials = StaticCredentialProvider(AuthMode.API_KEY, standupless.api_key)
    tracker = StanduplessTracker(config, credentials)
    async with standupless.client() as http:
        worker = await standupless_project(http, standupless, namespace.name("worker"))
        owner = await standupless_project(http, standupless, namespace.name("owner"))
        team_key = await standupless_team_key(http, standupless)

        async def file_ticket() -> IssueKey:
            """File the tagged ticket in the worker's project and delegate it as a person.

            Returns:
                The ticket.
            """
            draft = IssueDraft(
                team_key=team_key, title=namespace.title(TICKET_TITLE), project_id=worker
            )
            key = (await tracker.create_issue(draft)).key
            agent = await tracker.whoami()
            async with standupless.client(standupless_delegator) as delegator:
                await standupless_delegate(delegator, standupless, key, agent.actor_id)
            return key

        def source(scopes: ScopeReader) -> EventSource:
            """Build the workspace's real poller.

            Args:
                scopes: Reads the registry's scopes.

            Returns:
                The poller.
            """
            return StanduplessPoller(config, credentials, scopes)

        trace, sandbox = await run_main_scenario(
            ScenarioInputs(
                tracker=tracker,
                source=source,
                file_ticket=file_ticket,
                worker_project=worker,
                owner_project=owner,
                data_dir=tmp_path / "data",
                run="standupless",
                timeout=TIMEOUT_SECONDS,
                start=WakeReason.DELEGATION,
            )
        )
        ticket, comments = await _comments(tracker, trace)
        links = await standupless_links(http, standupless, ticket)
    issue = await tracker.get_issue(ticket)
    check_outcome(
        trace,
        sandbox,
        status=issue.status.category,
        links=links,
        comments=comments,
        start=WakeReason.DELEGATION,
    )


async def test_linear_ticket_ends_done_with_a_merged_signed_off_pull_request(
    linear_app_token: Secret, e2e_run: E2eRun, tmp_path: Path
) -> None:
    """A tagged Linear ticket another app delegates to the agent wakes its SME and ends Done."""
    tenant = linear_tenant()
    assert tenant is not None
    if not tenant.team_id:
        pytest.skip("LINEAR_E2E_TEAM_ID is not set")
    delegator = linear_delegator()
    namespace = e2e_run.namespace
    client = LinearClient(linear_app_token)
    delegating = await delegator.client()
    try:
        tracker = LinearTracker(client)
        agent_user_id = await linear_viewer_id(client)
        worker = await linear_project(client, tenant.team_id, namespace.name("worker"))
        owner = await linear_project(client, tenant.team_id, namespace.name("owner"))
        team_key = await linear_team_key(client, tenant.team_id)

        async def file_ticket() -> IssueKey:
            """File the tagged ticket in the worker's project and delegate it to the agent.

            Returns:
                The ticket.
            """
            draft = IssueDraft(
                team_key=team_key, title=namespace.title(TICKET_TITLE), project_id=worker
            )
            key = (await tracker.create_issue(draft)).key
            await linear_delegate(delegating, key, agent_user_id)
            return key

        def source(scopes: ScopeReader) -> EventSource:
            """Build the workspace's real poller.

            Args:
                scopes: Reads the registry's scopes.

            Returns:
                The poller.
            """
            return LinearEventSource(client, scopes)

        trace, sandbox = await run_main_scenario(
            ScenarioInputs(
                tracker=tracker,
                source=source,
                file_ticket=file_ticket,
                worker_project=worker,
                owner_project=owner,
                data_dir=tmp_path / "data",
                run="linear",
                timeout=TIMEOUT_SECONDS,
                start=WakeReason.DELEGATION,
            )
        )
        ticket, comments = await _comments(tracker, trace)
        links = await linear_links(client, ticket)
        issue = await tracker.get_issue(ticket)
    finally:
        await delegating.aclose()
        await client.aclose()
    check_outcome(
        trace,
        sandbox,
        status=issue.status.category,
        links=links,
        comments=comments,
        start=WakeReason.DELEGATION,
        audit_comments=False,
    )

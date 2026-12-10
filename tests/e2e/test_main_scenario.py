"""The main scenario against the live trackers: a ticket in scope ends Done and merged.

Each test creates two tagged projects in its tracker's e2e workspace, runs the whole
local process with that tracker's real poller, files a tagged ticket in the worker's
project, and reads the outcome back from the tracker. The repository is the in-memory
forge and the model is the scripted runtime in `tests.e2e.scenario`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

import pytest

from omnissiah.adapters.linear import LinearClient, LinearEventSource, LinearTracker
from omnissiah.adapters.standupless.poller import StanduplessPoller
from omnissiah.adapters.standupless.tracker import StanduplessConfig, StanduplessTracker
from omnissiah.core import AuthMode, IssueDraft, IssueKey
from tests.e2e.live import linear_tenant
from tests.e2e.scenario import ScenarioInputs, check_outcome, run_main_scenario
from tests.e2e.tenant_api import (
    linear_links,
    linear_project,
    linear_team_key,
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
KEYLESS_LINK: Final = "POST /api/workspaces/"
KEYLESS_LINK_REFUSAL: Final = "/attachments/url with 403 (INSUFFICIENT_SCOPE)"
QUARANTINE: Final = (
    "STUP-879: Standupless API keys cannot link a URL to an issue; "
    "OMNI-191 removes this quarantine once it ships"
)


def _refused_link_only(failures: list[str]) -> bool:
    """Tell whether the run's only failure is Standupless refusing the PR link to a key.

    Args:
        failures: The run's recorded failures.

    Returns:
        True if there is exactly one failure and it is `attach_link` refused with 403.
    """
    if len(failures) != 1:
        return False
    (failure,) = failures
    return (
        "ToolError: attach_link failed" in failure
        and KEYLESS_LINK in failure
        and KEYLESS_LINK_REFUSAL in failure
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


async def test_standupless_ticket_ends_done_with_a_merged_signed_off_pull_request(
    standupless: StanduplessTenant, e2e_run: E2eRun, tmp_path: Path
) -> None:
    """A tagged Standupless ticket wakes its SME once and ends Done, linked and audited."""
    namespace = e2e_run.namespace
    config = StanduplessConfig(workspace_id=standupless.workspace_id, api_url=standupless.api_url)
    credentials = StaticCredentialProvider(AuthMode.API_KEY, standupless.api_key)
    tracker = StanduplessTracker(config, credentials)
    async with standupless.client() as http:
        worker = await standupless_project(http, standupless, namespace.name("worker"))
        owner = await standupless_project(http, standupless, namespace.name("owner"))
        team_key = await standupless_team_key(http, standupless)

        async def file_ticket() -> IssueKey:
            """File the tagged ticket in the worker's project.

            Returns:
                The ticket.
            """
            draft = IssueDraft(
                team_key=team_key, title=namespace.title(TICKET_TITLE), project_id=worker
            )
            return (await tracker.create_issue(draft)).key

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
            )
        )
        if _refused_link_only(trace.failures):
            pytest.xfail(QUARANTINE)
        ticket, comments = await _comments(tracker, trace)
        links = await standupless_links(http, standupless, ticket)
    issue = await tracker.get_issue(ticket)
    check_outcome(trace, sandbox, status=issue.status.category, links=links, comments=comments)
    pytest.fail(f"XPASS: attach_link now works, so remove the quarantine. {QUARANTINE}")


async def test_linear_ticket_ends_done_with_a_merged_signed_off_pull_request(
    linear_app_token: Secret, e2e_run: E2eRun, tmp_path: Path
) -> None:
    """A tagged Linear ticket wakes its SME once and ends Done, linked and audited."""
    tenant = linear_tenant()
    assert tenant is not None
    if not tenant.team_id:
        pytest.skip("LINEAR_E2E_TEAM_ID is not set")
    namespace = e2e_run.namespace
    client = LinearClient(linear_app_token)
    try:
        tracker = LinearTracker(client)
        worker = await linear_project(client, tenant.team_id, namespace.name("worker"))
        owner = await linear_project(client, tenant.team_id, namespace.name("owner"))
        team_key = await linear_team_key(client, tenant.team_id)

        async def file_ticket() -> IssueKey:
            """File the tagged ticket in the worker's project.

            Returns:
                The ticket.
            """
            draft = IssueDraft(
                team_key=team_key, title=namespace.title(TICKET_TITLE), project_id=worker
            )
            return (await tracker.create_issue(draft)).key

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
            )
        )
        ticket, comments = await _comments(tracker, trace)
        links = await linear_links(client, ticket)
        issue = await tracker.get_issue(ticket)
    finally:
        await client.aclose()
    check_outcome(trace, sandbox, status=issue.status.category, links=links, comments=comments)

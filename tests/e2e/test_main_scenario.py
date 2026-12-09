"""The main scenario against the live trackers: a ticket in scope ends Done and merged.

Each test creates two tagged projects in its tracker's e2e workspace, runs the whole
local process with that tracker's real poller, files a tagged ticket in the worker's
project, and reads the outcome back from the tracker. The repository is the in-memory
forge and the model is the scripted runtime in `tests.e2e.scenario`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final
from urllib.parse import quote

import pytest

from omnissiah.adapters.linear import LinearClient, LinearEventSource, LinearTracker
from omnissiah.adapters.linear.parse import as_list, as_object, field_object, field_str
from omnissiah.adapters.standupless.poller import StanduplessPoller
from omnissiah.adapters.standupless.tracker import StanduplessConfig, StanduplessTracker
from omnissiah.core import AuthMode, IssueDraft, IssueKey
from tests.e2e.live import linear_tenant
from tests.e2e.scenario import ScenarioInputs, check_outcome, run_main_scenario
from tests.fakes import StaticCredentialProvider

if TYPE_CHECKING:
    from pathlib import Path

    import httpx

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

LINEAR_PROJECT_CREATE: Final = """
mutation E2eProjectCreate($name: String!, $team: String!) {
  projectCreate(input: {name: $name, teamIds: [$team]}) { success project { id } }
}
"""
LINEAR_TEAM_KEY: Final = """
query E2eTeamKey($team: String!) { team(id: $team) { key } }
"""
LINEAR_ISSUE_LINKS: Final = """
query E2eIssueLinks($id: String!) {
  issue(id: $id) { attachments(first: 50) { nodes { url } } }
}
"""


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


async def _standupless_project(
    http: httpx.AsyncClient, tenant: StanduplessTenant, name: str
) -> str:
    """Create a project in the Standupless e2e team.

    Args:
        http: A client for the e2e workspace.
        tenant: The workspace.
        name: The project's tagged name.

    Returns:
        The project's id.
    """
    workspace = quote(tenant.workspace_id, safe="")
    response = await http.post(
        f"/api/workspaces/{workspace}/projects", json={"name": name, "team_ids": [tenant.team_id]}
    )
    response.raise_for_status()
    return field_str(as_object(response.json(), "project"), "project_id")


async def _standupless_team_key(http: httpx.AsyncClient, tenant: StanduplessTenant) -> str:
    """Read the e2e team's issue key prefix.

    Args:
        http: A client for the e2e workspace.
        tenant: The workspace.

    Returns:
        The team key prefix, such as "OMNI".
    """
    workspace = quote(tenant.workspace_id, safe="")
    team = quote(tenant.team_id, safe="")
    response = await http.get(f"/api/workspaces/{workspace}/teams/{team}")
    response.raise_for_status()
    return field_str(as_object(response.json(), "team"), "key_prefix")


async def _standupless_links(
    http: httpx.AsyncClient, tenant: StanduplessTenant, key: IssueKey
) -> list[str]:
    """List the URLs linked on a Standupless issue.

    Args:
        http: A client for the e2e workspace.
        tenant: The workspace.
        key: The issue.

    Returns:
        The linked URLs.
    """
    workspace = quote(tenant.workspace_id, safe="")
    issue = await http.get(f"/api/workspaces/{workspace}/issues/by-key/{quote(key, safe='')}")
    issue.raise_for_status()
    issue_id = field_str(as_object(issue.json(), "issue"), "id")
    response = await http.get(
        f"/api/workspaces/{workspace}/attachments", params={"issue_id": issue_id, "limit": "100"}
    )
    response.raise_for_status()
    body = as_object(response.json(), "attachments")
    rows = as_list(body.get("attachments"), "attachments")
    return [field_str(as_object(row, "attachment"), "url") for row in rows]


async def test_standupless_ticket_ends_done_with_a_merged_signed_off_pull_request(
    standupless: StanduplessTenant, e2e_run: E2eRun, tmp_path: Path
) -> None:
    """A tagged Standupless ticket wakes its SME once and ends Done, linked and audited."""
    namespace = e2e_run.namespace
    config = StanduplessConfig(workspace_id=standupless.workspace_id, api_url=standupless.api_url)
    credentials = StaticCredentialProvider(AuthMode.API_KEY, standupless.api_key)
    tracker = StanduplessTracker(config, credentials)
    async with standupless.client() as http:
        worker = await _standupless_project(http, standupless, namespace.name("worker"))
        owner = await _standupless_project(http, standupless, namespace.name("owner"))
        team_key = await _standupless_team_key(http, standupless)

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
        links = await _standupless_links(http, standupless, ticket)
    issue = await tracker.get_issue(ticket)
    check_outcome(trace, sandbox, status=issue.status.category, links=links, comments=comments)
    pytest.fail(f"XPASS: attach_link now works, so remove the quarantine. {QUARANTINE}")


async def _linear_links(client: LinearClient, key: IssueKey) -> list[str]:
    """List the URLs attached to a Linear issue.

    Args:
        client: The e2e client.
        key: The issue's identifier.

    Returns:
        The attached URLs.
    """
    data = await client.execute("E2eIssueLinks", LINEAR_ISSUE_LINKS, {"id": key})
    attachments = field_object(field_object(data, "issue"), "attachments")
    nodes = as_list(attachments.get("nodes"), "nodes")
    return [field_str(as_object(node, "attachment"), "url") for node in nodes]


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
        projects: list[str] = []
        for role in ("worker", "owner"):
            created = await client.execute(
                "E2eProjectCreate",
                LINEAR_PROJECT_CREATE,
                {"name": namespace.name(role), "team": tenant.team_id},
            )
            project = field_object(field_object(created, "projectCreate"), "project")
            projects.append(field_str(project, "id"))
        worker, owner = projects
        team = await client.execute("E2eTeamKey", LINEAR_TEAM_KEY, {"team": tenant.team_id})
        team_key = field_str(field_object(team, "team"), "key")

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
        links = await _linear_links(client, ticket)
        issue = await tracker.get_issue(ticket)
    finally:
        await client.aclose()
    check_outcome(trace, sandbox, status=issue.status.category, links=links, comments=comments)

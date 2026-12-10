"""Direct reads and setup calls against the live e2e tenants, outside the adapters under test.

The live suites create their tagged projects and read back what an adapter wrote through
these calls, so that a check never trusts the adapter it is checking.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final
from urllib.parse import quote

from omnissiah.adapters.linear.parse import as_list, as_object, field_object, field_str

if TYPE_CHECKING:
    import httpx

    from omnissiah.adapters.linear import LinearClient
    from omnissiah.core import IssueKey
    from tests.e2e.live import StanduplessTenant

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


async def standupless_project(http: httpx.AsyncClient, tenant: StanduplessTenant, name: str) -> str:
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


async def standupless_team_key(http: httpx.AsyncClient, tenant: StanduplessTenant) -> str:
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


async def standupless_links(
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


async def linear_project(client: LinearClient, team_id: str, name: str) -> str:
    """Create a project in the Linear e2e team.

    Args:
        client: The e2e client.
        team_id: The e2e team's id.
        name: The project's tagged name.

    Returns:
        The project's id.
    """
    created = await client.execute(
        "E2eProjectCreate", LINEAR_PROJECT_CREATE, {"name": name, "team": team_id}
    )
    project = field_object(field_object(created, "projectCreate"), "project")
    return field_str(project, "id")


async def linear_team_key(client: LinearClient, team_id: str) -> str:
    """Read the Linear e2e team's issue key prefix.

    Args:
        client: The e2e client.
        team_id: The e2e team's id.

    Returns:
        The team key, such as "OMNI".
    """
    team = await client.execute("E2eTeamKey", LINEAR_TEAM_KEY, {"team": team_id})
    return field_str(field_object(team, "team"), "key")


async def linear_links(client: LinearClient, key: IssueKey) -> list[str]:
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

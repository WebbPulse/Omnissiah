"""Direct reads and setup calls against the live e2e tenants, outside the adapters under test.

The live suites create their tagged projects and read back what an adapter wrote through
these calls, so that a check never trusts the adapter it is checking.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final
from urllib.parse import quote

from omnissiah.adapters.linear import LinearError
from omnissiah.adapters.linear.parse import (
    as_list,
    as_object,
    field_bool,
    field_float,
    field_object,
    field_str,
)
from omnissiah.core import IssueKey, IssuePriority, RelationKind
from tests.e2e.live import LINEAR_E2E_DELEGATOR_APP_NAME, STANDUPLESS_DELEGATOR_API_KEY

if TYPE_CHECKING:
    from collections.abc import Mapping

    import httpx

    from omnissiah.adapters.linear import LinearClient
    from tests.e2e.live import StanduplessTenant

LINEAR_PROJECT_CREATE: Final = """
mutation E2eProjectCreate($name: String!, $team: String!) {
  projectCreate(input: {name: $name, teamIds: [$team]}) { success project { id } }
}
"""
LINEAR_TEAM_KEY: Final = """
query E2eTeamKey($team: String!) { team(id: $team) { key } }
"""
LINEAR_VIEWER_ID: Final = """
query E2eViewerId { viewer { id } }
"""
LINEAR_ISSUE_DELEGATE: Final = """
mutation E2eIssueDelegate($id: String!, $delegate: String!) {
  issueUpdate(id: $id, input: {delegateId: $delegate}) { success }
}
"""
LINEAR_ISSUE_LINKS: Final = """
query E2eIssueLinks($id: String!) {
  issue(id: $id) { attachments(first: 50) { nodes { url title } } }
}
"""
LINEAR_TEAM_TRIAGE: Final = """
query E2eTeamTriage($team: String!) { team(id: $team) { triageEnabled } }
"""
LINEAR_ISSUE_PRIORITY: Final = """
query E2eIssuePriority($id: String!) { issue(id: $id) { priority } }
"""
LINEAR_DOCUMENT_CREATE: Final = """
mutation E2eDocumentCreate($title: String!, $content: String!, $project: String!) {
  documentCreate(input: {title: $title, content: $content, projectId: $project}) {
    success document { id }
  }
}
"""
LINEAR_INITIATIVE_CREATE: Final = """
mutation E2eInitiativeCreate($name: String!) {
  initiativeCreate(input: {name: $name}) { success initiative { id } }
}
"""
LINEAR_INITIATIVE_PROJECT: Final = """
mutation E2eInitiativeProject($initiative: String!, $project: String!) {
  initiativeToProjectCreate(input: {initiativeId: $initiative, projectId: $project}) { success }
}
"""
LINEAR_ISSUE_RELATIONS: Final = """
query E2eIssueRelations($id: String!) {
  issue(id: $id) {
    relations(first: 250) { nodes { type relatedIssue { identifier } } }
    inverseRelations(first: 250) { nodes { type issue { identifier } } }
  }
}
"""
LINEAR_OUTGOING_RELATIONS: Final = {
    "blocks": RelationKind.BLOCKS,
    "duplicate": RelationKind.DUPLICATE_OF,
    "related": RelationKind.RELATES_TO,
}
LINEAR_INCOMING_RELATIONS: Final = {
    "blocks": RelationKind.BLOCKED_BY,
    "duplicate": RelationKind.DUPLICATED_BY,
    "related": RelationKind.RELATES_TO,
}
LINEAR_PRIORITIES: Final = {
    0: IssuePriority.NONE,
    1: IssuePriority.URGENT,
    2: IssuePriority.HIGH,
    3: IssuePriority.MEDIUM,
    4: IssuePriority.LOW,
}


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


async def _standupless_issue(
    http: httpx.AsyncClient, tenant: StanduplessTenant, key: IssueKey
) -> Mapping[str, object]:
    """Read a Standupless issue by key.

    Args:
        http: A client for the e2e workspace.
        tenant: The workspace.
        key: The issue.

    Returns:
        The issue as the API returns it.
    """
    workspace = quote(tenant.workspace_id, safe="")
    issue = await http.get(f"/api/workspaces/{workspace}/issues/by-key/{quote(key, safe='')}")
    issue.raise_for_status()
    return as_object(issue.json(), "issue")


async def standupless_user_id(http: httpx.AsyncClient) -> str:
    """Read the id of the member a client's key acts as.

    Args:
        http: A client for the e2e workspace.

    Returns:
        The member's user id.
    """
    response = await http.get("/api/users/me")
    response.raise_for_status()
    return field_str(as_object(response.json(), "me"), "id")


async def standupless_delegate(
    delegator: httpx.AsyncClient, tenant: StanduplessTenant, key: IssueKey, agent_id: str
) -> None:
    """Delegate a Standupless issue to the agent as a member other than the agent.

    Args:
        delegator: A client sending the delegator's key.
        tenant: The workspace.
        key: The issue.
        agent_id: The user id the agent acts as.

    Raises:
        AssertionError: If the delegator is the agent itself, or Standupless refused the
            delegation.
    """
    delegator_id = await standupless_user_id(delegator)
    assert delegator_id != agent_id, (
        f"{STANDUPLESS_DELEGATOR_API_KEY} acts as the agent's own user {agent_id}; "
        "the agent ignores its own changes, so it must be another member's key"
    )
    issue_id = field_str(await _standupless_issue(delegator, tenant, key), "id")
    workspace = quote(tenant.workspace_id, safe="")
    response = await delegator.patch(
        f"/api/workspaces/{workspace}/issues/{quote(issue_id, safe='')}",
        json={"delegate_id": agent_id},
    )
    assert response.is_success, f"delegating {key} answered {response.status_code}"


async def _standupless_attachments(
    http: httpx.AsyncClient, tenant: StanduplessTenant, key: IssueKey
) -> list[Mapping[str, object]]:
    """List the attachments on a Standupless issue.

    Args:
        http: A client for the e2e workspace.
        tenant: The workspace.
        key: The issue.

    Returns:
        The attachments as the API returns them.
    """
    workspace = quote(tenant.workspace_id, safe="")
    issue_id = field_str(await _standupless_issue(http, tenant, key), "id")
    response = await http.get(
        f"/api/workspaces/{workspace}/attachments", params={"issue_id": issue_id, "limit": "100"}
    )
    response.raise_for_status()
    body = as_object(response.json(), "attachments")
    rows = as_list(body.get("attachments"), "attachments")
    return [as_object(row, "attachment") for row in rows]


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
    return [field_str(row, "url") for row in await _standupless_attachments(http, tenant, key)]


async def standupless_attachment_titles(
    http: httpx.AsyncClient, tenant: StanduplessTenant, key: IssueKey
) -> list[str]:
    """List the titles of the attachments on a Standupless issue.

    Args:
        http: A client for the e2e workspace.
        tenant: The workspace.
        key: The issue.

    Returns:
        The attachments' titles.
    """
    return [field_str(row, "title") for row in await _standupless_attachments(http, tenant, key)]


async def standupless_priority(
    http: httpx.AsyncClient, tenant: StanduplessTenant, key: IssueKey
) -> IssuePriority:
    """Read a Standupless issue's priority.

    Args:
        http: A client for the e2e workspace.
        tenant: The workspace.
        key: The issue.

    Returns:
        The issue's priority.
    """
    return IssuePriority(field_str(await _standupless_issue(http, tenant, key), "priority"))


async def standupless_relations(
    http: httpx.AsyncClient, tenant: StanduplessTenant, key: IssueKey
) -> list[tuple[RelationKind, IssueKey]]:
    """Read the blocking, duplicate and related links a Standupless issue holds.

    Args:
        http: A client for the e2e workspace.
        tenant: The workspace.
        key: The issue.

    Returns:
        Each relation's kind and the other issue's key, sorted.
    """
    workspace = quote(tenant.workspace_id, safe="")
    issue_id = quote(field_str(await _standupless_issue(http, tenant, key), "id"), safe="")
    response = await http.get(f"/api/workspaces/{workspace}/issues/{issue_id}/links")
    response.raise_for_status()
    kinds = {kind.value: kind for kind in RelationKind}
    rows = as_list(as_object(response.json(), "links").get("links"), "links")
    links = [as_object(row, "link") for row in rows]
    return sorted(
        (kinds[field_str(link, "type")], IssueKey(field_str(link, "target_key")))
        for link in links
        if field_str(link, "type") in kinds
    )


async def standupless_triage_enabled(http: httpx.AsyncClient, tenant: StanduplessTenant) -> bool:
    """Read whether the Standupless e2e team has its triage inbox on.

    Args:
        http: A client for the e2e workspace.
        tenant: The workspace.

    Returns:
        True if the team has triage on.
    """
    workspace = quote(tenant.workspace_id, safe="")
    team = quote(tenant.team_id, safe="")
    response = await http.get(f"/api/workspaces/{workspace}/teams/{team}/triage-settings")
    response.raise_for_status()
    return field_bool(as_object(response.json(), "triage settings"), "enabled")


async def standupless_document(
    http: httpx.AsyncClient, tenant: StanduplessTenant, project_id: str, title: str, body: str
) -> str:
    """Create a document in a Standupless project.

    Args:
        http: A client for the e2e workspace.
        tenant: The workspace.
        project_id: The project.
        title: The document's tagged title.
        body: The document's Markdown.

    Returns:
        The document's id.
    """
    workspace = quote(tenant.workspace_id, safe="")
    project = quote(project_id, safe="")
    response = await http.post(
        f"/api/workspaces/{workspace}/projects/{project}/documents",
        json={"title": title, "body": body},
    )
    response.raise_for_status()
    return field_str(as_object(response.json(), "document"), "document_id")


async def standupless_initiative(
    http: httpx.AsyncClient, tenant: StanduplessTenant, name: str, project_id: str
) -> str:
    """Create an initiative led by the Standupless e2e team, holding one project.

    Args:
        http: A client for the e2e workspace.
        tenant: The workspace.
        name: The initiative's tagged name.
        project_id: The project it holds.

    Returns:
        The initiative's id.
    """
    workspace = quote(tenant.workspace_id, safe="")
    created = await http.post(
        f"/api/workspaces/{workspace}/initiatives", json={"name": name, "team_id": tenant.team_id}
    )
    created.raise_for_status()
    initiative_id = field_str(as_object(created.json(), "initiative"), "initiative_id")
    held = await http.put(
        f"/api/workspaces/{workspace}/initiatives/{quote(initiative_id, safe='')}"
        f"/projects/{quote(project_id, safe='')}"
    )
    held.raise_for_status()
    return initiative_id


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


async def linear_viewer_id(client: LinearClient) -> str:
    """Read the id of the Linear user a client acts as.

    Args:
        client: A Linear client.

    Returns:
        The viewer's user id; for an app-actor token, the app's user.
    """
    viewer = await client.execute("E2eViewerId", LINEAR_VIEWER_ID)
    return field_str(field_object(viewer, "viewer"), "id")


async def linear_delegate(delegator: LinearClient, key: IssueKey, agent_user_id: str) -> None:
    """Delegate a Linear issue to the agent's app, acting as a different app.

    Args:
        delegator: A client holding the delegator app's token.
        key: The issue.
        agent_user_id: The app user of the agent under test.

    Raises:
        AssertionError: If the delegator acts as the agent's own app, or Linear refused or
            did not apply the delegation, naming the fix for a delegator outside the team.
    """
    delegator_id = await linear_viewer_id(delegator)
    assert delegator_id != agent_user_id, (
        f"the Linear delegator acts as the agent's own app user {agent_user_id!r}; the e2e "
        "must delegate from a different app"
    )
    refused = (
        f"Linear refused to let the {LINEAR_E2E_DELEGATOR_APP_NAME} app delegate {key}; "
        f"add the {LINEAR_E2E_DELEGATOR_APP_NAME} app user to the e2e team"
    )
    try:
        updated = await delegator.execute(
            "E2eIssueDelegate", LINEAR_ISSUE_DELEGATE, {"id": key, "delegate": agent_user_id}
        )
    except LinearError as error:
        msg = f"{refused} ({error})"
        raise AssertionError(msg) from error
    assert field_bool(field_object(updated, "issueUpdate"), "success"), refused


async def _linear_attachments(client: LinearClient, key: IssueKey) -> list[Mapping[str, object]]:
    """List the attachments on a Linear issue.

    Args:
        client: The e2e client.
        key: The issue's identifier.

    Returns:
        The attachment nodes.
    """
    data = await client.execute("E2eIssueLinks", LINEAR_ISSUE_LINKS, {"id": key})
    attachments = field_object(field_object(data, "issue"), "attachments")
    nodes = as_list(attachments.get("nodes"), "nodes")
    return [as_object(node, "attachment") for node in nodes]


async def linear_links(client: LinearClient, key: IssueKey) -> list[str]:
    """List the URLs attached to a Linear issue.

    Args:
        client: The e2e client.
        key: The issue's identifier.

    Returns:
        The attached URLs.
    """
    return [field_str(node, "url") for node in await _linear_attachments(client, key)]


async def linear_attachment_titles(client: LinearClient, key: IssueKey) -> list[str]:
    """List the titles of the attachments on a Linear issue.

    Args:
        client: The e2e client.
        key: The issue's identifier.

    Returns:
        The attachments' titles.
    """
    return [field_str(node, "title") for node in await _linear_attachments(client, key)]


async def linear_priority(client: LinearClient, key: IssueKey) -> IssuePriority:
    """Read a Linear issue's priority.

    Args:
        client: The e2e client.
        key: The issue's identifier.

    Returns:
        The issue's priority.
    """
    data = await client.execute("E2eIssuePriority", LINEAR_ISSUE_PRIORITY, {"id": key})
    return LINEAR_PRIORITIES[int(field_float(field_object(data, "issue"), "priority"))]


async def linear_relations(
    client: LinearClient, key: IssueKey
) -> list[tuple[RelationKind, IssueKey]]:
    """Read the blocking, duplicate and related relations a Linear issue holds.

    Args:
        client: The e2e client.
        key: The issue's identifier.

    Returns:
        Each relation's kind and the other issue's identifier, sorted.
    """
    data = await client.execute("E2eIssueRelations", LINEAR_ISSUE_RELATIONS, {"id": key})
    issue = field_object(data, "issue")
    relations: list[tuple[RelationKind, IssueKey]] = []
    for field, other, kinds in (
        ("relations", "relatedIssue", LINEAR_OUTGOING_RELATIONS),
        ("inverseRelations", "issue", LINEAR_INCOMING_RELATIONS),
    ):
        for raw in as_list(field_object(issue, field).get("nodes"), field):
            relation = as_object(raw, field)
            kind = kinds.get(field_str(relation, "type"))
            if kind is not None:
                other_key = field_str(field_object(relation, other), "identifier")
                relations.append((kind, IssueKey(other_key)))
    return sorted(relations)


async def linear_triage_enabled(client: LinearClient, team_id: str) -> bool:
    """Read whether the Linear e2e team has triage turned on.

    Args:
        client: The e2e client.
        team_id: The e2e team's id.

    Returns:
        True if the team has triage on.
    """
    data = await client.execute("E2eTeamTriage", LINEAR_TEAM_TRIAGE, {"team": team_id})
    return field_bool(field_object(data, "team"), "triageEnabled")


async def linear_document(client: LinearClient, project_id: str, title: str, content: str) -> str:
    """Create a document in a Linear project.

    Args:
        client: The e2e client.
        project_id: The project.
        title: The document's tagged title.
        content: The document's Markdown.

    Returns:
        The document's id.
    """
    data = await client.execute(
        "E2eDocumentCreate",
        LINEAR_DOCUMENT_CREATE,
        {"title": title, "content": content, "project": project_id},
    )
    return field_str(field_object(field_object(data, "documentCreate"), "document"), "id")


async def linear_initiative(client: LinearClient, name: str, project_id: str) -> str:
    """Create a Linear initiative holding one project.

    Args:
        client: The e2e client.
        name: The initiative's tagged name.
        project_id: The project it holds.

    Returns:
        The initiative's id.
    """
    data = await client.execute("E2eInitiativeCreate", LINEAR_INITIATIVE_CREATE, {"name": name})
    initiative = field_object(field_object(data, "initiativeCreate"), "initiative")
    initiative_id = field_str(initiative, "id")
    await client.execute(
        "E2eInitiativeProject",
        LINEAR_INITIATIVE_PROJECT,
        {"initiative": initiative_id, "project": project_id},
    )
    return initiative_id

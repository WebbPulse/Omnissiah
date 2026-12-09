"""A run's teardown removes exactly its own tagged objects from each live tenant."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from omnissiah.adapters.linear import LinearClient
from omnissiah.adapters.linear.parse import as_object, field_object, field_str
from tests.e2e.cleaners import LinearCleaner, StanduplessCleaner
from tests.e2e.isolation import LeftoverKind, RunNamespace, only, sweep
from tests.e2e.live import linear_tenant

if TYPE_CHECKING:
    from omnissiah.core.models import Secret
    from tests.e2e.conftest import E2eRun
    from tests.e2e.isolation import Cleaner
    from tests.e2e.live import StanduplessTenant

pytestmark = pytest.mark.anyio

LINEAR_CREATE = """
mutation E2eIssueCreate($team: String!, $title: String!) {
  issueCreate(input: {teamId: $team, title: $title}) { success issue { id } }
}
"""


async def _labels(cleaner: Cleaner, run: RunNamespace) -> set[tuple[LeftoverKind, str]]:
    """List what a cleaner finds of one run.

    Args:
        cleaner: The cleaner.
        run: The run.

    Returns:
        Each object's kind and label.
    """
    return {(item.kind, item.label) for item in await cleaner.leftovers() if item.run == run}


async def test_standupless_teardown_removes_only_its_runs_objects(
    standupless: StanduplessTenant, e2e_run: E2eRun
) -> None:
    """Tagged issues and projects of this run go; a concurrent run's issue stays."""
    other = RunNamespace.new()
    async with standupless.client() as http:
        base = f"/api/workspaces/{standupless.workspace_id}"
        mine = e2e_run.namespace.title("isolation probe")
        theirs = other.title("concurrent run probe")
        project = e2e_run.namespace.name("isolation-probe")
        for title in (mine, theirs):
            created = await http.post(
                f"{base}/issues", json={"team_id": standupless.team_id, "title": title}
            )
            created.raise_for_status()
        made = await http.post(
            f"{base}/projects", json={"team_id": standupless.team_id, "name": project}
        )
        made.raise_for_status()
        cleaner = StanduplessCleaner(http, standupless.workspace_id, standupless.team_id)
        try:
            assert await _labels(cleaner, e2e_run.namespace) == {
                (LeftoverKind.ISSUE, mine),
                (LeftoverKind.PROJECT, project),
            }

            report = await sweep([cleaner], only(e2e_run.namespace))

            assert report.ok, report.summary()
            assert await _labels(cleaner, e2e_run.namespace) == set()
            assert await _labels(cleaner, other) == {(LeftoverKind.ISSUE, theirs)}
        finally:
            await sweep([cleaner], only(other))
        assert await _labels(cleaner, other) == set()
        assert e2e_run.cleaners


async def test_linear_teardown_removes_its_runs_issue(
    linear_app_token: Secret, e2e_run: E2eRun
) -> None:
    """A tagged Linear issue is found by its run's tag and removed by the teardown."""
    tenant = linear_tenant()
    assert tenant is not None
    if not tenant.team_id:
        pytest.fail("LINEAR_E2E_TEAM_ID is not set")
    client = LinearClient(linear_app_token)
    try:
        title = e2e_run.namespace.title("isolation probe")
        data = await client.execute(
            "E2eIssueCreate", LINEAR_CREATE, {"team": tenant.team_id, "title": title}
        )
        created = field_object(data, "issueCreate")
        assert created.get("success") is True
        field_str(as_object(created.get("issue"), "issue"), "id")
        cleaner = LinearCleaner(client, tenant.team_id)
        assert await _labels(cleaner, e2e_run.namespace) == {(LeftoverKind.ISSUE, title)}

        report = await sweep([cleaner], only(e2e_run.namespace))

        assert report.ok, report.summary()
        assert await _labels(cleaner, e2e_run.namespace) == set()
    finally:
        await client.aclose()

"""A run's teardown removes exactly its own tagged objects from each live tenant."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import anyio
import pytest

from omnissiah.adapters.linear import LinearClient
from omnissiah.adapters.linear.parse import as_object, field_object, field_str
from tests.e2e.cleaners import LinearCleaner, ProjectRemoval, StanduplessCleaner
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


SETTLE_SECONDS = 30.0


async def _settled(
    cleaner: Cleaner, run: RunNamespace, expected: set[tuple[LeftoverKind, str]]
) -> set[tuple[LeftoverKind, str]]:
    """List what a cleaner finds of one run once its listings catch up with recent writes.

    Both trackers serve listings from eventually consistent indexes, so a fresh object
    can be missing, or a deleted one present, for a few seconds.

    Args:
        cleaner: The cleaner.
        run: The run.
        expected: What the listing should settle on.

    Returns:
        The listing once it matches, or the last listing when the wait ran out.
    """
    deadline = time.monotonic() + SETTLE_SECONDS
    found = await _labels(cleaner, run)
    while found != expected and time.monotonic() < deadline:
        await anyio.sleep(1)
        found = await _labels(cleaner, run)
    return found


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
    """Tagged issues and projects of this run are archived; a concurrent run's issue stays."""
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
        workspace, team = standupless.workspace_id, standupless.team_id
        archive = ProjectRemoval.ARCHIVE
        cleaner = StanduplessCleaner(http, workspace, team, projects=archive)
        listing = StanduplessCleaner(http, workspace, team, run=e2e_run.namespace)
        theirs_only = StanduplessCleaner(http, workspace, team, projects=archive, run=other)
        try:
            created = {(LeftoverKind.ISSUE, mine), (LeftoverKind.PROJECT, project)}
            assert await _settled(listing, e2e_run.namespace, created) == created

            report = await sweep([cleaner], only(e2e_run.namespace))

            assert report.ok, report.summary()
            assert await _settled(listing, e2e_run.namespace, set()) == set()
            spared = {(LeftoverKind.ISSUE, theirs)}
            assert await _settled(theirs_only, other, spared) == spared
        finally:
            await sweep([theirs_only], only(other))
        assert await _settled(theirs_only, other, set()) == set()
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
        expected = {(LeftoverKind.ISSUE, title)}
        assert await _settled(cleaner, e2e_run.namespace, expected) == expected

        report = await sweep([cleaner], only(e2e_run.namespace))

        assert report.ok, report.summary()
        assert await _settled(cleaner, e2e_run.namespace, set()) == set()
    finally:
        await client.aclose()

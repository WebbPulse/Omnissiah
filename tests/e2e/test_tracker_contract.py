"""The shared `Tracker` contract, run against the live Standupless and Linear e2e workspaces.

Each test files tagged issues into a tagged project the test creates, so the run's cleaners
remove everything afterwards. The links an adapter attaches are read back through the
tenant's own API, not through the adapter.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

import pytest

from omnissiah.adapters.linear import LinearClient, LinearTracker
from omnissiah.adapters.standupless import StanduplessAPIError
from omnissiah.adapters.standupless.tracker import StanduplessConfig, StanduplessTracker
from omnissiah.core import AuthMode
from tests.e2e.live import linear_tenant
from tests.e2e.tenant_api import (
    linear_links,
    linear_project,
    linear_team_key,
    standupless_links,
    standupless_project,
    standupless_team_key,
)
from tests.fakes import StaticCredentialProvider
from tests.tracker_contract import TrackerBackend, TrackerContract

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    from omnissiah.core import IssueKey
    from omnissiah.core.models import Secret
    from tests.e2e.conftest import E2eRun
    from tests.e2e.live import StanduplessTenant

pytestmark = pytest.mark.anyio

LINK_QUARANTINE: Final = (
    "STUP-879: Standupless API keys cannot link a URL to an issue; "
    "OMNI-191 removes this quarantine once it ships"
)


class TestStanduplessTrackerContract(TrackerContract):
    """The shared `Tracker` contract, run against the Standupless e2e workspace."""

    @pytest.fixture
    async def backend(
        self, standupless: StanduplessTenant, e2e_run: E2eRun
    ) -> AsyncIterator[TrackerBackend]:
        """Build the Standupless tracker and a tagged project for the test.

        Args:
            standupless: The e2e workspace.
            e2e_run: The run's namespace and cleaners.

        Yields:
            The tracker under contract.
        """
        namespace = e2e_run.namespace
        config = StanduplessConfig(
            workspace_id=standupless.workspace_id, api_url=standupless.api_url
        )
        credentials = StaticCredentialProvider(AuthMode.API_KEY, standupless.api_key)
        async with standupless.client() as http:
            project_id = await standupless_project(http, standupless, namespace.name("contract"))
            team_key = await standupless_team_key(http, standupless)

            async def links(key: IssueKey) -> Sequence[str]:
                """Read an issue's links through the workspace API.

                Args:
                    key: The issue.

                Returns:
                    The linked URLs.
                """
                return await standupless_links(http, standupless, key)

            yield TrackerBackend(
                tracker=StanduplessTracker(config, credentials),
                team_key=team_key,
                project_id=project_id,
                tag=namespace.title,
                links=links,
            )

    @pytest.mark.xfail(raises=StanduplessAPIError, reason=LINK_QUARANTINE, strict=True)
    async def test_attach_link_is_visible_once(self, backend: TrackerBackend) -> None:
        """A link attached twice is visible on the issue exactly once."""
        await super().test_attach_link_is_visible_once(backend)


class TestLinearTrackerContract(TrackerContract):
    """The shared `Tracker` contract, run against the Linear e2e workspace."""

    @pytest.fixture
    async def backend(
        self, linear_app_token: Secret, e2e_run: E2eRun
    ) -> AsyncIterator[TrackerBackend]:
        """Build the Linear tracker and a tagged project for the test.

        Args:
            linear_app_token: A fresh app-actor token for the e2e workspace.
            e2e_run: The run's namespace and cleaners.

        Yields:
            The tracker under contract.
        """
        tenant = linear_tenant()
        assert tenant is not None
        if not tenant.team_id:
            pytest.skip("LINEAR_E2E_TEAM_ID is not set")
        namespace = e2e_run.namespace
        client = LinearClient(linear_app_token)
        try:
            project_id = await linear_project(client, tenant.team_id, namespace.name("contract"))
            team_key = await linear_team_key(client, tenant.team_id)

            async def links(key: IssueKey) -> Sequence[str]:
                """Read an issue's attachments through the Linear API.

                Args:
                    key: The issue.

                Returns:
                    The attached URLs.
                """
                return await linear_links(client, key)

            yield TrackerBackend(
                tracker=LinearTracker(client),
                team_key=team_key,
                project_id=project_id,
                tag=namespace.title,
                links=links,
            )
        finally:
            await client.aclose()

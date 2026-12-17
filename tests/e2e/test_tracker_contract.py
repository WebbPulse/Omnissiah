"""The shared `Tracker` contract, run against the live Standupless and Linear e2e workspaces.

Each test files tagged issues into a tagged project the test creates, and tags the labels,
documents and initiatives it makes, so the run's cleaners remove everything afterwards. What
an adapter wrote, such as links, attachments and priorities, is read back through the
tenant's own API, and the documents and initiatives it lists are created that way too.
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
    linear_attachment_titles,
    linear_document,
    linear_initiative,
    linear_links,
    linear_priority,
    linear_project,
    linear_relations,
    linear_team_key,
    linear_triage_enabled,
    standupless_attachment_titles,
    standupless_document,
    standupless_initiative,
    standupless_links,
    standupless_priority,
    standupless_project,
    standupless_relations,
    standupless_team_key,
    standupless_triage_enabled,
)
from tests.fakes import StaticCredentialProvider
from tests.tracker_contract import TrackerBackend, TrackerContract

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    from omnissiah.core import IssueKey, IssuePriority, RelationKind
    from omnissiah.core.models import Secret
    from tests.e2e.conftest import E2eRun
    from tests.e2e.live import StanduplessTenant

pytestmark = pytest.mark.anyio

LINEAR_READ_LAG_SECONDS: Final = 10.0
LABEL_QUARANTINE: Final = (
    "STUP-938: a Standupless workspace key acts as a team member, and creating a team "
    "label needs team admin; remove this quarantine once it ships"
)
TEAM_INITIATIVES_SKIP: Final = (
    "OMNI-480: the Linear e2e workspace lacks the teamInitiatives feature, so an initiative "
    "cannot have a lead team; remove this skip once the workspace has it"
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
            triage_enabled = await standupless_triage_enabled(http, standupless)

            async def links(key: IssueKey) -> Sequence[str]:
                """Read an issue's links through the workspace API.

                Args:
                    key: The issue.

                Returns:
                    The linked URLs.
                """
                return await standupless_links(http, standupless, key)

            async def priority(key: IssueKey) -> IssuePriority:
                """Read an issue's priority through the workspace API.

                Args:
                    key: The issue.

                Returns:
                    The issue's priority.
                """
                return await standupless_priority(http, standupless, key)

            async def relations(key: IssueKey) -> Sequence[tuple[RelationKind, IssueKey]]:
                """Read an issue's relations through the workspace API.

                Args:
                    key: The issue.

                Returns:
                    The issue's relations, read from its side.
                """
                return await standupless_relations(http, standupless, key)

            async def attachments(key: IssueKey) -> Sequence[str]:
                """Read an issue's attachment titles through the workspace API.

                Args:
                    key: The issue.

                Returns:
                    The attachments' titles.
                """
                return await standupless_attachment_titles(http, standupless, key)

            async def add_document(project: str, title: str, content: str) -> str:
                """Create a tagged document through the workspace API.

                Args:
                    project: The project to put it in.
                    title: Its tagged title.
                    content: Its Markdown.

                Returns:
                    The document's id.
                """
                return await standupless_document(http, standupless, project, title, content)

            async def add_initiative(name: str, project: str) -> str:
                """Create a tagged initiative holding a project through the workspace API.

                Args:
                    name: Its tagged name.
                    project: The project it holds.

                Returns:
                    The initiative's id.
                """
                return await standupless_initiative(http, standupless, name, project)

            yield TrackerBackend(
                tracker=StanduplessTracker(config, credentials),
                team_key=team_key,
                project_id=project_id,
                tag=namespace.title,
                name=namespace.name,
                triage_enabled=triage_enabled,
                links=links,
                priority=priority,
                relations=relations,
                attachments=attachments,
                add_document=add_document,
                add_initiative=add_initiative,
            )

    @pytest.mark.xfail(raises=StanduplessAPIError, reason=LABEL_QUARANTINE, strict=True)
    async def test_labels_on_create_are_created_once_and_reused(
        self, backend: TrackerBackend
    ) -> None:
        """Missing labels are created on create, repeats collapse, and later issues reuse them."""
        await super().test_labels_on_create_are_created_once_and_reused(backend)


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
            triage_enabled = await linear_triage_enabled(client, tenant.team_id)

            async def links(key: IssueKey) -> Sequence[str]:
                """Read an issue's attachments through the Linear API.

                Args:
                    key: The issue.

                Returns:
                    The attached URLs.
                """
                return await linear_links(client, key)

            async def priority(key: IssueKey) -> IssuePriority:
                """Read an issue's priority through the Linear API.

                Args:
                    key: The issue.

                Returns:
                    The issue's priority.
                """
                return await linear_priority(client, key)

            async def relations(key: IssueKey) -> Sequence[tuple[RelationKind, IssueKey]]:
                """Read an issue's relations through the Linear API.

                Args:
                    key: The issue.

                Returns:
                    The issue's relations, read from its side.
                """
                return await linear_relations(client, key)

            async def attachments(key: IssueKey) -> Sequence[str]:
                """Read an issue's attachment titles through the Linear API.

                Args:
                    key: The issue.

                Returns:
                    The attachments' titles.
                """
                return await linear_attachment_titles(client, key)

            async def add_document(project: str, title: str, content: str) -> str:
                """Create a tagged document through the Linear API.

                Args:
                    project: The project to put it in.
                    title: Its tagged title.
                    content: Its Markdown.

                Returns:
                    The document's id.
                """
                return await linear_document(client, project, title, content)

            async def add_initiative(name: str, project: str) -> str:
                """Create a tagged initiative holding a project through the Linear API.

                Args:
                    name: Its tagged name.
                    project: The project it holds.

                Returns:
                    The initiative's id.
                """
                return await linear_initiative(client, name, project)

            yield TrackerBackend(
                tracker=LinearTracker(client),
                team_key=team_key,
                project_id=project_id,
                tag=namespace.title,
                name=namespace.name,
                triage_enabled=triage_enabled,
                links=links,
                priority=priority,
                relations=relations,
                attachments=attachments,
                add_document=add_document,
                add_initiative=add_initiative,
                read_lag=LINEAR_READ_LAG_SECONDS,
            )
        finally:
            await client.aclose()

    @pytest.mark.skip(reason=TEAM_INITIATIVES_SKIP)
    async def test_initiative_lead_team_is_set_and_cleared(self, backend: TrackerBackend) -> None:
        """An initiative made led by a team reads back so, and can be made workspace level."""
        await super().test_initiative_lead_team_is_set_and_cleared(backend)

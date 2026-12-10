"""The shared `Tracker` contract, run against `InMemoryTracker` on every PR."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

import pytest

from omnissiah.core import Actor, ActorKind
from omnissiah.core.registry import TrackerProject
from tests.fakes import InMemoryTracker
from tests.tracker_contract import TrackerBackend, TrackerContract

if TYPE_CHECKING:
    from collections.abc import Sequence

    from omnissiah.core import IssueKey

pytestmark = [pytest.mark.anyio, pytest.mark.component]

PROJECT: Final = "contract-project"


class TestInMemoryTrackerContract(TrackerContract):
    """The shared `Tracker` contract, run against `InMemoryTracker`."""

    @pytest.fixture
    def backend(self) -> TrackerBackend:
        """Build an empty in-memory tracker with one project.

        Returns:
            The tracker under contract.
        """
        tracker = InMemoryTracker(Actor("omnissiah", "Omnissiah", ActorKind.APP))
        tracker.add_project(TrackerProject(project_id=PROJECT, name="Contract"))

        async def links(key: IssueKey) -> Sequence[str]:
            """Read the links the fake stored for an issue.

            Args:
                key: The issue.

            Returns:
                The linked URLs.
            """
            return list(tracker.links.get(key, {}))

        return TrackerBackend(
            tracker=tracker,
            team_key="CON",
            project_id=PROJECT,
            tag=lambda title: f"[contract] {title}",
            links=links,
        )

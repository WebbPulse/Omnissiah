"""The shared `Tracker` contract, run against `InMemoryTracker` on every PR."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

import pytest

from omnissiah.core import Actor, ActorKind, Document, IssuePriority, RelationKind
from omnissiah.core.registry import TrackerInitiative, TrackerProject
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

        async def priority(key: IssueKey) -> IssuePriority:
            """Read the priority the fake stored for an issue.

            Args:
                key: The issue.

            Returns:
                The issue's priority.
            """
            return tracker.priorities[key]

        async def attachments(key: IssueKey) -> Sequence[str]:
            """Read the filenames the fake stored for an issue.

            Args:
                key: The issue.

            Returns:
                The uploaded files' names.
            """
            return [upload.filename for upload in tracker.uploads.get(key, [])]

        async def add_document(project_id: str, title: str, content: str) -> str:
            """Store a document on a project.

            Args:
                project_id: The project.
                title: The document's title.
                content: The document's text.

            Returns:
                The document's id.
            """
            documents = tracker.documents.setdefault(project_id, [])
            document_id = f"doc-{len(documents) + 1}"
            documents.append(Document(document_id=document_id, title=title, content=content))
            return document_id

        async def add_initiative(name: str, project_id: str) -> str:
            """Store an initiative holding one project.

            Args:
                name: The initiative's name.
                project_id: The project it holds.

            Returns:
                The initiative's id.
            """
            initiative_id = f"initiative-{len(tracker.initiatives) + 1}"
            tracker.add_initiative(
                TrackerInitiative(
                    initiative_id=initiative_id, name=name, project_ids=frozenset({project_id})
                )
            )
            return initiative_id

        async def relations(key: IssueKey) -> Sequence[tuple[RelationKind, IssueKey]]:
            """Read the relations the fake stored for an issue.

            Args:
                key: The issue.

            Returns:
                The issue's relations, read from its side.
            """
            return sorted(tracker.relations.get(key, set()))

        return TrackerBackend(
            tracker=tracker,
            team_key="CON",
            project_id=PROJECT,
            tag=lambda title: f"[contract] {title}",
            name=lambda text: f"contract-{text}",
            triage_enabled=True,
            links=links,
            priority=priority,
            attachments=attachments,
            add_document=add_document,
            add_initiative=add_initiative,
            relations=relations,
        )

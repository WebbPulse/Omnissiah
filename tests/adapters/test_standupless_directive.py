"""Tests for reading a scope's directive from Standupless, against a mocked API."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
import respx

from omnissiah.adapters.standupless import StanduplessConfig, StanduplessTracker
from omnissiah.core import AuthMode, Secret
from omnissiah.core.directive import directive_version
from omnissiah.core.manifest import TrackerScope, TrackerScopeKind

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

pytestmark = [pytest.mark.anyio, pytest.mark.component]

API = "https://api.example.test"
WEB = "https://app.example.test"
WS = "ws1"
BASE = f"/api/workspaces/{WS}"
TOKEN = "sk-standupless-very-secret"  # noqa: S105
EDITED_AT = datetime(2026, 12, 10, 2, 21, tzinfo=UTC)
DESCRIPTION = "# Omnissiah\n\n## Agent directive\n\nShip the CLI first.\n\n## Notes\nLater."


@dataclass(slots=True)
class FixedCredentials:
    """A credential provider that returns one Standupless API key."""

    secret: Secret | None

    @property
    def auth_mode(self) -> AuthMode:
        """The auth mode, which the tracker does not read."""
        return AuthMode.API_KEY

    async def resolve(self) -> Secret | None:
        """Return the configured key.

        Returns:
            The key.
        """
        return self.secret


def scope_json(scope_id: str, description: str | None) -> dict[str, object]:
    """Build a project or initiative as the Standupless API returns it."""
    return {
        "id": scope_id,
        "name": "Omnissiah",
        "description": description,
        "updated_at": EDITED_AT.isoformat(),
    }


@pytest.fixture
def api() -> Iterator[respx.MockRouter]:
    """Mock the Standupless API with the workspace in place."""
    with respx.mock(base_url=API, assert_all_called=False) as router:
        router.get(BASE).respond(json={"id": WS, "slug": "acme", "name": "Acme"})
        yield router


@pytest.fixture
async def tracker() -> AsyncIterator[StanduplessTracker]:
    """A tracker for the mocked workspace, holding a valid key."""
    config = StanduplessConfig(workspace_id=WS, api_url=API, web_url=WEB)
    async with StanduplessTracker(config, FixedCredentials(Secret(TOKEN))) as subject:
        yield subject


async def test_project_directive_is_read_but_never_trusted(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """The API does not name the description's last editor, so the author is unknown."""
    api.get(f"{BASE}/projects/pr-1").respond(json=scope_json("pr-1", DESCRIPTION))
    directive = await tracker.scope_directive(TrackerScope(TrackerScopeKind.PROJECT, "pr-1"))
    assert directive is not None
    assert directive.text == "Ship the CLI first."
    assert directive.author_ids == ()
    assert not directive.author_is_human
    assert directive.version == directive_version("Ship the CLI first.", EDITED_AT)
    assert directive.url == f"{WEB}/w/acme/projects/pr-1"


async def test_initiative_directive_is_read_from_the_initiative(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """An initiative scope reads the initiative and links to it."""
    api.get(f"{BASE}/initiatives/in-1").respond(
        json=scope_json("in-1", "## Agent directive\nCoordinate.")
    )
    directive = await tracker.scope_directive(TrackerScope(TrackerScopeKind.INITIATIVE, "in-1"))
    assert directive is not None
    assert directive.text == "Coordinate."
    assert directive.url == f"{WEB}/w/acme/initiatives/in-1"


@pytest.mark.parametrize("description", [None, "", "# Omnissiah\nNo directive."])
async def test_description_without_a_directive_is_none(
    api: respx.MockRouter, tracker: StanduplessTracker, description: str | None
) -> None:
    """Without an `Agent directive` section there is no directive."""
    api.get(f"{BASE}/projects/pr-1").respond(json=scope_json("pr-1", description))
    assert await tracker.scope_directive(TrackerScope(TrackerScopeKind.PROJECT, "pr-1")) is None


async def test_adhoc_scope_reads_nothing(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """The ad-hoc scope has no project or initiative to read."""
    assert await tracker.scope_directive(TrackerScope(TrackerScopeKind.ADHOC, "")) is None
    assert not api.calls


async def test_missing_scope_raises_key_error(
    api: respx.MockRouter, tracker: StanduplessTracker
) -> None:
    """A 404 becomes a KeyError."""
    api.get(f"{BASE}/projects/gone").respond(404, json={"detail": "not found"})
    with pytest.raises(KeyError):
        await tracker.scope_directive(TrackerScope(TrackerScopeKind.PROJECT, "gone"))

"""Tests for reading a scope's directive from Linear, against a GraphQL server served by respx."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import httpx
import pytest
import respx

from omnissiah.adapters.linear import LINEAR_API_URL, LinearClient, LinearTracker
from omnissiah.adapters.linear.parse import as_object, field_object, field_str
from omnissiah.core.directive import directive_version
from omnissiah.core.manifest import TrackerScope, TrackerScopeKind
from omnissiah.core.models import Secret

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

pytestmark = [pytest.mark.anyio, pytest.mark.component]

TOKEN = "lin_oauth_test_token_value"  # noqa: S105
EDITED = "2026-12-10T02:21:00.000Z"
EDITED_AT = datetime(2026, 12, 10, 2, 21, tzinfo=UTC)
EARLIER = "2026-12-10T01:00:00.000Z"
DESCRIPTION = "# Omnissiah\n\n## Agent directive\n\nShip the CLI first.\n\n## Notes\nLater."
PROJECT = TrackerScope(TrackerScopeKind.PROJECT, "proj-1")
INITIATIVE = TrackerScope(TrackerScopeKind.INITIATIVE, "init-1")

type Json = dict[str, object]


@dataclass
class FakeLinear:
    """A Linear workspace holding projects, initiatives, content histories and users."""

    scopes: dict[str, Json] = field(default_factory=dict[str, Json])
    histories: dict[str, list[Json]] = field(default_factory=dict[str, list[Json]])
    users: list[Json] = field(default_factory=list[Json])
    operations: list[str] = field(default_factory=list[str])

    def add_scope(self, scope_id: str, content: str | None, *, edited: str = EDITED) -> None:
        """Store a project or initiative whose description was last edited at `edited`."""
        self.scopes[scope_id] = {
            "id": scope_id,
            "url": f"https://linear.app/acme/project/{scope_id}",
            "updatedAt": edited,
            "content": content,
            "documentContent": {"id": f"content-{scope_id}", "updatedAt": edited},
        }

    def add_edit(self, scope_id: str, *actors: str, at: str = EDITED) -> None:
        """Record an edit to a description, newest first as Linear lists the history."""
        entry: Json = {"actorIds": list(actors), "contentDataSnapshotAt": at}
        self.histories.setdefault(f"content-{scope_id}", []).insert(0, entry)

    def add_user(
        self, user_id: str, *, app: bool = False, guest: bool = False, active: bool = True
    ) -> None:
        """Store a workspace user."""
        self.users.append({"id": user_id, "app": app, "guest": guest, "active": active})

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Answer one GraphQL request."""
        payload = as_object(json.loads(request.content), "payload")
        operation = field_str(payload, "operationName")
        variables = field_object(payload, "variables")
        self.operations.append(operation)
        if operation in {"ProjectDirective", "InitiativeDirective"}:
            key = "project" if operation == "ProjectDirective" else "initiative"
            return httpx.Response(200, json={"data": {key: self.scopes.get(str(variables["id"]))}})
        if operation == "DocumentContentHistory":
            history = self.histories.get(str(variables["id"]), [])
            return httpx.Response(
                200,
                json={"data": {"documentContentHistory": {"success": True, "history": history}}},
            )
        assert operation == "DirectiveAuthors"
        wanted = variables["ids"]
        assert isinstance(wanted, list)
        nodes = [user for user in self.users if user["id"] in wanted]
        return httpx.Response(200, json={"data": {"users": {"nodes": nodes}}})


@pytest.fixture
def linear() -> Iterator[FakeLinear]:
    """Serve the fake workspace at the GraphQL endpoint."""
    fake = FakeLinear()
    with respx.mock(assert_all_called=False) as router:
        router.post(LINEAR_API_URL).mock(side_effect=fake.handle)
        yield fake


@pytest.fixture
def tracker() -> LinearTracker:
    """Make a tracker over the fake workspace."""
    return LinearTracker(LinearClient(Secret(TOKEN), http=httpx.AsyncClient()))


async def test_human_edited_directive_is_trusted(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """A directive whose newest edit is by active human members is trusted."""
    linear.add_scope("proj-1", DESCRIPTION)
    linear.add_edit("proj-1", "u-bot", at=EARLIER)
    linear.add_edit("proj-1", "u-ada", "u-bob")
    linear.add_user("u-ada")
    linear.add_user("u-bob")
    directive = await tracker.scope_directive(PROJECT)
    assert directive is not None
    assert directive.text == "Ship the CLI first."
    assert directive.author_ids == ("u-ada", "u-bob")
    assert directive.author_is_human
    assert directive.updated_at == EDITED_AT
    assert directive.version == directive_version("Ship the CLI first.", EDITED_AT)
    assert directive.url == "https://linear.app/acme/project/proj-1"
    assert linear.operations == ["ProjectDirective", "DocumentContentHistory", "DirectiveAuthors"]


@pytest.mark.parametrize("user", [{"app": True}, {"guest": True}, {"active": False}, None], ids=str)
async def test_directive_last_edited_by_a_non_member_is_untrusted(
    linear: FakeLinear, tracker: LinearTracker, user: Mapping[str, bool] | None
) -> None:
    """An app, a guest, a deactivated or an unknown user makes the directive untrusted."""
    linear.add_scope("proj-1", DESCRIPTION)
    linear.add_edit("proj-1", "u-ada", "u-other")
    linear.add_user("u-ada")
    if user is not None:
        linear.add_user("u-other", **user)
    directive = await tracker.scope_directive(PROJECT)
    assert directive is not None
    assert directive.author_ids == ("u-ada", "u-other")
    assert not directive.author_is_human


async def test_edit_missing_from_the_history_leaves_the_author_unknown(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """If the newest history entry predates the last edit, nobody is credited with it."""
    linear.add_scope("proj-1", DESCRIPTION)
    linear.add_edit("proj-1", "u-ada", at=EARLIER)
    linear.add_user("u-ada")
    directive = await tracker.scope_directive(PROJECT)
    assert directive is not None
    assert directive.author_ids == ()
    assert not directive.author_is_human
    assert "DirectiveAuthors" not in linear.operations


async def test_empty_history_leaves_the_author_unknown(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """A description with no recorded history has no known author."""
    linear.add_scope("proj-1", DESCRIPTION)
    directive = await tracker.scope_directive(PROJECT)
    assert directive is not None
    assert not directive.author_is_human


async def test_initiative_directive_is_read_from_the_initiative(
    linear: FakeLinear, tracker: LinearTracker
) -> None:
    """An initiative scope reads the initiative's description."""
    linear.add_scope("init-1", "## Agent directive\nCoordinate.")
    linear.add_edit("init-1", "u-ada")
    linear.add_user("u-ada")
    directive = await tracker.scope_directive(INITIATIVE)
    assert directive is not None
    assert directive.text == "Coordinate."
    assert directive.author_is_human
    assert linear.operations[0] == "InitiativeDirective"


@pytest.mark.parametrize("content", [None, "", "# Omnissiah\nNo directive."])
async def test_description_without_a_directive_is_none(
    linear: FakeLinear, tracker: LinearTracker, content: str | None
) -> None:
    """Without an `Agent directive` section there is no directive and no history read."""
    linear.add_scope("proj-1", content)
    assert await tracker.scope_directive(PROJECT) is None
    assert linear.operations == ["ProjectDirective"]


async def test_adhoc_scope_reads_nothing(linear: FakeLinear, tracker: LinearTracker) -> None:
    """The ad-hoc scope has no project or initiative to read."""
    assert await tracker.scope_directive(TrackerScope(TrackerScopeKind.ADHOC, "")) is None
    assert linear.operations == []


async def test_missing_scope_raises_key_error(linear: FakeLinear, tracker: LinearTracker) -> None:
    """A project Linear does not have is a KeyError."""
    with pytest.raises(KeyError):
        await tracker.scope_directive(PROJECT)
    assert linear.operations == ["ProjectDirective"]

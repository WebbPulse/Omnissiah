"""Tests for reading tracker issues for scope routing, as Standupless and Linear alike."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, cast

import httpx
import pytest
import respx

from omnissiah.adapters.linear.app_token import LINEAR_OAUTH_URL
from omnissiah.adapters.linear.client import LINEAR_API_URL
from omnissiah.cloud.ingress.signatures import Provider
from omnissiah.cloud.router.issues import (
    LINEAR_TOKEN_MAX_AGE_SECONDS,
    IssueLookupError,
    LinearCredential,
    LookedUpIssues,
    TrackerIssuesSource,
    TrackerUnavailableError,
)
from omnissiah.core.models import StatusCategory
from omnissiah.observability.redaction import Redactor
from tests.qa_account_fakes import FakeSecretsManager
from tests.router.support import FakeIssues, tracker_issue

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = [pytest.mark.anyio, pytest.mark.component]

STANDUPLESS_API: Final = "https://api.standupless.example.test"
WORKSPACE: Final = "ws1"
BASE: Final = f"/api/workspaces/{WORKSPACE}"
STANDUPLESS_SECRET: Final = "omnissiah/trackers/standupless"  # noqa: S105
LINEAR_SECRET: Final = "omnissiah/trackers/linear"  # noqa: S105
STANDUPLESS_KEY: Final = "sk-standupless-router-key"
LINEAR_KEY: Final = "lin_api_router_key"
CLIENT_SECRET: Final = "linear-client-secret-value"  # noqa: S105
MINTED: Final = "lin_oauth_minted_router_token"

type Json = dict[str, object]


@dataclass
class Clock:
    """A monotonic clock the test moves by hand.

    Attributes:
        now: The current reading, in seconds.
    """

    now: float = 1000.0

    def __call__(self) -> float:
        """Read the clock.

        Returns:
            The current reading.
        """
        return self.now


@dataclass
class FakeLinear:
    """A Linear GraphQL endpoint holding issues by identifier and ID.

    Attributes:
        issues: Each issue node, by identifier.
        failing: Whether every request is answered with a server error.
        authorizations: The Authorization header of each request, in order.
    """

    issues: dict[str, Json] = field(default_factory=dict[str, Json])
    failing: bool = False
    authorizations: list[str] = field(default_factory=list[str])

    def add(self, key: str, *, labels: tuple[str, ...] = (), state: str = "started") -> None:
        """Store an issue.

        Args:
            key: Its identifier.
            labels: Its label names.
            state: Its workflow state type.
        """
        self.issues[key] = {
            "id": f"uuid-{key}",
            "identifier": key,
            "title": f"Title of {key}",
            "description": None,
            "url": f"https://linear.app/acme/issue/{key}",
            "state": {"name": state.title(), "type": state},
            "assignee": None,
            "delegate": None,
            "labels": {"nodes": [{"name": name} for name in labels]},
            "project": None,
            "parent": None,
        }

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Answer one GraphQL request.

        Args:
            request: The request.

        Returns:
            The issue it names, Linear's not-found error, or a server error.
        """
        self.authorizations.append(request.headers["Authorization"])
        if self.failing:
            return httpx.Response(500, text="down")
        payload = cast("Json", json.loads(request.content))
        wanted = cast("Json", payload["variables"]).get("id")
        for key, issue in self.issues.items():
            if wanted in {key, issue["id"]}:
                return httpx.Response(200, json={"data": {"issue": issue}})
        return httpx.Response(
            200,
            json={
                "errors": [
                    {"message": "Entity not found: Issue", "extensions": {"code": "INPUT_ERROR"}}
                ],
                "data": None,
            },
        )


@pytest.fixture
def linear() -> Iterator[FakeLinear]:
    """Serve a fake Linear workspace, so no test reaches the network.

    Yields:
        The workspace.
    """
    fake = FakeLinear()
    with respx.mock(assert_all_called=False) as router:
        router.post(LINEAR_API_URL).mock(side_effect=fake.handle)
        yield fake


@pytest.fixture
def standupless() -> Iterator[respx.MockRouter]:
    """Mock the Standupless API with one team and its statuses and labels.

    Yields:
        The router to register issues on.
    """
    with respx.mock(base_url=STANDUPLESS_API, assert_all_called=False) as router:
        router.get(BASE).respond(json={"id": WORKSPACE, "slug": "acme", "name": "Acme"})
        router.get(f"{BASE}/teams").respond(
            json={"teams": [{"id": "team-eng", "key_prefix": "ENG"}]}
        )
        router.get(f"{BASE}/teams/team-eng/statuses").respond(
            json={
                "statuses": [
                    {"id": "st-doing", "name": "Doing", "category": "started", "position": 0},
                    {"id": "st-done", "name": "Done", "category": "completed", "position": 1},
                ]
            }
        )
        router.get(f"{BASE}/teams/team-eng/labels").respond(
            json={"labels": [{"id": "lb-review", "name": "review"}]}
        )
        router.get(f"{BASE}/members").respond(json={"members": []})
        yield router


def standupless_issue(key: str, **overrides: object) -> Json:
    """Build an issue as the Standupless API returns it.

    Args:
        key: Its key.
        **overrides: Fields to replace.

    Returns:
        The issue body.
    """
    body: Json = {
        "id": f"id-{key}",
        "key": key,
        "title": f"Title of {key}",
        "team_id": "team-eng",
        "status_id": "st-doing",
        "body": "",
        "label_ids": [],
        "assignee_id": None,
        "project_id": None,
        "parent_key": None,
        "in_triage": False,
    }
    body.update(overrides)
    return body


def source(
    values: dict[str, str] | None = None,
    *,
    standupless_secret: str = STANDUPLESS_SECRET,
    linear_secret: str = LINEAR_SECRET,
    clock: Clock | None = None,
    redactor: Redactor | None = None,
) -> TrackerIssuesSource:
    """Build a source over fake secrets.

    Args:
        values: Each secret's value, by name.
        standupless_secret: The Standupless secret's name, or empty for none.
        linear_secret: The Linear secret's name, or empty for none.
        clock: The clock that ages a minted Linear token.
        redactor: Where credentials are registered.

    Returns:
        The source.
    """
    return TrackerIssuesSource(
        secrets=FakeSecretsManager(dict(values or {})),
        redactor=redactor or Redactor(),
        standupless_secret=standupless_secret,
        linear_secret=linear_secret,
        standupless_api_url=STANDUPLESS_API,
        clock=clock or Clock(),
    )


def oauth() -> str:
    """Encode an OAuth app's Linear credential.

    Returns:
        The secret's value.
    """
    return json.dumps({"client_id": "client-1", "client_secret": CLIENT_SECRET})


async def test_looked_up_issues_read_each_issue_once_per_invocation() -> None:
    """A batch of changes to one issue reads it once, missing issues included."""
    reader = FakeIssues(issues={(Provider.LINEAR, "ENG-1"): tracker_issue()})
    looked_up = LookedUpIssues(reader)

    first = await looked_up.of(Provider.LINEAR, "ENG-1", None)
    again = await looked_up.of(Provider.LINEAR, "ENG-1", None)
    missing = await looked_up.of(Provider.LINEAR, "ENG-9", None)
    missing_again = await looked_up.of(Provider.LINEAR, "ENG-9", None)

    assert first is again
    assert missing is None
    assert missing_again is None
    assert reader.reads == [(Provider.LINEAR, "ENG-1", None), (Provider.LINEAR, "ENG-9", None)]


async def test_a_failed_read_is_not_cached() -> None:
    """A read that fails raises each time, so a later read may succeed."""
    reader = FakeIssues(failing=True)
    looked_up = LookedUpIssues(reader)

    for _ in range(2):
        with pytest.raises(IssueLookupError):
            await looked_up.of(Provider.STANDUPLESS, "ENG-1", WORKSPACE)

    assert len(reader.reads) == 2


async def test_a_standupless_issue_is_read_with_the_secrets_key(
    standupless: respx.MockRouter,
) -> None:
    """A Standupless issue is read from the workspace with the API key from the secret."""
    route = standupless.get(f"{BASE}/issues/by-key/ENG-1").respond(
        json=standupless_issue("ENG-1", label_ids=["lb-review"])
    )
    redactor = Redactor()
    subject = source({STANDUPLESS_SECRET: STANDUPLESS_KEY}, redactor=redactor)

    async with subject.session() as session:
        issue = await session.get_issue(Provider.STANDUPLESS, "ENG-1", WORKSPACE)

    assert issue is not None
    assert issue.key == "ENG-1"
    assert issue.labels == ("review",)
    assert issue.status.category is StatusCategory.STARTED
    assert route.calls.last.request.headers["Authorization"] == f"Bearer {STANDUPLESS_KEY}"
    assert STANDUPLESS_KEY not in redactor.scrub(f"key {STANDUPLESS_KEY}")


async def test_a_standupless_issue_the_workspace_lacks_is_none(
    standupless: respx.MockRouter,
) -> None:
    """A 404 is an issue the tracker does not have, not a failure."""
    standupless.get(f"{BASE}/issues/by-key/ENG-404").respond(404, json={"detail": "nope"})

    async with source({STANDUPLESS_SECRET: STANDUPLESS_KEY}).session() as session:
        assert await session.get_issue(Provider.STANDUPLESS, "ENG-404", WORKSPACE) is None


async def test_a_failing_standupless_read_is_a_lookup_error(
    standupless: respx.MockRouter,
) -> None:
    """A server error is a lookup error naming the issue, never the key."""
    standupless.get(f"{BASE}/issues/by-key/ENG-1").respond(500, json={"detail": "down"})

    async with source({STANDUPLESS_SECRET: STANDUPLESS_KEY}).session() as session:
        with pytest.raises(IssueLookupError, match="ENG-1") as caught:
            await session.get_issue(Provider.STANDUPLESS, "ENG-1", WORKSPACE)

    assert STANDUPLESS_KEY not in str(caught.value)


@pytest.mark.parametrize(
    ("values", "secret", "workspace"),
    [
        ({STANDUPLESS_SECRET: STANDUPLESS_KEY}, STANDUPLESS_SECRET, None),
        ({STANDUPLESS_SECRET: STANDUPLESS_KEY}, "", WORKSPACE),
        ({}, STANDUPLESS_SECRET, WORKSPACE),
    ],
    ids=["no-workspace", "no-secret-configured", "secret-unreadable"],
)
async def test_standupless_without_a_workspace_or_key_is_unavailable(
    standupless: respx.MockRouter,
    values: dict[str, str],
    secret: str,
    workspace: str | None,
) -> None:
    """Without a workspace, a configured secret or a readable key, Standupless is unavailable."""
    route = standupless.get(f"{BASE}/issues/by-key/ENG-1").respond(json=standupless_issue("ENG-1"))

    async with source(values, standupless_secret=secret).session() as session:
        with pytest.raises(TrackerUnavailableError):
            await session.get_issue(Provider.STANDUPLESS, "ENG-1", workspace)

    assert not route.called


async def test_a_linear_issue_is_read_by_identifier_or_id_with_an_api_key(
    linear: FakeLinear,
) -> None:
    """A Linear API key is sent bare, and an issue is found by its identifier or UUID."""
    linear.add("ENG-1", labels=("review",))
    redactor = Redactor()
    subject = source({LINEAR_SECRET: json.dumps({"api_key": LINEAR_KEY})}, redactor=redactor)

    async with subject.session() as session:
        by_key = await session.get_issue(Provider.LINEAR, "ENG-1", None)
        by_id = await session.get_issue(Provider.LINEAR, "uuid-ENG-1", None)

    assert by_key is not None
    assert by_id is not None
    assert by_key.key == by_id.key == "ENG-1"
    assert by_key.labels == ("review",)
    assert linear.authorizations == [LINEAR_KEY, LINEAR_KEY]
    assert LINEAR_KEY not in redactor.scrub(LINEAR_KEY)


async def test_a_linear_issue_linear_lacks_is_none(linear: FakeLinear) -> None:
    """Linear's not-found error is an issue the tracker does not have."""
    subject = source({LINEAR_SECRET: json.dumps({"api_key": LINEAR_KEY})})

    async with subject.session() as session:
        assert await session.get_issue(Provider.LINEAR, "ENG-404", None) is None

    assert linear.authorizations == [LINEAR_KEY]


async def test_an_oauth_apps_token_is_minted_once_and_kept_across_invocations(
    linear: FakeLinear,
) -> None:
    """An OAuth app's token is minted once, then reused by later invocations until it ages out."""
    linear.add("ENG-1")
    clock = Clock()
    redactor = Redactor()
    subject = source({LINEAR_SECRET: oauth()}, clock=clock, redactor=redactor)
    with respx.mock(assert_all_called=False) as tokens:
        mint = tokens.post(LINEAR_OAUTH_URL).respond(json={"access_token": MINTED})
        tokens.post(LINEAR_API_URL).mock(side_effect=linear.handle)

        for _ in range(2):
            async with subject.session() as session:
                assert await session.get_issue(Provider.LINEAR, "ENG-1", None) is not None
        assert mint.call_count == 1

        clock.now += LINEAR_TOKEN_MAX_AGE_SECONDS
        async with subject.session() as session:
            assert await session.get_issue(Provider.LINEAR, "ENG-1", None) is not None
        assert mint.call_count == 2

    assert linear.authorizations == [f"Bearer {MINTED}"] * 3
    assert CLIENT_SECRET not in redactor.scrub(CLIENT_SECRET)
    assert MINTED not in redactor.scrub(MINTED)


async def test_a_failed_linear_read_drops_the_kept_token(linear: FakeLinear) -> None:
    """A failed read is a lookup error, and the next invocation mints a fresh token."""
    linear.add("ENG-1")
    subject = source({LINEAR_SECRET: oauth()})
    with respx.mock(assert_all_called=False) as tokens:
        mint = tokens.post(LINEAR_OAUTH_URL).respond(json={"access_token": MINTED})
        tokens.post(LINEAR_API_URL).mock(side_effect=linear.handle)

        linear.failing = True
        async with subject.session() as session:
            with pytest.raises(IssueLookupError, match="ENG-1"):
                await session.get_issue(Provider.LINEAR, "ENG-1", None)

        linear.failing = False
        async with subject.session() as session:
            assert await session.get_issue(Provider.LINEAR, "ENG-1", None) is not None

    assert mint.call_count == 2


async def test_a_refused_mint_is_a_lookup_error(linear: FakeLinear) -> None:
    """Linear refusing to mint a token is a lookup error that never quotes the secret."""
    subject = source({LINEAR_SECRET: oauth()})
    with respx.mock(assert_all_called=False) as tokens:
        tokens.post(LINEAR_OAUTH_URL).respond(400, json={"error": "invalid_client"})
        tokens.post(LINEAR_API_URL).mock(side_effect=linear.handle)

        async with subject.session() as session:
            with pytest.raises(IssueLookupError) as caught:
                await session.get_issue(Provider.LINEAR, "ENG-1", None)

    assert CLIENT_SECRET not in str(caught.value)
    assert not linear.authorizations


@pytest.mark.parametrize(
    ("values", "secret"),
    [
        ({LINEAR_SECRET: json.dumps({"api_key": LINEAR_KEY})}, ""),
        ({}, LINEAR_SECRET),
        ({LINEAR_SECRET: "not json"}, LINEAR_SECRET),
    ],
    ids=["no-secret-configured", "secret-unreadable", "secret-malformed"],
)
async def test_linear_without_a_usable_credential_is_unavailable(
    linear: FakeLinear, values: dict[str, str], secret: str
) -> None:
    """Without a configured, readable and well-formed credential, Linear is unavailable."""
    async with source(values, linear_secret=secret).session() as session:
        with pytest.raises(TrackerUnavailableError):
            await session.get_issue(Provider.LINEAR, "ENG-1", None)

    assert not linear.authorizations


async def test_github_is_not_a_tracker_issues_are_read_from() -> None:
    """A GitHub issue key is not read as a tracker issue."""
    async with source().session() as session:
        with pytest.raises(TrackerUnavailableError):
            await session.get_issue(Provider.GITHUB, "acme/mono#1", None)


@pytest.mark.parametrize(
    ("raw", "api_key", "client_id"),
    [
        (json.dumps({"api_key": LINEAR_KEY}), LINEAR_KEY, ""),
        (json.dumps({"client_id": "client-1", "client_secret": CLIENT_SECRET}), None, "client-1"),
        (
            json.dumps({"api_key": LINEAR_KEY, "client_id": "c", "client_secret": "s"}),
            LINEAR_KEY,
            "",
        ),
    ],
)
def test_a_linear_credential_holds_a_key_or_an_oauth_app(
    raw: str, api_key: str | None, client_id: str
) -> None:
    """An API key wins over an OAuth app's client credentials."""
    credential = LinearCredential.parse(raw)

    assert (None if credential.api_key is None else credential.api_key.reveal()) == api_key
    assert credential.client_id == client_id


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "not json",
        "[]",
        json.dumps({"api_key": ""}),
        json.dumps({"client_id": "client-1"}),
        json.dumps({"client_id": "", "client_secret": CLIENT_SECRET}),
        json.dumps({"client_id": "client-1", "client_secret": 7}),
    ],
)
def test_a_malformed_linear_credential_is_unavailable_and_never_quoted(raw: str) -> None:
    """A credential holding neither a key nor a whole OAuth app is refused without its value."""
    with pytest.raises(TrackerUnavailableError) as caught:
        LinearCredential.parse(raw)

    assert CLIENT_SECRET not in str(caught.value)

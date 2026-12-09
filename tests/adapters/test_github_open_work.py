"""Tests for `GitHubOpenPullRequests`, the open-pull-request half of the default re-wake."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import httpx
import pytest
import respx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from omnissiah.adapters.github import GitHubApiError, GitHubAppAuth, GitHubOpenPullRequests
from omnissiah.core import DEFAULT_REWAKE_DELAY, any_open_work, default_rewake
from omnissiah.core.manifest import parse_manifest
from omnissiah.core.models import AgentId, Secret

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

pytestmark = pytest.mark.anyio

API = "https://api.github.com"
BASE = "/repos/WebbPulse/omnissiah"
SLUG = "omnissiah"
OMNI = AgentId("project-OMNI")
WEB = AgentId("project-WEB")
REPO_ID = 1
APP_USER: dict[str, object] = {"login": "omnissiah[bot]", "id": 7, "type": "Bot"}
HUMAN_USER: dict[str, object] = {"login": "T-Webb1", "id": 8, "type": "User"}
MANIFEST = """\
version: 1
scopes:
  - id: omni
    tracker: {kind: project, id: OMNI}
    repos:
      - repo: WebbPulse/omnissiah
        paths: ["src/**"]
    checks: []
    autonomy: act
    model: claude-opus-5-5
  - id: web
    tracker: {kind: project, id: WEB}
    repos:
      - repo: WebbPulse/omnissiah
        paths: ["web/**"]
    checks: []
    autonomy: act
    model: claude-opus-5-5
"""


class StaticKey:
    """A private key source that always returns the same key."""

    def __init__(self, pem: str) -> None:
        """Hold the key.

        Args:
            pem: The PEM-encoded private key.
        """
        self._key = Secret(pem)

    async def resolve(self) -> Secret | None:
        """Return the key.

        Returns:
            The key.
        """
        return self._key


@pytest.fixture(scope="module")
def private_pem() -> str:
    """Generate an RSA private key once for the module.

    Returns:
        The PEM-encoded key.
    """
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


@pytest.fixture
def github() -> Iterator[respx.MockRouter]:
    """Intercept every HTTP request, with the App's installation and token routes set up.

    Yields:
        The router to register GitHub routes on.
    """
    with respx.mock(base_url=API, assert_all_called=False) as mocked:
        mocked.get(f"{BASE}/installation").respond(200, json={"id": 42})
        mocked.post("/app/installations/42/access_tokens", name="mint").respond(
            201, json={"token": "ghs_open_work", "expires_at": "2099-01-01T00:00:00Z"}
        )
        yield mocked


@pytest.fixture
async def check(private_pem: str) -> AsyncIterator[GitHubOpenPullRequests]:
    """Make the open-pull-request check over the test manifest.

    Args:
        private_pem: The App's private key.

    Yields:
        The check.
    """
    async with httpx.AsyncClient() as client:
        app = GitHubAppAuth("123", StaticKey(private_pem), client=client)
        yield GitHubOpenPullRequests(parse_manifest(MANIFEST), app, app_slug=SLUG, client=client)


def _pull(
    number: int = 5,
    *,
    user: dict[str, object] = APP_USER,
    head_repo_id: int | None = REPO_ID,
    head_sha: str = "a" * 40,
) -> dict[str, object]:
    """Build an open GitHub pull request payload.

    Args:
        number: The pull request number.
        user: Who opened it.
        head_repo_id: The repository the head branch lives in, or None if deleted.
        head_sha: The head commit.

    Returns:
        The payload.
    """
    head_repo = None if head_repo_id is None else {"id": head_repo_id}
    return {
        "number": number,
        "state": "open",
        "user": user,
        "head": {"ref": "tw/x", "sha": head_sha, "repo": head_repo},
        "base": {"ref": "staging", "sha": "c" * 40, "repo": {"id": REPO_ID}},
    }


def _open(github: respx.MockRouter, *pulls: dict[str, object]) -> respx.Route:
    """Serve the repository's open pull requests.

    Args:
        github: The router.
        pulls: The open pull requests.

    Returns:
        The route.
    """
    return github.get(f"{BASE}/pulls", params={"state": "open"}).respond(200, json=list(pulls))


def _files(github: respx.MockRouter, number: int, *paths: str) -> respx.Route:
    """Serve the files a pull request changes.

    Args:
        github: The router.
        number: The pull request number.
        paths: The changed paths.

    Returns:
        The route.
    """
    return github.get(f"{BASE}/pulls/{number}/files").respond(
        200, json=[{"filename": path} for path in paths]
    )


async def test_an_open_pull_request_the_sme_owns_is_open_work(
    github: respx.MockRouter, check: GitHubOpenPullRequests
) -> None:
    """The App's open pull request on the SME's paths counts for that SME."""
    _open(github, _pull())
    _files(github, 5, "src/omnissiah/core/rewake.py")
    assert await check(OMNI)


async def test_another_smes_pull_request_is_not_open_work(
    github: respx.MockRouter, check: GitHubOpenPullRequests
) -> None:
    """A pull request on another scope's paths counts for that scope only."""
    _open(github, _pull())
    _files(github, 5, "web/index.html")
    assert not await check(OMNI)
    assert await check(WEB)


async def test_no_open_pull_request_is_no_open_work(
    github: respx.MockRouter, check: GitHubOpenPullRequests
) -> None:
    """Merged and closed pull requests are not listed as open, so nothing counts."""
    listed = _open(github)
    assert not await check(OMNI)
    assert listed.call_count == 1


async def test_a_humans_or_a_forks_pull_request_is_not_open_work(
    github: respx.MockRouter, check: GitHubOpenPullRequests
) -> None:
    """Only pull requests the App opened from the repository's own branches count."""
    _open(
        github,
        _pull(1, user=HUMAN_USER),
        _pull(2, head_repo_id=99),
        _pull(3, head_repo_id=None),
    )
    files = github.get(url__regex=rf"{BASE}/pulls/\d+/files").respond(
        200, json=[{"filename": "src/x.py"}]
    )
    assert not await check(OMNI)
    assert files.call_count == 0


async def test_an_agent_without_a_scope_asks_nothing(
    github: respx.MockRouter, check: GitHubOpenPullRequests
) -> None:
    """An agent no manifest scope names has no repositories to ask."""
    listed = _open(github, _pull())
    assert not await check(AgentId("project-UNKNOWN"))
    assert listed.call_count == 0


async def test_owners_are_read_once_per_head_commit(
    github: respx.MockRouter, check: GitHubOpenPullRequests
) -> None:
    """The changed files are fetched again only after the head moves."""
    listed = _open(github, _pull())
    files = _files(github, 5, "web/index.html")
    assert not await check(OMNI)
    assert not await check(OMNI)
    assert files.call_count == 1
    listed.respond(200, json=[_pull(head_sha="b" * 40)])
    assert not await check(OMNI)
    assert files.call_count == 2


async def test_every_page_of_open_pull_requests_is_read(
    github: respx.MockRouter, check: GitHubOpenPullRequests
) -> None:
    """An owned pull request on a later page still counts."""
    later = f"{API}{BASE}/pulls?state=open&page=2"
    github.get(f"{BASE}/pulls", params={"page": "2"}).respond(200, json=[_pull(6)])
    github.get(f"{BASE}/pulls", params={"state": "open", "per_page": "100"}).respond(
        200, json=[_pull(5)], headers={"Link": f'<{later}>; rel="next"'}
    )
    _files(github, 5, "web/index.html")
    _files(github, 6, "src/omnissiah/core/rewake.py")
    assert await check(OMNI)


async def test_a_next_link_off_the_api_is_refused(
    github: respx.MockRouter, check: GitHubOpenPullRequests
) -> None:
    """The installation token never follows a `next` link outside the API."""
    github.get(f"{BASE}/pulls").respond(
        200, json=[], headers={"Link": '<https://evil.example/pulls?page=2>; rel="next"'}
    )
    with pytest.raises(GitHubApiError, match="outside the GitHub API"):
        await check(OMNI)


async def test_an_error_status_raises(
    github: respx.MockRouter, check: GitHubOpenPullRequests
) -> None:
    """A GitHub failure is raised, not read as no open work."""
    github.get(f"{BASE}/pulls").respond(502, json={"message": "Bad Gateway"})
    with pytest.raises(GitHubApiError, match="502: Bad Gateway"):
        await check(OMNI)


async def test_a_turn_that_leaves_an_owned_pull_request_open_is_rewoken_in_an_hour(
    github: respx.MockRouter, check: GitHubOpenPullRequests
) -> None:
    """With no tracker work, the SME's open pull request alone earns the default re-wake."""

    async def no_tracker_work(agent_id: AgentId) -> bool:
        """Find no started issues for any SME."""
        del agent_id
        return False

    _open(github, _pull())
    _files(github, 5, "src/omnissiah/core/rewake.py")
    now = datetime(2026, 1, 1, tzinfo=UTC)
    open_work = any_open_work(no_tracker_work, check)
    rewake = default_rewake(OMNI, now=now, open_work=await open_work(OMNI))
    assert rewake is not None
    assert rewake.due_at == now + DEFAULT_REWAKE_DELAY
    assert default_rewake(WEB, now=now, open_work=await open_work(WEB)) is None

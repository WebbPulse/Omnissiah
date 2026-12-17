"""Tests for reading a pull request's files as the GitHub App, for path routing."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final

import httpx
import pytest
import respx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from omnissiah.adapters.github.auth import GitHubAuthError
from omnissiah.cloud.router.entrypoint import github_files
from omnissiah.cloud.router.files import (
    CHECK_PERMISSIONS,
    ROUTER_PERMISSIONS,
    ChangedFiles,
    GitHubFilesSource,
    ParameterStorePrivateKey,
    PullRequestFilesError,
)
from omnissiah.observability.redaction import Redactor
from tests.ingress.support import FakeSsm

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

pytestmark = [pytest.mark.anyio, pytest.mark.component]

API: Final = "https://api.github.com"
APP_ID: Final = "6113810"
KEY_NAME: Final = "/omnissiah/github-app-private-key"
MINTED: Final = "ghs_routerreadonlytoken0001"
FILES: Final = "/repos/Acme/mono/pulls/7/files"
HEAD: Final = "a" * 40
CHECK_RUNS: Final = f"/repos/Acme/mono/commits/{HEAD}/check-runs"


@pytest.fixture(scope="module")
def private_pem() -> str:
    """Generate an RSA private key once for the module.

    Returns:
        The key, PEM-encoded.
    """
    return (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        .decode()
    )


@pytest.fixture
def router() -> Iterator[respx.MockRouter]:
    """Intercept every HTTP request, so no test reaches the network.

    Yields:
        The router to register GitHub routes on.
    """
    with respx.mock(base_url=API, assert_all_called=False) as mocked:
        yield mocked


@dataclass(slots=True)
class FakeFiles:
    """Pull request files from a mapping, counting each read.

    Attributes:
        files: Each pull request's files, by repository and number.
        reads: Each read's repository and number, in order.
        runs: Each commit's check runs, by repository and commit.
        run_reads: Each check runs read's repository and commit, in order.
    """

    files: dict[tuple[str, int], tuple[str, ...]] = field(
        default_factory=dict[tuple[str, int], tuple[str, ...]]
    )
    reads: list[tuple[str, int]] = field(default_factory=list[tuple[str, int]])
    runs: dict[tuple[str, str], list[dict[str, object]]] = field(
        default_factory=dict[tuple[str, str], list[dict[str, object]]]
    )
    run_reads: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])

    async def list_check_runs(self, repo: str, head_sha: str) -> Sequence[Mapping[str, object]]:
        """List a commit's check runs.

        Args:
            repo: The repository.
            head_sha: The commit.

        Returns:
            Its check runs.

        Raises:
            PullRequestFilesError: If the mapping does not hold the commit.
        """
        self.run_reads.append((repo, head_sha))
        if (repo, head_sha) not in self.runs:
            msg = f"{repo}@{head_sha} is unknown"
            raise PullRequestFilesError(msg)
        return self.runs[repo, head_sha]

    async def list_files(self, repo: str, number: int) -> Sequence[str]:
        """List a pull request's files.

        Args:
            repo: The repository.
            number: The pull request number.

        Returns:
            Its files.

        Raises:
            PullRequestFilesError: If the mapping does not hold the pull request.
        """
        self.reads.append((repo, number))
        if (repo, number) not in self.files:
            msg = f"{repo}#{number} is unknown"
            raise PullRequestFilesError(msg)
        return self.files[repo, number]


def source(private_pem: str, redactor: Redactor | None = None) -> GitHubFilesSource:
    """Make a files source over a fake Secrets Manager holding the key.

    Args:
        private_pem: The App's private key.
        redactor: The redactor, or None for a fresh one.

    Returns:
        The source.
    """
    return GitHubFilesSource(
        app_id=APP_ID,
        private_key=ParameterStorePrivateKey(
            client=FakeSsm({KEY_NAME: private_pem}), name=KEY_NAME
        ),
        redactor=redactor or Redactor(),
    )


def install(router: respx.MockRouter) -> respx.Route:
    """Register the installation lookup and the token endpoint.

    Args:
        router: The router.

    Returns:
        The token endpoint's route.
    """
    router.get("/repos/Acme/mono/installation").respond(200, json={"id": 42})
    expires = (datetime.now(UTC) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    return router.post("/app/installations/42/access_tokens").respond(
        201, json={"token": MINTED, "expires_at": expires}
    )


def page(start: int, count: int, next_page: int | None) -> httpx.Response:
    """Build one page of a pull request's files.

    Args:
        start: The first file's index.
        count: How many files the page holds.
        next_page: The next page's number, or None on the last page.

    Returns:
        The response.
    """
    headers = (
        {}
        if next_page is None
        else {"Link": f'<{API}{FILES}?per_page=100&page={next_page}>; rel="next"'}
    )
    return httpx.Response(
        200,
        json=[{"filename": f"src/f{i}.py"} for i in range(start, start + count)],
        headers=headers,
    )


async def test_files_are_read_once_per_head_commit() -> None:
    """A batch reads a pull request's files once per head commit, whatever the case."""
    fake = FakeFiles({("Acme/mono", 7): ("a.py",)})
    files = ChangedFiles(fake)

    assert await files.of("Acme/mono", 7, "a" * 40) == ("a.py",)
    assert await files.of("acme/MONO", 7, "a" * 40) == ("a.py",)
    assert await files.of("Acme/mono", 7, "b" * 40) == ("a.py",)

    assert fake.reads == [("Acme/mono", 7), ("Acme/mono", 7)]


async def test_a_failed_read_is_none_and_is_not_retried() -> None:
    """A pull request whose files cannot be read is None, read once per batch."""
    fake = FakeFiles()
    files = ChangedFiles(fake)

    assert await files.of("acme/mono", 8, None) is None
    assert await files.of("acme/mono", 8, None) is None

    assert fake.reads == [("acme/mono", 8)]


async def test_check_runs_are_read_afresh_on_every_call() -> None:
    """A head's check runs are never cached, and an unreadable head is None."""
    fake = FakeFiles(runs={("acme/mono", HEAD): [{"id": 1}]})
    files = ChangedFiles(fake)

    assert await files.check_runs("acme/mono", HEAD) == ({"id": 1},)
    fake.runs["acme/mono", HEAD].append({"id": 2})
    assert await files.check_runs("acme/mono", HEAD) == ({"id": 1}, {"id": 2})
    assert await files.check_runs("acme/mono", "b" * 40) is None

    assert fake.run_reads == [("acme/mono", HEAD), ("acme/mono", HEAD), ("acme/mono", "b" * 40)]


def runs_page(start: int, count: int, next_url: str | None) -> httpx.Response:
    """Build one page of a commit's check runs.

    Args:
        start: The first run's ID.
        count: How many runs the page holds.
        next_url: The next page's URL, or None on the last page.

    Returns:
        The response.
    """
    headers = {} if next_url is None else {"Link": f'<{next_url}>; rel="next"'}
    return httpx.Response(
        200,
        json={
            "total_count": 150,
            "check_runs": [{"id": i} for i in range(start, start + count)],
        },
        headers=headers,
    )


async def test_a_heads_check_runs_are_read_across_every_page(
    router: respx.MockRouter, private_pem: str
) -> None:
    """A head's check runs are read page by page, with a token narrowed to reading checks."""
    mint = install(router)
    second = f"{API}{CHECK_RUNS}?per_page=100&page=2"
    pages = iter([runs_page(0, 100, second), runs_page(100, 50, None)])
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Serve the next page, recording the request.

        Args:
            request: The request.

        Returns:
            The next page.
        """
        requests.append(request)
        return next(pages)

    router.get(CHECK_RUNS).mock(side_effect=respond)

    async with source(private_pem).session() as session:
        runs = await session.list_check_runs("Acme/mono", HEAD)

    assert [run["id"] for run in runs] == list(range(150))
    assert [request.url.params.get("page") for request in requests] == [None, "2"]
    assert {request.headers["Authorization"] for request in requests} == {f"Bearer {MINTED}"}
    assert json.loads(mint.calls.last.request.content)["permissions"] == dict(CHECK_PERMISSIONS)


async def test_a_check_runs_page_link_outside_the_api_is_refused(
    router: respx.MockRouter, private_pem: str
) -> None:
    """A `next` link leaving the GitHub API is never followed."""
    install(router)
    router.get(CHECK_RUNS).mock(return_value=runs_page(0, 1, "https://evil.example/runs"))

    async with source(private_pem).session() as session:
        with pytest.raises(PullRequestFilesError, match="leaves the GitHub API"):
            await session.list_check_runs("Acme/mono", HEAD)


@pytest.mark.parametrize(
    ("repo", "head_sha"),
    [("Acme/mono", "../../pulls"), ("Acme/mono", ""), ("not-a-repo", "a" * 40)],
)
async def test_a_malformed_check_runs_read_is_a_files_error(
    private_pem: str, repo: str, head_sha: str
) -> None:
    """A commit that is not a SHA, or a repository that is not `owner/name`, is refused."""
    async with source(private_pem).session() as session:
        with pytest.raises(PullRequestFilesError):
            await session.list_check_runs(repo, head_sha)


async def test_a_malformed_check_runs_page_is_a_files_error(
    router: respx.MockRouter, private_pem: str
) -> None:
    """A page without a list of check run objects is a `PullRequestFilesError`."""
    install(router)
    router.get(CHECK_RUNS).respond(200, json={"check_runs": [1]})

    async with source(private_pem).session() as session:
        with pytest.raises(PullRequestFilesError):
            await session.list_check_runs("Acme/mono", HEAD)


async def test_a_large_pull_requests_files_are_read_across_every_page(
    router: respx.MockRouter, private_pem: str
) -> None:
    """A pull request with over 100 files is read page by page, with a read-only token."""
    mint = install(router)
    pages = iter([page(0, 100, 2), page(100, 100, 3), page(200, 50, None)])
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        """Serve the next page, recording the request.

        Args:
            request: The request.

        Returns:
            The next page.
        """
        requests.append(request)
        return next(pages)

    router.get(FILES).mock(side_effect=respond)
    redactor = Redactor()

    async with source(private_pem, redactor).session() as session:
        files = await session.list_files("Acme/mono", 7)

    assert list(files) == [f"src/f{i}.py" for i in range(250)]
    assert [request.url.params["per_page"] for request in requests] == ["100"] * 3
    assert [request.url.params.get("page") for request in requests] == [None, "2", "3"]
    assert {request.headers["Authorization"] for request in requests} == {f"Bearer {MINTED}"}
    minted = json.loads(mint.calls.last.request.content)
    assert minted["permissions"] == dict(ROUTER_PERMISSIONS)
    assert minted["repositories"] == ["mono"]
    assert MINTED not in redactor.scrub(MINTED)


async def test_a_missing_pull_request_is_a_files_error(
    router: respx.MockRouter, private_pem: str
) -> None:
    """A pull request GitHub does not have is a `PullRequestFilesError`."""
    install(router)
    router.get("/repos/Acme/mono/pulls/9/files").respond(404, json={})

    async with source(private_pem).session() as session:
        with pytest.raises(PullRequestFilesError, match="no pull request 9"):
            await session.list_files("Acme/mono", 9)


async def test_a_repo_the_app_is_not_installed_on_is_a_files_error(
    router: respx.MockRouter, private_pem: str
) -> None:
    """A repository the App cannot reach is a `PullRequestFilesError`."""
    router.get("/repos/Acme/mono/installation").respond(404, json={})

    async with source(private_pem).session() as session:
        with pytest.raises(PullRequestFilesError):
            await session.list_files("Acme/mono", 7)


async def test_a_malformed_repo_is_a_files_error(private_pem: str) -> None:
    """A repository name that is not `owner/name` is a `PullRequestFilesError`."""
    async with source(private_pem).session() as session:
        with pytest.raises(PullRequestFilesError):
            await session.list_files("not-a-repo", 7)


async def test_the_private_key_comes_from_parameter_store(private_pem: str) -> None:
    """The App's key is read from the named SecureString parameter."""
    key = ParameterStorePrivateKey(FakeSsm({KEY_NAME: private_pem}), KEY_NAME)

    secret = await key.resolve()

    assert secret is not None
    assert secret.reveal() == private_pem


async def test_an_unreadable_private_key_is_an_auth_error() -> None:
    """A key parameter that cannot be read is a `GitHubAuthError`."""
    key = ParameterStorePrivateKey(FakeSsm(), KEY_NAME)

    with pytest.raises(GitHubAuthError):
        await key.resolve()


def test_the_app_is_wired_from_the_environment() -> None:
    """The entry point builds the App's files source from its ID and key parameter."""
    environ = {"GITHUB_APP_ID": APP_ID, "GITHUB_APP_PRIVATE_KEY_PARAMETER": KEY_NAME}

    files = github_files(environ, ssm=FakeSsm(), redactor=Redactor())

    assert files is not None
    assert files.app_id == APP_ID
    assert isinstance(files.private_key, ParameterStorePrivateKey)
    assert files.private_key.name == KEY_NAME


@pytest.mark.parametrize(
    "environ",
    [
        {},
        {"GITHUB_APP_ID": APP_ID},
        {"GITHUB_APP_PRIVATE_KEY_PARAMETER": KEY_NAME},
        {"GITHUB_APP_ID": "", "GITHUB_APP_PRIVATE_KEY_PARAMETER": KEY_NAME},
    ],
)
def test_without_the_app_pull_requests_route_by_repo(environ: dict[str, str]) -> None:
    """Without both the App's ID and key parameter, no files source is built."""
    assert github_files(environ, ssm=FakeSsm(), redactor=Redactor()) is None

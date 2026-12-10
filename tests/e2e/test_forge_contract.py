"""The shared `Forge` contract, run against `GitHubForge` on the sandbox repository.

Every branch the suite makes is under the run's tag, including the base branch each test
opens its pull requests against and merges into, so the sandbox's default branch is never
written and the run's cleaners close the pull requests and delete the branches afterwards.
Head commits are pushed and comments are read through the REST API, not the adapter.
"""

from __future__ import annotations

import base64
import os
import secrets
from contextlib import AsyncExitStack
from functools import partial
from typing import TYPE_CHECKING, Final
from urllib.parse import quote

import httpx
import pytest

from omnissiah.adapters.github.forge import GitHubForge
from omnissiah.adapters.linear.parse import as_list, as_object, field_object, field_str
from tests.e2e.live import (
    GITHUB_APP_ID,
    GITHUB_APP_PRIVATE_KEY,
    GITHUB_REPO,
    REQUIRED_FLAG,
    TIMEOUT_SECONDS,
    github_app_tenant,
)
from tests.e2e.mergeability import await_mergeability
from tests.forge_contract import ForgeBackend, ForgeContract

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    from tests.e2e.conftest import E2eRun

pytestmark = pytest.mark.anyio

SUFFIX_BYTES: Final = 3
SANDBOX_MISSING: Final = f"{GITHUB_REPO}, {GITHUB_APP_ID} and {GITHUB_APP_PRIVATE_KEY} are not set"


def _json(response: httpx.Response) -> object:
    """Decode a successful GitHub response.

    Args:
        response: The response.

    Returns:
        The decoded body.

    Raises:
        httpx.HTTPStatusError: If GitHub answered with an error.
    """
    response.raise_for_status()
    decoded: object = response.json()
    return decoded


async def default_head(rest: httpx.AsyncClient, repo: str) -> str:
    """Read the SHA at the tip of the sandbox repository's default branch.

    Args:
        rest: A client on the GitHub REST API.
        repo: The repository, as `owner/name`.

    Returns:
        The commit SHA.
    """
    meta = as_object(_json(await rest.get(f"/repos/{repo}")), "repository")
    branch = quote(field_str(meta, "default_branch"), safe="/")
    ref = as_object(_json(await rest.get(f"/repos/{repo}/git/ref/heads/{branch}")), "ref")
    return field_str(field_object(ref, "object"), "sha")


async def create_branch(rest: httpx.AsyncClient, repo: str, name: str, sha: str) -> None:
    """Create a branch at a commit.

    Args:
        rest: A client on the GitHub REST API.
        repo: The repository, as `owner/name`.
        name: The branch name.
        sha: The commit it points at.
    """
    _json(
        await rest.post(f"/repos/{repo}/git/refs", json={"ref": f"refs/heads/{name}", "sha": sha})
    )


async def commit_file(rest: httpx.AsyncClient, repo: str, branch: str, path: str) -> str:
    """Commit a new file on a branch through the contents API.

    Args:
        rest: A client on the GitHub REST API.
        repo: The repository, as `owner/name`.
        branch: The branch to commit on.
        path: The new file's path.

    Returns:
        The new commit's SHA.
    """
    body = {
        "message": f"Forge contract commit on {branch}",
        "content": base64.b64encode(f"{branch}\n".encode()).decode(),
        "branch": branch,
    }
    created = as_object(
        _json(await rest.put(f"/repos/{repo}/contents/{quote(path, safe='/')}", json=body)),
        "contents",
    )
    return field_str(field_object(created, "commit"), "sha")


async def comment_bodies(rest: httpx.AsyncClient, repo: str, number: int) -> list[str]:
    """Read a pull request's conversation comments through the REST API.

    Args:
        rest: A client on the GitHub REST API.
        repo: The repository, as `owner/name`.
        number: The pull request.

    Returns:
        The comment bodies.
    """
    listed = as_list(_json(await rest.get(f"/repos/{repo}/issues/{number}/comments")), "comments")
    return [field_str(as_object(item, "comment"), "body") for item in listed]


class TestGitHubForgeContract(ForgeContract):
    """The shared `Forge` contract, run against `GitHubForge` on the sandbox repository."""

    @pytest.fixture
    async def backend(self, e2e_run: E2eRun) -> AsyncIterator[ForgeBackend]:
        """Build the GitHub forge and a tagged base branch for the test.

        Args:
            e2e_run: The run's namespace and cleaners.

        Yields:
            The forge under contract.
        """
        tenant = github_app_tenant()
        if tenant is None:
            if os.environ.get(REQUIRED_FLAG):
                pytest.fail(SANDBOX_MISSING)
            pytest.skip(SANDBOX_MISSING)
        namespace = e2e_run.namespace
        repo = tenant.repo.full_name
        suffix = secrets.token_hex(SUFFIX_BYTES)
        async with AsyncExitStack() as stack:
            app, rest = await tenant.open(stack)
            forge_client = await stack.enter_async_context(
                httpx.AsyncClient(timeout=TIMEOUT_SECONDS)
            )
            base_sha = await default_head(rest, repo)
            base_ref = namespace.branch(f"contract-base-{suffix}")
            await create_branch(rest, repo, base_ref, base_sha)

            async def push_branch(name: str) -> tuple[str, str]:
                """Push a fresh commit on a new tagged branch off the base branch.

                Args:
                    name: The untagged branch name.

                Returns:
                    The branch name and its head SHA.
                """
                branch = namespace.branch(f"contract-{suffix}-{name}")
                await create_branch(rest, repo, branch, base_sha)
                sha = await commit_file(rest, repo, branch, f"contract/{suffix}-{name}.txt")
                return branch, sha

            async def comments(number: int) -> Sequence[str]:
                """Read a pull request's comments through the REST API.

                Args:
                    number: The pull request.

                Returns:
                    The comment bodies.
                """
                return await comment_bodies(rest, repo, number)

            forge = GitHubForge(tenant.repo, app, client=forge_client)
            yield ForgeBackend(
                forge=forge,
                base_ref=base_ref,
                push_branch=push_branch,
                comments=comments,
                await_mergeability=partial(await_mergeability, forge),
            )

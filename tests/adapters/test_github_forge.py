"""Tests for `GitHubForge` against a respx-mocked GitHub REST API; no network."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import httpx
import pytest
import respx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from omnissiah.adapters.github import GitHubApiError, GitHubAppAuth, GitHubForge, RepoRef
from omnissiah.core.merging import RuleSuiteResult
from omnissiah.core.models import (
    Actor,
    ActorKind,
    AuthMode,
    CheckAnnotation,
    CheckConclusion,
    CheckReport,
    CheckRun,
    CheckStatus,
    MergeMethod,
    MergeState,
    PullRequestDraft,
    PullRequestState,
    ReviewState,
    ReviewThread,
    Secret,
    ThreadComment,
)
from tests.fakes import StaticCredentialProvider

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

    from omnissiah.core.interfaces import Forge

pytestmark = [pytest.mark.anyio, pytest.mark.component]

API = "https://api.github.com"
REPO = RepoRef("WebbPulse", "omnissiah")
PULLS = "/repos/WebbPulse/omnissiah/pulls"
REPO_ID = 1001
HEAD = "a" * 40
MOVED = "b" * 40
MINTED = "ghs_forgeinstallation"
APP_USER: dict[str, object] = {"login": "omnissiah[bot]", "id": 7, "type": "Bot"}
HUMAN_USER: dict[str, object] = {"login": "T-Webb1", "id": 8, "type": "User"}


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
def router() -> Iterator[respx.MockRouter]:
    """Intercept every HTTP request, with the App's installation and token routes set up.

    Yields:
        The router to register GitHub routes on.
    """
    with respx.mock(base_url=API, assert_all_called=False) as mocked:
        mocked.get("/repos/WebbPulse/omnissiah/installation").respond(200, json={"id": 42})
        mocked.post("/app/installations/42/access_tokens").respond(
            201, json={"token": MINTED, "expires_at": "2099-01-01T00:00:00Z"}
        )
        yield mocked


@pytest.fixture
async def forge(private_pem: str) -> AsyncIterator[GitHubForge]:
    """Make a forge on the test repository.

    Args:
        private_pem: The App's private key.

    Yields:
        The forge.
    """
    async with httpx.AsyncClient() as client:
        app = GitHubAppAuth(
            "123", StaticCredentialProvider(AuthMode.API_KEY, Secret(private_pem)), client=client
        )
        yield GitHubForge(REPO, app, client=client)


def _pull(
    number: int = 5,
    *,
    state: str = "open",
    merged_at: str | None = None,
    head_sha: str = HEAD,
    head_repo_id: int | None = REPO_ID,
) -> dict[str, object]:
    """Build a GitHub pull request payload, authored by the App's bot.

    Args:
        number: The pull request number.
        state: GitHub's `open` or `closed`.
        merged_at: When it merged, or None.
        head_sha: The head commit.
        head_repo_id: The head repository's ID, or None if it was deleted.

    Returns:
        The payload.
    """
    return {
        "mergeable_state": "clean",
        "number": number,
        "title": "OMNI-36: Forge",
        "html_url": f"https://github.com/WebbPulse/omnissiah/pull/{number}",
        "state": state,
        "merged_at": merged_at,
        "draft": True,
        "user": APP_USER,
        "head": {
            "ref": "tw/omni-36-forge",
            "sha": head_sha,
            "repo": None if head_repo_id is None else {"id": head_repo_id},
        },
        "base": {"ref": "staging", "sha": "c" * 40, "repo": {"id": REPO_ID}},
    }


def _body(route: respx.Route) -> object:
    """Decode the JSON body of a route's last request.

    Args:
        route: The route.

    Returns:
        The decoded body.
    """
    return json.loads(route.calls.last.request.content)


async def test_forge_satisfies_the_protocol(forge: GitHubForge) -> None:
    """`GitHubForge` is a `Forge`, which pyright checks through this assignment."""
    as_protocol: Forge = forge
    assert as_protocol is forge


async def test_get_pull_request_maps_fields_and_sends_the_installation_token(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """A pull request is read with a repo-scoped bearer token and mapped field by field."""
    route = router.get(f"{PULLS}/5").respond(200, json=_pull())

    pull_request = await forge.get_pull_request(5)

    headers = route.calls.last.request.headers
    assert headers["Authorization"] == f"Bearer {MINTED}"
    assert headers["X-GitHub-Api-Version"] == "2022-11-28"
    assert pull_request.number == 5
    assert pull_request.url == "https://github.com/WebbPulse/omnissiah/pull/5"
    assert (pull_request.head_ref, pull_request.base_ref) == ("tw/omni-36-forge", "staging")
    assert pull_request.head_sha == HEAD
    assert pull_request.author == Actor("7", "omnissiah[bot]", ActorKind.APP)
    assert pull_request.state is PullRequestState.OPEN
    assert pull_request.draft
    assert not pull_request.is_fork


@pytest.mark.parametrize(
    ("state", "merged_at", "expected"),
    [
        ("closed", "2026-12-08T00:00:00Z", PullRequestState.MERGED),
        ("closed", None, PullRequestState.CLOSED),
    ],
)
async def test_pull_request_states(
    forge: GitHubForge,
    router: respx.MockRouter,
    state: str,
    merged_at: str | None,
    expected: PullRequestState,
) -> None:
    """A merged pull request reads as merged and an unmerged closed one as closed."""
    router.get(f"{PULLS}/5").respond(200, json=_pull(state=state, merged_at=merged_at))
    assert (await forge.get_pull_request(5)).state is expected


async def test_deleted_or_foreign_head_repo_is_a_fork(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """A pull request from another or a deleted repository is a fork."""
    by_human = _pull(head_repo_id=None)
    by_human["user"] = HUMAN_USER
    router.get(f"{PULLS}/5").respond(200, json=by_human)
    router.get(f"{PULLS}/6").respond(200, json=_pull(6, head_repo_id=999))

    deleted = await forge.get_pull_request(5)
    foreign = await forge.get_pull_request(6)

    assert deleted.is_fork
    assert foreign.is_fork
    assert deleted.author.kind is ActorKind.HUMAN


async def test_missing_pull_request_raises_key_error(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """Reading, commenting on or reviewing a missing pull request raises `KeyError`."""
    router.get(f"{PULLS}/9").respond(404, json={"message": "Not Found"})
    router.post("/repos/WebbPulse/omnissiah/issues/9/comments").respond(404, json={})
    router.get(f"{PULLS}/9/reviews").respond(404, json={})

    with pytest.raises(KeyError):
        await forge.get_pull_request(9)
    with pytest.raises(KeyError):
        await forge.comment_on_pull_request(9, "hi")
    with pytest.raises(KeyError):
        await forge.list_reviews(9)


async def test_other_errors_carry_status_and_github_message(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """A non-404 failure raises `GitHubApiError` with the status and GitHub's message."""
    router.post(PULLS).respond(422, json={"message": "Validation Failed"})

    with pytest.raises(GitHubApiError, match="Validation Failed") as raised:
        await forge.open_pull_request(PullRequestDraft("t", "b", "tw/x", "staging"))
    assert raised.value.status_code == 422


async def test_open_pull_request_posts_the_draft(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """Opening sends the draft's title, body, branches and draft flag."""
    route = router.post(PULLS).respond(201, json=_pull())
    draft = PullRequestDraft("OMNI-36: Forge", "Refs OMNI-36", "tw/omni-36-forge", "staging")

    opened = await forge.open_pull_request(draft)

    assert _body(route) == {
        "title": "OMNI-36: Forge",
        "body": "Refs OMNI-36",
        "head": "tw/omni-36-forge",
        "base": "staging",
        "draft": True,
    }
    assert opened.number == 5


async def test_find_open_pull_request_by_branch(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """The open pull request from a branch is found by `owner:branch`, or None."""
    route = router.get(PULLS).mock(
        side_effect=[httpx.Response(200, json=[_pull()]), httpx.Response(200, json=[])]
    )

    found = await forge.find_open_pull_request("tw/omni-36-forge")
    absent = await forge.find_open_pull_request("tw/none")

    assert found is not None
    assert found.number == 5
    assert absent is None
    assert route.calls.last.request.url.params["head"] == "WebbPulse:tw/none"
    assert route.calls.last.request.url.params["state"] == "open"


async def test_update_pull_request_sends_only_changed_fields(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """Updating sends just the fields given, such as a body with verification evidence."""
    route = router.patch(f"{PULLS}/5").respond(200, json=_pull())

    await forge.update_pull_request(5, body="Verified by CI run 1")

    assert _body(route) == {"body": "Verified by CI run 1"}


async def test_comment_on_pull_request(forge: GitHubForge, router: respx.MockRouter) -> None:
    """A comment is posted on the pull request's conversation."""
    route = router.post("/repos/WebbPulse/omnissiah/issues/5/comments").respond(201, json={})

    await forge.comment_on_pull_request(5, "Looks good")

    assert _body(route) == {"body": "Looks good"}


async def test_submit_review(forge: GitHubForge, router: respx.MockRouter) -> None:
    """A submitted review is returned as a `Review`."""
    route = router.post(f"{PULLS}/5/reviews").respond(
        200,
        json={
            "id": 77,
            "user": APP_USER,
            "state": "COMMENTED",
            "body": "Nit",
            "submitted_at": "2026-12-08T10:00:00Z",
            "commit_id": HEAD,
        },
    )

    review = await forge.submit_review(5, "Nit")

    assert _body(route) == {"body": "Nit", "event": "COMMENT"}
    assert review.review_id == "77"
    assert review.state is ReviewState.COMMENTED
    assert review.submitted_at == datetime(2026, 12, 8, 10, tzinfo=UTC)


async def test_list_files_lists_renames_once_across_pages(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """A pull request's files come from every page, with both sides of a rename."""
    next_page = f'<{API}{PULLS}/5/files?per_page=100&page=2>; rel="next"'
    router.get(f"{PULLS}/5/files").mock(
        side_effect=[
            httpx.Response(
                200,
                json=[
                    {"filename": "src/a.py"},
                    {"filename": "docs/new.md", "previous_filename": "docs/old.md"},
                ],
                headers={"Link": next_page},
            ),
            httpx.Response(200, json=[{"filename": "src/a.py"}]),
        ]
    )

    files = await forge.list_files(5)

    assert files == ("src/a.py", "docs/old.md", "docs/new.md")


async def test_list_files_of_a_missing_pull_request(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """A 404 names the missing pull request."""
    router.get(f"{PULLS}/9/files").respond(404, json={})

    with pytest.raises(KeyError, match="pull request 9"):
        await forge.list_files(9)


async def test_list_reviews_follows_pages_and_drops_pending(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """Reviews are read across every page, oldest first, without pending ones."""

    def review(review_id: int, state: str) -> dict[str, object]:
        """Build a review payload.

        Args:
            review_id: The review's ID.
            state: GitHub's review state.

        Returns:
            The payload.
        """
        return {
            "id": review_id,
            "user": HUMAN_USER,
            "state": state,
            "body": None,
            "submitted_at": "2026-12-08T10:00:00Z",
            "commit_id": HEAD,
        }

    next_page = f'<{API}{PULLS}/5/reviews?per_page=100&page=2>; rel="next"'
    route = router.get(f"{PULLS}/5/reviews").mock(
        side_effect=[
            httpx.Response(
                200,
                json=[review(1, "CHANGES_REQUESTED"), review(2, "PENDING")],
                headers={"Link": next_page},
            ),
            httpx.Response(200, json=[review(3, "APPROVED")]),
        ]
    )

    reviews = await forge.list_reviews(5)

    assert [(r.review_id, r.state) for r in reviews] == [
        ("1", ReviewState.CHANGES_REQUESTED),
        ("3", ReviewState.APPROVED),
    ]
    assert reviews[0].body == ""
    assert route.call_count == 2
    assert route.calls.last.request.url.params["page"] == "2"


async def test_pagination_never_sends_the_token_off_the_api(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """A `next` link outside the GitHub API is refused instead of followed."""
    router.get(f"{PULLS}/5/reviews").respond(
        200, json=[], headers={"Link": '<https://evil.invalid/steal>; rel="next"'}
    )
    evil = router.get("https://evil.invalid/steal").respond(200, json=[])

    with pytest.raises(GitHubApiError, match="outside the GitHub API"):
        await forge.list_reviews(5)
    assert not evil.called


async def test_list_checks_maps_runs(forge: GitHubForge, router: respx.MockRouter) -> None:
    """Check runs are read with the latest filter and mapped to statuses and conclusions."""
    route = router.get(f"/repos/WebbPulse/omnissiah/commits/{HEAD}/check-runs").respond(
        200,
        json={
            "total_count": 3,
            "check_runs": [
                {"name": "lint", "status": "completed", "conclusion": "success"},
                {"name": "test", "status": "in_progress", "conclusion": None},
                {"name": "deploy", "status": "waiting", "conclusion": None},
            ],
        },
    )

    checks = await forge.list_checks(HEAD)

    assert checks == (
        CheckRun("lint", CheckStatus.COMPLETED, CheckConclusion.SUCCESS),
        CheckRun("test", CheckStatus.IN_PROGRESS),
        CheckRun("deploy", CheckStatus.QUEUED),
    )
    assert route.calls.last.request.url.params["filter"] == "latest"


async def test_request_review(forge: GitHubForge, router: respx.MockRouter) -> None:
    """Reviewers are requested by login."""
    route = router.post(f"{PULLS}/5/requested_reviewers").respond(201, json=_pull())

    await forge.request_review(5, ["T-Webb1"])

    assert _body(route) == {"reviewers": ["T-Webb1"]}


async def test_merge_passes_the_expected_head_sha(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """Merging sends the method and the reviewed head SHA, so GitHub enforces it too."""
    router.get(f"{PULLS}/5").respond(200, json=_pull())
    route = router.put(f"{PULLS}/5/merge").respond(200, json={"merged": True, "sha": "d" * 40})

    await forge.merge(5, method=MergeMethod.SQUASH, expected_head_sha=HEAD)

    assert _body(route) == {"merge_method": "squash", "sha": HEAD}


async def test_merge_refuses_a_fork(forge: GitHubForge, router: respx.MockRouter) -> None:
    """A fork pull request is never merged."""
    router.get(f"{PULLS}/5").respond(200, json=_pull(head_repo_id=999))
    route = router.put(f"{PULLS}/5/merge").respond(200, json={"merged": True})

    with pytest.raises(PermissionError):
        await forge.merge(5, method=MergeMethod.MERGE, expected_head_sha=HEAD)
    assert not route.called


async def test_close_pull_request_patches_its_state_to_closed(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """Closing sends only `state=closed` and returns the pull request GitHub reports."""
    router.get(f"{PULLS}/5").respond(200, json=_pull())
    route = router.patch(f"{PULLS}/5").respond(200, json=_pull(state="closed"))

    closed = await forge.close_pull_request(5)

    assert _body(route) == {"state": "closed"}
    assert closed.state is PullRequestState.CLOSED


@pytest.mark.parametrize(
    ("payload", "error"),
    [
        (_pull(head_repo_id=999), PermissionError),
        (_pull(head_repo_id=None), PermissionError),
        (_pull(state="closed"), ValueError),
    ],
    ids=["fork", "deleted-head-repo", "closed"],
)
async def test_close_pull_request_refuses_a_fork_or_one_not_open(
    forge: GitHubForge,
    router: respx.MockRouter,
    payload: dict[str, object],
    error: type[Exception],
) -> None:
    """A fork pull request, or one already closed, is never patched."""
    router.get(f"{PULLS}/5").respond(200, json=payload)
    route = router.patch(f"{PULLS}/5").respond(200, json=_pull(state="closed"))

    with pytest.raises(error, match="pull request 5"):
        await forge.close_pull_request(5)
    assert not route.called


async def test_close_pull_request_of_a_missing_pull_request(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """A 404 names the missing pull request."""
    router.get(f"{PULLS}/9").respond(404, json={})

    with pytest.raises(KeyError, match="pull request 9"):
        await forge.close_pull_request(9)


@pytest.mark.parametrize(
    "payload",
    [_pull(head_sha=MOVED), _pull(state="closed")],
    ids=["head-moved", "closed"],
)
async def test_merge_refuses_a_moved_or_closed_pull_request(
    forge: GitHubForge, router: respx.MockRouter, payload: dict[str, object]
) -> None:
    """A pull request whose head moved, or that is not open, is not merged."""
    router.get(f"{PULLS}/5").respond(200, json=payload)
    route = router.put(f"{PULLS}/5/merge").respond(200, json={"merged": True})

    with pytest.raises(ValueError, match="pull request 5"):
        await forge.merge(5, method=MergeMethod.MERGE, expected_head_sha=HEAD)
    assert not route.called


@pytest.mark.parametrize("state", ["blocked", "behind", "dirty", "draft", "unknown", "new"])
async def test_merge_defers_to_githubs_mergeability(
    forge: GitHubForge, router: respx.MockRouter, state: str
) -> None:
    """A pull request GitHub does not report as mergeable is not merged."""
    router.get(f"{PULLS}/5").respond(200, json={**_pull(), "mergeable_state": state})
    route = router.put(f"{PULLS}/5/merge").respond(200, json={"merged": True})

    with pytest.raises(ValueError, match="GitHub reports pull request 5 as"):
        await forge.merge(5, method=MergeMethod.MERGE, expected_head_sha=HEAD)
    assert not route.called


@pytest.mark.parametrize("state", ["clean", "has_hooks", "unstable"])
async def test_merge_proceeds_when_github_reports_it_mergeable(
    forge: GitHubForge, router: respx.MockRouter, state: str
) -> None:
    """GitHub's mergeable states let the merge through to GitHub's own rules."""
    router.get(f"{PULLS}/5").respond(200, json={**_pull(), "mergeable_state": state})
    route = router.put(f"{PULLS}/5/merge").respond(200, json={"merged": True})

    await forge.merge(5, method=MergeMethod.MERGE, expected_head_sha=HEAD)

    assert route.called


async def test_a_pull_request_reads_githubs_merge_state(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """The merge state is read when GitHub reports it, and unknown values stay unknown."""
    router.get(f"{PULLS}/5").respond(200, json={**_pull(), "mergeable_state": "blocked"})
    router.get(f"{PULLS}/6").respond(200, json={**_pull(6), "mergeable_state": "brand_new"})

    assert (await forge.get_pull_request(5)).merge_state is MergeState.BLOCKED
    assert (await forge.get_pull_request(6)).merge_state is MergeState.UNKNOWN


async def test_merge_conflict_from_github_means_the_head_moved(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """GitHub's 409 for a stale SHA surfaces as `ValueError`."""
    router.get(f"{PULLS}/5").respond(200, json=_pull())
    router.put(f"{PULLS}/5/merge").respond(409, json={"message": "Head branch was modified"})

    with pytest.raises(ValueError, match="head moved"):
        await forge.merge(5, method=MergeMethod.MERGE, expected_head_sha=HEAD)


async def test_merge_blocked_by_branch_protection(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """A merge GitHub refuses, such as for branch protection, raises with the status."""
    router.get(f"{PULLS}/5").respond(200, json=_pull())
    router.put(f"{PULLS}/5/merge").respond(405, json={"message": "Pull Request is not mergeable"})

    with pytest.raises(GitHubApiError, match="not mergeable") as raised:
        await forge.merge(5, method=MergeMethod.MERGE, expected_head_sha=HEAD)
    assert raised.value.status_code == 405


async def test_mark_ready_runs_the_graphql_mutation_on_the_pull_request_node(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """A draft is taken out of draft through GraphQL, under the installation token."""
    draft = {**_pull(), "node_id": "PR_node5"}
    ready = {**draft, "draft": False}
    router.get(f"{PULLS}/5").mock(
        side_effect=[httpx.Response(200, json=draft), httpx.Response(200, json=ready)]
    )
    route = router.post("/graphql").respond(
        200, json={"data": {"markPullRequestReadyForReview": {"pullRequest": {"isDraft": False}}}}
    )

    marked = await forge.mark_ready_for_review(5)

    assert not marked.draft
    sent = json.loads(route.calls.last.request.content)
    assert sent["variables"] == {"id": "PR_node5"}
    assert "markPullRequestReadyForReview" in sent["query"]
    assert route.calls.last.request.headers["Authorization"] == f"Bearer {MINTED}"


async def test_mark_ready_leaves_a_ready_pull_request_alone(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """A pull request that is not a draft sends no mutation."""
    router.get(f"{PULLS}/5").respond(200, json={**_pull(), "draft": False, "node_id": "PR_n"})
    route = router.post("/graphql").respond(200, json={})

    marked = await forge.mark_ready_for_review(5)

    assert not marked.draft
    assert not route.called


async def test_mark_ready_refuses_a_fork_or_closed_pull_request(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """Forks and closed pull requests are never marked ready."""
    route = router.post("/graphql").respond(200, json={})
    router.get(f"{PULLS}/5").respond(200, json={**_pull(head_repo_id=None), "node_id": "n"})
    router.get(f"{PULLS}/6").respond(200, json={**_pull(6, state="closed"), "node_id": "n"})

    with pytest.raises(PermissionError, match="fork"):
        await forge.mark_ready_for_review(5)
    with pytest.raises(ValueError, match="not open"):
        await forge.mark_ready_for_review(6)
    assert not route.called


async def test_mark_ready_surfaces_graphql_errors(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """GraphQL reports a refusal with a 200; it still fails the call."""
    router.get(f"{PULLS}/5").respond(200, json={**_pull(), "node_id": "PR_n"})
    router.post("/graphql").respond(
        200, json={"data": None, "errors": [{"message": "Resource not accessible by integration"}]}
    )

    with pytest.raises(GitHubApiError, match="Resource not accessible by integration"):
        await forge.mark_ready_for_review(5)


async def test_mark_ready_fails_when_github_leaves_it_a_draft(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """A mutation that answers with the pull request still a draft is a failure."""
    router.get(f"{PULLS}/5").respond(200, json={**_pull(), "node_id": "PR_n"})
    router.post("/graphql").respond(
        200, json={"data": {"markPullRequestReadyForReview": {"pullRequest": {"isDraft": True}}}}
    )

    with pytest.raises(GitHubApiError, match="left pull request 5 a draft"):
        await forge.mark_ready_for_review(5)


CHECK_RUNS = "/repos/WebbPulse/omnissiah/check-runs"
STORAGE = "https://logs.example.invalid/job/77"


def _check_payload(app: str) -> dict[str, object]:
    """Build a failed check run payload.

    Args:
        app: The slug of the App that ran the check.

    Returns:
        The payload.
    """
    return {
        "id": 77,
        "name": "pytest",
        "status": "completed",
        "conclusion": "failure",
        "app": {"slug": app},
        "output": {"title": "1 failed", "summary": "tests/test_x.py::test_y failed"},
    }


async def test_list_checks_keeps_each_runs_id(forge: GitHubForge, router: respx.MockRouter) -> None:
    """A run's ID is kept so its report and log can be read."""
    router.get(f"/repos/WebbPulse/omnissiah/commits/{HEAD}/check-runs").respond(
        200,
        json={
            "check_runs": [{"id": 77, "name": "t", "status": "completed", "conclusion": "failure"}]
        },
    )

    (run,) = await forge.list_checks(HEAD)

    assert run.check_id == "77"


async def test_check_report_reads_output_annotations_and_the_log_tail(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """An Actions job's log is fetched from the signed URL, without the installation token."""
    router.get(f"{CHECK_RUNS}/77").respond(200, json=_check_payload("github-actions"))
    router.get(f"{CHECK_RUNS}/77/annotations").respond(
        200,
        json=[
            {
                "path": "tests/test_x.py",
                "start_line": 12,
                "annotation_level": "failure",
                "message": "assert 1 == 2",
            }
        ],
    )
    logs = router.get("/repos/WebbPulse/omnissiah/actions/jobs/77/logs").respond(
        302, headers={"Location": STORAGE}
    )
    stored = router.get(STORAGE).respond(200, text="line one\nFAILED tests/test_x.py\n")

    report = await forge.check_report("77")

    assert report == CheckReport(
        name="pytest",
        conclusion=CheckConclusion.FAILURE,
        title="1 failed",
        summary="tests/test_x.py::test_y failed",
        annotations=(CheckAnnotation("tests/test_x.py", 12, "failure", "assert 1 == 2"),),
        log="line one\nFAILED tests/test_x.py\n",
    )
    assert logs.calls.last.request.headers["Authorization"] == f"Bearer {MINTED}"
    assert "Authorization" not in stored.calls.last.request.headers


async def test_check_report_without_log_access_still_reports(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """A refused log request leaves the log out instead of failing the report."""
    router.get(f"{CHECK_RUNS}/77").respond(200, json=_check_payload("github-actions"))
    router.get(f"{CHECK_RUNS}/77/annotations").respond(200, json=[])
    router.get("/repos/WebbPulse/omnissiah/actions/jobs/77/logs").respond(
        403, json={"message": "Resource not accessible by integration"}
    )

    report = await forge.check_report("77")

    assert report.log is None
    assert report.title == "1 failed"


async def test_check_report_survives_a_log_storage_that_drops_the_connection(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """A storage URL that fails mid-request leaves the log out instead of failing the report."""
    router.get(f"{CHECK_RUNS}/77").respond(200, json=_check_payload("github-actions"))
    router.get(f"{CHECK_RUNS}/77/annotations").respond(200, json=[])
    router.get("/repos/WebbPulse/omnissiah/actions/jobs/77/logs").respond(
        302, headers={"Location": STORAGE}
    )
    router.get(STORAGE).mock(side_effect=httpx.ReadTimeout("storage timed out"))

    report = await forge.check_report("77")

    assert report.log is None
    assert report.title == "1 failed"


async def test_check_report_reads_no_log_for_other_apps(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """Only GitHub Actions runs have a job log to read."""
    router.get(f"{CHECK_RUNS}/77").respond(200, json=_check_payload("some-ci"))
    router.get(f"{CHECK_RUNS}/77/annotations").respond(200, json=[])
    logs = router.get("/repos/WebbPulse/omnissiah/actions/jobs/77/logs").respond(500)

    report = await forge.check_report("77")

    assert report.log is None
    assert not logs.called


async def test_check_report_of_a_missing_run(forge: GitHubForge, router: respx.MockRouter) -> None:
    """A run GitHub does not have is a `KeyError`."""
    router.get(f"{CHECK_RUNS}/77").respond(404, json={"message": "Not Found"})

    with pytest.raises(KeyError):
        await forge.check_report("77")


async def test_list_review_threads_maps_nodes(forge: GitHubForge, router: respx.MockRouter) -> None:
    """Threads come back with their place in the diff, state and comments."""
    route = router.post("/graphql").respond(
        200,
        json={
            "data": {
                "repository": {
                    "pullRequest": {
                        "reviewThreads": {
                            "nodes": [
                                {
                                    "id": "PRRT_1",
                                    "isResolved": False,
                                    "isOutdated": True,
                                    "path": "src/a.py",
                                    "line": None,
                                    "comments": {
                                        "nodes": [
                                            {"author": {"login": "T-Webb1"}, "body": "rename"},
                                            {"author": None, "body": "ghost"},
                                        ]
                                    },
                                }
                            ]
                        }
                    }
                }
            }
        },
    )

    threads = await forge.list_review_threads(5)

    assert threads == (
        ReviewThread(
            thread_id="PRRT_1",
            path="src/a.py",
            line=None,
            resolved=False,
            outdated=True,
            comments=(ThreadComment("T-Webb1", "rename"), ThreadComment("", "ghost")),
        ),
    )
    sent = _body(route)
    assert isinstance(sent, dict)
    assert sent["variables"] == {"owner": "WebbPulse", "name": "omnissiah", "number": 5}


async def test_list_review_threads_of_a_missing_pull_request(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """A pull request GitHub does not have is a `KeyError`."""
    router.post("/graphql").respond(200, json={"data": {"repository": {"pullRequest": None}}})

    with pytest.raises(KeyError):
        await forge.list_review_threads(5)


async def test_reply_and_resolve_run_their_mutations(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """A reply and a resolve each send their mutation on the thread's node."""
    route = router.post("/graphql").respond(200, json={"data": {}})

    await forge.reply_to_review_thread("PRRT_1", "done in abc123")
    reply = _body(route)
    await forge.resolve_review_thread("PRRT_1")
    resolve = _body(route)

    assert isinstance(reply, dict)
    assert isinstance(resolve, dict)
    assert "addPullRequestReviewThreadReply" in reply["query"]
    assert reply["variables"] == {"id": "PRRT_1", "body": "done in abc123"}
    assert "resolveReviewThread" in resolve["query"]
    assert resolve["variables"] == {"id": "PRRT_1"}


async def test_thread_mutation_errors_surface(forge: GitHubForge, router: respx.MockRouter) -> None:
    """GraphQL refusals fail the call."""
    router.post("/graphql").respond(
        200, json={"data": None, "errors": [{"message": "Could not resolve to a node"}]}
    )

    with pytest.raises(GitHubApiError, match="Could not resolve"):
        await forge.resolve_review_thread("PRRT_x")


async def test_a_pull_request_reads_its_body_and_only_a_merged_commit(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """The body is read, and the merge commit only once the pull request has merged."""
    open_pull = {**_pull(), "body": "Merge after #4.", "merge_commit_sha": "d" * 40}
    merged = {**_pull(6, state="closed", merged_at="2026-12-10T00:00:00Z"), "body": None}
    router.get(f"{PULLS}/5").respond(200, json={**open_pull})
    router.get(f"{PULLS}/6").respond(200, json={**merged, "merge_commit_sha": "e" * 40})

    opened = await forge.get_pull_request(5)
    done = await forge.get_pull_request(6)

    assert (opened.body, opened.merge_commit_sha) == ("Merge after #4.", None)
    assert (done.body, done.merge_commit_sha) == ("", "e" * 40)


async def test_list_pull_requests_filters_open_ones_by_base_and_head(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """Listing asks for open pull requests, naming the head branch with the owner."""
    route = router.get(PULLS).respond(200, json=[_pull(5), _pull(6)])

    found = await forge.list_pull_requests(base_ref="tw/a", head_ref="tw/b")

    assert [pull.number for pull in found] == [5, 6]
    params = route.calls.last.request.url.params
    assert {key: params[key] for key in ("state", "base", "head")} == {
        "state": "open",
        "base": "tw/a",
        "head": "WebbPulse:tw/b",
    }


async def test_unresolved_review_threads_counts_open_threads(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """Only threads GitHub has not resolved are counted."""
    threads = [{"isResolved": False}, {"isResolved": True}, {"isResolved": False}]
    route = router.post("/graphql").respond(
        200,
        json={"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": threads}}}}},
    )

    assert await forge.unresolved_review_threads(5) == 2
    sent = json.loads(route.calls.last.request.content)
    assert sent["variables"] == {"owner": "WebbPulse", "name": "omnissiah", "number": 5}


async def test_unresolved_review_threads_of_a_missing_pull_request(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """A pull request GraphQL cannot find raises KeyError."""
    router.post("/graphql").respond(200, json={"data": {"repository": {"pullRequest": None}}})

    with pytest.raises(KeyError):
        await forge.unresolved_review_threads(5)


async def test_retarget_patches_the_base(forge: GitHubForge, router: respx.MockRouter) -> None:
    """Retargeting sends only the new base and returns the pull request afterwards."""
    route = router.patch(f"{PULLS}/5").respond(200, json=_pull())

    moved = await forge.retarget(5, "staging")

    assert _body(route) == {"base": "staging"}
    assert moved.base_ref == "staging"


@pytest.mark.parametrize("status", [204, 404, 422])
async def test_delete_branch_tolerates_a_branch_already_gone(
    forge: GitHubForge, router: respx.MockRouter, status: int
) -> None:
    """Deleting a branch that is gone already is not an error."""
    route = router.delete("/repos/WebbPulse/omnissiah/git/refs/heads/tw/x").respond(status)

    await forge.delete_branch("tw/x")

    assert route.called


async def test_delete_branch_surfaces_other_errors(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """A refusal other than a missing branch is raised."""
    router.delete("/repos/WebbPulse/omnissiah/git/refs/heads/tw/x").respond(
        403, json={"message": "Resource not accessible by integration"}
    )

    with pytest.raises(GitHubApiError):
        await forge.delete_branch("tw/x")


async def test_rule_suites_reads_with_an_administration_read_token(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """Rule suites are read under a token narrowed to administration read; unknowns stay."""
    suites = [
        {"ref": "refs/heads/staging", "after_sha": HEAD, "result": "bypass", "actor_name": "T"},
        {"ref": "refs/heads/staging", "after_sha": MOVED, "result": "pass", "actor_name": None},
        {"ref": "refs/heads/staging", "after_sha": MOVED, "result": "later", "actor_name": None},
    ]
    tokens = router.post("/app/installations/42/access_tokens").respond(
        201, json={"token": "ghs_rules", "expires_at": "2099-01-01T00:00:00Z"}
    )
    route = router.get("/repos/WebbPulse/omnissiah/rulesets/rule-suites").respond(200, json=suites)

    found = await forge.rule_suites("staging")

    assert [(suite.after_sha, suite.result, suite.actor_name) for suite in found] == [
        (HEAD, RuleSuiteResult.BYPASS, "T"),
        (MOVED, RuleSuiteResult.PASS, None),
        (MOVED, RuleSuiteResult.UNKNOWN, None),
    ]
    params = dict(route.calls.last.request.url.params)
    assert params == {"ref": "refs/heads/staging", "time_period": "day", "per_page": "100"}
    assert _body(tokens) == {
        "repositories": [REPO.name],
        "permissions": {"administration": "read"},
    }


async def test_rule_suites_are_read_across_pages(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """A merge's suite on a later page is found, read under the same narrowed token."""
    rules = "/repos/WebbPulse/omnissiah/rulesets/rule-suites"
    router.post("/app/installations/42/access_tokens").respond(
        201, json={"token": "ghs_rules", "expires_at": "2099-01-01T00:00:00Z"}
    )
    next_page = f'<{API}{rules}?ref=refs%2Fheads%2Fstaging&page=2>; rel="next"'
    route = router.get(rules).mock(
        side_effect=[
            httpx.Response(
                200,
                json=[{"ref": "staging", "after_sha": HEAD, "result": "pass", "actor_name": None}],
                headers={"Link": next_page},
            ),
            httpx.Response(
                200,
                json=[
                    {"ref": "staging", "after_sha": MOVED, "result": "bypass", "actor_name": "T"}
                ],
            ),
        ]
    )

    found = await forge.rule_suites("staging")

    assert [(suite.after_sha, suite.result) for suite in found] == [
        (HEAD, RuleSuiteResult.PASS),
        (MOVED, RuleSuiteResult.BYPASS),
    ]
    assert route.call_count == 2
    assert route.calls.last.request.headers["Authorization"] == "Bearer ghs_rules"


@pytest.mark.parametrize("status", [403, 404])
async def test_rule_suites_hidden_from_the_app_is_a_permission_error(
    forge: GitHubForge, router: respx.MockRouter, status: int
) -> None:
    """GitHub refusing to show rule suites is a PermissionError, not a pass."""
    router.get("/repos/WebbPulse/omnissiah/rulesets/rule-suites").respond(
        status, json={"message": "Resource not accessible by integration"}
    )

    with pytest.raises(PermissionError, match=str(status)):
        await forge.rule_suites("staging")


async def test_rule_suites_without_administration_read_is_a_permission_error(
    forge: GitHubForge, router: respx.MockRouter
) -> None:
    """An installation that cannot mint an administration read token cannot verify."""
    router.post("/app/installations/42/access_tokens").respond(
        422, json={"message": "The permissions requested are not granted to this installation."}
    )

    with pytest.raises(PermissionError, match="cannot read rule suites"):
        await forge.rule_suites("staging")

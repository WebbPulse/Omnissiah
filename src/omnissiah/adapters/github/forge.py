"""The GitHub `Forge`: one repository's pull requests, reviews and checks over the REST API.

Taking a pull request out of draft has no REST endpoint, so `mark_ready_for_review` alone
uses the GraphQL API, under the same token.

Every request carries an installation token scoped to the forge's one repository, minted by
`GitHubAppAuth`, so the forge acts as the App and can touch nothing else. A pull request
whose head lives in another repository, or in a deleted one, is a fork, and `merge` refuses
it. `merge` also passes the reviewed head commit to GitHub, which rejects the merge if the
branch moved after review.
"""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING, Literal

from omnissiah.adapters.github._payload import (
    GitHubApiError,
    as_list,
    as_object,
    get_bool,
    get_datetime,
    get_id,
    get_int,
    get_object,
    get_optional_object,
    get_optional_str,
    get_str,
)
from omnissiah.adapters.github.auth import GITHUB_API_URL, GITHUB_API_VERSION
from omnissiah.core.models import (
    MERGEABLE_STATES,
    Actor,
    ActorKind,
    CheckConclusion,
    CheckRun,
    CheckStatus,
    MergeState,
    PullRequest,
    PullRequestState,
    Review,
    ReviewState,
)
from omnissiah.observability import SpanName, api_span

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    import httpx

    from omnissiah.adapters.github.auth import GitHubAppAuth, PermissionLevel, RepoRef
    from omnissiah.core.models import MergeMethod, PullRequestDraft

type ReviewEvent = Literal["COMMENT", "APPROVE", "REQUEST_CHANGES"]

PAGE_SIZE = 100

FORGE_PERMISSIONS: Mapping[str, PermissionLevel] = {
    "pull_requests": "write",
    "contents": "write",
    "checks": "read",
}

_MARK_READY_MUTATION = (
    "mutation($id: ID!) { markPullRequestReadyForReview(input: {pullRequestId: $id}) "
    "{ pullRequest { isDraft } } }"
)

_REVIEW_STATES = {
    "APPROVED": ReviewState.APPROVED,
    "CHANGES_REQUESTED": ReviewState.CHANGES_REQUESTED,
    "COMMENTED": ReviewState.COMMENTED,
    "DISMISSED": ReviewState.DISMISSED,
}


def _actor(payload: Mapping[str, object]) -> Actor:
    """Read a GitHub user or bot.

    Args:
        payload: The user object.

    Returns:
        The actor, an app when GitHub marks it as a bot.
    """
    kind = ActorKind.APP if payload.get("type") == "Bot" else ActorKind.HUMAN
    return Actor(str(get_int(payload, "id")), get_id(payload, "login"), kind)


def _pull_request(payload: Mapping[str, object]) -> PullRequest:
    """Read a pull request.

    Args:
        payload: The pull request object.

    Returns:
        The pull request.
    """
    head = get_object(payload, "head")
    base = get_object(payload, "base")
    head_repo = get_optional_object(head, "repo")
    reported = get_optional_str(payload, "mergeable_state")
    if get_optional_str(payload, "merged_at") is not None:
        state = PullRequestState.MERGED
    elif get_str(payload, "state") == "closed":
        state = PullRequestState.CLOSED
    else:
        state = PullRequestState.OPEN
    return PullRequest(
        number=get_int(payload, "number"),
        title=get_str(payload, "title"),
        url=get_str(payload, "html_url"),
        head_ref=get_str(head, "ref"),
        base_ref=get_str(base, "ref"),
        head_sha=get_str(head, "sha"),
        head_repo_id=None if head_repo is None else get_int(head_repo, "id"),
        base_repo_id=get_int(get_object(base, "repo"), "id"),
        author=_actor(get_object(payload, "user")),
        state=state,
        draft=get_bool(payload, "draft", default=False),
        merge_state=None if reported is None else _merge_state(reported),
    )


def _merge_state(value: str) -> MergeState:
    """Read GitHub's `mergeable_state`.

    Args:
        value: The reported state.

    Returns:
        The state, or `MergeState.UNKNOWN` for one GitHub added after this was written.
    """
    try:
        return MergeState(value)
    except ValueError:
        return MergeState.UNKNOWN


def _review(payload: Mapping[str, object]) -> Review | None:
    """Read a submitted review.

    Args:
        payload: The review object.

    Returns:
        The review, or None for a pending review that was never submitted.

    Raises:
        GitHubApiError: If the review's state is unknown.
    """
    raw_state = get_str(payload, "state")
    if raw_state == "PENDING":
        return None
    state = _REVIEW_STATES.get(raw_state)
    if state is None:
        msg = f"unknown review state {raw_state!r}"
        raise GitHubApiError(msg)
    return Review(
        review_id=str(get_int(payload, "id")),
        author=_actor(get_object(payload, "user")),
        state=state,
        body=get_optional_str(payload, "body") or "",
        submitted_at=get_datetime(payload, "submitted_at"),
        commit_sha=get_str(payload, "commit_id"),
    )


def _check_run(payload: Mapping[str, object]) -> CheckRun:
    """Read a check run.

    GitHub's `waiting`, `requested` and `pending` statuses all count as queued.

    Args:
        payload: The check run object.

    Returns:
        The check run.

    Raises:
        GitHubApiError: If the run's conclusion is unknown.
    """
    raw_status = get_str(payload, "status")
    if raw_status == "completed":
        status = CheckStatus.COMPLETED
    elif raw_status == "in_progress":
        status = CheckStatus.IN_PROGRESS
    else:
        status = CheckStatus.QUEUED
    raw_conclusion = get_optional_str(payload, "conclusion")
    try:
        conclusion = None if raw_conclusion is None else CheckConclusion(raw_conclusion)
    except ValueError:
        msg = f"unknown check conclusion {raw_conclusion!r}"
        raise GitHubApiError(msg) from None
    return CheckRun(name=get_str(payload, "name"), status=status, conclusion=conclusion)


class GitHubForge:
    """A `Forge` over one GitHub repository, acting as the GitHub App."""

    def __init__(
        self,
        repo: RepoRef,
        app: GitHubAppAuth,
        *,
        client: httpx.AsyncClient,
        api_url: str = GITHUB_API_URL,
        permissions: Mapping[str, PermissionLevel] = FORGE_PERMISSIONS,
    ) -> None:
        """Bind the forge to a repository.

        Args:
            repo: The repository this forge acts on.
            app: The App whose installation tokens authenticate every request.
            client: The HTTP client to call GitHub with.
            api_url: The GitHub REST API root, for GitHub Enterprise Server.
            permissions: What its installation tokens are narrowed to; a read-only caller
                passes read levels.
        """
        self.repo = repo
        self._auth = app.httpx_auth(repo, permissions=permissions)
        self._client = client
        self._api_root = f"{api_url.rstrip('/')}/"
        self._base = f"{self._api_root}repos/{repo.owner}/{repo.name}"

    async def get_pull_request(self, number: int) -> PullRequest:
        """Fetch a single pull request.

        Args:
            number: The pull request number.

        Returns:
            The pull request.

        Raises:
            KeyError: If the repository has no such pull request.
        """
        response = await self._request("GET", f"/pulls/{number}", missing=f"pull request {number}")
        return _pull_request(as_object(response.json(), "pull request"))

    async def find_open_pull_request(self, head_ref: str) -> PullRequest | None:
        """Find the open pull request from a branch of this repository, if there is one.

        Args:
            head_ref: The branch the changes come from.

        Returns:
            The open pull request, or None.
        """
        response = await self._request(
            "GET",
            "/pulls",
            params={"state": "open", "head": f"{self.repo.owner}:{head_ref}"},
        )
        found = as_list(response.json(), "pull requests")
        return _pull_request(as_object(found[0], "pull request")) if found else None

    async def open_pull_request(self, draft: PullRequestDraft) -> PullRequest:
        """Open a pull request from a branch of this repository.

        Args:
            draft: What to open.

        Returns:
            The opened pull request.
        """
        response = await self._request(
            "POST",
            "/pulls",
            json={
                "title": draft.title,
                "body": draft.body,
                "head": draft.head_ref,
                "base": draft.base_ref,
                "draft": draft.draft,
            },
        )
        return _pull_request(as_object(response.json(), "pull request"))

    async def update_pull_request(
        self, number: int, *, title: str | None = None, body: str | None = None
    ) -> PullRequest:
        """Change a pull request's title or description, such as to add verification evidence.

        Args:
            number: The pull request number.
            title: The new title, or None to keep it.
            body: The new description, as Markdown, or None to keep it.

        Returns:
            The updated pull request.

        Raises:
            KeyError: If the repository has no such pull request.
        """
        changes = {
            field: value for field, value in (("title", title), ("body", body)) if value is not None
        }
        response = await self._request(
            "PATCH", f"/pulls/{number}", json=changes, missing=f"pull request {number}"
        )
        return _pull_request(as_object(response.json(), "pull request"))

    async def comment_on_pull_request(self, number: int, body: str) -> None:
        """Post a comment on a pull request.

        Args:
            number: The pull request number.
            body: The text of the comment, as Markdown.

        Raises:
            KeyError: If the repository has no such pull request.
        """
        await self._request(
            "POST",
            f"/issues/{number}/comments",
            json={"body": body},
            missing=f"pull request {number}",
        )

    async def submit_review(
        self, number: int, body: str, *, event: ReviewEvent = "COMMENT"
    ) -> Review:
        """Submit a review on a pull request.

        GitHub refuses an App's approval or change request on its own pull request.

        Args:
            number: The pull request number.
            body: The review's summary, as Markdown.
            event: Whether to comment, approve or request changes.

        Returns:
            The submitted review.

        Raises:
            KeyError: If the repository has no such pull request.
            GitHubApiError: If GitHub returned a review that was not submitted.
        """
        response = await self._request(
            "POST",
            f"/pulls/{number}/reviews",
            json={"body": body, "event": event},
            missing=f"pull request {number}",
        )
        review = _review(as_object(response.json(), "review"))
        if review is None:
            msg = "GitHub left the review pending"
            raise GitHubApiError(msg)
        return review

    async def list_reviews(self, number: int) -> Sequence[Review]:
        """List a pull request's submitted reviews.

        Args:
            number: The pull request number.

        Returns:
            The reviews, oldest first, without pending ones.

        Raises:
            KeyError: If the repository has no such pull request.
        """
        items = await self._paginate(f"/pulls/{number}/reviews", missing=f"pull request {number}")
        reviews = (_review(as_object(item, "review")) for item in items)
        return tuple(review for review in reviews if review is not None)

    async def list_files(self, number: int) -> Sequence[str]:
        """List the files a pull request changes.

        GitHub lists at most 3000 files for a pull request.

        Args:
            number: The pull request number.

        Returns:
            Repository-relative paths, each once, in GitHub's order. A rename lists both
            its old and new path.

        Raises:
            KeyError: If the repository has no such pull request.
        """
        items = await self._paginate(f"/pulls/{number}/files", missing=f"pull request {number}")
        paths: dict[str, None] = {}
        for item in items:
            entry = as_object(item, "file")
            for key in ("previous_filename", "filename"):
                value = entry.get(key)
                if isinstance(value, str) and value:
                    paths[value] = None
        return tuple(paths)

    async def list_checks(self, sha: str) -> Sequence[CheckRun]:
        """List the latest check runs on a commit.

        Args:
            sha: The commit to list checks for.

        Returns:
            The latest run of each check.
        """
        items = await self._paginate(
            f"/commits/{sha}/check-runs", params={"filter": "latest"}, key="check_runs"
        )
        return tuple(_check_run(as_object(item, "check run")) for item in items)

    async def request_review(self, number: int, reviewers: Sequence[str]) -> None:
        """Ask people to review a pull request.

        Args:
            number: The pull request number.
            reviewers: The logins to request.

        Raises:
            KeyError: If the repository has no such pull request.
        """
        await self._request(
            "POST",
            f"/pulls/{number}/requested_reviewers",
            json={"reviewers": list(reviewers)},
            missing=f"pull request {number}",
        )

    async def mark_ready_for_review(self, number: int) -> PullRequest:
        """Take a draft pull request out of draft, with GraphQL's `markPullRequestReadyForReview`.

        REST cannot clear the draft flag, so this mutation runs on the GraphQL API under
        the same repository-scoped installation token. A pull request that is already
        ready is returned as it is.

        Args:
            number: The pull request number.

        Returns:
            The pull request as GitHub reports it afterwards.

        Raises:
            KeyError: If the repository has no such pull request.
            PermissionError: If the pull request comes from a fork.
            ValueError: If the pull request is not open.
            GitHubApiError: If GitHub refuses the mutation or leaves it a draft.
        """
        response = await self._request("GET", f"/pulls/{number}", missing=f"pull request {number}")
        payload = as_object(response.json(), "pull request")
        pull_request = _pull_request(payload)
        if pull_request.is_fork:
            msg = f"refusing to mark pull request {number} from a fork ready"
            raise PermissionError(msg)
        if pull_request.state is not PullRequestState.OPEN:
            msg = f"pull request {number} is {pull_request.state}, not open"
            raise ValueError(msg)
        if not pull_request.draft:
            return pull_request
        result = await self._request(
            "POST",
            f"{self._api_root}graphql",
            json={
                "query": _MARK_READY_MUTATION,
                "variables": {"id": get_id(payload, "node_id")},
            },
        )
        _raise_for_graphql_errors(result, f"marking pull request {number} ready")
        data = get_object(as_object(result.json(), "GraphQL result"), "data")
        marked = get_object(get_object(data, "markPullRequestReadyForReview"), "pullRequest")
        if get_bool(marked, "isDraft", default=True):
            msg = f"GitHub left pull request {number} a draft"
            raise GitHubApiError(msg, status_code=result.status_code)
        return await self.get_pull_request(number)

    async def merge(self, number: int, *, method: MergeMethod, expected_head_sha: str) -> None:
        """Merge a pull request, but only at the commit that was reviewed.

        GitHub receives `expected_head_sha` as the merge's required head, so a push that
        lands between this check and the merge still fails the merge. GitHub's own
        mergeability is authoritative: a pull request it does not report as mergeable,
        including one whose mergeability it has not computed yet, is not merged. The
        merge never asks to bypass a ruleset or branch protection.

        Args:
            number: The pull request number.
            method: How to merge.
            expected_head_sha: The head commit the merge must match.

        Raises:
            KeyError: If the repository has no such pull request.
            PermissionError: If the pull request comes from a fork.
            ValueError: If the pull request is not open, its head is no longer
                `expected_head_sha`, or GitHub does not report it as mergeable.
            GitHubApiError: If GitHub refuses the merge, such as for branch protection.
        """
        pull_request = await self.get_pull_request(number)
        if pull_request.is_fork:
            msg = f"refusing to merge pull request {number} from a fork"
            raise PermissionError(msg)
        if pull_request.state is not PullRequestState.OPEN:
            msg = f"pull request {number} is {pull_request.state}, not open"
            raise ValueError(msg)
        if pull_request.head_sha != expected_head_sha:
            msg = f"pull request {number} head moved since review"
            raise ValueError(msg)
        if pull_request.merge_state not in MERGEABLE_STATES:
            msg = f"GitHub reports pull request {number} as {pull_request.merge_state}"
            raise ValueError(msg)
        response = await self._send(
            "PUT",
            f"/pulls/{number}/merge",
            json={"merge_method": method.value, "sha": expected_head_sha},
        )
        if response.status_code == HTTPStatus.CONFLICT:
            msg = f"pull request {number} head moved since review"
            raise ValueError(msg)
        if response.status_code == HTTPStatus.NOT_FOUND:
            missing = f"pull request {number}"
            raise KeyError(missing)
        _raise_for_status(response, f"merge of pull request {number}")
        if not get_bool(as_object(response.json(), "merge result"), "merged", default=False):
            msg = f"GitHub did not merge pull request {number}"
            raise GitHubApiError(msg, status_code=response.status_code)

    async def _send(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        json: object = None,
    ) -> httpx.Response:
        """Send an authenticated request to the repository's API.

        Args:
            method: The HTTP method.
            path: The path under the repository, or an absolute URL for a next page.
            params: Query parameters.
            json: The JSON body, or None for no body.

        Returns:
            The response, whatever its status.

        Raises:
            GitHubApiError: If an absolute URL points outside the API, where the token
                must not go.
        """
        if "://" in path:
            if not path.startswith(self._api_root):
                msg = "refusing to send the installation token outside the GitHub API"
                raise GitHubApiError(msg)
            url = path
        else:
            url = f"{self._base}{path}"
        with api_span(SpanName.FORGE_API):
            return await self._client.request(
                method,
                url,
                params=params,
                json=json,
                auth=self._auth,
                headers={
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": GITHUB_API_VERSION,
                },
            )

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        json: object = None,
        missing: str | None = None,
    ) -> httpx.Response:
        """Send a request and fail on an error status.

        Args:
            method: The HTTP method.
            path: The path under the repository, or an absolute URL for a next page.
            params: Query parameters.
            json: The JSON body, or None for no body.
            missing: What a 404 means is missing, or None to treat it as any error.

        Returns:
            The successful response.

        Raises:
            KeyError: If GitHub answered 404 and `missing` is set.
        """
        response = await self._send(method, path, params=params, json=json)
        if missing is not None and response.status_code == HTTPStatus.NOT_FOUND:
            raise KeyError(missing)
        _raise_for_status(response, f"{method} {path}")
        return response

    async def _paginate(
        self,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        key: str | None = None,
        missing: str | None = None,
    ) -> list[object]:
        """Read every page of a list endpoint by following its `next` links.

        Args:
            path: The path under the repository.
            params: Query parameters for the first page.
            key: The field holding the items when the page is an object, or None when the
                page is the array itself.
            missing: What a 404 means is missing, or None to treat it as any error.

        Returns:
            The items of every page, in order.
        """
        items: list[object] = []
        next_path: str | None = path
        next_params: Mapping[str, str] | None = {**(params or {}), "per_page": str(PAGE_SIZE)}
        while next_path is not None:
            response = await self._request("GET", next_path, params=next_params, missing=missing)
            page: object = response.json()
            if key is not None:
                page = as_object(page, "page").get(key)
            items.extend(as_list(page, key or "page"))
            next_path = response.links.get("next", {}).get("url")
            next_params = None
        return items


def _raise_for_graphql_errors(response: httpx.Response, what: str) -> None:
    """Fail when a GraphQL response reports errors, which GitHub sends with a 200.

    Args:
        response: The response.
        what: The operation, for the error message.

    Raises:
        GitHubApiError: If the response carries any error.
    """
    errors = as_object(response.json(), "GraphQL result").get("errors")
    if not errors:
        return
    messages = [
        get_optional_str(as_object(error, "GraphQL error"), "message") or "unknown error"
        for error in as_list(errors, "GraphQL errors")
    ]
    msg = f"GitHub {what} failed: {'; '.join(messages)}"
    raise GitHubApiError(msg, status_code=response.status_code)


def _raise_for_status(response: httpx.Response, what: str) -> None:
    """Fail on an error status, without echoing anything but GitHub's own message.

    Args:
        response: The response.
        what: The request, for the error message.

    Raises:
        GitHubApiError: If the status is 400 or above.
    """
    if response.status_code < HTTPStatus.BAD_REQUEST:
        return
    detail = ""
    try:
        detail = get_optional_str(as_object(response.json(), "error"), "message") or ""
    except (ValueError, GitHubApiError):
        detail = ""
    msg = f"GitHub {what} failed with {response.status_code}" + (f": {detail}" if detail else "")
    raise GitHubApiError(msg, status_code=response.status_code)

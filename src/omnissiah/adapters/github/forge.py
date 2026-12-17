"""The GitHub `Forge`: one repository's pull requests, reviews and checks over the REST API.

Taking a pull request out of draft and working review threads have no REST endpoint, so
`mark_ready_for_review`, `unresolved_review_threads` and the review thread methods use the
GraphQL API, under the same token.

A check run's job log is read under a separate token narrowed to `actions: read`, which
the App may not hold. Without it the report carries the run's output and annotations, read
under `checks: read`, and no log. GitHub answers a log request with a redirect to a signed
storage URL, which is fetched without the token and only up to `LOG_BYTE_LIMIT` bytes from
its end.

`rule_suites` reads how the repository's rulesets judged recent pushes, which GitHub shows
only to a token with administration read. It mints that token separately, narrowed to
administration read alone, so an installation without the permission fails only that one
call, as a `PermissionError`, and every other call goes on as before.

Every request carries an installation token scoped to the forge's one repository, minted by
`GitHubAppAuth`, so the forge acts as the App and can touch nothing else. A pull request
whose head lives in another repository, or in a deleted one, is a fork, and `merge` refuses
it. `merge` also passes the reviewed head commit to GitHub, which rejects the merge if the
branch moved after review.
"""

from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING, Literal

import httpx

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
from omnissiah.adapters.github.auth import GITHUB_API_URL, GITHUB_API_VERSION, GitHubAuthError
from omnissiah.adapters.github.permissions import narrowed
from omnissiah.core.merging import RuleSuite, RuleSuiteResult
from omnissiah.core.models import (
    MERGEABLE_STATES,
    Actor,
    ActorKind,
    CheckAnnotation,
    CheckConclusion,
    CheckReport,
    CheckRun,
    CheckStatus,
    MergeState,
    PullRequest,
    PullRequestState,
    Review,
    ReviewState,
    ReviewThread,
    ThreadComment,
)
from omnissiah.observability import SpanName, api_span

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from omnissiah.adapters.github.auth import GitHubAppAuth, PermissionLevel, RepoRef
    from omnissiah.core.models import MergeMethod, PullRequestDraft

type ReviewEvent = Literal["COMMENT", "APPROVE", "REQUEST_CHANGES"]

PAGE_SIZE = 100

FORGE_PERMISSIONS: Mapping[str, PermissionLevel] = narrowed(
    pull_requests="write", contents="write", checks="read"
)

LOG_PERMISSIONS: Mapping[str, PermissionLevel] = narrowed(actions="read")

LOG_BYTE_LIMIT = 4 * 1024 * 1024

ACTIONS_APP = "github-actions"

_THREADS_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!) { repository(owner: $owner, "
    "name: $name) { pullRequest(number: $number) { reviewThreads(first: 100) { nodes { id "
    "isResolved isOutdated path line comments(first: 50) { nodes { author { login } body } "
    "} } } } } }"
)

_REPLY_MUTATION = (
    "mutation($id: ID!, $body: String!) { addPullRequestReviewThreadReply(input: "
    "{pullRequestReviewThreadId: $id, body: $body}) { comment { id } } }"
)

_RESOLVE_MUTATION = (
    "mutation($id: ID!) { resolveReviewThread(input: {threadId: $id}) { thread { isResolved } } }"
)

_MARK_READY_MUTATION = (
    "mutation($id: ID!) { markPullRequestReadyForReview(input: {pullRequestId: $id}) "
    "{ pullRequest { isDraft } } }"
)

RULE_SUITE_PERMISSIONS: Mapping[str, PermissionLevel] = narrowed(administration="read")
RULE_SUITE_PAGES = 10

_REVIEW_THREADS_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!) { repository(owner: $owner, "
    "name: $name) { pullRequest(number: $number) { reviewThreads(first: 100) "
    "{ nodes { isResolved } } } } }"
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
        body=get_optional_str(payload, "body") or "",
        merge_commit_sha=(
            get_optional_str(payload, "merge_commit_sha")
            if state is PullRequestState.MERGED
            else None
        ),
    )


def _rule_suite(payload: Mapping[str, object]) -> RuleSuite:
    """Read one rule suite.

    Args:
        payload: The rule suite object.

    Returns:
        The rule suite, with `RuleSuiteResult.UNKNOWN` for a result GitHub added after this
        was written, which never counts as a pass.
    """
    try:
        result = RuleSuiteResult(get_str(payload, "result"))
    except ValueError:
        result = RuleSuiteResult.UNKNOWN
    return RuleSuite(
        ref=get_str(payload, "ref"),
        after_sha=get_str(payload, "after_sha"),
        result=result,
        actor_name=get_optional_str(payload, "actor_name"),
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
    run_id = payload.get("id")
    return CheckRun(
        name=get_str(payload, "name"),
        status=status,
        conclusion=conclusion,
        check_id=str(run_id) if isinstance(run_id, int) and not isinstance(run_id, bool) else None,
    )


def _conclusion(payload: Mapping[str, object]) -> CheckConclusion | None:
    """Read a check run's conclusion, keeping one this code does not know as None.

    Args:
        payload: The check run object.

    Returns:
        The conclusion, or None while unfinished or when GitHub sends an unknown one.
    """
    raw = get_optional_str(payload, "conclusion")
    try:
        return None if raw is None else CheckConclusion(raw)
    except ValueError:
        return None


def _annotation(payload: Mapping[str, object]) -> CheckAnnotation:
    """Read a check run annotation.

    Args:
        payload: The annotation object.

    Returns:
        The annotation.
    """
    line = payload.get("start_line")
    return CheckAnnotation(
        path=get_optional_str(payload, "path") or "",
        line=line if isinstance(line, int) and not isinstance(line, bool) else None,
        level=get_optional_str(payload, "annotation_level") or "",
        message=get_optional_str(payload, "message") or "",
    )


def _thread(payload: Mapping[str, object]) -> ReviewThread:
    """Read a GraphQL review thread node.

    Args:
        payload: The thread node.

    Returns:
        The thread.
    """
    line = payload.get("line")
    comments = get_optional_object(payload, "comments") or {}
    return ReviewThread(
        thread_id=get_id(payload, "id"),
        path=get_optional_str(payload, "path") or "",
        line=line if isinstance(line, int) and not isinstance(line, bool) else None,
        resolved=get_bool(payload, "isResolved", default=False),
        outdated=get_bool(payload, "isOutdated", default=False),
        comments=tuple(
            ThreadComment(
                author=get_optional_str(
                    get_optional_object(as_object(node, "comment"), "author") or {}, "login"
                )
                or "",
                body=get_optional_str(as_object(node, "comment"), "body") or "",
            )
            for node in as_list(comments.get("nodes") or [], "comments")
        ),
    )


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
        self._log_auth = app.httpx_auth(repo, permissions=LOG_PERMISSIONS)
        self._rules_auth = app.httpx_auth(repo, permissions=RULE_SUITE_PERMISSIONS)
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

    async def list_pull_requests(
        self, *, base_ref: str | None = None, head_ref: str | None = None
    ) -> Sequence[PullRequest]:
        """List the repository's open pull requests, optionally by base or head branch.

        Args:
            base_ref: Only pull requests that merge into this branch, if given.
            head_ref: Only pull requests from this branch of the repository, if given.

        Returns:
            The open pull requests, without their merge state, which GitHub leaves out of
            lists.
        """
        params = {"state": "open"}
        if base_ref is not None:
            params["base"] = base_ref
        if head_ref is not None:
            params["head"] = f"{self.repo.owner}:{head_ref}"
        found = await self._paginate("/pulls", params=params)
        return [_pull_request(as_object(item, "pull request")) for item in found]

    async def unresolved_review_threads(self, number: int) -> int:
        """Count the unresolved threads among a pull request's first 100 review threads.

        Args:
            number: The pull request number.

        Returns:
            How many review threads are still open.

        Raises:
            KeyError: If the repository has no such pull request.
        """
        result = await self._request(
            "POST",
            f"{self._api_root}graphql",
            json={
                "query": _REVIEW_THREADS_QUERY,
                "variables": {"owner": self.repo.owner, "name": self.repo.name, "number": number},
            },
        )
        _raise_for_graphql_errors(result, f"reading review threads of pull request {number}")
        data = get_object(as_object(result.json(), "GraphQL result"), "data")
        pull = get_optional_object(get_object(data, "repository"), "pullRequest")
        if pull is None:
            msg = f"pull request {number}"
            raise KeyError(msg)
        threads = as_list(get_object(pull, "reviewThreads").get("nodes"), "review threads")
        return sum(
            1
            for thread in threads
            if not get_bool(as_object(thread, "review thread"), "isResolved", default=False)
        )

    async def retarget(self, number: int, base_ref: str) -> PullRequest:
        """Change the branch an open pull request merges into.

        Args:
            number: The pull request number.
            base_ref: The new base branch.

        Returns:
            The pull request afterwards.

        Raises:
            KeyError: If the repository has no such pull request.
        """
        response = await self._request(
            "PATCH", f"/pulls/{number}", json={"base": base_ref}, missing=f"pull request {number}"
        )
        return _pull_request(as_object(response.json(), "pull request"))

    async def delete_branch(self, branch: str) -> None:
        """Delete a branch. A branch already gone is not an error.

        Args:
            branch: The branch's name.
        """
        response = await self._send("DELETE", f"/git/refs/heads/{branch}")
        if response.status_code in {HTTPStatus.NOT_FOUND, HTTPStatus.UNPROCESSABLE_ENTITY}:
            return
        _raise_for_status(response, f"deleting branch {branch}")

    async def rule_suites(self, branch: str) -> Sequence[RuleSuite]:
        """Read how the repository's rulesets judged pushes to a branch in the last day.

        Args:
            branch: The branch's name.

        Returns:
            The evaluations GitHub reports, newest first, from up to `RULE_SUITE_PAGES`
            pages.

        Raises:
            PermissionError: If the installation cannot read rule suites, because it lacks
                administration read or GitHub refuses the request.
        """
        suites: list[RuleSuite] = []
        next_path: str | None = "/rulesets/rule-suites"
        params: Mapping[str, str] | None = {
            "ref": f"refs/heads/{branch}",
            "time_period": "day",
            "per_page": str(PAGE_SIZE),
        }
        for _ in range(RULE_SUITE_PAGES):
            if next_path is None:
                break
            response = await self._rule_suite_page(next_path, params)
            _raise_for_status(response, f"reading rule suites of {branch}")
            suites.extend(
                _rule_suite(as_object(item, "rule suite"))
                for item in as_list(response.json(), "rule suites")
            )
            next_path = response.links.get("next", {}).get("url")
            params = None
        return suites

    async def _rule_suite_page(self, path: str, params: Mapping[str, str] | None) -> httpx.Response:
        """Read one page of rule suites under the administration read token.

        Args:
            path: The path under the repository, or the next page's URL.
            params: Query parameters for the first page, or None for a next page.

        Returns:
            The response.

        Raises:
            PermissionError: If the installation cannot read rule suites, because it lacks
                administration read or GitHub refuses the request.
        """
        try:
            response = await self._send("GET", path, params=params, auth=self._rules_auth)
        except GitHubAuthError as error:
            msg = f"cannot read rule suites of {self.repo.full_name}: {error}"
            raise PermissionError(msg) from error
        if response.status_code in {HTTPStatus.FORBIDDEN, HTTPStatus.NOT_FOUND}:
            msg = (
                f"GitHub refused to show rule suites of {self.repo.full_name} "
                f"({response.status_code})"
            )
            raise PermissionError(msg)
        return response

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

    async def check_report(self, check_id: str) -> CheckReport:
        """Read what a check run reported: its output, annotations and, if readable, log.

        Args:
            check_id: The run's identifier, from `CheckRun.check_id`.

        Returns:
            The report. Its log is None unless the run is a GitHub Actions job whose log
            the App may read.

        Raises:
            KeyError: If the repository has no such check run.
        """
        response = await self._request(
            "GET", f"/check-runs/{check_id}", missing=f"check run {check_id}"
        )
        payload = as_object(response.json(), "check run")
        output = get_optional_object(payload, "output") or {}
        annotations = await self._request(
            "GET",
            f"/check-runs/{check_id}/annotations",
            params={"per_page": str(PAGE_SIZE)},
            missing=f"check run {check_id}",
        )
        app = get_optional_object(payload, "app") or {}
        log = (
            await self._job_log(check_id) if get_optional_str(app, "slug") == ACTIONS_APP else None
        )
        return CheckReport(
            name=get_str(payload, "name"),
            conclusion=_conclusion(payload),
            title=get_optional_str(output, "title") or "",
            summary=get_optional_str(output, "summary") or "",
            annotations=tuple(
                _annotation(as_object(item, "annotation"))
                for item in as_list(annotations.json(), "annotations")
            ),
            log=log,
        )

    async def list_review_threads(self, number: int) -> Sequence[ReviewThread]:
        """List a pull request's review threads, at most the first hundred.

        Args:
            number: The pull request number.

        Returns:
            The threads, oldest first.

        Raises:
            KeyError: If the repository has no such pull request.
        """
        data = await self._graphql(
            _THREADS_QUERY,
            {"owner": self.repo.owner, "name": self.repo.name, "number": number},
            f"listing review threads of pull request {number}",
        )
        pull = get_optional_object(get_object(data, "repository"), "pullRequest")
        if pull is None:
            missing = f"pull request {number}"
            raise KeyError(missing)
        threads = get_object(pull, "reviewThreads")
        return tuple(
            _thread(as_object(node, "review thread"))
            for node in as_list(threads.get("nodes") or [], "review threads")
        )

    async def reply_to_review_thread(self, thread_id: str, body: str) -> None:
        """Reply in a review thread.

        Args:
            thread_id: The thread, from `ReviewThread.thread_id`.
            body: The reply.
        """
        await self._graphql(
            _REPLY_MUTATION, {"id": thread_id, "body": body}, f"replying in thread {thread_id}"
        )

    async def resolve_review_thread(self, thread_id: str) -> None:
        """Mark a review thread resolved.

        Args:
            thread_id: The thread, from `ReviewThread.thread_id`.
        """
        await self._graphql(_RESOLVE_MUTATION, {"id": thread_id}, f"resolving thread {thread_id}")

    async def _graphql(
        self, query: str, variables: Mapping[str, object], what: str
    ) -> Mapping[str, object]:
        """Run a GraphQL query or mutation under the repository-scoped token.

        Args:
            query: The GraphQL document.
            variables: Its variables.
            what: The operation, for error messages.

        Returns:
            The result's `data`.
        """
        result = await self._request(
            "POST", f"{self._api_root}graphql", json={"query": query, "variables": variables}
        )
        _raise_for_graphql_errors(result, what)
        return get_object(as_object(result.json(), "GraphQL result"), "data")

    async def _job_log(self, job_id: str) -> str | None:
        """Read the end of an Actions job's log, if the App may read it.

        Args:
            job_id: The job, whose ID is its check run's.

        Returns:
            The log's last `LOG_BYTE_LIMIT` bytes as text, or None when the token cannot
            be minted with `actions: read`, GitHub refuses the request, or the storage URL
            does not answer or fails part way.
        """
        try:
            return await self._read_job_log(job_id)
        except (GitHubApiError, httpx.HTTPError):
            return None

    async def _read_job_log(self, job_id: str) -> str | None:
        """Follow an Actions job's log redirect and keep the end of what it serves.

        Args:
            job_id: The job, whose ID is its check run's.

        Returns:
            The log's last `LOG_BYTE_LIMIT` bytes as text, or None when GitHub answers
            without a redirect or the storage URL answers with an error.
        """
        with api_span(SpanName.FORGE_API):
            response = await self._client.get(
                f"{self._base}/actions/jobs/{job_id}/logs",
                auth=self._log_auth,
                follow_redirects=False,
                headers={
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": GITHUB_API_VERSION,
                },
            )
        location = response.headers.get("location")
        if not response.is_redirect or not location:
            return None
        tail = bytearray()
        async with self._client.stream("GET", location, follow_redirects=False) as stored:
            if stored.is_error or stored.is_redirect:
                return None
            async for chunk in stored.aiter_bytes():
                tail.extend(chunk)
                if len(tail) > LOG_BYTE_LIMIT:
                    del tail[: len(tail) - LOG_BYTE_LIMIT]
        return tail.decode(errors="replace")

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

    async def close_pull_request(self, number: int) -> PullRequest:
        """Close an open pull request without merging it.

        Args:
            number: The pull request number.

        Returns:
            The pull request as GitHub reports it afterwards.

        Raises:
            KeyError: If the repository has no such pull request.
            PermissionError: If the pull request comes from a fork.
            ValueError: If the pull request is not open.
        """
        pull_request = await self.get_pull_request(number)
        if pull_request.is_fork:
            msg = f"refusing to close pull request {number} from a fork"
            raise PermissionError(msg)
        if pull_request.state is not PullRequestState.OPEN:
            msg = f"pull request {number} is {pull_request.state}, not open"
            raise ValueError(msg)
        response = await self._request(
            "PATCH", f"/pulls/{number}", json={"state": "closed"}, missing=f"pull request {number}"
        )
        return _pull_request(as_object(response.json(), "pull request"))

    async def _send(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        json: object = None,
        auth: httpx.Auth | None = None,
    ) -> httpx.Response:
        """Send an authenticated request to the repository's API.

        Args:
            method: The HTTP method.
            path: The path under the repository, or an absolute URL for a next page.
            params: Query parameters.
            json: The JSON body, or None for no body.
            auth: The token to send, or None for the forge's own.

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
                auth=self._auth if auth is None else auth,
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

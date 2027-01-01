"""A polling `EventSource` over GitHub pull requests: reviews, comments, CI, mergeability, closes.

Each poll walks the open pull requests of the watched repositories and turns what changed
since the last poll into `Event`s, including a head commit whose checks failed or all
passed, once each per head, and a pull request being merged or closed, with
`omnissiah.adapters.github.normalize`, the same normalization webhook ingress uses, so a
change seen both ways carries one `event_id`.
Events go to the agents that own the files a pull request changes, as `Router` says, and
to those an `AreaRouter` finds through the ownership config's areas and the project
footprints learned from linked pull requests, narrowed by an `OwnerNarrower` to the most
specific of them. A pull request this App opened from an SME's worktree branch is owned
first by that SME, as an `OpenerFinder` names it, so its team's hub is narrowed away. A
pull request another App opened, such as one from a second install watching the same
repository, has no owners. Each pull request seen merged or closed is recorded in
`FinishedPulls`, with whether this App opened it.

Given a `discover` callable, the poller also watches every repository the App is installed
on. On a pull request nobody owns it reads only reviews and conversation comments, and
routes those that mention the App to a fallback agent, so an `@mention` wakes someone in
any installed repository. A repository discovered after the first poll starts from what it
holds then: its first poll records marks and reports nothing, so old mentions wake no one.

Every list and object is fetched with `If-None-Match` and the ETag GitHub returned last
time. GitHub answers an unchanged resource with 304, which does not count against the rate
limit. A list that spans more than one page keeps no ETag, because a new item lands on its
last page and leaves the first unchanged.

The cursor is the poller's durable state, encoded as JSON: per pull request the ETags, the
highest review and comment IDs already reported, the CI outcomes already reported for the
head commit, the conflict last reported, the head last reported mergeable, and who opened
it from which branch. The caller persists it once the page's events are enqueued, which
makes delivery at least once.

The poller never sleeps. When GitHub rate limits it, the remaining quota runs low, or
GitHub fails, it returns what it has so far and answers empty pages until the backoff
ends, measured on the injected clock.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Literal

import httpx

from omnissiah.adapters.github._payload import (
    GitHubApiError,
    as_list,
    as_object,
    get_int,
    get_object,
    get_optional_str,
    get_str,
)
from omnissiah.adapters.github.auth import GITHUB_API_URL, GITHUB_API_VERSION, GitHubAuthError
from omnissiah.adapters.github.normalize import (
    ChangeKind,
    GitHubChange,
    change_events,
    closed_change,
    conflict_change,
    head_checks_change,
    is_app,
    issue_comment_change,
    mergeable_change,
    opened_by_other_app,
    pull_author,
    review_change,
)
from omnissiah.adapters.github.permissions import narrowed
from omnissiah.adapters.polling import exponential_backoff
from omnissiah.core.footprints import (
    Change,
    change_owners,
    known_team_issue_keys,
    known_teams,
    learn_footprint,
    linked_issue_keys,
    linked_scopes,
)
from omnissiah.core.models import EventPage, IssueKey
from omnissiah.core.registry import sme_id
from omnissiah.core.watches import WorkItem

if TYPE_CHECKING:
    from collections.abc import Mapping

    from omnissiah.adapters.github.auth import GitHubAppAuth, PermissionLevel, RepoRef
    from omnissiah.core.footprints import FootprintStore
    from omnissiah.core.manifest import Manifest
    from omnissiah.core.mentions import AliasProvider
    from omnissiah.core.models import AgentId, Event, Issue
    from omnissiah.core.ownership import OwnershipConfig
    from omnissiah.core.pull_wakes import FinishedPulls, OpenerFinder, OwnerNarrower
    from omnissiah.core.watches import Consulter

type Router = Callable[[RepoRef, Sequence[str]], frozenset[AgentId]]
type AreaRouter = Callable[[RepoRef, Sequence[str], Sequence[str]], Awaitable[frozenset[AgentId]]]
type IssueLookup = Callable[[IssueKey], Awaitable[Issue]]
type Discover = Callable[[], Awaitable[Sequence[RepoRef]]]
type Clock = Callable[[], datetime]
type _Resource = Literal["pull", "reviews", "comments", "checks"]
type _Opener = Literal["", "own", "app", "person"]

CURSOR_VERSION = 1
PAGE_SIZE = 100
READ_PERMISSIONS: Mapping[str, PermissionLevel] = narrowed(pull_requests="read", checks="read")

_log = logging.getLogger(__name__)
_OPENERS: Mapping[str, _Opener] = {"own": "own", "app": "app", "person": "person"}
_SERVER_ERROR = HTTPStatus.INTERNAL_SERVER_ERROR


def _utc_now() -> datetime:
    """Return the current time.

    Returns:
        The current time in UTC.
    """
    return datetime.now(UTC)


def manifest_router(manifest: Manifest) -> Router:
    """Route pull requests to the SMEs whose manifest scopes own the files they change.

    The project scopes a team scope derives co-own the team's repositories, so a pull
    request on them goes to the team hub SME once rather than to every project SME. A
    project owns paths of its own only through the ownership config, as `area_router` says.

    Args:
        manifest: The scope manifest.

    Returns:
        A router that maps a repository and changed paths to the owning SMEs' agent IDs.
    """
    trackers = {scope.id: scope.tracker for scope in manifest.scopes}

    def route(repo: RepoRef, paths: Sequence[str]) -> frozenset[AgentId]:
        """Find the SMEs that own any of the paths.

        Args:
            repo: The repository.
            paths: The paths the pull request changes.

        Returns:
            The owning SMEs' agent IDs.
        """
        return frozenset(
            sme_id(trackers.get(scope.owner_id, scope.tracker))
            for scope in manifest.owners(repo.full_name, paths)
        )

    return route


def area_router(
    manifest: Manifest,
    areas: Callable[[], Awaitable[OwnershipConfig | None]],
    *,
    footprints: FootprintStore | None = None,
    issues: IssueLookup | None = None,
) -> AreaRouter:
    """Route pull requests to one SME in each area that owns their files.

    The ownership config is read afresh for every pull request head, so a change to it
    applies to the next commit. Inside each owning area the pull request goes to the scope
    its linked issues route to, otherwise to the project whose learned footprint overlaps
    it most, otherwise to the area's team scope (`omnissiah.core.footprints.change_owners`).
    A linked pull request also grows the footprints of the project scopes it works for.
    Only keys whose team prefix is a known tracker team are looked up.

    Args:
        manifest: The scope manifest, with any derived scopes.
        areas: Reads the ownership config in force, or None when there is none.
        footprints: Where project footprints are learned and read, or None to route
            without them.
        issues: Fetches a linked issue by key, raising `KeyError` for an unknown key, or
            None to ignore linked issues.

    Returns:
        A router that maps a repository, changed paths and linked issue keys to the
        owning SMEs' agent IDs.
    """
    scopes = {scope.id: scope for scope in manifest.scopes}

    async def linked(keys: Sequence[str]) -> list[Issue]:
        """Fetch the linked issues the tracker knows.

        Args:
            keys: The issue keys the pull request names.

        Returns:
            The issues, skipping keys the tracker does not know.
        """
        if issues is None:
            return []
        found: list[Issue] = []
        for key in keys:
            try:
                found.append(await issues(IssueKey(key)))
            except KeyError:
                continue
        return found

    async def route(repo: RepoRef, paths: Sequence[str], keys: Sequence[str]) -> frozenset[AgentId]:
        """Find one SME in each area that owns any of the paths.

        Args:
            repo: The repository.
            paths: The paths the pull request changes.
            keys: The issue keys the pull request names.

        Returns:
            The owning SMEs' agent IDs, or none when no ownership config is in force.
        """
        config = await areas()
        if config is None:
            return frozenset()
        keys = known_team_issue_keys(keys, known_teams(config, manifest))
        working = linked_scopes(config, manifest, await linked(keys))
        known: Mapping[str, frozenset[str]] = {}
        if footprints is not None:
            await learn_footprint(footprints, manifest, repo.full_name, paths, working)
            known = await footprints.footprints(repo.full_name)
        change = Change(repo.full_name, paths, working)
        owners = change_owners(config, manifest, change, known)
        return frozenset(sme_id(scopes[scope_id].tracker) for scope_id in owners)

    return route


@dataclass(frozen=True, slots=True)
class PollPolicy:
    """How the poller paces itself against GitHub's rate limits, and whose words it heeds.

    Attributes:
        min_remaining: Pause once fewer requests than this remain in the window, until
            GitHub's reset time.
        base_backoff: The first wait after GitHub fails or limits without saying how
            long; doubled on each failure in a row.
        max_backoff: The longest such wait.
        trusted_logins: Logins whose comments and reviews may wake an agent whatever
            their `author_association`, beside the repository's owner, members and
            collaborators.
    """

    min_remaining: int = 100
    base_backoff: timedelta = timedelta(minutes=1)
    max_backoff: timedelta = timedelta(minutes=15)
    trusted_logins: frozenset[str] = frozenset()


@dataclass(slots=True)
class _PullState:
    """What the poller already reported for one pull request.

    Attributes:
        head_sha: The head commit last seen, or an empty string before the first fetch.
        review_mark: The highest review ID already reported.
        comment_mark: The highest conversation comment ID already reported.
        ci: The CI outcomes, `ci_failed` or `ci_passed`, already reported for the head
            commit.
        conflict: The key parts of the conflict last reported, joined, or None.
        mergeable: The head last reported mergeable, or None.
        etags: The ETag last returned for each resource.
        opener: Who opened the pull request: `own` for this App, `app` for another App,
            `person` for anyone else, or an empty string before the first fetch.
        branch: The pull request's head branch, or an empty string before the first fetch.
    """

    head_sha: str = ""
    review_mark: int = 0
    comment_mark: int = 0
    ci: set[str] = field(default_factory=set[str])
    conflict: str | None = None
    mergeable: str | None = None
    etags: dict[str, str] = field(default_factory=dict[str, str])
    opener: _Opener = ""
    branch: str = ""


@dataclass(slots=True)
class _RepoState:
    """What the poller knows about one repository.

    Attributes:
        etag: The ETag of the open pull request list, or None.
        pulls: The state of each open pull request, by number.
    """

    etag: str | None = None
    pulls: dict[int, _PullState] = field(default_factory=dict[int, _PullState])


class _ThrottledError(Exception):
    """GitHub asked the poller to stop until a given time."""


@dataclass(frozen=True, slots=True)
class _Fetched:
    """A successful response that was not 304.

    Attributes:
        body: The decoded JSON body.
        etag: The ETag to send next time, or None when the resource must be refetched.
    """

    body: object
    etag: str | None


class GitHubPoller:
    """An `EventSource` that polls GitHub pull requests as the GitHub App."""

    def __init__(  # noqa: PLR0913
        self,
        repos: Sequence[RepoRef],
        app: GitHubAppAuth,
        *,
        app_slug: str,
        router: Router,
        client: httpx.AsyncClient,
        api_url: str = GITHUB_API_URL,
        clock: Clock = _utc_now,
        policy: PollPolicy | None = None,
        discover: Discover | None = None,
        mention_fallback: AgentId | None = None,
        aliases: AliasProvider | None = None,
        areas: AreaRouter | None = None,
        consults: Consulter | None = None,
        narrow: OwnerNarrower | None = None,
        finished: FinishedPulls | None = None,
        openers: OpenerFinder | None = None,
    ) -> None:
        """Configure the poller.

        Args:
            repos: The repositories whose open pull requests are watched.
            app: The App whose read-only installation tokens authenticate every request.
            app_slug: The App's slug, so changes the App made itself wake no one.
            router: Maps a pull request's changed paths to the agents that own it.
            client: The HTTP client to call GitHub with.
            api_url: The GitHub REST API root, for GitHub Enterprise Server.
            clock: The current time, for backoff.
            policy: Rate limit pacing, or None for the defaults.
            discover: Lists the repositories the App is installed on, which are watched
                alongside `repos`, or None to watch only `repos`.
            mention_fallback: The agent woken by a mention of the App on a pull request
                nobody owns, or None to read only pull requests that have owners.
            aliases: Returns the installation's mention aliases, read on every poll,
                which mention the App as its slug does; or None for none.
            areas: Adds the agents of the areas that own a pull request's files, given
                the issue keys it names, or None to route by `router` alone.
            consults: Consults the SMEs whose interest watches match an owned pull
                request, once per head, or None to consult no one.
            narrow: Narrows a pull request's owners to the most specific ones, such as
                its project SME rather than also its team's hub, or None to wake them all.
            finished: Told of every pull request seen merged or closed, and whether this
                App opened it, or None to tell no one.
            openers: Names the SME that opened a pull request this App opened, from its
                head branch, or None to route this App's pull requests like any other.
        """
        self._repos = tuple(repos)
        self._app = app
        self._auths: dict[str, httpx.Auth] = {}
        self._discover = discover
        self._mention_fallback = mention_fallback
        self._read_aliases = aliases
        self._aliases = frozenset[str]()
        self._app_slug = app_slug
        self._router = router
        self._areas = areas
        self._links: dict[tuple[str, int], tuple[str, ...]] = {}
        self._client = client
        self._api_root = f"{api_url.rstrip('/')}/"
        self._clock = clock
        self._policy = policy or PollPolicy()
        self._resume_at: datetime | None = None
        self._failures = 0
        self._owners: dict[tuple[str, int, str], frozenset[AgentId]] = {}
        self._paths: dict[tuple[str, int, str], tuple[str, ...]] = {}
        self._consults = consults
        self._consulted: set[tuple[str, int, str]] = set()
        self._narrow = narrow
        self._finished = finished
        self._openers = openers

    @property
    def resume_at(self) -> datetime | None:
        """When the poller next calls GitHub, or None when it is not backing off."""
        return self._resume_at

    async def poll(self, cursor: str | None) -> EventPage:
        """Read the pull request changes since the cursor.

        Args:
            cursor: The cursor from the previous page, or None to report everything the
                open pull requests hold.

        Returns:
            The events, oldest first, and the cursor after them. While backing off, no
            events and the same cursor.

        Raises:
            ValueError: If the cursor is not one this poller wrote.
            GitHubApiError: If GitHub refuses a request for a reason other than rate
                limits or a server failure.
        """
        if self._backing_off():
            return EventPage(events=(), cursor=cursor)
        state = _decode_cursor(cursor)
        if self._read_aliases is not None:
            self._aliases = await self._read_aliases()
        repos = await self._watched()
        events: list[Event] = []
        baselining: set[str] = set()
        try:
            for repo in repos:
                baseline = repo.full_name not in state and repo not in self._repos
                if baseline:
                    baselining.add(repo.full_name)
                repo_state = state.setdefault(repo.full_name, _RepoState())
                await self._poll_repo(repo, repo_state, [] if baseline else events)
                baselining.discard(repo.full_name)
        except _ThrottledError:
            _log.warning("GitHub rate limited the poller until %s", self._resume_at)
        except (httpx.TransportError, GitHubApiError) as error:
            if isinstance(error, GitHubApiError) and not _is_server_error(error):
                raise
            self._back_off()
            _log.warning("GitHub poll failed; backing off until %s", self._resume_at)
        else:
            self._failures = 0
        kept = {
            repo.full_name: state[repo.full_name]
            for repo in repos
            if repo.full_name in state and repo.full_name not in baselining
        }
        ordered = tuple(sorted(events, key=lambda event: event.occurred_at))
        return EventPage(events=ordered, cursor=_encode_cursor(kept))

    async def _watched(self) -> tuple[RepoRef, ...]:
        """List the repositories this poll walks: the configured ones, then the installed ones.

        Returns:
            The repositories, each once. Only the configured ones when discovery fails.
        """
        if self._discover is None:
            return self._repos
        try:
            discovered = await self._discover()
        except (GitHubAuthError, GitHubApiError, httpx.HTTPError) as error:
            _log.warning("could not list the App's repositories, polling the manifest's: %s", error)
            return self._repos
        seen = {repo.full_name.casefold() for repo in self._repos}
        extra: list[RepoRef] = []
        for repo in discovered:
            if repo.full_name.casefold() not in seen:
                seen.add(repo.full_name.casefold())
                extra.append(repo)
        return (*self._repos, *extra)

    async def _poll_repo(self, repo: RepoRef, state: _RepoState, events: list[Event]) -> None:
        """Poll every open pull request of a repository, and those that just closed.

        Args:
            repo: The repository.
            state: Its state, updated in place as changes are reported.
            events: Where to append the events.
        """
        fetched = await self._fetch(
            repo, "pulls", params={"state": "open", "sort": "created"}, etag=state.etag
        )
        if fetched is not None:
            open_numbers = {
                get_int(as_object(item, "pull request"), "number")
                for item in as_list(fetched.body, "pull requests")
            }
            for number in sorted(open_numbers - state.pulls.keys()):
                state.pulls[number] = _PullState()
            state.etag = fetched.etag
        for number in sorted(state.pulls):
            await self._poll_pull(repo, state, number, events)

    async def _poll_pull(
        self, repo: RepoRef, state: _RepoState, number: int, events: list[Event]
    ) -> None:
        """Poll one pull request's state, reviews, comments and checks.

        Args:
            repo: The repository.
            state: The repository's state, from which a closed pull request is dropped.
            number: The pull request number.
            events: Where to append the events.
        """
        pull_state = state.pulls[number]
        fetched = await self._fetch_object(repo, f"pulls/{number}", pull_state.etags.get("pull"))
        if fetched is not None:
            pull = as_object(fetched.body, "pull request")
            head = get_object(pull, "head")
            head_sha = get_str(head, "sha")
            self._links[repo.full_name, number] = linked_issue_keys(
                get_optional_str(pull, "title") or "",
                get_optional_str(pull, "body") or "",
                get_optional_str(head, "ref") or "",
            )
            if head_sha != pull_state.head_sha:
                pull_state.head_sha = head_sha
                pull_state.ci = set()
                pull_state.etags.pop("checks", None)
            pull_state.opener = self._opener(pull)
            pull_state.branch = get_optional_str(head, "ref") or ""
            owners = await self._pull_owners(repo, number, pull_state)
            closed = closed_change(repo, pull)
            if closed is not None:
                if self._finished is not None:
                    own = pull_state.opener == "own"
                    self._finished.note(repo.full_name, number, own=own)
                self._emit(closed, owners, events)
                del state.pulls[number]
                self._forget_owners(repo, number)
                return
            self._note_conflict(repo, pull, pull_state, owners, events)
            self._note_mergeable(repo, pull, pull_state, owners, events)
            await self._consult(repo, pull, head_sha, owners, events)
            _set_etag(pull_state, "pull", fetched.etag)
        owners = await self._pull_owners(repo, number, pull_state)
        if not owners and self._mention_fallback is None:
            return
        await self._poll_reviews(repo, number, pull_state, owners, events)
        await self._poll_comments(repo, number, pull_state, owners, events)
        if owners:
            await self._poll_checks(repo, number, pull_state, owners, events)

    async def _consult(
        self,
        repo: RepoRef,
        pull: Mapping[str, object],
        head_sha: str,
        owners: frozenset[AgentId],
        events: list[Event],
    ) -> None:
        """Consult the SMEs whose watches match an owned pull request, once per head.

        Args:
            repo: The repository.
            pull: The pull request object.
            head_sha: The head commit.
            owners: The agents that own the pull request, never consulted on it.
            events: Where to append the consult events.
        """
        number = get_int(pull, "number")
        key = (repo.full_name, number, head_sha)
        if self._consults is None or not owners or key in self._consulted:
            return
        self._consulted.add(key)
        labels = frozenset(
            get_str(as_object(item, "label"), "name")
            for item in as_list(pull.get("labels") or [], "labels")
        )
        title = get_optional_str(pull, "title") or ""
        body = get_optional_str(pull, "body") or ""
        work = WorkItem(
            repo=repo.full_name,
            number=number,
            head_sha=head_sha,
            paths=self._paths.get(key, ()),
            labels=labels,
            issues=tuple(IssueKey(k) for k in self._links.get((repo.full_name, number), ())),
            text=f"{title}\n{body}",
            url=get_optional_str(pull, "html_url") or "",
        )
        events.extend(await self._consults(work, owners))

    def _note_conflict(
        self,
        repo: RepoRef,
        pull: Mapping[str, object],
        state: _PullState,
        owners: frozenset[AgentId],
        events: list[Event],
    ) -> None:
        """Report a merge conflict once per head and base commit pair.

        Args:
            repo: The repository.
            pull: The pull request object.
            state: The pull request's state.
            owners: The agents that own the pull request.
            events: Where to append the events.
        """
        conflict = conflict_change(repo, pull)
        if conflict is None:
            if pull.get("mergeable") is True:
                state.conflict = None
            return
        marker = "/".join(str(part) for part in conflict.key_parts)
        if marker != state.conflict:
            self._emit(conflict, owners, events)
            state.conflict = marker

    def _note_mergeable(
        self,
        repo: RepoRef,
        pull: Mapping[str, object],
        state: _PullState,
        owners: frozenset[AgentId],
        events: list[Event],
    ) -> None:
        """Report a pull request turning mergeable once per head commit.

        Args:
            repo: The repository.
            pull: The pull request object.
            state: The pull request's state.
            owners: The agents that own the pull request.
            events: Where to append the events.
        """
        change = mergeable_change(repo, pull)
        if change is None:
            return
        if state.head_sha != state.mergeable:
            self._emit(change, owners, events)
            state.mergeable = state.head_sha

    async def _poll_reviews(
        self,
        repo: RepoRef,
        number: int,
        state: _PullState,
        owners: frozenset[AgentId],
        events: list[Event],
    ) -> None:
        """Report reviews submitted since the last poll.

        Args:
            repo: The repository.
            number: The pull request number.
            state: The pull request's state.
            owners: The agents that own the pull request.
            events: Where to append the events.
        """
        fetched = await self._fetch(
            repo, f"pulls/{number}/reviews", etag=state.etags.get("reviews")
        )
        if fetched is None:
            return
        for item in as_list(fetched.body, "reviews"):
            review = as_object(item, "review")
            review_id = get_int(review, "id")
            if review_id <= state.review_mark:
                continue
            if get_str(review, "state") == "PENDING":
                continue
            change = review_change(
                repo,
                number,
                review,
                app_slug=self._app_slug,
                aliases=self._aliases,
                trusted_logins=self._policy.trusted_logins,
            )
            if change is not None:
                self._emit(change, owners, events)
            state.review_mark = review_id
        _set_etag(state, "reviews", fetched.etag)

    async def _poll_comments(
        self,
        repo: RepoRef,
        number: int,
        state: _PullState,
        owners: frozenset[AgentId],
        events: list[Event],
    ) -> None:
        """Report conversation comments posted since the last poll.

        Args:
            repo: The repository.
            number: The pull request number.
            state: The pull request's state.
            owners: The agents that own the pull request.
            events: Where to append the events.
        """
        fetched = await self._fetch(
            repo, f"issues/{number}/comments", etag=state.etags.get("comments")
        )
        if fetched is None:
            return
        for item in as_list(fetched.body, "comments"):
            comment = as_object(item, "comment")
            comment_id = get_int(comment, "id")
            if comment_id <= state.comment_mark:
                continue
            change = issue_comment_change(
                repo,
                number,
                comment,
                app_slug=self._app_slug,
                aliases=self._aliases,
                trusted_logins=self._policy.trusted_logins,
            )
            if change is not None:
                self._emit(change, owners, events)
            state.comment_mark = comment_id
        _set_etag(state, "comments", fetched.etag)

    async def _poll_checks(
        self,
        repo: RepoRef,
        number: int,
        state: _PullState,
        owners: frozenset[AgentId],
        events: list[Event],
    ) -> None:
        """Report the head commit's CI outcome once, when a check fails or all have passed.

        Args:
            repo: The repository.
            number: The pull request number.
            state: The pull request's state.
            owners: The agents that own the pull request.
            events: Where to append the events.
        """
        fetched = await self._fetch(
            repo,
            f"commits/{state.head_sha}/check-runs",
            etag=state.etags.get("checks"),
            key="check_runs",
        )
        if fetched is None:
            return
        runs = [as_object(item, "check run") for item in as_list(fetched.body, "check runs")]
        change = head_checks_change(repo, number, state.head_sha, runs)
        if change is not None and change.kind.value not in state.ci:
            self._emit(change, owners, events)
            state.ci.add(change.kind.value)
        _set_etag(state, "checks", fetched.etag)

    def _opener(self, pull: Mapping[str, object]) -> _Opener:
        """Classify who opened a pull request.

        Args:
            pull: The pull request object.

        Returns:
            `own` for this App, `app` for another App, else `person`.
        """
        if is_app(pull_author(pull), self._app_slug):
            return "own"
        if opened_by_other_app(pull, self._app_slug):
            return "app"
        return "person"

    async def _pull_owners(
        self, repo: RepoRef, number: int, state: _PullState
    ) -> frozenset[AgentId]:
        """Find the agents that own a pull request, or none when another App opened it.

        A pull request another App opened, such as a second Omnissiah install watching
        the same repository, belongs to that install, so only a mention of this App on it
        wakes anyone, and then the fallback agent. One this App opened from an SME's
        worktree branch is owned by that SME too, narrowed with the rest.

        Args:
            repo: The repository.
            number: The pull request number.
            state: The pull request's state, with its head, opener and branch.

        Returns:
            The owning agents.
        """
        if state.opener == "app":
            return frozenset()
        owners = await self._owners_of(repo, number, state.head_sha)
        opener = self._opener_sme(state)
        if opener is None or opener in owners:
            return owners
        owners |= {opener}
        return owners if self._narrow is None else self._narrow(owners)

    def _opener_sme(self, state: _PullState) -> AgentId | None:
        """Name the SME that opened a pull request this App opened.

        Args:
            state: The pull request's state, with its opener and branch.

        Returns:
            The SME its head branch names, or None for a pull request this App did not
            open or whose branch names no SME.
        """
        if self._openers is None or state.opener != "own" or not state.branch:
            return None
        return self._openers(state.branch)

    async def _owners_of(self, repo: RepoRef, number: int, head_sha: str) -> frozenset[AgentId]:
        """Find the agents that own a pull request at a head commit, once per commit.

        Args:
            repo: The repository.
            number: The pull request number.
            head_sha: The head commit.

        Returns:
            The owning agents, from the router and the area router over the files the
            pull request changes and the issue keys it names, narrowed to the most
            specific ones when a narrower is set.
        """
        cache_key = (repo.full_name, number, head_sha)
        cached = self._owners.get(cache_key)
        if cached is not None:
            return cached
        fetched = await self._fetch(repo, f"pulls/{number}/files", etag=None)
        body = [] if fetched is None else as_list(fetched.body, "files")
        paths = [get_str(as_object(item, "file"), "filename") for item in body]
        self._paths[cache_key] = tuple(paths)
        owners = self._router(repo, paths)
        if self._areas is not None:
            keys = self._links.get((repo.full_name, number), ())
            owners |= await self._areas(repo, paths, keys)
        if self._narrow is not None:
            owners = self._narrow(owners)
        self._owners[cache_key] = owners
        return owners

    def _forget_owners(self, repo: RepoRef, number: int) -> None:
        """Drop the cached owners of a pull request that closed.

        Args:
            repo: The repository.
            number: The pull request number.
        """
        stale = [key for key in self._owners if key[:2] == (repo.full_name, number)]
        for key in stale:
            del self._owners[key]
            self._paths.pop(key, None)
        self._consulted = {key for key in self._consulted if key[:2] != (repo.full_name, number)}
        self._links.pop((repo.full_name, number), None)

    def _emit(self, change: GitHubChange, owners: frozenset[AgentId], events: list[Event]) -> None:
        """Append a change's events for its owners, or a mention's for the fallback agent.

        Args:
            change: The change.
            owners: The agents that own its pull request.
            events: Where to append the events.
        """
        if not owners and change.kind is ChangeKind.MENTION and self._mention_fallback:
            owners = frozenset({self._mention_fallback})
        events.extend(change_events(change, owners, app_slug=self._app_slug))

    def _auth_for(self, repo: RepoRef) -> httpx.Auth:
        """Return the read-only installation auth for a repository, made on first use.

        Args:
            repo: The repository.

        Returns:
            The auth.
        """
        auth = self._auths.get(repo.full_name)
        if auth is None:
            auth = self._app.httpx_auth(repo, permissions=READ_PERMISSIONS)
            self._auths[repo.full_name] = auth
        return auth

    async def _fetch_object(self, repo: RepoRef, path: str, etag: str | None) -> _Fetched | None:
        """Fetch a single object conditionally.

        Args:
            repo: The repository.
            path: The path under the repository.
            etag: The ETag from the last fetch, or None to fetch unconditionally.

        Returns:
            The body with the ETag to send next time, or None when GitHub answered 304.
        """
        url = f"{self._api_root}repos/{repo.owner}/{repo.name}/{path}"
        response = await self._get(repo, url, None, etag)
        if response is None:
            return None
        return _Fetched(response.json(), response.headers.get("ETag"))

    async def _fetch(
        self,
        repo: RepoRef,
        path: str,
        *,
        etag: str | None,
        params: Mapping[str, str] | None = None,
        key: str | None = None,
    ) -> _Fetched | None:
        """Fetch a list conditionally, following every page.

        Args:
            repo: The repository.
            path: The path under the repository.
            etag: The ETag from the last fetch, or None to fetch unconditionally.
            params: Query parameters for the first page.
            key: The field holding the items when a page is an object, or None when the
                page is the array itself.

        Returns:
            Every page's items concatenated, with the first page's ETag when the list fits
            on one page, or None when GitHub answered 304.

        Raises:
            GitHubApiError: If a page link points outside the API.
        """
        url: str | None = f"{self._api_root}repos/{repo.owner}/{repo.name}/{path}"
        query: Mapping[str, str] | None = {**(params or {}), "per_page": str(PAGE_SIZE)}
        items: list[object] = []
        first_etag: str | None = None
        pages = 0
        while url is not None:
            if not url.startswith(self._api_root):
                msg = "refusing to send the installation token outside the GitHub API"
                raise GitHubApiError(msg)
            response = await self._get(repo, url, query, etag if pages == 0 else None)
            if response is None:
                return None
            page: object = response.json()
            if key is not None:
                page = as_object(page, "page").get(key)
            items.extend(as_list(page, key or "page"))
            if pages == 0:
                first_etag = response.headers.get("ETag")
            pages += 1
            url = response.links.get("next", {}).get("url")
            query = None
        return _Fetched(items, first_etag if pages == 1 else None)

    async def _get(
        self, repo: RepoRef, url: str, params: Mapping[str, str] | None, etag: str | None
    ) -> httpx.Response | None:
        """Send one conditional GET and account for the rate limit it reports.

        Args:
            repo: The repository, whose installation token authenticates the request.
            url: The absolute URL.
            params: Query parameters.
            etag: The ETag to send as `If-None-Match`, or None.

        Returns:
            The successful response, or None when GitHub answered 304.

        Raises:
            _ThrottledError: If the poller is backing off or GitHub rate limited it.
            GitHubApiError: If GitHub answered with another error status.
        """
        if self._backing_off():
            raise _ThrottledError
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
        }
        if etag is not None:
            headers["If-None-Match"] = etag
        response = await self._client.get(
            url, params=params, headers=headers, auth=self._auth_for(repo)
        )
        if _is_rate_limited(response):
            self._resume_at = self._limit_ends(response)
            raise _ThrottledError
        if response.status_code == HTTPStatus.NOT_MODIFIED:
            return None
        if response.status_code >= HTTPStatus.BAD_REQUEST:
            msg = f"GitHub GET {url} failed with {response.status_code}"
            raise GitHubApiError(msg, status_code=response.status_code)
        remaining = _int_header(response, "X-RateLimit-Remaining")
        if remaining is not None and remaining < self._policy.min_remaining:
            self._resume_at = self._reset_time(response)
        return response

    def _backing_off(self) -> bool:
        """Report whether the poller must not call GitHub yet.

        Returns:
            True until the backoff time passes.
        """
        if self._resume_at is None:
            return False
        if self._clock() < self._resume_at:
            return True
        self._resume_at = None
        return False

    def _back_off(self) -> None:
        """Wait exponentially longer after each failure in a row, up to the policy's cap."""
        self._failures += 1
        delay = exponential_backoff(
            self._failures, base=self._policy.base_backoff, cap=self._policy.max_backoff
        )
        self._resume_at = self._clock() + delay

    def _limit_ends(self, response: httpx.Response) -> datetime:
        """Work out when a rate limited request may be retried.

        Args:
            response: The rate limited response.

        Returns:
            The time `Retry-After` names, else the window's reset time when the quota is
            spent, else an exponential backoff.
        """
        retry_after = _int_header(response, "Retry-After")
        if retry_after is not None:
            return self._clock() + timedelta(seconds=retry_after)
        if _int_header(response, "X-RateLimit-Remaining") == 0:
            return self._reset_time(response)
        self._back_off()
        return self._resume_at or self._clock()

    def _reset_time(self, response: httpx.Response) -> datetime:
        """Read when the rate limit window resets.

        Args:
            response: A response carrying `X-RateLimit-Reset`.

        Returns:
            The reset time, or the base backoff from now when GitHub did not say.
        """
        reset = _int_header(response, "X-RateLimit-Reset")
        if reset is None:
            return self._clock() + self._policy.base_backoff
        return datetime.fromtimestamp(reset, UTC)


def _is_rate_limited(response: httpx.Response) -> bool:
    """Report whether GitHub refused a request for its rate limits.

    Args:
        response: The response.

    Returns:
        True for a 429, or a 403 that spends the quota or carries `Retry-After`.
    """
    if response.status_code == HTTPStatus.TOO_MANY_REQUESTS:
        return True
    if response.status_code != HTTPStatus.FORBIDDEN:
        return False
    return (
        _int_header(response, "X-RateLimit-Remaining") == 0
        or response.headers.get("Retry-After") is not None
    )


def _is_server_error(error: GitHubApiError) -> bool:
    """Report whether an API error is GitHub's own failure, worth retrying later.

    Args:
        error: The error.

    Returns:
        True for a 5xx status.
    """
    return error.status_code is not None and error.status_code >= _SERVER_ERROR


def _int_header(response: httpx.Response, name: str) -> int | None:
    """Read an integer header.

    Args:
        response: The response.
        name: The header.

    Returns:
        The value, or None when it is missing or not an integer.
    """
    raw = response.headers.get(name)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _set_etag(state: _PullState, resource: _Resource, etag: str | None) -> None:
    """Remember a resource's ETag, or forget it when there is none to reuse.

    Args:
        state: The pull request's state.
        resource: Which resource.
        etag: The ETag, or None.
    """
    if etag is None:
        state.etags.pop(resource, None)
    else:
        state.etags[resource] = etag


def _encode_cursor(state: Mapping[str, _RepoState]) -> str:
    """Serialize the poller's state into a cursor.

    Args:
        state: Each watched repository's state, by full name.

    Returns:
        Compact JSON with sorted keys.
    """
    repos = {
        name: {
            "etag": repo.etag,
            "pulls": {
                str(number): {
                    "head_sha": pull.head_sha,
                    "review_mark": pull.review_mark,
                    "comment_mark": pull.comment_mark,
                    "ci": sorted(pull.ci),
                    "conflict": pull.conflict,
                    "mergeable": pull.mergeable,
                    "etags": dict(sorted(pull.etags.items())),
                    "opener": pull.opener,
                    "branch": pull.branch,
                }
                for number, pull in sorted(repo.pulls.items())
            },
        }
        for name, repo in sorted(state.items())
    }
    return json.dumps(
        {"version": CURSOR_VERSION, "repos": repos}, separators=(",", ":"), sort_keys=True
    )


def _decode_cursor(cursor: str | None) -> dict[str, _RepoState]:
    """Parse a cursor this poller wrote.

    Args:
        cursor: The cursor, or None for an empty state.

    Returns:
        Each repository's state, by full name.

    Raises:
        ValueError: If the cursor is not valid JSON of the current version.
    """
    if cursor is None:
        return {}
    try:
        document = as_object(json.loads(cursor), "cursor")
        if document.get("version") != CURSOR_VERSION:
            msg = "unsupported GitHub poller cursor version"
            raise ValueError(msg)
        return {
            name: _repo_state(as_object(raw, "repository"))
            for name, raw in get_object(document, "repos").items()
        }
    except GitHubApiError as error:
        msg = "unreadable GitHub poller cursor"
        raise ValueError(msg) from error


def _repo_state(raw: Mapping[str, object]) -> _RepoState:
    """Read one repository's state from a cursor.

    Args:
        raw: The repository's object.

    Returns:
        The state.
    """
    etag = raw.get("etag")
    return _RepoState(
        etag=etag if isinstance(etag, str) else None,
        pulls={
            int(number): _pull_state(as_object(pull, "pull request"))
            for number, pull in get_object(raw, "pulls").items()
        },
    )


def _pull_state(raw: Mapping[str, object]) -> _PullState:
    """Read one pull request's state from a cursor.

    Args:
        raw: The pull request's object.

    Returns:
        The state.

    Raises:
        GitHubApiError: If a field has the wrong type.
    """
    conflict = raw.get("conflict")
    mergeable = raw.get("mergeable")
    opener = raw.get("opener")
    branch = raw.get("branch")
    etags = get_object(raw, "etags")
    ci: set[str] = set()
    stored = raw.get("ci")
    for outcome in () if stored is None else as_list(stored, "ci"):
        if not isinstance(outcome, str):
            msg = "expected CI outcomes to be strings"
            raise GitHubApiError(msg)
        ci.add(outcome)
    return _PullState(
        head_sha=get_str(raw, "head_sha"),
        review_mark=get_int(raw, "review_mark"),
        comment_mark=get_int(raw, "comment_mark"),
        ci=ci,
        conflict=conflict if isinstance(conflict, str) else None,
        mergeable=mergeable if isinstance(mergeable, str) else None,
        etags={name: value for name, value in etags.items() if isinstance(value, str)},
        opener=_OPENERS.get(opener, "") if isinstance(opener, str) else "",
        branch=branch if isinstance(branch, str) else "",
    )

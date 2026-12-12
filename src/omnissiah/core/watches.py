"""Interest watches: concern SMEs pushed into the front-line SME's work as advisory consults.

The front-line SME of a pull request is the narrowest SME that works it, as the GitHub
poller's routers pick it. Other SMEs may have something to say about that work: a
security project about a new API route, a platform team about a Terraform change. Each
SME keeps its own interest watches, through its `add_watch`, `list_watches` and
`remove_watch` tools, in a `WatchStore`. A watch matches a `WorkItem` by one of:

- `path`: a glob over the changed paths, optionally in one repository;
- `label`: a pull request or linked issue label, case-insensitively;
- `issue`: a linked issue key;
- `project`: the tracker project of a linked issue;
- `keyword`: a word or phrase in the pull request's or linked issues' title and body.

When a watch of another SME matches, that SME gets one `advice_requested` event from
`WATCH_SOURCE`, keyed by the repository, pull request and head, so one change consults
each watcher once however often it is seen. The consult is advice, not ownership: the
watcher answers the front-line SME with `send_advice`, and sign-off stays its own,
explicit request. A watch fires only while its SME is active, so the watches of a
completed project's retired SME stop firing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

from omnissiah.core.events import event_key
from omnissiah.core.manifest import matches, normalize_path
from omnissiah.core.models import Event, WakeReason

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Sequence
    from datetime import datetime

    from omnissiah.core.models import AgentId, Issue, IssueKey

type IssueLookup = Callable[[IssueKey], Awaitable[Issue]]
type ActiveSmes = Callable[[], Awaitable[frozenset[AgentId]]]
type Consulter = Callable[[WorkItem, frozenset[AgentId]], Awaitable[tuple[Event, ...]]]

WATCH_SOURCE = "omnissiah:watch"
ISSUE_KEY = re.compile(r"[A-Za-z][A-Za-z0-9]*-[1-9][0-9]*")
MIN_KEYWORD_LENGTH = 3
SUBJECT_WATCH_LIMIT = 5


class WatchKind(StrEnum):
    """What a watch matches on.

    Attributes:
        PATH: A glob over the changed paths.
        LABEL: A pull request or linked issue label.
        ISSUE: A linked issue key.
        PROJECT: The tracker project of a linked issue.
        KEYWORD: A word or phrase in the work's titles and bodies.
    """

    PATH = "path"
    LABEL = "label"
    ISSUE = "issue"
    PROJECT = "project"
    KEYWORD = "keyword"


@dataclass(frozen=True, slots=True)
class Watch:
    """One interest watch, owned by one SME.

    Attributes:
        watch_id: The store's identifier for the watch.
        agent_id: The SME that keeps the watch and is consulted when it matches.
        kind: What the watch matches on.
        pattern: The glob, label, issue key, project id or keyword, normalized.
        repo: For a path watch, the one repository it covers as `owner/name`, or None
            for every repository.
        reason: Why the SME watches it, in its own words.
        created_at: When the watch was added.
    """

    watch_id: str
    agent_id: AgentId
    kind: WatchKind
    pattern: str
    repo: str | None = None
    reason: str = ""
    created_at: datetime | None = None

    def describe(self) -> str:
        """Render the watch in one line for a consult.

        Returns:
            Its kind, pattern, repository if any and reason if any.
        """
        where = f" in {self.repo}" if self.repo else ""
        why = f" ({self.reason})" if self.reason else ""
        return f"{self.kind.value} `{self.pattern}`{where}{why}"


@dataclass(frozen=True, slots=True)
class WorkItem:
    """A pull request head the front-line SME works, as watches see it.

    Attributes:
        repo: The repository as `owner/name`.
        number: The pull request number.
        head_sha: The head commit the consult is for.
        paths: The paths the pull request changes.
        labels: The labels of the pull request and its linked issues.
        issues: The linked issue keys, first mention first.
        projects: The tracker projects of the linked issues.
        text: The titles and bodies of the pull request and its linked issues.
        url: The pull request's web URL, or an empty string.
    """

    repo: str
    number: int
    head_sha: str
    paths: tuple[str, ...] = ()
    labels: frozenset[str] = frozenset()
    issues: tuple[IssueKey, ...] = ()
    projects: frozenset[str] = frozenset()
    text: str = ""
    url: str = ""

    @property
    def issue(self) -> IssueKey | None:
        """The first linked issue, which a consult names, or None."""
        return self.issues[0] if self.issues else None


@dataclass(frozen=True, slots=True)
class WatchDraft:
    """A watch to add, before the store gives it an identifier.

    Attributes:
        kind: What the watch matches on.
        pattern: The glob, label, issue key, project id or keyword.
        repo: For a path watch, the one repository it covers, or None for every one.
        reason: Why the SME watches it.
    """

    kind: WatchKind
    pattern: str
    repo: str | None = None
    reason: str = ""


class WatchStore(Protocol):
    """Durable interest watches, each owned by one SME."""

    async def add(self, agent_id: AgentId, draft: WatchDraft, at: datetime) -> Watch:
        """Add a watch for an SME, or return the same watch it already keeps.

        Args:
            agent_id: The SME that keeps the watch.
            draft: The watch, already normalized by `normalize_watch`.
            at: When it is added.

        Returns:
            The stored watch.
        """
        ...

    async def remove(self, agent_id: AgentId, watch_id: str) -> bool:
        """Remove one of an SME's watches.

        Args:
            agent_id: The SME that keeps the watch.
            watch_id: The watch's identifier.

        Returns:
            True if the SME kept such a watch and it is gone.
        """
        ...

    async def watches(self, agent_id: AgentId | None = None) -> Sequence[Watch]:
        """List watches, oldest first.

        Args:
            agent_id: Only this SME's watches, or None for every SME's.

        Returns:
            The watches.
        """
        ...


@dataclass(frozen=True, slots=True)
class Consult:
    """One watcher's consult on one work item.

    Attributes:
        agent_id: The watching SME.
        watches: Its watches that matched.
    """

    agent_id: AgentId
    watches: tuple[Watch, ...] = ()


def normalize_watch(draft: WatchDraft) -> WatchDraft:
    """Check a watch and normalize its pattern so equal watches compare equal.

    Args:
        draft: The watch as the SME asked for it.

    Returns:
        The watch with a normalized pattern: a normalized glob, a case-folded label or
        keyword, an upper-cased issue key, or a trimmed project id.

    Raises:
        ValueError: If the pattern is empty, an issue key is malformed, a keyword is too
            short, or a repository is given for a watch that is not on paths.
    """
    pattern = draft.pattern.strip()
    repo = draft.repo.strip() if draft.repo else None
    if repo and draft.kind is not WatchKind.PATH:
        msg = "only a path watch may name a repository"
        raise ValueError(msg)
    if draft.kind is WatchKind.PATH:
        pattern = normalize_path(pattern)
    elif draft.kind is WatchKind.ISSUE:
        if ISSUE_KEY.fullmatch(pattern) is None:
            msg = f"{pattern!r} is not an issue key such as OMNI-12"
            raise ValueError(msg)
        pattern = pattern.upper()
    elif draft.kind in {WatchKind.LABEL, WatchKind.KEYWORD}:
        pattern = " ".join(pattern.split()).casefold()
        if draft.kind is WatchKind.KEYWORD and len(pattern) < MIN_KEYWORD_LENGTH:
            msg = f"a keyword needs at least {MIN_KEYWORD_LENGTH} characters"
            raise ValueError(msg)
    if not pattern:
        msg = "a watch needs a non-empty pattern"
        raise ValueError(msg)
    return WatchDraft(kind=draft.kind, pattern=pattern, repo=repo, reason=draft.reason.strip())


def watch_matches(watch: Watch, work: WorkItem) -> bool:
    """Tell whether a watch matches a work item.

    Args:
        watch: The watch.
        work: The work item.

    Returns:
        True if the watch's pattern matches what its kind looks at.
    """
    if watch.kind is WatchKind.PATH:
        if watch.repo is not None and watch.repo.casefold() != work.repo.casefold():
            return False
        return any(matches(watch.pattern, normalize_path(path)) for path in work.paths)
    if watch.kind is WatchKind.LABEL:
        return watch.pattern in {label.casefold() for label in work.labels}
    if watch.kind is WatchKind.ISSUE:
        return watch.pattern in {key.upper() for key in work.issues}
    if watch.kind is WatchKind.PROJECT:
        return watch.pattern in work.projects
    words = r"\s+".join(re.escape(word) for word in watch.pattern.split())
    return re.search(rf"(?<!\w){words}(?!\w)", work.text, re.IGNORECASE) is not None


def consults(
    watches: Iterable[Watch],
    work: WorkItem,
    front_line: frozenset[AgentId],
    active: frozenset[AgentId] | None = None,
) -> tuple[Consult, ...]:
    """Find the SMEs to consult on a work item, each once, with the watches that matched.

    Args:
        watches: Every SME's watches.
        work: The work item.
        front_line: The SMEs working it, who are never consulted on their own work.
        active: The SMEs whose watches may fire, or None for every SME.

    Returns:
        One consult per watching SME with a matching watch, sorted by SME.
    """
    matched: dict[AgentId, list[Watch]] = {}
    for watch in watches:
        if watch.agent_id in front_line:
            continue
        if active is not None and watch.agent_id not in active:
            continue
        if watch_matches(watch, work):
            matched.setdefault(watch.agent_id, []).append(watch)
    return tuple(
        Consult(agent_id=agent_id, watches=tuple(found))
        for agent_id, found in sorted(matched.items())
    )


def consult_key(work: WorkItem) -> str:
    """Derive a consult's idempotency key: one per repository, pull request and head.

    Args:
        work: The work item.

    Returns:
        The event key, the same for every watcher, which the queue keeps apart per SME.
    """
    return event_key(
        WakeReason.ADVICE_REQUESTED, WATCH_SOURCE, work.repo.casefold(), work.number, work.head_sha
    )


def consult_subject(work: WorkItem, front_line: frozenset[AgentId], consult: Consult) -> str:
    """Render what a consult asks of the watching SME.

    Args:
        work: The work item.
        front_line: The SMEs working it.
        consult: The watcher and its matching watches.

    Returns:
        The pull request, who works it, the watches that matched and how to answer.
    """
    shown = [watch.describe() for watch in consult.watches[:SUBJECT_WATCH_LIMIT]]
    hidden = len(consult.watches) - len(shown)
    if hidden:
        shown.append(f"and {hidden} more")
    workers = ", ".join(f"`{agent}`" for agent in sorted(front_line))
    where = f" ({work.url})" if work.url else ""
    issue = f" for {work.issue}" if work.issue is not None else ""
    return (
        f"Consult: {work.repo}#{work.number}{where}{issue} at {work.head_sha[:12]} is worked "
        f"by {workers}. Your watches matched: {'; '.join(shown)}. If you have input, call "
        "send_advice for that SME; you advise, you do not take the work over."
    )


def consult_events(
    work: WorkItem,
    front_line: frozenset[AgentId],
    found: Sequence[Consult],
    at: datetime,
) -> tuple[Event, ...]:
    """Turn consults into one `advice_requested` event per watching SME.

    Args:
        work: The work item.
        front_line: The SMEs working it.
        found: The consults, from `consults`.
        at: When the consult is made.

    Returns:
        The events, keyed by `consult_key`.
    """
    key = consult_key(work)
    return tuple(
        Event(
            event_id=key,
            agent_id=consult.agent_id,
            reason=WakeReason.ADVICE_REQUESTED,
            occurred_at=at,
            subject=consult_subject(work, front_line, consult),
            issue=work.issue,
            pull_request=work.number,
            source=WATCH_SOURCE,
        )
        for consult in found
    )


async def with_linked_issues(work: WorkItem, issues: IssueLookup | None) -> WorkItem:
    """Add the labels, projects and text of a work item's linked issues.

    Args:
        work: The work item.
        issues: Fetches an issue by key, raising `KeyError` for an unknown key, or None
            to add nothing.

    Returns:
        The work item with its linked issues' labels, projects, titles and bodies, and
        only the linked keys the tracker knows, so text such as UTF-8 links nothing.
    """
    if issues is None or not work.issues:
        return work
    known: list[IssueKey] = []
    labels = set(work.labels)
    projects = set(work.projects)
    texts = [work.text]
    for key in work.issues:
        try:
            issue = await issues(key)
        except KeyError:
            continue
        known.append(key)
        labels.update(issue.labels)
        if issue.project_id is not None:
            projects.add(issue.project_id)
        texts.extend((issue.title, issue.body))
    return WorkItem(
        repo=work.repo,
        number=work.number,
        head_sha=work.head_sha,
        paths=work.paths,
        labels=frozenset(labels),
        issues=tuple(known),
        projects=frozenset(projects),
        text="\n".join(text for text in texts if text),
        url=work.url,
    )


def watch_consulter(
    store: WatchStore,
    clock: Callable[[], datetime],
    *,
    active: ActiveSmes | None = None,
    issues: IssueLookup | None = None,
) -> Consulter:
    """Build the consulter the GitHub poller and the SME tools call for each new head.

    Args:
        store: Where every SME's watches are kept.
        clock: The current time, for the consult events.
        active: Reads the SMEs whose watches may fire, or None for every SME.
        issues: Fetches a linked issue by key, or None to match on the pull request alone.

    Returns:
        A callable from a work item and its front-line SMEs to the consult events.
    """

    async def consult(work: WorkItem, front_line: frozenset[AgentId]) -> tuple[Event, ...]:
        """Consult every other SME whose watch matches the work.

        Args:
            work: The work item.
            front_line: The SMEs working it.

        Returns:
            One `advice_requested` event per matching watcher.
        """
        if not front_line:
            return ()
        watches = await store.watches()
        if not watches:
            return ()
        allowed = None if active is None else await active()
        enriched = await with_linked_issues(work, issues)
        found = consults(watches, enriched, front_line, allowed)
        return consult_events(enriched, front_line, found, clock())

    return consult


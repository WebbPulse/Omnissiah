"""Tests for interest watches: normalizing, matching and consulting watching SMEs."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from omnissiah.core.models import (
    AgentId,
    Issue,
    IssueKey,
    Status,
    StatusCategory,
    WakeReason,
)
from omnissiah.core.watches import (
    WATCH_SOURCE,
    Watch,
    WatchDraft,
    WatchKind,
    WorkItem,
    consult_key,
    consults,
    normalize_watch,
    watch_consulter,
    watch_matches,
    with_linked_issues,
)
from tests.fakes import EPOCH, InMemoryWatchStore

if TYPE_CHECKING:
    from datetime import datetime

pytestmark = pytest.mark.anyio

SECURITY = AgentId("project-SEC")
FEATURE = AgentId("project-proj-checkout")
DOCS = AgentId("team-DOCS")
REPO = "example/shop"


def _clock() -> datetime:
    """Return a fixed time."""
    return EPOCH


def _work(
    *paths: str,
    head: str = "a" * 40,
    labels: frozenset[str] = frozenset(),
    issues: tuple[str, ...] = (),
    text: str = "",
) -> WorkItem:
    """Build a pull request work item touching some paths."""
    keys = tuple(IssueKey(key) for key in issues)
    return WorkItem(REPO, 7, head, paths=paths, labels=labels, issues=keys, text=text)


def _issue(key: str, project_id: str | None = None, labels: tuple[str, ...] = ()) -> Issue:
    """Build a started issue."""
    return Issue(
        key=IssueKey(key),
        title="Add the checkout API",
        status=Status("In Progress", StatusCategory.STARTED),
        body="Expose a payment endpoint.",
        labels=labels,
        project_id=project_id,
    )


def _watch(kind: WatchKind, pattern: str, repo: str | None = None) -> Watch:
    """Build a security SME watch."""
    return Watch("w", SECURITY, kind, pattern, repo)


async def _security_store() -> InMemoryWatchStore:
    """Build a store where the security SME watches API routes."""
    store = InMemoryWatchStore()
    route = normalize_watch(WatchDraft(WatchKind.PATH, "src/**/routes/*.py", reason="new API"))
    await store.add(SECURITY, route, EPOCH)
    return store


async def test_a_security_watch_fires_on_a_new_api_route_in_a_feature_pr() -> None:
    """A feature project's PR adding an API route consults the security SME once."""
    consult = watch_consulter(await _security_store(), _clock)
    work = _work("src/shop/routes/checkout.py", "src/shop/cart.py")

    events = await consult(work, frozenset({FEATURE}))

    assert len(events) == 1
    event = events[0]
    assert event.agent_id == SECURITY
    assert event.reason is WakeReason.ADVICE_REQUESTED
    assert event.source == WATCH_SOURCE
    assert event.event_id == consult_key(work)
    assert event.pull_request == 7
    assert event.occurred_at == EPOCH
    assert "send_advice" in event.subject
    assert "do not take the work over" in event.subject
    assert f"`{FEATURE}`" in event.subject
    assert "src/**/routes/*.py" in event.subject


async def test_a_security_watch_stays_silent_on_an_unrelated_change() -> None:
    """A PR touching no watched path consults no one."""
    consult = watch_consulter(await _security_store(), _clock)

    events = await consult(_work("docs/readme.md", "src/shop/cart.py"), frozenset({FEATURE}))

    assert events == ()


async def test_several_matching_watches_consult_their_sme_once() -> None:
    """Two matching watches of one SME give one consult listing both."""
    store = await _security_store()
    await store.add(SECURITY, normalize_watch(WatchDraft(WatchKind.KEYWORD, "payment")), EPOCH)
    consult = watch_consulter(store, _clock)
    work = _work("src/shop/routes/pay.py", text="Add a payment route")

    events = await consult(work, frozenset({FEATURE}))

    assert [event.agent_id for event in events] == [SECURITY]
    assert "keyword `payment`" in events[0].subject


async def test_the_consult_key_is_stable_per_head_and_changes_with_it() -> None:
    """The same head gives the same key, so the queue folds a repeat; a new head does not."""
    consult = watch_consulter(await _security_store(), _clock)
    first = await consult(_work("src/a/routes/x.py"), frozenset({FEATURE}))
    again = await consult(_work("src/a/routes/x.py"), frozenset({FEATURE}))
    pushed = await consult(_work("src/a/routes/x.py", head="b" * 40), frozenset({FEATURE}))

    assert first[0].event_id == again[0].event_id
    assert pushed[0].event_id != first[0].event_id


async def test_the_front_line_and_retired_smes_are_not_consulted() -> None:
    """The SME working the change and SMEs no longer active are never consulted."""
    store = await _security_store()
    await store.add(DOCS, normalize_watch(WatchDraft(WatchKind.PATH, "src/**")), EPOCH)
    work = _work("src/a/routes/x.py")

    async def only_docs() -> frozenset[AgentId]:
        """Report the docs SME as the only active one."""
        return frozenset({DOCS})

    own = await watch_consulter(store, _clock)(work, frozenset({SECURITY}))
    assert [event.agent_id for event in own] == [DOCS]

    retired = await watch_consulter(store, _clock, active=only_docs)(work, frozenset({FEATURE}))
    assert [event.agent_id for event in retired] == [DOCS]


async def test_no_front_line_or_no_watches_consults_no_one() -> None:
    """Work no SME is on, or a store with no watches, consults no one."""
    work = _work("src/a/routes/x.py")

    assert await watch_consulter(await _security_store(), _clock)(work, frozenset()) == ()
    assert await watch_consulter(InMemoryWatchStore(), _clock)(work, frozenset({FEATURE})) == ()


async def test_linked_issues_add_labels_projects_and_text_and_drop_unknown_keys() -> None:
    """Known linked issues widen the work item; keys the tracker lacks are dropped."""
    known = {"SHOP-1": _issue("SHOP-1", "proj-checkout", ("Security",))}

    async def lookup(key: IssueKey) -> Issue:
        """Fetch a known issue or raise KeyError."""
        return known[key]

    work = _work(issues=("UTF-8", "SHOP-1"), text="PR body")

    enriched = await with_linked_issues(work, lookup)

    assert enriched.issues == ("SHOP-1",)
    assert enriched.issue == "SHOP-1"
    assert enriched.labels == {"Security"}
    assert enriched.projects == {"proj-checkout"}
    assert "payment endpoint" in enriched.text
    assert "PR body" in enriched.text
    assert await with_linked_issues(work, None) is work


async def test_a_project_watch_fires_through_a_linked_issue() -> None:
    """A watch on a project fires when the PR links an issue in it."""
    store = InMemoryWatchStore()
    await store.add(SECURITY, WatchDraft(WatchKind.PROJECT, "proj-checkout"), EPOCH)

    async def lookup(key: IssueKey) -> Issue:
        """Fetch the linked issue."""
        return _issue(key, "proj-checkout")

    consult = watch_consulter(store, _clock, issues=lookup)
    events = await consult(_work("x.py", issues=("SHOP-1",)), frozenset({FEATURE}))

    assert [event.agent_id for event in events] == [SECURITY]
    assert events[0].issue == "SHOP-1"


@pytest.mark.parametrize(
    ("watch", "work", "expected"),
    [
        (_watch(WatchKind.PATH, "src/**"), _work("src/a.py"), True),
        (_watch(WatchKind.PATH, "src/**", "other/repo"), _work("src/a.py"), False),
        (_watch(WatchKind.PATH, "src/**", "Example/Shop"), _work("src/a.py"), True),
        (_watch(WatchKind.LABEL, "security"), _work(labels=frozenset({"Security"})), True),
        (_watch(WatchKind.ISSUE, "SHOP-1"), _work(issues=("shop-1",)), True),
        (_watch(WatchKind.ISSUE, "SHOP-1"), _work(issues=("SHOP-11",)), False),
        (_watch(WatchKind.KEYWORD, "auth token"), _work(text="Auth  Token"), True),
        (_watch(WatchKind.KEYWORD, "auth"), _work(text="author"), False),
    ],
)
def test_watch_matches_by_kind(watch: Watch, work: WorkItem, *, expected: bool) -> None:
    """Each kind of watch matches what it looks at, and only that."""
    assert watch_matches(watch, work) is expected


def test_consults_group_matches_per_sme_sorted() -> None:
    """Matches group per SME, sorted, skipping the front line."""
    watches = [
        Watch("1", SECURITY, WatchKind.PATH, "**"),
        Watch("2", DOCS, WatchKind.PATH, "**"),
        Watch("3", DOCS, WatchKind.PATH, "*.md"),
        Watch("4", FEATURE, WatchKind.PATH, "**"),
    ]

    found = consults(watches, _work("README.md"), frozenset({FEATURE}))

    assert [(consult.agent_id, len(consult.watches)) for consult in found] == [
        (SECURITY, 1),
        (DOCS, 2),
    ]


@pytest.mark.parametrize(
    ("draft", "expected"),
    [
        (WatchDraft(WatchKind.PATH, "./src//api/"), WatchDraft(WatchKind.PATH, "src/api")),
        (WatchDraft(WatchKind.ISSUE, " omni-12 "), WatchDraft(WatchKind.ISSUE, "OMNI-12")),
        (
            WatchDraft(WatchKind.LABEL, " Needs  Review "),
            WatchDraft(WatchKind.LABEL, "needs review"),
        ),
        (WatchDraft(WatchKind.KEYWORD, "OAuth"), WatchDraft(WatchKind.KEYWORD, "oauth")),
    ],
)
def test_normalize_watch_normalizes_patterns(draft: WatchDraft, expected: WatchDraft) -> None:
    """Patterns normalize so equal watches compare equal."""
    assert normalize_watch(draft) == expected


@pytest.mark.parametrize(
    ("draft", "message"),
    [
        (WatchDraft(WatchKind.PATH, "  "), "non-empty pattern"),
        (WatchDraft(WatchKind.ISSUE, "UTF8"), "not an issue key"),
        (WatchDraft(WatchKind.KEYWORD, "ok"), "at least 3 characters"),
        (WatchDraft(WatchKind.LABEL, "x", repo="a/b"), "only a path watch"),
    ],
)
def test_normalize_watch_refuses_malformed_watches(draft: WatchDraft, message: str) -> None:
    """Empty, malformed or misplaced patterns are refused."""
    with pytest.raises(ValueError, match=message):
        normalize_watch(draft)

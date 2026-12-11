"""Tests for escalating decisions and human actions to the owner through the tracker."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from omnissiah.core import (
    Actor,
    ActorKind,
    Comment,
    Issue,
    IssueKey,
    IssuePriority,
    Notifier,
    RelationKind,
    Status,
    StatusCategory,
)
from omnissiah.core.escalation import (
    DECISION_MARKER,
    DecisionOption,
    DecisionRequest,
    EscalationKind,
    EscalationReceipt,
    HumanActionQueue,
    HumanActionRequest,
    TrackerNotifier,
    answer_from,
    choose,
    parse_decision,
    render_decision,
    render_human_action,
)
from tests.fakes import InMemoryTracker

pytestmark = [pytest.mark.anyio, pytest.mark.component]

BOT = Actor("app-1", "omnissiah", ActorKind.APP)
OWNER = Actor("u-1", "owner")
OTHER_APP = Actor("app-2", "another bot", ActorKind.APP)
TEAMMATE = Actor("u-2", "teammate")
ANSWERERS = frozenset({OWNER.actor_id})
ORIGIN = IssueKey("OMNI-1")
NOW = datetime(2026, 12, 10, tzinfo=UTC)

RECOMMENDED = DecisionOption(
    "Ship behind a flag", "Reversible and unblocks staging", recommended=True
)
ALTERNATIVES = (DecisionOption("Ship to everyone"), DecisionOption("Wait a release"))


def decision(*options: DecisionOption, issue: IssueKey = ORIGIN) -> DecisionRequest:
    """Build a decision with the given options, or the default three."""
    return DecisionRequest(
        issue=issue,
        question="How should the importer roll out?",
        options=options or (RECOMMENDED, *ALTERNATIVES),
        blocked="The release of the importer",
        meanwhile="Writing the importer's docs",
    )


def human_action(*unblocks: IssueKey) -> HumanActionRequest:
    """Build a human action unblocking the given issues, or the origin."""
    return HumanActionRequest(
        origin=ORIGIN,
        title="Approve the GitHub App's new permissions",
        steps=("Open the installation page", "Approve the Contents permission"),
        why="The App cannot push branches until the permission is approved.",
        unblocks=unblocks or (ORIGIN,),
    )


def tracker() -> InMemoryTracker:
    """Build a tracker holding the origin issue in project p-omni and a second issue."""
    found = InMemoryTracker(BOT)
    backlog = Status("Backlog", StatusCategory.BACKLOG)
    found.add_issue(Issue(ORIGIN, "Importer", backlog, project_id="p-omni"))
    found.add_issue(Issue(IssueKey("OMNI-2"), "Release", backlog, project_id="p-omni"))
    return found


def reply(question: Comment, author: Actor, body: str, number: int) -> Comment:
    """Build a reply in a decision's thread."""
    return Comment(f"r{number}", question.issue, author, body, NOW, parent_id=question.comment_id)


def test_decision_without_a_recommended_option_is_rejected() -> None:
    """A decision must lead with its recommended option."""
    with pytest.raises(ValueError, match="recommended"):
        decision(*ALTERNATIVES)
    with pytest.raises(ValueError, match="recommended"):
        decision(ALTERNATIVES[0], RECOMMENDED)


@pytest.mark.parametrize(
    ("options", "match"),
    [
        ((RECOMMENDED,), "2 to 4"),
        ((RECOMMENDED, *ALTERNATIVES, DecisionOption("d"), DecisionOption("e")), "2 to 4"),
        ((RECOMMENDED, DecisionOption("ship BEHIND a flag")), "distinct"),
        ((RECOMMENDED, DecisionOption("Other", "why", recommended=True)), "only one"),
    ],
)
def test_decision_options_are_validated(options: tuple[DecisionOption, ...], match: str) -> None:
    """A decision has two to four distinct options and one recommendation."""
    with pytest.raises(ValueError, match=match):
        decision(*options)


def test_decision_needs_what_it_blocks_and_meanwhile() -> None:
    """A decision says what waits on it and what the SME does meanwhile."""
    with pytest.raises(ValueError, match="blocks"):
        DecisionRequest(ORIGIN, "Q?", (RECOMMENDED, *ALTERNATIVES), " ", "docs")


@pytest.mark.parametrize(
    "option",
    [
        {"label": " "},
        {"label": "two\nlines"},
        {"label": "**bold**"},
        {"label": "Ship", "recommended": True},
    ],
)
def test_option_is_validated(option: dict[str, str | bool]) -> None:
    """An option has a one-line label, and the recommended one has its reasoning."""
    with pytest.raises(ValueError, match="option"):
        DecisionOption(**option)  # pyright: ignore[reportArgumentType]


def test_human_action_needs_steps_and_what_it_unblocks() -> None:
    """A human action has its exact steps and the issues it unblocks."""
    with pytest.raises(ValueError, match="steps"):
        HumanActionRequest(ORIGIN, "Sign in", (), "why", (ORIGIN,))
    with pytest.raises(ValueError, match="unblocks"):
        HumanActionRequest(ORIGIN, "Sign in", ("Open the page",), "why", ())


def test_queue_rejects_a_blank_team() -> None:
    """A configured queue team is never blank."""
    with pytest.raises(ValueError, match="team"):
        HumanActionQueue(team_key=" ")


def test_decision_comment_carries_the_recommendation_first() -> None:
    """The rendered decision leads with the recommended option and its reasoning."""
    body = render_decision(decision())
    assert body.startswith("**Decision needed:** How should the importer roll out?")
    assert "1. **Ship behind a flag** (recommended): Reversible and unblocks staging" in body
    assert "2. **Ship to everyone**" in body
    assert "**Blocked until answered:** The release of the importer" in body
    assert "**Meanwhile:** Writing the importer's docs" in body
    assert DECISION_MARKER in body


def test_decision_round_trips_through_its_comment() -> None:
    """The options read back from the comment are the options asked."""
    assert parse_decision(render_decision(decision())) == (RECOMMENDED, *ALTERNATIVES)


def test_parse_tolerates_escaped_markdown() -> None:
    """A tracker that escapes parentheses still reads back the recommendation."""
    options = (DecisionOption("Ship (v2)", "Safe: off by default", recommended=True), *ALTERNATIVES)
    body = render_decision(decision(*options)).replace("(", r"\(").replace(")", r"\)")
    assert parse_decision(body) == options


def test_backslashes_round_trip() -> None:
    """A backslash in a label or its reasoning survives the escaping."""
    options = (DecisionOption(r"Use C:\temp\(x)", r"Path \* glob", recommended=True), *ALTERNATIVES)
    assert parse_decision(render_decision(decision(*options))) == options


def test_parse_ignores_comments_that_are_not_decisions() -> None:
    """A comment without the marker is not a decision."""
    assert parse_decision("1. **Ship**: reasons") is None


label = st.text(
    st.characters(codec="utf-8", exclude_characters="*\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"),
    min_size=1,
    max_size=30,
).filter(lambda value: bool(value) and value == " ".join(value.split()))


@settings(max_examples=50)
@given(st.lists(label, min_size=2, max_size=4, unique_by=str.casefold))
def test_any_labels_round_trip(labels: list[str]) -> None:
    """Labels of any one-line text read back unchanged."""
    options = (
        DecisionOption(labels[0], "because", recommended=True),
        *(DecisionOption(value) for value in labels[1:]),
    )
    assert parse_decision(render_decision(decision(*options))) == options


@pytest.mark.parametrize(
    ("reply_text", "chosen"),
    [
        ("2", 1),
        ("#3", 2),
        ("Option 1.", 0),
        ("option 2!", 1),
        ("2.", 1),
        ("ship to everyone", 1),
        ("**Wait a release**: no rush", 2),
        ("Recommended.", 0),
        ("\n\n  1\nmore words", 0),
    ],
)
def test_choose_reads_the_chosen_option(reply_text: str, chosen: int) -> None:
    """A reply chooses by number, by label or by saying recommended."""
    options = (RECOMMENDED, *ALTERNATIVES)
    assert choose(options, reply_text) == options[chosen]


@pytest.mark.parametrize(
    "reply_text",
    [
        "",
        "5",
        "2.5 percent",
        "Neither: build it in-house",
        "3 weeks is too long",
        "1 more thing",
        "2 and 3",
        "#3 please",
    ],
)
def test_choose_leaves_free_answers_alone(reply_text: str) -> None:
    """A reply that names no option is the owner's own answer."""
    assert choose((RECOMMENDED, *ALTERNATIVES), reply_text) is None


def test_choose_prefers_the_longest_matching_label() -> None:
    """A label that extends another wins when the reply names it."""
    options = (DecisionOption("Ship", "why", recommended=True), DecisionOption("Ship later"))
    assert choose(options, "ship later") == options[1]
    assert choose(options, "ship now") == options[0]


def test_choose_ignores_labels_of_only_punctuation() -> None:
    """A label that is only punctuation is chosen by number, never by every reply."""
    options = (DecisionOption("Ship", "why", recommended=True), DecisionOption("?!"))
    assert choose(options, "- no idea") is None
    assert choose(options, "2") == options[1]


def test_human_action_body_lists_steps_and_unblocks() -> None:
    """The human-action description carries the steps and what they unblock."""
    body = render_human_action(human_action(ORIGIN, IssueKey("OMNI-2")))
    assert "1. Open the installation page" in body
    assert "2. Approve the Contents permission" in body
    assert "**Unblocks:** OMNI-1, OMNI-2" in body


async def test_tracker_notifier_satisfies_the_protocol() -> None:
    """The tracker notifier is a Notifier."""
    notifier: Notifier = TrackerNotifier(tracker())
    assert isinstance(notifier, TrackerNotifier)


async def test_decision_posts_a_structured_comment() -> None:
    """A decision is a comment on its issue, and the receipt names it."""
    found = tracker()
    receipt = await TrackerNotifier(found).escalate(decision())
    posted = found.comments[ORIGIN][-1]
    assert receipt == EscalationReceipt(
        EscalationKind.DECISION, "tracker", ORIGIN, posted.comment_id
    )
    assert parse_decision(posted.body) == (RECOMMENDED, *ALTERNATIVES)


async def test_human_action_lands_in_the_configured_queue_blocking_its_issues() -> None:
    """A human action is filed in the queue's team, prefixed, and blocks what it unblocks."""
    found = tracker()
    queue = HumanActionQueue(
        team_key="OWN",
        title_prefix="Owner: ",
        project_id="p-own",
        labels=("human",),
        priority=IssuePriority.HIGH,
    )
    notifier = TrackerNotifier(found, queue)
    receipt = await notifier.escalate(human_action(ORIGIN, IssueKey("OMNI-2"), ORIGIN))
    assert receipt == EscalationReceipt(EscalationKind.HUMAN_ACTION, "tracker", IssueKey("OWN-1"))
    filed = found.issues[IssueKey("OWN-1")]
    assert filed.title == "Owner: Approve the GitHub App's new permissions"
    assert filed.project_id == "p-own"
    assert filed.labels == ("human",)
    assert found.priorities[filed.key] is IssuePriority.HIGH
    assert "1. Open the installation page" in filed.body
    for blocked in (ORIGIN, IssueKey("OMNI-2")):
        assert found.relations[blocked] == {(RelationKind.BLOCKED_BY, filed.key)}
    assert "OWN-1" in found.comments[ORIGIN][-1].body
    assert await notifier.read_answer(receipt) is None


async def test_human_action_defaults_to_the_origin_team_and_project() -> None:
    """With no queue configured, nothing workspace-specific is assumed."""
    found = tracker()
    receipt = await TrackerNotifier(found).escalate(human_action())
    filed = found.issues[receipt.issue]
    assert receipt.issue == IssueKey("OMNI-3")
    assert filed.title == "Approve the GitHub App's new permissions"
    assert filed.project_id == "p-omni"
    assert found.relations[ORIGIN] == {(RelationKind.BLOCKED_BY, filed.key)}


async def test_queue_team_without_project_files_outside_any_project() -> None:
    """A queue in another team never inherits the origin's project."""
    found = tracker()
    receipt = await TrackerNotifier(found, HumanActionQueue(team_key="OWN")).escalate(
        human_action()
    )
    assert found.issues[receipt.issue].project_id is None


async def test_reply_answers_with_the_chosen_option() -> None:
    """The owner's latest human reply in the thread is the answer."""
    found = tracker()
    notifier = TrackerNotifier(found, answerers=ANSWERERS)
    receipt = await notifier.escalate(decision())
    assert await notifier.read_answer(receipt) is None
    question = found.comments[ORIGIN][-1]
    found.comments[ORIGIN] += [
        reply(question, BOT, "1", 1),
        reply(question, OTHER_APP, "1", 2),
        reply(question, OWNER, "3", 3),
        Comment("r4", ORIGIN, OWNER, "2", NOW),
        reply(question, OWNER, "2\ngo wide", 5),
        reply(question, TEAMMATE, "1", 6),
    ]
    answer = await notifier.read_answer(receipt)
    assert answer is not None
    assert (answer.comment_id, answer.author, answer.text) == ("r5", OWNER, "2\ngo wide")
    assert answer.option == ALTERNATIVES[0]


async def test_a_reply_from_a_non_owner_human_never_answers() -> None:
    """A teammate, guest or synced comment that is not an answerer cannot settle a decision."""
    found = tracker()
    notifier = TrackerNotifier(found, answerers=ANSWERERS)
    receipt = await notifier.escalate(decision())
    question = found.comments[ORIGIN][-1]
    found.comments[ORIGIN].append(reply(question, TEAMMATE, "1", 1))
    assert await notifier.read_answer(receipt) is None


async def test_with_no_answerers_no_reply_answers() -> None:
    """With no owners configured, escalation fails closed and accepts no answer."""
    found = tracker()
    notifier = TrackerNotifier(found)
    receipt = await notifier.escalate(decision())
    question = found.comments[ORIGIN][-1]
    found.comments[ORIGIN].append(reply(question, OWNER, "1", 1))
    assert await notifier.read_answer(receipt) is None


async def test_a_decision_someone_else_posted_is_refused() -> None:
    """A planted comment shaped like a decision is not one the notifier asked."""
    found = tracker()
    planted = Comment("c9", ORIGIN, TEAMMATE, render_decision(decision()), NOW)
    found.comments[ORIGIN] += [planted, reply(planted, OWNER, "1", 1)]
    receipt = EscalationReceipt(EscalationKind.DECISION, "tracker", ORIGIN, "c9")
    with pytest.raises(ValueError, match="not a decision"):
        await TrackerNotifier(found, answerers=ANSWERERS).read_answer(receipt)


async def test_reply_in_own_words_is_an_answer_without_an_option() -> None:
    """A reply naming no option still answers, in the owner's words."""
    found = tracker()
    notifier = TrackerNotifier(found, answerers=ANSWERERS)
    receipt = await notifier.escalate(decision())
    question = found.comments[ORIGIN][-1]
    found.comments[ORIGIN].append(reply(question, OWNER, "Ask the customer first", 1))
    answer = await notifier.read_answer(receipt)
    assert answer is not None
    assert answer.option is None
    assert answer.text == "Ask the customer first"


async def test_read_answer_of_a_missing_comment_fails() -> None:
    """A receipt pointing at no comment is an error, not silence."""
    receipt = EscalationReceipt(EscalationKind.DECISION, "tracker", ORIGIN, "gone")
    with pytest.raises(KeyError, match="gone"):
        await TrackerNotifier(tracker()).read_answer(receipt)


def test_answer_from_a_comment_that_is_not_a_decision_fails() -> None:
    """Only a decision comment has an answer."""
    question = Comment("c1", ORIGIN, BOT, "just a note", NOW)
    with pytest.raises(ValueError, match="not a decision"):
        answer_from(question, [question], asker=BOT.actor_id, answerers=ANSWERERS)

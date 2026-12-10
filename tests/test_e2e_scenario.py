"""The main e2e scenario, offline: the whole local process against an in-memory tracker.

The live run in `tests/e2e/test_main_scenario.py` drives the same harness against the
Standupless and Linear e2e workspaces with their real pollers. Here the tracker is
`InMemoryTracker` and the waking event, a scope entry or a delegation summons, is
published as the poller would raise it, so the scenario's orchestration is checked on
every PR.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

import pytest

from omnissiah.core import Event, IssueDraft, TrackerCapability, WakeReason
from omnissiah.core.events import event_key
from omnissiah.core.registry import TrackerProject
from tests.e2e.scenario import (
    BOT,
    ScenarioInputs,
    check_outcome,
    project_sme,
    run_main_scenario,
)
from tests.fakes import InMemoryEventSource, InMemoryTracker, ManualClock

if TYPE_CHECKING:
    from pathlib import Path

    from omnissiah.core import EventSource, IssueKey

pytestmark = [pytest.mark.anyio, pytest.mark.functional]

WORKER: Final = "proj-worker"
OWNER: Final = "proj-owner"
NOW: Final = datetime(2026, 12, 9, 12, tzinfo=UTC)
TIMEOUT_SECONDS: Final = 20.0


@pytest.mark.parametrize("sessions", [True, False])
@pytest.mark.parametrize("start", [WakeReason.ISSUE_ENTERED_SCOPE, WakeReason.DELEGATION])
async def test_a_ticket_in_scope_ends_done_with_a_signed_off_merged_pull_request(
    tmp_path: Path, start: WakeReason, *, sessions: bool
) -> None:
    """One wake, an in-scope PR, a refused early merge, owner sign-off, merge, Done."""
    capabilities = frozenset(TrackerCapability) if sessions else frozenset[TrackerCapability]()
    tracker = InMemoryTracker(BOT, capabilities=capabilities, clock=ManualClock(NOW))
    tracker.add_project(TrackerProject(project_id=WORKER, name="Worker"))
    tracker.add_project(TrackerProject(project_id=OWNER, name="Owner"))
    events = InMemoryEventSource()
    worker = project_sme(WORKER)

    async def file_ticket() -> IssueKey:
        """File the ticket and raise the event that wakes its SME.

        Returns:
            The ticket.
        """
        issue = await tracker.create_issue(
            IssueDraft(team_key="E2E", title="Change the shared path", project_id=WORKER)
        )
        source = f"memory:{issue.key}"
        events.publish(
            Event(
                event_id=event_key(start, source, issue.key),
                agent_id=worker,
                reason=start,
                occurred_at=NOW,
                subject=issue.title,
                issue=issue.key,
                source=source,
            )
        )
        return issue.key

    def source(_scopes: object) -> EventSource:
        """Hand over the in-memory source.

        Returns:
            The source.
        """
        return events

    trace, sandbox = await run_main_scenario(
        ScenarioInputs(
            tracker=tracker,
            source=source,
            file_ticket=file_ticket,
            worker_project=WORKER,
            owner_project=OWNER,
            data_dir=tmp_path / "data",
            run="offline",
            timeout=TIMEOUT_SECONDS,
            start=start,
        )
    )

    ticket = trace.ticket
    assert ticket is not None
    check_outcome(
        trace,
        sandbox,
        status=tracker.issues[ticket].status.category,
        links=tracker.links.get(ticket, {}),
        comments=[comment.body for comment in tracker.comments.get(ticket, [])],
        start=start,
        audit_comments=not sessions,
    )

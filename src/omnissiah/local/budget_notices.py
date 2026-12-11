"""Local-mode wiring for the daily budgets: opening the ledger, pause comments and alarms.

`open_budget` opens the `SqliteBudget` for a config and its manifest: the global ceiling
from the config's `daily_budget_usd`, and each opted-in scope's own `daily_budget_usd`. It
opens the ledger even when nothing is capped, so every turn's spend is recorded and a
budget set later in the day counts what was already spent.
`BudgetNotices` is the supervisor's `on_budget_paused` hook. When a full budget pauses a
wake, it comments once per issue per budget day on each issue the wake was about, naming
the cap that was hit and when it resets; the store records each notice before it is
posted, so a restart does not repeat it. A wake about no issue is only logged.
`audited_alarms` turns the 80% and 100% alarms into audit events, so they reach the
structured log's audit trail as well as the store's own warning or error.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from omnissiah.core.budget import budget_pause_comment, micro_to_usd_text, usd_to_micro
from omnissiah.core.models import AgentId, AuditEvent, AuditOutcome
from omnissiah.local.budget_store import EXHAUSTED_PERCENT, SqliteBudget

if TYPE_CHECKING:
    from collections.abc import Callable

    from omnissiah.core.budget import BudgetAlarm
    from omnissiah.core.interfaces import AuditSink, Tracker
    from omnissiah.core.manifest import Manifest
    from omnissiah.core.models import BudgetRefusal, IssueKey, Wake
    from omnissiah.local.budget_store import AlarmHook
    from omnissiah.local.config import LocalConfig

logger = logging.getLogger(__name__)

BUDGET_AGENT = AgentId("budget")
BUDGET_ALARM_TOOL = "daily_budget_alarm"
AUDITED_PERCENTS = frozenset({80, 100})
GLOBAL_TARGET = "global"


def scope_caps(manifest: Manifest) -> dict[str, int]:
    """Collect the opted-in scopes' daily budgets.

    Args:
        manifest: The manifest.

    Returns:
        Each budgeted opted-in scope's daily budget, in millionths of a US dollar, by id.
    """
    return {
        scope.id: usd_to_micro(scope.daily_budget_usd)
        for scope in manifest.opted_in().scopes
        if scope.daily_budget_usd is not None
    }


def open_budget(
    config: LocalConfig,
    manifest: Manifest,
    *,
    clock: Callable[[], datetime],
    on_alarm: AlarmHook | None = None,
) -> SqliteBudget:
    """Open the daily budgets a config and its manifest set, capped or not.

    Args:
        config: The loaded configuration, whose `daily_budget_usd` is the ceiling.
        manifest: The manifest, whose opted-in scopes may set their own budgets.
        clock: Returns the current, timezone-aware time.
        on_alarm: Called with each alarm, or None to only log.

    Returns:
        The budget store, which refuses nothing when there is neither a ceiling nor a scope
        budget.
    """
    ceiling = config.daily_budget_usd
    return SqliteBudget(
        config.data_dir,
        None if ceiling is None else usd_to_micro(ceiling),
        clock=clock,
        scope_caps=scope_caps(manifest),
        on_alarm=on_alarm,
    )


class BudgetNotices:
    """Comments on each issue a full daily budget paused, once per issue per day."""

    def __init__(self, budget: SqliteBudget, tracker: Tracker) -> None:
        """Create the notifier.

        Args:
            budget: The budget store, which records the notices already posted.
            tracker: Where the comments go.
        """
        self._budget = budget
        self._tracker = tracker

    async def paused(self, wake: Wake, refusal: BudgetRefusal) -> None:
        """Comment on each issue a refused wake was about, unless told already today.

        A comment that fails is logged, and the issue is not told again that day.

        Args:
            wake: The refused wake.
            refusal: The cap it hit and when that resets.
        """
        issues: dict[IssueKey, None] = dict.fromkeys(
            event.issue for event in wake.events if event.issue is not None
        )
        if not issues:
            logger.info(
                "budget pause on a wake about no issue; nothing to comment on",
                extra={"sme_id": wake.agent_id, "scope_id": refusal.scope_id},
            )
            return
        body = budget_pause_comment(refusal)
        for issue in issues:
            if not await self._budget.claim_notice(issue):
                continue
            try:
                await self._tracker.comment(issue, body)
            except Exception:
                logger.exception("posting a budget pause comment failed", extra={"issue": issue})


def audited_alarms(audit: AuditSink, clock: Callable[[], datetime]) -> AlarmHook:
    """Build an alarm hook that audits the 80% and 100% thresholds.

    Args:
        audit: Where the audit events go.
        clock: Returns the current, timezone-aware time.

    Returns:
        The hook, which ignores every other threshold.
    """

    async def on_alarm(alarm: BudgetAlarm) -> None:
        """Record one alarm as an audit event if it is at 80% or 100%.

        Args:
            alarm: The alarm.
        """
        if alarm.percent not in AUDITED_PERCENTS:
            return
        budget = (
            "global daily ceiling"
            if alarm.scope_id is None
            else f"daily budget of scope {alarm.scope_id}"
        )
        await audit.record(
            AuditEvent(
                agent_id=BUDGET_AGENT,
                tool=BUDGET_ALARM_TOOL,
                outcome=AuditOutcome.DENIED
                if alarm.percent >= EXHAUSTED_PERCENT
                else AuditOutcome.DONE,
                at=clock().astimezone(UTC),
                target=GLOBAL_TARGET if alarm.scope_id is None else alarm.scope_id,
                detail=(
                    f"{alarm.percent}% of the {budget} spent on {alarm.day.isoformat()}: "
                    f"{micro_to_usd_text(alarm.spent_micro_usd)} of "
                    f"{micro_to_usd_text(alarm.cap_micro_usd)}"
                ),
            )
        )

    return on_alarm

"""The SME's tools: an in-process MCP server over the tracker, forge, sign-off and re-wakes.

An SME acts only through these tools, so every action is gated and audited in one place.
Each call is checked against the SME's autonomy first:

- shadow: may attempt everything propose may, but only reads and `wake_me_in` run. Every
  other call is recorded in the audit log as shadowed, with its arguments, and returns
  without writing anything, so the log shows what the SME would have done.
- observe: read issues, comments, documents, pull requests, reviews and checks; search
  issues; comment on issues and pull requests; review and sign off pull requests; request
  sign-off and advice; and `wake_me_in`.
- propose: also move issues, route them to child projects, attach links, file sub-issues
  and follow-ups, relate issues, make the planning writes, create and push branches,
  spawn, message and stop subagents, open pull requests, edit the title and body of its
  own, mark its own ready for review and request reviews.
- act: merge-when-allowed. Also merge its own pull requests, as `merge_pull_request`
  describes.

Whether to merge is the SME's judgment above the forge's floor. `merge_context` gathers
what the judgment needs: where the pull request sits in a stack, whether the branch below
it has merged, the pull requests its description or issue says must merge first ("merge
after #N"), its unresolved review threads and the repository's merge conventions.
`defer_merge` records why it waits and on which pull requests, on the pull request and the
issue and in `ToolContext.merges`; when one of those merges, the waiting SME is woken
with `pr_mergeable`. `decline_merge` records why it will not merge at all.

An initiative SME coordinates its project SMEs rather than writing code. It gets
`route_issue`, which moves an issue between its child projects so the child project's SME
owns it, and by default none of the tools in `CODE_TOOLS`; `ToolContext.code_tools`
overrides that either way. The workspace hub SME coordinates the same way, and routes an
issue into the project of any area, as `ToolContext.area_projects` lists them. It names the
target by project id, by the agent id of the project's SME or by a scope reporting to it,
and a refusal lists the projects it may route into. A project SME gets every code tool and
no `route_issue`.

Pushing a branch, opening a pull request, marking one ready, signing one off and merging
one are held to scope ownership, as `omnissiah.tools.ownership` describes. A push or pull
request may change only paths the SME's own scopes own, unless the SME declares it
cross-scope; a path no scope owns is always refused. Opening a pull request, or pushing a
new head to one, asks the SME of every other scope that owns a changed path for its
sign-off at that head: a `signoff_requested` event for that SME, and a comment on the
issue when one is named. A sign-off needs one of the SME's scopes to own a changed path,
and is recorded in the review for that SME, its scopes and the pull request's head, and
on the issue when one is named. A merge needs a recorded sign-off at the head from every
other scope that owns a changed path, given by that scope's own SME. Only the SME's own
pull request, opened by Omnissiah and changing a path one of its scopes owns, may be
marked ready, so that a draft becomes one a merge accepts. No model-written forge text
may contain a sign-off record.

A merge happens only when every gate of Omnissiah's own holds and the forge also allows
it: the pull request is the SME's own and not a draft, every other owning scope signed
off its head, every check and every required one passed on the forge, the verification
gate passes at the head and its evidence is attached to the pull request, and the forge
reports the pull request as mergeable. A mergeability the forge has not computed yet is
waited for, briefly; blocked, behind, dirty or still unknown is refused whatever the SME
asks. The forge's branch rules still decide; nothing asks to bypass them. The merge method
follows the repository's `MergeConventions`, and the issue is told what merged.

After a merge, open pull requests stacked on the merged branch are retargeted onto its
base, and only then, when the conventions say so and every retarget held, is the branch
deleted; a release branch never is. The forge's rule suites for the merge commit are then
read: a merge the forge records as a bypass of its rules files an urgent issue in the
triage of the issue's team and stops every SME merging in that repository until a person
clears it. Pull requests deferred on the merged one are released, as `pr_mergeable`
requests.

Repairing the SME's own pull request has its own tools. `read_check_log` gives a failed
check's annotations and a filtered, bounded excerpt of its log, never the whole log.
`list_review_threads`, `reply_to_review_thread` and `resolve_review_thread` answer inline
review points; only a thread on the SME's own pull request may be resolved.
`checkout_branch` gives the SME a worktree on its own pull request's head, and
`rebase_branch` rebases that head onto its base and replaces it with a lease on the
commit the rebase started from, never on another author's branch, a fork, or a protected
branch. A worktree that is not at the pull request's head is not rebased, so a commit
pushed by someone else is never overwritten. A failed check's log, summary and
annotations are masked for secrets before the SME reads them. No tool re-runs a check.
Once a pull request's capped repairs pass the attempt cap in
`ToolContext.exhausted_repairs`, pushing to it, by number or by its head branch, and
rebasing it are refused, so the SME escalates through the tracker instead, once.

Pushing a branch, opening a pull request and merging one also pass a verification gate.
The tool finds the scopes that own the changed paths, runs their declared checks in the
branch's worktree through the context's `Verifier`, and refuses the action unless every
check passed on the commit at stake. An allowed push or pull request carries the
evidence on the pull request and the ticket, an allowed merge carries it on the pull
request before merging, and every gate decision is audited under
`GATE_TOOL`.

Every call, allowed or not, writes one `AuditEvent` to the `AuditSink`. A refused or
failed call returns an error result whose text is redacted, and no result ever carries a
credential: the tracker, forge and git workspace hold those.

Every tracker tool but the planning tools is confined to the SME's own issues and
documents, as `ToolContext.reaches_issue`, `ToolContext.reaches_project` and
`ToolContext.reaches_documents` define them from the SME's scope kind: a project or
initiative SME reaches its routed projects, a team hub its whole team and every project
the team is on, and the workspace hub the whole workspace. A call naming an issue or
project outside them is refused before anything is read or written. Sign-off and
advice requests post on the issue under discussion, which must be in scope, and reach the
other SME only through its wake. The SME woken that way may read and comment on that
issue during the turn, as `consulted_issues` gives them, and on no other issue outside
its scope; a request that reaches a turn already running opens its issue through
`SmeToolset.open_issues`. An SME answering a delegation that names an issue may read and
comment on that issue while it answers, as `delegated_issues` gives them, but no other
tool may change it unless its scope or a summons already lets it. The one exception is a
sign-off verdict, which may also be posted on an issue the pull request names in its title
or head branch, since the issue asking for it belongs to the requesting SME.

The planning tools, `PLANNING_TOOLS`, are gated by `ToolContext.planning_policy` instead,
as `omnissiah.core.planning` describes: `search_issues` reads any opted-in team, and
`file_into_project`, `decompose`, `create_project`, `link_initiative`, `mark_duplicate`,
`pull_into_project` and `edit_issue` write in any opted-in team at propose autonomy,
unless a project they touch is marked `omni:off` or their team opted out of planning
writes. Called directly, a planning write that touches a project or initiative another SME
owns is refused and pointed to `propose_restructure`, so the owner is consulted first;
writes inside the SME's own scope stay direct. The policy is checked before a shadow
SME's call is recorded, so a refusal reads the same in shadow. Each write posts what
changed on the issue it touched. `mark_duplicate` relates the duplicate to its original,
says so and cancels it; nothing is deleted. Duplicates are marked only that way, so the
other relation tools refuse `duplicate_of`. An SME gets no planning tool while its policy
reaches no team.

Initiatives are optional: a project is planned the same with or without one, and every
project still belongs to a team. `link_initiative` may name a lead team for the initiative
it creates, and a hub SME, whose policy limits it to no projects, sets or clears an existing
initiative's lead team, nested or not, with `set_initiative_lead_team`, which needs the
policy to allow creating an initiative in both the old and the new lead team.

A restructure batches planning writes into one plan, through `RESTRUCTURE_TOOLS`, offered
with the planning tools. `propose_restructure` posts the plan on the issue it is for and
checks each step with its tool's own check. A plan that touches only the SME's own projects
is applied at once; otherwise each SME owning a touched project, or an initiative a touched
project sits under or a step names, is sent an advice request,
and the proposer a re-wake when the window `Manifest.planning` sets closes.
`respond_to_restructure` posts an owner's consent or objection and wakes the proposer.
`apply_restructure` runs the steps once every owner consented or the window closed with no
objection, since consultation advises and silence is consent; an objection holds the plan
until a revision consults again or `escalate_restructure` asks the human to apply or drop
it. The plan and its answers live as records in the issue's comments, as
`omnissiah.core.restructure` describes, and no write may carry their tag.

A sub-issue or follow-up goes into the team of the issue it comes from, and into that
issue's project or another project in the SME's scope. A project SME files a standalone
issue with `create_issue`, only into one of its own projects and one of that project's
teams; another SME's project is refused and pointed to `propose_restructure`, as the
planning gates are. The SME may touch the new issue for
the rest of the turn, and `ToolContext.ledger` records it as summoned to the SME so later
turns may too. The audit event of the call that created it names its key.

Every string argument of a write loses the secret values in `ToolContext.redactor` and
the distinctive token shapes before the call is made, so nothing the process holds is
published to the tracker or forge; the audit trail records how many were masked, never
what. Refusal and failure messages are cleaned the same way.

`delegate` and `ask` are offered when `ToolContext.delegation` is set: `delegate` hands
a request to another SME of the tree and `ask` puts a question to one, each running that
SME's turn through the ask path, as `omnissiah.core.delegation` describes. Both return a
handle at once and the reply comes back later as a `delegation_replied` wake, unless the
caller asks to wait briefly for it. Their guardrails refuse the caller itself, a target
already upstream and a chain past the depth limit, listing valid targets with the
caller's children first.

`delegate`, `ask`, `request_signoff`, `request_advice` and `send_advice` name another SME
the same way, as `omnissiah.core.delegation.id_rank` ranks its ids: by agent ID, manifest
scope id, team key or project id. A name that gives none is refused with the valid ids.

Re-wakes, sign-off requests and advice requests are not delivered here. They are
collected during the turn on `rewakes` and `requests`, and the caller enqueues them after
the turn.
"""

from __future__ import annotations

import contextlib
import json
import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

import anyio
from claude_agent_sdk import SdkMcpTool, create_sdk_mcp_server

from omnissiah.core.check_logs import filter_log
from omnissiah.core.constraints import LiftRefusedError
from omnissiah.core.delegation import (
    ASK_SME_TOOL,
    DELEGATE_TOOL,
    MAX_DELEGATION_DEPTH,
    MAX_DELEGATION_WAIT,
    DelegationFailedError,
    DelegationKind,
    DelegationRefusedError,
    delegate,
    delegating_sme,
    resolve_scope,
    unknown_sme,
)
from omnissiah.core.escalation import (
    TRACKER_CHANNEL,
    DecisionOption,
    DecisionRequest,
    EscalationKind,
    EscalationReceipt,
    HumanActionRequest,
    TrackerNotifier,
)
from omnissiah.core.events import event_key
from omnissiah.core.linking import link_issue, open_linked_pull_request
from omnissiah.core.manifest import Autonomy, TrackerScope, TrackerScopeKind
from omnissiah.core.merging import (
    RULE_SUITE_DELAYS_SECONDS,
    HaltKind,
    MergeHalt,
    MergeWait,
    RuleSuiteResult,
    await_mergeability,
    merge_dependencies,
    released_event,
)
from omnissiah.core.models import (
    MERGEABLE_STATES,
    AgentId,
    AuditEvent,
    AuditOutcome,
    ChecksState,
    Event,
    Issue,
    IssueDraft,
    IssueKey,
    IssuePriority,
    MergeState,
    ProjectDraft,
    PullRequestDraft,
    PullRequestState,
    RelationKind,
    StatusCategory,
    WakeReason,
    combine_checks,
)
from omnissiah.core.ownership import Principal, PrincipalKind
from omnissiah.core.registry import sme_id, sme_tracker
from omnissiah.core.restructure import (
    APPLY_OPTION,
    DROP_OPTION,
    MAX_ROUNDS,
    NEW_PROJECT_PREFIX,
    RESTRUCTURE_SOURCE,
    RESTRUCTURE_TAG,
    STEP_TOOLS,
    ConsultState,
    PlanStep,
    Recommendation,
    RecordKind,
    RestructureRecord,
    Verdict,
    carries_record,
    consultation,
    records,
)
from omnissiah.core.rewake import Rewake, due_time, wake_me_in
from omnissiah.core.subagents import (
    SubagentFinishedError,
    SubagentSpec,
    UnknownSubagentError,
)
from omnissiah.core.verification import (
    GateDecision,
    VerificationRecord,
    gate,
    plan_checks,
    render_evidence,
    unmapped_scopes,
)
from omnissiah.core.watches import WATCH_SOURCE, WatchDraft, WatchKind, normalize_watch
from omnissiah.core.worktrees import WorktreeOutcome
from omnissiah.observability import SpanFields, SpanName, traced
from omnissiah.observability.redaction import REDACTED, Redactor, redact_text, redact_tokens
from omnissiah.tools.arguments import (
    Arguments,
    choice,
    flag,
    integer,
    integers,
    optional_text,
    parse_duration,
    render,
    strings,
    text,
)
from omnissiah.tools.builtins import BuiltinGuard, sme_policy
from omnissiah.tools.constraints import (
    CONSTRAINT_TOOLS,
    RULE_KINDS,
    denial,
    merge_blocks,
    render_constraint,
    rule_from_arguments,
)
from omnissiah.tools.ownership import (
    SIGNOFF_TAG,
    Ownership,
    SignoffRecord,
    approvals,
    caller_scopes,
    ownership,
    signers,
)
from omnissiah.tools.repo_access import (
    MissingAccess,
    MissingRepoAccessError,
    already_reported,
    comment_body,
    needs,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
    from contextlib import AbstractAsyncContextManager
    from pathlib import Path

    from claude_agent_sdk import McpSdkServerConfig

    from omnissiah.core.constraints import ConstraintStore
    from omnissiah.core.escalation import DecisionAnswer
    from omnissiah.core.interfaces import AuditSink, Notifier
    from omnissiah.core.manifest import Scope, VerificationCheck
    from omnissiah.core.merging import PullRequestReader, RuleSuite
    from omnissiah.core.models import (
        MergeMethod,
        ProjectMilestone,
        PullRequest,
        RebaseOutcome,
        Wake,
    )
    from omnissiah.core.planning import PlanningDecision, PlanningPolicy
    from omnissiah.core.registry import TrackerInitiative, TrackerProject
    from omnissiah.core.restructure import Consultation
    from omnissiah.core.subagents import SubagentPool
    from omnissiah.core.watches import WatchStore
    from omnissiah.tools.context import RepoAccess, ReviewVerdict, ToolContext

type Clock = Callable[[], datetime]
type MergeabilityWait = Callable[[PullRequestReader, int], Awaitable[PullRequest]]
type Sleep = Callable[[float], Awaitable[None]]
type ToolResult = dict[str, Any]
type _EvidenceKey = tuple[str, str, tuple[VerificationCheck, ...]]

SERVER_NAME = "omnissiah"
SERVER_VERSION = "1.0.0"
SIGNOFF_SOURCE = "omnissiah:signoff"
ADVICE_SOURCE = "omnissiah:advice"
ADVICE_GIVEN_SOURCE = "omnissiah:advice-given"
FILED_SOURCE = "omnissiah:filed"
TARGET_KEYS = (
    "repo",
    "number",
    "issue",
    "target",
    "branch",
    "scope",
    "project_id",
    "constraint",
)
SHADOW_DETAIL_LIMIT = 4000
SPAWNED_NOTE = (
    "The subagent is queued, not yet working: it starts in the background in its own "
    "worktree once a slot frees up, even after this turn ends. You will be woken with its "
    "result when it finishes; until then it has done nothing you can report as progress. "
    "Use list_subagents to see its status."
)
GATE_TOOL = "verification_gate"
PR_BODY_LIMIT = 65536

CODE_TOOLS = frozenset(
    {
        "create_branch",
        "push_branch",
        "spawn_subagent",
        "message_subagent",
        "list_subagents",
        "stop_subagent",
        "open_pull_request",
        "edit_pull_request",
        "request_review",
        "mark_ready_for_review",
        "merge_pull_request",
        "merge_context",
        "defer_merge",
        "decline_merge",
        "checkout_branch",
        "rebase_branch",
    }
)
COORDINATION_TOOLS = frozenset({"route_issue"})
OWN_PROJECT_TOOLS = frozenset({"create_issue"})
ISSUE_ESTIMATES = ("XS", "S", "M", "L", "XL")
PLANNING_TOOLS = frozenset(
    {
        "search_issues",
        "file_into_project",
        "decompose",
        "create_project",
        "link_initiative",
        "mark_duplicate",
        "pull_into_project",
        "edit_issue",
    }
)
RESTRUCTURE_TOOLS = frozenset(
    {"propose_restructure", "respond_to_restructure", "apply_restructure", "escalate_restructure"}
)
INITIATIVE_TOOLS = frozenset({"set_initiative_lead_team"})
LINK_KINDS = (RelationKind.BLOCKS, RelationKind.BLOCKED_BY, RelationKind.RELATES_TO)
MAX_SUB_ISSUES = 20
MAX_PLAN_STEPS = 20
MAX_ROUTE_CHOICES = 20
WATCH_TOOLS = frozenset({"add_watch", "list_watches", "remove_watch"})
_UNSAFE_PATH = re.compile(r"[^A-Za-z0-9_-]+")


def utc_now() -> datetime:
    """Read the current time.

    Returns:
        The current time in UTC.
    """
    return datetime.now(UTC)


def tool_name(name: str) -> str:
    """Name a tool as the Agent SDK's `allowed_tools` refers to it.

    Args:
        name: The tool's name on the server.

    Returns:
        `mcp__omnissiah__<name>`.
    """
    return f"mcp__{SERVER_NAME}__{name}"


class ToolDeniedError(Exception):
    """A gate other than autonomy, such as required checks, refused an action."""


class IssueNotFoundError(Exception):
    """A tool call named an issue, team, project or initiative the tracker does not hold."""


@dataclass(frozen=True, slots=True)
class _Change:
    """A change in a worktree that an action would publish or merge.

    Attributes:
        repo: The repository as `owner/name`.
        access: The repository's access.
        worktree: The worktree holding the change.
        base: The branch the change merges into, or None for the repository's base.
        worktree_sha: The commit checked out in the worktree.
        head_sha: The commit the action would publish or merge.
    """

    repo: str
    access: RepoAccess
    worktree: Path
    base: str | None
    worktree_sha: str
    head_sha: str


@dataclass(frozen=True, slots=True)
class _Verified:
    """An open verification gate and the evidence it opened on.

    Attributes:
        record: The evidence, or None when the change requires no check.
        decision: The gate's decision.
    """

    record: VerificationRecord | None
    decision: GateDecision

    @property
    def evidence(self) -> str | None:
        """The rendered evidence block, or None when nothing was verified."""
        return None if self.record is None else render_evidence(self.record, self.decision)


def _schema(properties: dict[str, object], *required: str) -> dict[str, object]:
    """Build a JSON Schema for a tool's arguments.

    Args:
        properties: Each argument's schema, by name.
        *required: The arguments that must be given.

    Returns:
        An object schema that rejects unknown arguments.
    """
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


def _string(description: str) -> dict[str, object]:
    """Describe a string argument.

    Args:
        description: What the argument is.

    Returns:
        The argument's schema.
    """
    return {"type": "string", "description": description}


def _wait_seconds() -> dict[str, object]:
    """Describe the optional wait for a delegation's answer within the caller's turn.

    Returns:
        The argument's schema.
    """
    limit = int(MAX_DELEGATION_WAIT.total_seconds())
    return {
        "type": "integer",
        "minimum": 0,
        "maximum": limit,
        "description": "Seconds to wait for the answer within this turn, at most "
        f"{limit}; leave it out to get the handle at once, which is almost always right",
    }


def _for_asks() -> dict[str, object]:
    """Describe the asks and delegations a delegation is sent for.

    Returns:
        The argument's schema.
    """
    return {
        "type": "array",
        "items": {"type": "string"},
        "description": "When this turn answers several asks, the `event_id` of each ask "
        "this is for, or for a `delegation_replied` event the delegation ID it names, so "
        "its reply reaches only those conversations and SMEs. Required when this turn "
        "handles more than one request from other SMEs; otherwise leave it out when it "
        "is for all of them",
    }


def _seconds(arguments: Arguments, name: str) -> int:
    """Read an optional count of seconds, zero when absent.

    Args:
        arguments: The tool's arguments.
        name: The argument's name.

    Returns:
        The value, or zero if it is absent.

    Raises:
        ValueError: If the argument is present but not a non-negative integer.
    """
    value = arguments.get(name)
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        msg = f"{name} must be a non-negative integer"
        raise ValueError(msg)
    return value


def _enum(description: str, values: list[str]) -> dict[str, object]:
    """Describe a string argument limited to some values.

    Args:
        description: What the argument is.
        values: The allowed values.

    Returns:
        The argument's schema.
    """
    return {"type": "string", "enum": values, "description": description}


CROSS_SCOPE: dict[str, object] = {
    "type": "boolean",
    "description": "True if the change deliberately touches paths other scopes own; "
    "each of those scopes must then sign it off before it merges",
}
REPO = _string("The repository, as owner/name")
NUMBER: dict[str, object] = {
    "type": "integer",
    "minimum": 1,
    "description": "The pull request number",
}
ISSUE = _string("The issue key, such as OMNI-12")
SUBAGENT = _string("The subagent's name, as you spawned it")
BODY = _string("The text, as Markdown")
STATUS = _string(
    "A status in the team's workflow to file it into, by name or id, such as Todo or "
    "In Progress; the team's default, often Triage, if omitted"
)
SME_IDS = (
    "named by its agent ID such as team-OMNI or project-<id>, its manifest scope id, its "
    "team key or its project id"
)


def _target(arguments: Arguments) -> str:
    """Name what a call acts on, for the audit trail.

    Args:
        arguments: The call's arguments.

    Returns:
        The values of the identifying arguments it was given, space-separated.
    """
    return " ".join(str(arguments[key]) for key in TARGET_KEYS if key in arguments)


def _shadow_detail(arguments: Arguments, known: Redactor) -> str:
    """Describe a shadowed call for the audit trail.

    Args:
        arguments: The call's arguments.
        known: The secret values to mask.

    Returns:
        The arguments as sorted JSON, redacted and cut to `SHADOW_DETAIL_LIMIT` characters.
    """
    rendered = redact_text(json.dumps(arguments, sort_keys=True, default=str), known)
    return rendered[:SHADOW_DETAIL_LIMIT]


def _markers(value: object) -> int:
    """Count the redaction markers in a value.

    Args:
        value: Any JSON-shaped value.

    Returns:
        How many times `[REDACTED]` appears in its JSON rendering.
    """
    return json.dumps(value, default=str).count(REDACTED)


def _scrub_value(value: object, known: Redactor) -> object:
    """Mask secrets in every string inside an argument value.

    Args:
        value: A JSON-shaped argument value.
        known: The secret values to mask.

    Returns:
        A copy with each string passed through `redact_tokens`; lists and mappings are
        walked, anything else is returned unchanged.
    """
    if isinstance(value, str):
        return redact_tokens(value, known)
    if isinstance(value, list):
        return [_scrub_value(item, known) for item in cast("list[object]", value)]
    if isinstance(value, dict):
        items = cast("dict[object, object]", value)
        return {key: _scrub_value(item, known) for key, item in items.items()}
    return value


def _scrub(arguments: Arguments, known: Redactor) -> tuple[Arguments, int]:
    """Mask secrets in every string argument of a write.

    Each string, at any depth, loses the registered secret values and then the
    distinctive token shapes, so nothing the process holds reaches the tracker or forge.

    Args:
        arguments: The model's arguments.
        known: The secret values to mask.

    Returns:
        The cleaned arguments and how many secrets were masked.
    """
    cleaned = {name: _scrub_value(value, known) for name, value in arguments.items()}
    return cleaned, _markers(cleaned) - _markers(dict(arguments))


def _duration(delay: timedelta) -> str:
    """Write a delay the way `wake_me_in` durations are written.

    Args:
        delay: The delay.

    Returns:
        Whole hours as `2h`, whole minutes as `10m`, anything else in seconds as `90s`.
    """
    seconds = int(delay.total_seconds())
    if seconds and seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    if seconds and seconds % 60 == 0:
        return f"{seconds // 60}m"
    return f"{seconds}s"


def _result(output: str) -> ToolResult:
    """Wrap text as a successful tool result.

    Args:
        output: The text.

    Returns:
        The MCP result.
    """
    return {"content": [{"type": "text", "text": output}]}


def _error(message: str) -> ToolResult:
    """Wrap text as an error tool result.

    Args:
        message: The text, already redacted.

    Returns:
        The MCP result, marked as an error.
    """
    return {"content": [{"type": "text", "text": message}], "is_error": True}


def _forge_text(arguments: Arguments, name: str) -> str:
    """Read model-written text bound for the forge.

    Args:
        arguments: The call's arguments.
        name: The argument's name.

    Returns:
        The text.

    Raises:
        ToolDeniedError: If the text carries a sign-off record's tag, which only
            `sign_off` may write.
    """
    value = text(arguments, name)
    if SIGNOFF_TAG in value:
        msg = f"{name} may not contain {SIGNOFF_TAG!r}; only sign_off writes sign-off records"
        raise ToolDeniedError(msg)
    return value


def _optional_forge_text(arguments: Arguments, name: str) -> str | None:
    """Read optional model-written text bound for the forge.

    Args:
        arguments: The call's arguments.
        name: The argument's name.

    Returns:
        The text, or None if it is absent or empty.

    Raises:
        ToolDeniedError: If the text carries a sign-off record's tag.
    """
    if optional_text(arguments, name) is None:
        return None
    return _forge_text(arguments, name)


def _ids(values: Iterable[str]) -> str:
    """List names for a message.

    Args:
        values: The names.

    Returns:
        The names, sorted, each in backticks and comma-separated.
    """
    return ", ".join(f"`{value}`" for value in sorted(values))


def _issue_estimate(arguments: Arguments) -> str:
    """Read the T-shirt estimate a new issue must carry.

    Args:
        arguments: The call's arguments.

    Returns:
        The size, upper-cased.

    Raises:
        ToolDeniedError: If no estimate is given, or it is not a size from XS to XL.
    """
    sizes = ", ".join(ISSUE_ESTIMATES)
    value = optional_text(arguments, "estimate")
    if value is None:
        msg = f"every issue needs a T-shirt estimate; pass estimate as one of {sizes}"
        raise ToolDeniedError(msg)
    size = value.strip().upper()
    if size not in ISSUE_ESTIMATES:
        msg = f"estimate {value!r} is not a T-shirt size; pass one of {sizes}"
        raise ToolDeniedError(msg)
    return size


def _issue_priority(arguments: Arguments) -> IssuePriority:
    """Read the priority a new standalone issue must carry.

    Args:
        arguments: The call's arguments.

    Returns:
        The priority.

    Raises:
        ToolDeniedError: If no priority is given.
    """
    if "priority" not in arguments:
        levels = ", ".join(priority.value for priority in IssuePriority)
        msg = f"every issue needs a priority; pass priority as one of {levels}"
        raise ToolDeniedError(msg)
    return choice(arguments, "priority", IssuePriority)


def _milestone_list(milestones: Iterable[ProjectMilestone]) -> str:
    """List milestones for a message.

    Args:
        milestones: The milestones.

    Returns:
        Each milestone's ID in backticks with its name, comma-separated.
    """
    return ", ".join(f"`{milestone.milestone_id}` ({milestone.name})" for milestone in milestones)


@dataclass(frozen=True, slots=True)
class _Filing:
    """Where and how a standalone issue is filed.

    Attributes:
        project_id: The project, or None for a team hub's team-level issue.
        team: The team key to file in.
        estimate: The T-shirt estimate.
        milestone_id: The project milestone, or None for none.
        priority: The priority.
        blocks: The issues the new issue blocks, as the tracker spells their keys.
    """

    project_id: str | None
    team: str
    estimate: str
    milestone_id: str | None
    priority: IssuePriority
    blocks: tuple[IssueKey, ...]


def _link_kind(arguments: Arguments, name: str) -> RelationKind:
    """Read a relation an issue link may record: blocks, blocked by or relates to.

    Args:
        arguments: The tool's arguments.
        name: The argument's name.

    Returns:
        The relation.

    Raises:
        ToolDeniedError: If the relation marks a duplicate, which only `mark_duplicate`
            records.
    """
    kind = choice(arguments, name, RelationKind)
    if kind not in LINK_KINDS:
        msg = f"{name} {kind} marks a duplicate; use mark_duplicate, which also cancels it"
        raise ToolDeniedError(msg)
    return kind


def _plan_steps(arguments: Arguments) -> tuple[PlanStep, ...]:
    """Read a restructure plan's steps.

    Args:
        arguments: `steps`.

    Returns:
        The steps, in order.

    Raises:
        ValueError: If `steps` is not a list of one to `MAX_PLAN_STEPS` items.
        TypeError: If a step is not an object with a tool and an object of arguments.
    """
    value = arguments.get("steps")
    if not isinstance(value, list) or not 1 <= len(cast("list[object]", value)) <= MAX_PLAN_STEPS:
        msg = f"steps must list 1 to {MAX_PLAN_STEPS} planning writes"
        raise ValueError(msg)
    steps: list[PlanStep] = []
    for item in cast("list[object]", value):
        if not isinstance(item, dict):
            msg = "each step must be an object with tool and arguments"
            raise TypeError(msg)
        step = cast("dict[str, object]", item)
        tool, step_arguments = step.get("tool"), step.get("arguments")
        if not isinstance(tool, str) or not isinstance(step_arguments, dict):
            msg = "each step needs a tool name and an object of arguments"
            raise TypeError(msg)
        steps.append(PlanStep(tool, dict(cast("dict[str, object]", step_arguments))))
    return tuple(steps)


def _step_issues(step: PlanStep) -> tuple[IssueKey, ...]:
    """List the issues a plan step names.

    Args:
        step: The step.

    Returns:
        Its `issue`, `original` and `issues`, in that order.
    """
    named: list[object] = [step.arguments.get("issue"), step.arguments.get("original")]
    issues = step.arguments.get("issues")
    if isinstance(issues, list):
        named.extend(cast("list[object]", issues))
    return tuple(IssueKey(key) for key in named if isinstance(key, str) and key)


def _bind(step: PlanStep, created: Mapping[str, str]) -> dict[str, object]:
    """Fill in a plan step's arguments with the projects earlier steps created.

    Args:
        step: The step.
        created: Each created project's ID, by its `new:` name.

    Returns:
        The step's arguments, with a `new:` project ID replaced by the created project's.

    Raises:
        ValueError: If the step names a new project no earlier step created.
    """
    arguments = dict(step.arguments)
    target = arguments.get("project_id")
    if isinstance(target, str) and target.startswith(NEW_PROJECT_PREFIX):
        if target not in created:
            msg = f"{target} names no project an earlier step created"
            raise ValueError(msg)
        arguments["project_id"] = created[target]
    return arguments


def _created_id(output: str) -> str:
    """Read the ID of the project a `create_project` step created.

    Args:
        output: The step's rendered result.

    Returns:
        The project's ID.
    """
    result = cast("dict[str, Any]", json.loads(output))
    return str(result["project"]["project_id"])


def _plan_note(key: IssueKey, plan: RestructureRecord, summary: str) -> str:
    """Write the comment a restructure plan is posted in.

    Args:
        key: The origin issue.
        plan: The plan.
        summary: What the plan does and why, in the proposer's words.

    Returns:
        The comment, as Markdown, ending in the plan's record.
    """
    lines = [
        f"**Restructure proposed** by `{plan.agent}` for {key}: revision {plan.revision}",
        "",
        summary,
        "",
        "Steps:",
    ]
    lines.extend(
        f"{index}. `{step.tool}` {json.dumps(dict(step.arguments), sort_keys=True)}"
        for index, step in enumerate(plan.steps, start=1)
    )
    lines.append("")
    if plan.owners and plan.due_at is not None:
        lines.append(
            f"Consulting {_ids(plan.owners)}, whose projects it touches. Silence until "
            f"{plan.due_at.isoformat()} counts as consent; an objection holds the plan."
        )
    else:
        lines.append("It touches only the proposer's own projects, so it is applied now.")
    lines.extend(["", plan.render()])
    return "\n".join(lines)


def _sub_issue_drafts(arguments: Arguments, parent: Issue) -> tuple[IssueDraft, ...]:
    """Read the sub-issues to file under a parent, in its team and project.

    Args:
        arguments: The tool's arguments, with `sub_issues`.
        parent: The issue to file them under.

    Returns:
        One draft per sub-issue, in order.

    Raises:
        ValueError: If `sub_issues` is not a list of 1 to `MAX_SUB_ISSUES` sub-issues.
        TypeError: If a sub-issue is not an object.
    """
    value = arguments.get("sub_issues")
    items: list[object] = cast("list[object]", value) if isinstance(value, list) else []
    if not items or len(items) > MAX_SUB_ISSUES:
        msg = f"sub_issues must list 1 to {MAX_SUB_ISSUES} sub-issues"
        raise ValueError(msg)
    drafts: list[IssueDraft] = []
    for item in items:
        if not isinstance(item, dict):
            msg = "each sub-issue must be an object with a title"
            raise TypeError(msg)
        fields = cast("Arguments", item)
        priority = (
            choice(fields, "priority", IssuePriority)
            if "priority" in fields
            else IssuePriority.NONE
        )
        drafts.append(
            IssueDraft(
                team_key=parent.team_key,
                title=text(fields, "title"),
                body=optional_text(fields, "body") or "",
                priority=priority,
                project_id=parent.project_id,
                parent=parent.key,
            )
        )
    return tuple(drafts)


@dataclass(frozen=True, slots=True)
class _IssueEdit:
    """The fields `edit_issue` changes; None keeps a field.

    Attributes:
        title: The new title.
        body: The new description.
        priority: The new priority.
        labels: The label names to replace the issue's labels with.
        estimate: The new estimate.
    """

    title: str | None
    body: str | None
    priority: IssuePriority | None
    labels: tuple[str, ...] | None
    estimate: str | None

    @classmethod
    def read(cls, arguments: Arguments) -> _IssueEdit:
        """Read an edit from a call's arguments.

        Args:
            arguments: Optionally `title`, `body`, `priority`, `labels` and `estimate`.

        Returns:
            The edit.

        Raises:
            ValueError: If the call changes no field.
            TypeError: If `labels` is not a list of strings.
        """
        labels: tuple[str, ...] | None = None
        if "labels" in arguments:
            value = arguments["labels"]
            names = cast("list[object]", value) if isinstance(value, list) else None
            if names is None or not all(isinstance(name, str) and name for name in names):
                msg = "labels must be a list of label names"
                raise TypeError(msg)
            labels = tuple(cast("list[str]", names))
        edit = cls(
            title=optional_text(arguments, "title"),
            body=optional_text(arguments, "body"),
            priority=(
                choice(arguments, "priority", IssuePriority) if "priority" in arguments else None
            ),
            labels=labels,
            estimate=optional_text(arguments, "estimate"),
        )
        if not edit.changes:
            msg = "edit_issue needs at least one of title, body, priority, labels or estimate"
            raise ValueError(msg)
        return edit

    @property
    def changes(self) -> list[str]:
        """Each changed field, with its new value where it is short enough to show."""
        changes: list[str] = []
        if self.title is not None:
            changes.append(f'title to "{self.title}"')
        if self.body is not None:
            changes.append("description")
        if self.priority is not None:
            changes.append(f"priority to {self.priority}")
        if self.labels is not None:
            shown = ", ".join(f"`{label}`" for label in self.labels) or "none"
            changes.append(f"labels to {shown}")
        if self.estimate is not None:
            changes.append(f"estimate to {self.estimate}")
        return changes


def names_issue(pull_request: PullRequest, key: IssueKey) -> bool:
    """Tell whether a pull request names an issue in its title or head branch.

    The key matches case-insensitively as a whole word, so `OMNI-2` is not found in
    `OMNI-20` and is found in a branch such as `tw/omni-2-fix`.

    Args:
        pull_request: The pull request.
        key: The issue's key.

    Returns:
        True if the title or head branch names the issue.
    """
    pattern = re.compile(rf"(?<![A-Za-z0-9]){re.escape(key)}(?![0-9])", re.IGNORECASE)
    return any(pattern.search(value) for value in (pull_request.title, pull_request.head_ref))


def worktree_path(root: Path, branch: str) -> Path:
    """Choose where a branch's worktree lives.

    Args:
        root: The directory worktrees live under.
        branch: The branch name.

    Returns:
        A directory directly under `root`, named from the branch's letters, digits, `_`
        and `-`, so that no branch name can point outside `root`.

    Raises:
        ValueError: If the branch name has none of those characters.
    """
    name = _UNSAFE_PATH.sub("-", branch).strip("-")
    if not name:
        msg = f"{branch!r} is not a usable branch name"
        raise ValueError(msg)
    return root / name


@dataclass(frozen=True, slots=True)
class _Route:
    """How a request to another scope's SME is keyed and headed.

    Attributes:
        reason: The wake reason of the event it becomes.
        source: The event source it is keyed under.
        heading: The first line of the comment that carries it.
    """

    reason: WakeReason
    source: str
    heading: str


SIGNOFF = _Route(WakeReason.SIGNOFF_REQUESTED, SIGNOFF_SOURCE, "Sign-off requested")
ADVICE = _Route(WakeReason.ADVICE_REQUESTED, ADVICE_SOURCE, "Advice requested")
CONSULTING_ROUTES = frozenset(
    {
        (SIGNOFF.reason, SIGNOFF.source),
        (ADVICE.reason, ADVICE.source),
        (WakeReason.ADVICE_REQUESTED, RESTRUCTURE_SOURCE),
        (WakeReason.ADVICE_REQUESTED, WATCH_SOURCE),
    }
)


def delegated_issues(wake: Wake | None) -> frozenset[IssueKey]:
    """Find the issues named by the delegations a wake asks its SME to answer.

    Args:
        wake: The wake the SME's turn handles, or None.

    Returns:
        The issues named by its delegated asks from other SMEs, which the SME may read and
        comment on until it answers them.
    """
    if wake is None:
        return frozenset()
    return frozenset(
        event.issue
        for event in wake.events
        if event.issue is not None and delegating_sme(event) is not None
    )


def consulted_issues(wake: Wake | None) -> frozenset[IssueKey]:
    """Find the issues a wake asks its SME to sign off or advise on.

    Args:
        wake: The wake the SME's turn handles, or None.

    Returns:
        The issues named by its sign-off and advice requests from other SMEs and by the
        consults its interest watches raised.
    """
    if wake is None:
        return frozenset()
    return frozenset(
        event.issue
        for event in wake.events
        if event.issue is not None and (event.reason, event.source) in CONSULTING_ROUTES
    )


@dataclass(frozen=True, slots=True)
class _Ask:
    """A pull request head that other scopes must sign off.

    Attributes:
        repo: The repository as `owner/name`.
        pull_request: The pull request.
        sha: The head to sign off.
        scopes: The ids of the other scopes that own a changed path.
        issue: The issue to post the request on, if any.
    """

    repo: str
    pull_request: PullRequest
    sha: str
    scopes: frozenset[str]
    issue: IssueKey | None


@dataclass(frozen=True, slots=True)
class _Tool:
    """One tool before it is wrapped for the SDK.

    Attributes:
        name: The tool's name on the server.
        description: What the tool does, for the model.
        schema: The JSON Schema of its arguments.
        autonomy: The least autonomy that may call it.
        run: Performs the action and renders its result.
        writes: Whether it changes the tracker, the forge or a repository, so that a
            shadow SME's call is recorded instead of run.
        check: Refuses a call its policy does not allow, by raising, before a shadow
            SME's call is recorded or anyone's is run; None for no such check.
    """

    name: str
    description: str
    schema: dict[str, object]
    autonomy: Autonomy
    run: Callable[[Arguments], Awaitable[str]]
    writes: bool = True
    check: Callable[[Arguments], Awaitable[None]] | None = None


class SmeToolset:
    """One SME's tools for one turn, with what it asked for along the way.

    Build a fresh toolset for every turn. After the turn, schedule each of `rewakes` and
    enqueue each of `requests`.
    """

    def __init__(
        self,
        context: ToolContext,
        audit: AuditSink,
        *,
        clock: Clock = utc_now,
        mergeability: MergeabilityWait = await_mergeability,
        sleep: Sleep = anyio.sleep,
    ) -> None:
        """Create the toolset.

        Args:
            context: The SME, its autonomy, and the tracker and repositories it acts on.
            audit: Where every call is recorded.
            clock: The current time, for re-wakes and audit events.
            mergeability: Waits for the forge to compute a pull request's mergeability,
                raising `TimeoutError` when it does not in time.
            sleep: Sleeps for a number of seconds, between reads of a merge's rule suites
                that the forge has not recorded yet.
        """
        self._context = context
        self._sleep = sleep
        self._audit = audit
        self._clock = clock
        self._mergeability = mergeability
        self._rewakes: list[Rewake] = []
        self._requests: list[Event] = []
        self._spawned: list[tuple[str, str, IssueKey | None]] = []
        self._records: dict[_EvidenceKey, VerificationRecord] = {}
        self._asked: set[tuple[AgentId, str]] = set()
        self._missing: set[tuple[IssueKey, str]] = set()
        self._created: list[IssueKey] = []
        self._opened: set[IssueKey] = set()
        self._readable: set[IssueKey] = set()
        self._notes: list[str] = []
        self._tools = self._define()

    @property
    def context(self) -> ToolContext:
        """The SME, its autonomy, and what its tools act on this turn."""
        return self._context

    def open_issues(self, issues: Iterable[IssueKey], *, read_only: bool = False) -> None:
        """Let the tracker tools touch more issues for the rest of the turn.

        Args:
            issues: The issues, such as those a request that reached the running turn names.
            read_only: Whether the tools may only read and comment on them, as for the
                issues a delegation names.
        """
        (self._readable if read_only else self._opened).update(issues)

    @property
    def rewakes(self) -> tuple[Rewake, ...]:
        """The re-wakes the SME asked for during the turn, in order."""
        return tuple(self._rewakes)

    @property
    def requests(self) -> tuple[Event, ...]:
        """The requests the SME sent, and the wakes its filings owe, as events for their targets."""
        return tuple(self._requests)

    @property
    def spawned(self) -> tuple[tuple[str, str, IssueKey | None], ...]:
        """The subagents the SME spawned during the turn, in order.

        Each is its repository, its name, and the issue it works on, or None when the SME
        named none.
        """
        return tuple(self._spawned)

    @property
    def tools(self) -> tuple[SdkMcpTool[Any], ...]:
        """Every tool, wrapped for the SDK with its autonomy check and audit."""
        return tuple(self._wrap(spec) for spec in self._tools)

    @property
    def allowed_tools(self) -> list[str]:
        """Every tool's name as `allowed_tools` refers to it, so none needs a prompt."""
        return [tool_name(spec.name) for spec in self._tools]

    def builtin_guard(self, workdir: Path) -> BuiltinGuard:
        """Build the check over the CLI's built-in tools for this SME's turn.

        Args:
            workdir: The directory the turn runs in.

        Returns:
            A guard over the SME's built-in tools that audits each refusal to this
            toolset's sink.
        """
        policy = sme_policy(self._context, workdir, tool_name(""))
        return BuiltinGuard(policy, self._context.agent_id, self._audit, self._clock)

    def server(self) -> McpSdkServerConfig:
        """Build the in-process MCP server for the SDK's `mcp_servers` option.

        Returns:
            The server, registered under `SERVER_NAME`.
        """
        return create_sdk_mcp_server(SERVER_NAME, SERVER_VERSION, list(self.tools))

    def _wrap(self, spec: _Tool) -> SdkMcpTool[Any]:
        """Wrap a tool for the SDK.

        Args:
            spec: The tool.

        Returns:
            The SDK tool, whose handler checks autonomy and records an audit event.
        """

        async def handler(arguments: dict[str, Any]) -> ToolResult:
            """Run the tool for the model.

            Args:
                arguments: The model's arguments.

            Returns:
                The rendered result, or an error result if refused or failed.
            """
            return await self._call(spec, arguments)

        return SdkMcpTool(
            name=spec.name,
            description=spec.description,
            input_schema=spec.schema,
            handler=handler,
        )

    async def _record(
        self, spec: _Tool, outcome: AuditOutcome, arguments: Arguments, detail: str
    ) -> None:
        """Write one audit event.

        Args:
            spec: The tool called.
            outcome: What became of the call.
            arguments: The model's arguments, naming what the call acted on.
            detail: Why it was refused or how it failed.
        """
        issue = arguments.get("issue")
        await self._audit.record(
            AuditEvent(
                agent_id=self._context.agent_id,
                tool=spec.name,
                outcome=outcome,
                at=self._clock(),
                target=_target(arguments),
                detail=detail,
                writes=spec.writes,
                shadow=self._context.shadowed,
                issue=IssueKey(issue) if isinstance(issue, str) and issue else None,
            )
        )

    async def _call(self, spec: _Tool, arguments: Arguments) -> ToolResult:
        """Run a tool inside a TOOL_CALL span naming the ticket and pull request it acts on.

        Args:
            spec: The tool.
            arguments: The model's arguments.

        Returns:
            The rendered result, or an error result if refused or failed.
        """
        fields = SpanFields(tool_name=spec.name)
        issue = arguments.get("issue")
        if isinstance(issue, str) and issue:
            fields["ticket_key"] = issue
        number = arguments.get("number")
        if isinstance(number, int) and not isinstance(number, bool):
            fields["pr"] = number
        with traced(SpanName.TOOL_CALL, **fields):
            return await self._gated_call(spec, arguments)

    async def _gated_call(self, spec: _Tool, arguments: Arguments) -> ToolResult:
        """Check autonomy, run a tool and audit the call.

        Args:
            spec: The tool.
            arguments: The model's arguments.

        Returns:
            The rendered result, or an error result if refused or failed.
        """
        if not self._context.allows(spec.autonomy):
            detail = (
                f"{spec.name} needs {spec.autonomy} autonomy; this SME has {self._context.autonomy}"
            )
            await self._record(spec, AuditOutcome.DENIED, arguments, detail)
            return _error(f"denied: {detail}")
        known = self._context.redactor
        redactions = 0
        if spec.writes:
            arguments, redactions = _scrub(arguments, known)
            if carries_record(dict(arguments)):
                msg = (
                    f"no argument may contain {RESTRUCTURE_TAG!r}; only the restructure "
                    "tools write restructure records"
                )
                return await self._failure(spec, arguments, ToolDeniedError(msg))
        if spec.check is not None:
            try:
                await spec.check(arguments)
            except Exception as error:  # noqa: BLE001
                return await self._failure(spec, arguments, error)
        if spec.writes and self._context.shadowed:
            await self._record(
                spec, AuditOutcome.SHADOWED, arguments, _shadow_detail(arguments, known)
            )
            return _result(
                f"shadow: {spec.name} was recorded, not performed. This SME runs in shadow "
                "autonomy, so nothing reaches the tracker, forge or repository."
            )
        created = len(self._created)
        noted = len(self._notes)
        try:
            output = await spec.run(arguments)
        except Exception as error:  # noqa: BLE001
            return await self._failure(spec, arguments, error)
        notes = [f"created {key}" for key in self._created[created:]]
        notes.extend(self._notes[noted:])
        if redactions:
            notes.append(f"redacted {redactions} secret(s) from the arguments")
        await self._record(spec, AuditOutcome.DONE, arguments, "; ".join(notes))
        return _result(output)

    async def _failure(self, spec: _Tool, arguments: Arguments, error: Exception) -> ToolResult:
        """Audit a tool call that raised and turn the error into a result.

        Args:
            spec: The tool.
            arguments: The call's arguments, already scrubbed for a write.
            error: What the tool raised.

        Returns:
            The error result: missing access, a denial, an unknown issue, or a failure.
        """
        known = self._context.redactor
        if isinstance(error, MissingRepoAccessError):
            await self._record(spec, AuditOutcome.DENIED, arguments, str(error))
            return _error(f"missing access: {await self._report_missing(error.repo, arguments)}")
        if isinstance(error, ToolDeniedError):
            detail = redact_text(str(error), known)
            await self._record(spec, AuditOutcome.DENIED, arguments, detail)
            return _error(f"denied: {detail}")
        if isinstance(error, IssueNotFoundError):
            detail = redact_text(str(error), known)
            await self._record(spec, AuditOutcome.FAILED, arguments, detail)
            return _error(f"not found: {detail}")
        detail = redact_text(f"{type(error).__name__}: {error}", known)
        await self._record(spec, AuditOutcome.FAILED, arguments, detail)
        return _error(f"failed: {detail}")

    def _offers(self, name: str) -> bool:
        """Tell whether this SME gets a tool at all.

        Args:
            name: The tool's name.

        Returns:
            False for a code tool when the SME writes no code, for a coordination tool
            when the SME coordinates no projects, for `create_issue` when it does, for a
            planning or restructure tool when its policy reaches no team, for an initiative
            tool unless a hub's policy reaches a team, for a watch tool when no watch store
            is wired, for a constraint tool unless the SME is the workspace hub with a
            constraint store, and for `delegate` when the turn has nothing to delegate
            through; otherwise True.
        """
        context = self._context
        policy = context.planning_policy
        gates = (
            (CODE_TOOLS, lambda: context.writes_code),
            (
                PLANNING_TOOLS | RESTRUCTURE_TOOLS,
                lambda: context.planning_policy.reaches_any_team,
            ),
            (WATCH_TOOLS, lambda: context.watches is not None),
            (COORDINATION_TOOLS, lambda: context.coordinates),
            (OWN_PROJECT_TOOLS, lambda: not context.coordinates),
            (INITIATIVE_TOOLS, lambda: policy.projects is None and policy.reaches_any_team),
            (CONSTRAINT_TOOLS, lambda: context.hub and context.constraints is not None),
            (frozenset({DELEGATE_TOOL, ASK_SME_TOOL}), lambda: context.delegation is not None),
        )
        return next((allowed() for tools, allowed in gates if name in tools), True)

    def _define(self) -> tuple[_Tool, ...]:
        """List the tools this SME gets.

        Returns:
            The tools, tracker first, then forge, sign-off and advice, then re-wakes.
        """
        return tuple(spec for spec in self._catalog() if self._offers(spec.name))

    def _catalog(self) -> tuple[_Tool, ...]:
        """List every tool any SME may get.

        Returns:
            The tools, tracker first, then forge, sign-off and advice, then re-wakes.
        """
        observe, propose, act = Autonomy.OBSERVE, Autonomy.PROPOSE, Autonomy.ACT
        pr = _schema({"repo": REPO, "number": NUMBER}, "repo", "number")
        statuses = [category.value for category in StatusCategory]
        priorities = [priority.value for priority in IssuePriority]
        relations = [kind.value for kind in LINK_KINDS]
        return (
            _Tool(
                "get_issue",
                "Read an issue: its status, project, milestone, estimate, labels and people.",
                _schema({"issue": ISSUE}, "issue"),
                observe,
                self._get_issue,
                writes=False,
            ),
            _Tool(
                "list_comments",
                "Read an issue's comments, oldest first.",
                _schema({"issue": ISSUE}, "issue"),
                observe,
                self._list_comments,
                writes=False,
            ),
            _Tool(
                "comment_on_issue",
                "Post a comment on an issue, or a reply to one of its comments.",
                _schema(
                    {
                        "issue": ISSUE,
                        "body": BODY,
                        "parent_id": _string("The comment to reply to, if any"),
                    },
                    "issue",
                    "body",
                ),
                observe,
                self._comment_on_issue,
            ),
            _Tool(
                "set_issue_status",
                "Move an issue to its team's default status in a workflow stage.",
                _schema(
                    {"issue": ISSUE, "category": _enum("The workflow stage", statuses)},
                    "issue",
                    "category",
                ),
                propose,
                self._set_issue_status,
            ),
            _Tool(
                "route_issue",
                "Move an issue into another project you route to, so that project's SME "
                "owns it, and post why on the issue: one of your child projects, or for "
                "the workspace hub, the project of any area in the ownership config. This "
                "is how the workspace hub moves a ticket of any team into the owning "
                "area's project. That SME is woken when the issue enters its scope. A "
                "refusal lists the projects you may route into.",
                _schema(
                    {
                        "issue": ISSUE,
                        "project_id": _string(
                            "The project to move it into: its id, its SME's agent id "
                            "(`project-<id>`) or the id of a scope that reports to it"
                        ),
                        "reason": _string("Why that project's SME should own it"),
                    },
                    "issue",
                    "project_id",
                    "reason",
                ),
                propose,
                self._route_issue,
            ),
            _Tool(
                "attach_link",
                "Attach a link, such as a pull request, to an issue.",
                _schema(
                    {
                        "issue": ISSUE,
                        "url": _string("The link's target"),
                        "title": _string("The link's text"),
                    },
                    "issue",
                    "url",
                    "title",
                ),
                propose,
                self._attach_link,
            ),
            _Tool(
                "create_issue",
                "File a standalone issue in a project in your tracker scope: your own "
                "project, or for a team hub any project its team is on. It lands in the "
                "project's team unless you name another of its teams. A team hub may omit "
                "project_id to file a team-level issue in its team with no project; "
                "project_id is a project ID, never a team key. Every issue needs a T-shirt "
                "estimate, XS to XL, and a priority. It goes into the project's open "
                "milestone when there is exactly one; when there are several, pass "
                "milestone_id, listed by list_milestones. An issue you file skips triage: "
                "it lands in the team's first unstarted status, such as Todo, unless you "
                "name a status, or pass triage true for one a person must triage first. "
                "Pass blocks to record that it blocks other issues you may touch; when it "
                "blocks work you own, take it in the same turn. You may keep working it "
                "afterwards. A project outside your scope is refused: file it in your own "
                "and move it with propose_restructure, or ask the hub SME. Do not file "
                "issues for mechanical steps, such as fast-forwarding a branch, re-running "
                "CI or closing a duplicate pull request: do the step yourself, or ask for "
                "it inline in your reply to root. Issues are for work that changes the "
                "product.",
                _schema(
                    {
                        "project_id": _string(
                            "The project to file it in; a team hub may omit it to file at "
                            "team level"
                        ),
                        "title": _string("The issue's title"),
                        "body": BODY,
                        "priority": _enum("The issue's priority; required", priorities),
                        "estimate": _enum(
                            "The issue's T-shirt estimate; required", list(ISSUE_ESTIMATES)
                        ),
                        "milestone_id": _string(
                            "The project milestone to put it in; needed when the project "
                            "has more than one open milestone"
                        ),
                        "status": _string(
                            "A status in the team's workflow to file it into, by name or "
                            "id, such as In Progress; the team's first unstarted status, "
                            "such as Todo, if omitted"
                        ),
                        "triage": {
                            "type": "boolean",
                            "description": "True to file it into the team's triage "
                            "instead, for a person to triage; omit status with it",
                        },
                        "blocks": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Keys of issues the new issue blocks; each must "
                            "be one you may touch, as for relate_issues",
                        },
                        "team": _string(
                            "One of the project's team keys; needed if it has more than one"
                        ),
                    },
                    "title",
                    "estimate",
                    "priority",
                ),
                propose,
                self._create_issue,
                check=self._check_create_issue,
            ),
            _Tool(
                "create_sub_issue",
                "Split part of an issue into a sub-issue under it, in the issue's team. It "
                "lands in the issue's project unless you name another project in your scope. "
                "Every sub-issue needs a T-shirt estimate, XS to XL. You may keep working the "
                "sub-issue afterwards.",
                _schema(
                    {
                        "issue": _string("The parent issue's key, such as OMNI-12"),
                        "title": _string("The sub-issue's title"),
                        "body": BODY,
                        "priority": _enum("The sub-issue's priority", priorities),
                        "estimate": _enum(
                            "The sub-issue's T-shirt estimate", list(ISSUE_ESTIMATES)
                        ),
                        "project_id": _string(
                            "A project in your tracker scope to file it in instead"
                        ),
                    },
                    "issue",
                    "title",
                    "estimate",
                ),
                propose,
                self._create_sub_issue,
                check=self._check_create_sub_issue,
            ),
            _Tool(
                "file_follow_up",
                "File a follow-up issue for work found while on an issue, in the issue's "
                "team, and relate it to the issue. It lands in the issue's project unless "
                "you name another project in your scope, and in the team's default status "
                "unless you name one. Every follow-up needs a T-shirt estimate, XS to XL. It "
                "goes into the project's open milestone when there is exactly one; when "
                "there are several, pass milestone_id, listed by list_milestones. You may "
                "keep working it afterwards.",
                _schema(
                    {
                        "issue": _string("The issue the follow-up comes from"),
                        "title": _string("The follow-up's title"),
                        "body": BODY,
                        "priority": _enum("The follow-up's priority", priorities),
                        "estimate": _enum(
                            "The follow-up's T-shirt estimate; required", list(ISSUE_ESTIMATES)
                        ),
                        "project_id": _string(
                            "A project in your tracker scope to file it in instead"
                        ),
                        "milestone_id": _string(
                            "The milestone of the project it lands in to put it in; needed "
                            "when the project has more than one open milestone"
                        ),
                        "status": STATUS,
                        "relation": _enum(
                            "How the follow-up relates to the issue; relates_to if omitted",
                            relations,
                        ),
                    },
                    "issue",
                    "title",
                    "estimate",
                ),
                propose,
                self._file_follow_up,
                check=self._check_file_follow_up,
            ),
            _Tool(
                "relate_issues",
                "Record that an issue blocks, is blocked by, or relates to another issue. "
                "Both issues must be ones you may touch.",
                _schema(
                    {
                        "issue": ISSUE,
                        "target": _string("The other issue's key"),
                        "kind": _enum("How the issue relates to the target", relations),
                    },
                    "issue",
                    "target",
                    "kind",
                ),
                propose,
                self._relate_issues,
            ),
            *self._direct_planning_catalog(),
            *self._restructure_catalog(),
            _Tool(
                "escalate_decision",
                "Ask the owner a decision only they can make, as a comment on an issue. "
                "Decide yourself whenever what you can read settles it; escalate only what "
                "depends on the owner's intent, money, taste or commitments. Lead with your "
                "recommended option and why, give one to three alternatives, and say what "
                "the answer blocks and what you do meanwhile. Keep working on everything it "
                "does not block. A reply wakes you; read it with read_decision.",
                _schema(
                    {
                        "issue": _string("The issue to ask on"),
                        "question": _string("The question, standing on its own"),
                        "recommended": _string("Your recommended option, on one line"),
                        "recommended_reasoning": _string("Why you recommend it"),
                        "alternatives": {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 1,
                            "maxItems": 3,
                            "description": "One to three other options, each on one line",
                        },
                        "blocked": _string("What waits on the answer"),
                        "meanwhile": _string("What you keep doing while you wait"),
                    },
                    "issue",
                    "question",
                    "recommended",
                    "recommended_reasoning",
                    "alternatives",
                    "blocked",
                    "meanwhile",
                ),
                observe,
                self._escalate_decision,
            ),
            _Tool(
                "read_decision",
                "Read the owner's answer to a decision you asked with escalate_decision: the "
                "option they chose, or their own words, or that nobody has answered yet. Only "
                "a reply from one of the workspace's configured answerers counts.",
                _schema(
                    {
                        "issue": _string("The issue the decision was asked on"),
                        "comment_id": _string("The decision comment's id"),
                    },
                    "issue",
                    "comment_id",
                ),
                observe,
                self._read_decision,
                writes=False,
            ),
            _Tool(
                "request_human_action",
                "File an issue asking a person to do what only a person can physically do, "
                "such as signing in, approving a consent screen or paying, with the exact "
                "steps. It goes in the workspace's human-action queue and blocks the issues "
                "it unblocks. Keep working on everything it does not block.",
                _schema(
                    {
                        "issue": _string("The issue you found the need on"),
                        "title": _string("What the person has to do, as an issue title"),
                        "steps": {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 1,
                            "description": "The exact steps, in order",
                        },
                        "why": _string("Why it is needed and what finishing it unblocks"),
                        "unblocks": {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 1,
                            "description": "The issues that wait on it; the issue if omitted",
                        },
                    },
                    "issue",
                    "title",
                    "steps",
                    "why",
                ),
                propose,
                self._request_human_action,
            ),
            _Tool(
                "list_milestones",
                "List a tracker project's milestones, completed ones included, with their "
                "ids, names and target dates, to pick a milestone_id when filing.",
                _schema({"project_id": _string("The project id")}, "project_id"),
                observe,
                self._list_milestones,
                writes=False,
            ),
            _Tool(
                "list_documents",
                "Read the documents of a tracker project or initiative.",
                _schema({"project_id": _string("The project or initiative id")}, "project_id"),
                observe,
                self._list_documents,
                writes=False,
            ),
            _Tool(
                "get_pull_request",
                "Read a pull request.",
                pr,
                observe,
                self._get_pull_request,
                writes=False,
            ),
            _Tool(
                "list_reviews",
                "Read a pull request's reviews, oldest first.",
                pr,
                observe,
                self._list_reviews,
                writes=False,
            ),
            _Tool(
                "list_checks",
                "Read the checks on a pull request's head commit and their combined state.",
                pr,
                observe,
                self._list_checks,
                writes=False,
            ),
            _Tool(
                "read_check_log",
                "Read why a check on a pull request's head failed: its summary, the lines "
                "it flagged, and a filtered, bounded excerpt of its log around the errors. "
                "Never the whole log.",
                _schema(
                    {
                        "repo": REPO,
                        "number": NUMBER,
                        "check": _string("The check's name, as list_checks gives it"),
                    },
                    "repo",
                    "number",
                    "check",
                ),
                observe,
                self._read_check_log,
                writes=False,
            ),
            _Tool(
                "list_review_threads",
                "Read a pull request's inline review threads: where each is, whether it is "
                "resolved or outdated, and its comments.",
                pr,
                observe,
                self._list_review_threads,
                writes=False,
            ),
            _Tool(
                "reply_to_review_thread",
                "Reply in an inline review thread on a pull request.",
                _schema(
                    {
                        "repo": REPO,
                        "number": NUMBER,
                        "thread_id": _string("The thread's id, as list_review_threads gives it"),
                        "body": BODY,
                    },
                    "repo",
                    "number",
                    "thread_id",
                    "body",
                ),
                observe,
                self._reply_to_review_thread,
            ),
            _Tool(
                "resolve_review_thread",
                "Resolve an inline review thread on a pull request you opened, once its "
                "point is answered or its change pushed.",
                _schema(
                    {
                        "repo": REPO,
                        "number": NUMBER,
                        "thread_id": _string("The thread's id, as list_review_threads gives it"),
                    },
                    "repo",
                    "number",
                    "thread_id",
                ),
                propose,
                self._resolve_review_thread,
            ),
            _Tool(
                "comment_on_pull_request",
                "Post a comment on a pull request.",
                _schema({"repo": REPO, "number": NUMBER, "body": BODY}, "repo", "number", "body"),
                observe,
                self._comment_on_pull_request,
            ),
            _Tool(
                "review_pull_request",
                "Leave a review comment on a pull request, without a verdict.",
                _schema({"repo": REPO, "number": NUMBER, "body": BODY}, "repo", "number", "body"),
                observe,
                self._review_pull_request,
            ),
            _Tool(
                "sign_off",
                "Give or withhold your scope's sign-off on a pull request's current head "
                "when it changes paths your scope owns, as an approving or "
                "change-requesting review, and on the requesting issue if you name it.",
                _schema(
                    {
                        "repo": REPO,
                        "number": NUMBER,
                        "approve": {
                            "type": "boolean",
                            "description": "True to sign off, false to request changes",
                        },
                        "body": BODY,
                        "issue": _string(
                            "The issue the sign-off request came from, to post the verdict on"
                        ),
                    },
                    "repo",
                    "number",
                    "approve",
                    "body",
                ),
                observe,
                self._sign_off,
            ),
            _Tool(
                "create_branch",
                "Create a branch from the repository's base, checked out in its own "
                "worktree. Returns the worktree's path; make your changes there.",
                _schema(
                    {
                        "repo": REPO,
                        "branch": _string("The new branch's name"),
                        "base": _string("The branch to cut from, if not the default base"),
                    },
                    "repo",
                    "branch",
                ),
                propose,
                self._create_branch,
            ),
            _Tool(
                "push_branch",
                "Commit every change in a branch's worktree, run the checks its scopes "
                "require there, and push the branch only if they all pass. With nothing "
                "new to commit, verifies and pushes the worktree's current commit. When it "
                "updates an open pull request, every other scope that owns a changed path "
                "is asked to sign off the new head.",
                _schema(
                    {
                        "repo": REPO,
                        "branch": _string("The branch made with create_branch"),
                        "message": _string("The commit message"),
                        "number": {
                            **NUMBER,
                            "description": "The open pull request this branch updates, if any",
                        },
                        "issue": _string("The issue the work is for, to post the evidence on"),
                        "cross_scope": CROSS_SCOPE,
                    },
                    "repo",
                    "branch",
                    "message",
                ),
                propose,
                self._push_branch,
            ),
            _Tool(
                "checkout_branch",
                "Give yourself a worktree on the head branch of an open pull request you "
                "opened, to fix it and push_branch with `number`. Reuses the worktree you "
                "already have for that branch.",
                pr,
                propose,
                self._checkout_branch,
            ),
            _Tool(
                "rebase_branch",
                "Rebase the head branch of an open pull request you opened onto its base, "
                "run the checks its scopes require, and replace the branch with a lease on "
                "the commit the rebase started from, which must be the pull request's "
                "head. When the rebase stops on conflicts, resolve them in "
                "the worktree and call again with `action` set to `continue`, or `abort`.",
                _schema(
                    {
                        "repo": REPO,
                        "number": NUMBER,
                        "action": _enum(
                            "start to begin, continue after resolving conflicts, or abort; "
                            "start if omitted",
                            ["start", "continue", "abort"],
                        ),
                    },
                    "repo",
                    "number",
                ),
                propose,
                self._rebase_branch,
            ),
            _Tool(
                "spawn_subagent",
                "Start a subagent on one task in its own worktree and branch. Every code "
                "change goes through a subagent, even a one-line fix: you have no Edit or "
                "Write. It comes back queued: it starts in the background once one of a few "
                "slots frees up, keeps going after your turn ends, and you are woken with its "
                "result when it finishes. Until then, do not tell anyone it has made progress. "
                "When it reports done, its branch has passed your scope's checks: push it "
                "with push_branch and open its pull request. Name the issue it works on: "
                "you are woken on that issue when it finishes, and its progress and result "
                "belong on that issue, not on the one that woke you.",
                _schema(
                    {
                        "repo": REPO,
                        "name": _string(
                            "A short name, unique among your unfinished subagents, like "
                            "omni-12. A finished subagent's name continues its branch and "
                            "the work kept on it"
                        ),
                        "task": _string("The whole task: the issue, what to change, and why"),
                        "base": _string("The branch to cut from, if not the default base"),
                        "issue": _string(
                            "The issue the subagent works on, such as OMNI-12; its progress "
                            "and result are reported there"
                        ),
                    },
                    "repo",
                    "name",
                    "task",
                ),
                propose,
                self._spawn_subagent,
            ),
            _Tool(
                "message_subagent",
                "Send a running subagent more instructions. It takes them in as it works.",
                _schema(
                    {"repo": REPO, "name": SUBAGENT, "message": _string("The instructions")},
                    "repo",
                    "name",
                    "message",
                ),
                propose,
                self._message_subagent,
            ),
            _Tool(
                "list_subagents",
                "Read the status, branch, last reply and gate result of each of your "
                "subagents in a repository.",
                _schema({"repo": REPO}, "repo"),
                observe,
                self._list_subagents,
                writes=False,
            ),
            _Tool(
                "stop_subagent",
                "Stop a subagent. Its worktree is removed and its branch kept.",
                _schema({"repo": REPO, "name": SUBAGENT}, "repo", "name"),
                propose,
                self._stop_subagent,
            ),
            _Tool(
                "open_pull_request",
                "Run the checks the branch's scopes require in its worktree, then open a "
                "pull request from the pushed branch only if they all pass. The evidence "
                "is appended to the body and posted on the issue, the body links the "
                "issue and the issue links the pull request back, and every other scope "
                "that owns a changed path is asked to sign off.",
                _schema(
                    {
                        "repo": REPO,
                        "issue": ISSUE,
                        "title": _string("The title"),
                        "body": BODY,
                        "head": _string("The branch the changes come from"),
                        "base": _string("The branch to merge into"),
                        "draft": {"type": "boolean", "description": "Open as a draft"},
                        "cross_scope": CROSS_SCOPE,
                    },
                    "repo",
                    "issue",
                    "title",
                    "body",
                    "head",
                    "base",
                ),
                propose,
                self._open_pull_request,
            ),
            _Tool(
                "edit_pull_request",
                "Change the title or body of your own open pull request, for example to meet "
                "the repository's house rules. A new body replaces the whole description "
                "and is linked to the issue again; keep any evidence you want to keep.",
                _schema(
                    {
                        "repo": REPO,
                        "number": NUMBER,
                        "issue": ISSUE,
                        "title": _string("The new title; omit to keep it"),
                        "body": _string("The new description, as Markdown; omit to keep it"),
                    },
                    "repo",
                    "number",
                    "issue",
                ),
                propose,
                self._edit_pull_request,
            ),
            _Tool(
                "request_review",
                "Ask people to review a pull request.",
                _schema(
                    {
                        "repo": REPO,
                        "number": NUMBER,
                        "reviewers": {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 1,
                            "description": "The logins to ask",
                        },
                    },
                    "repo",
                    "number",
                    "reviewers",
                ),
                propose,
                self._request_review,
            ),
            _Tool(
                "mark_ready_for_review",
                "Take your own draft pull request out of draft, so reviewers see it and it "
                "can merge. Only a pull request you opened that changes paths your scopes "
                "own can be marked ready.",
                _schema({"repo": REPO, "number": NUMBER}, "repo", "number"),
                propose,
                self._mark_ready_for_review,
            ),
            _Tool(
                "merge_pull_request",
                "Merge your own ready pull request, one that changes a path your scopes own, "
                "at its current head, once every check has "
                "passed on the forge, the required checks pass again in its branch's "
                "worktree, every other scope that owns a changed path has signed off that "
                "head, and the forge reports it mergeable. The forge's floor is absolute: "
                "blocked, behind, dirty or uncomputed mergeability is refused. Above it, "
                "merging is your judgment: read merge_context first, and defer_merge or "
                "decline_merge instead when the branch below has not merged, a pull request "
                "it must merge after is still open, or review threads are unresolved. The "
                "evidence is attached to the pull request, the repository's merge "
                "conventions pick the method, stacked pull requests are retargeted before "
                "its branch is deleted, and the merge is posted on the issue. An active hub "
                "constraint, such as a freeze of its base branch, refuses the merge with its "
                "reason: comment that reason on the issue and defer, and escalate_decision "
                "when the freeze has no end.",
                _schema(
                    {"repo": REPO, "number": NUMBER, "issue": ISSUE},
                    "repo",
                    "number",
                    "issue",
                ),
                act,
                self._merge_pull_request,
            ),
            _Tool(
                "merge_context",
                "Gather what deciding whether to merge a pull request needs: its "
                "mergeability, the open pull request below it in a stack and those stacked "
                "on it, the pull requests its description or issue says it must merge after "
                "and whether each has merged, its unresolved review threads, whether merging "
                "in the repository has stopped, and the repository's merge conventions. "
                "`blockers` lists what argues for waiting and `waiting_for` the open pull "
                "requests to defer on.",
                _schema(
                    {
                        "repo": REPO,
                        "number": NUMBER,
                        "issue": _string("The issue the pull request works on, if any"),
                    },
                    "repo",
                    "number",
                ),
                observe,
                self._merge_context,
                writes=False,
            ),
            _Tool(
                "defer_merge",
                "Hold your own pull request until other pull requests in the same "
                "repository merge. Posts the reason on the pull request and the issue, and "
                "you are woken with pr_mergeable when any of them merges, to decide again.",
                _schema(
                    {
                        "repo": REPO,
                        "number": NUMBER,
                        "reason": _string("Why it waits, as Markdown"),
                        "waiting_for": {
                            "type": "array",
                            "items": {"type": "integer", "minimum": 1},
                            "minItems": 1,
                            "description": "The open pull requests it waits on",
                        },
                        "issue": _string("The issue the pull request works on, if any"),
                    },
                    "repo",
                    "number",
                    "reason",
                    "waiting_for",
                ),
                propose,
                self._defer_merge,
            ),
            _Tool(
                "decline_merge",
                "Decide not to merge your own pull request, and say why on the pull request "
                "and the issue, such as when it is superseded or the change is no longer "
                "wanted. Name superseded_by to also close it with a link to the open pull "
                "request that replaces it.",
                _schema(
                    {
                        "repo": REPO,
                        "number": NUMBER,
                        "reason": _string("Why it will not merge, as Markdown"),
                        "issue": _string("The issue the pull request works on, if any"),
                        "superseded_by": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "The open pull request that replaces it, if any",
                        },
                    },
                    "repo",
                    "number",
                    "reason",
                ),
                propose,
                self._decline_merge,
            ),
            _Tool(
                "request_signoff",
                "Ask another scope's SME to sign off a change to paths it owns. Posts the "
                "request on the issue and wakes that SME.",
                _schema(
                    {
                        "scope": _string(f"The SME whose sign-off you need, {SME_IDS}"),
                        "issue": ISSUE,
                        "summary": _string("What changes and why it needs their sign-off"),
                        "repo": REPO,
                        "number": NUMBER,
                    },
                    "scope",
                    "issue",
                    "summary",
                ),
                observe,
                self._request_signoff,
            ),
            _Tool(
                "request_advice",
                "Ask another scope's SME a question about code or work it owns. Posts the "
                "question on the issue and wakes that SME.",
                _schema(
                    {
                        "scope": _string(f"The SME to ask, {SME_IDS}"),
                        "issue": ISSUE,
                        "question": _string("The question"),
                    },
                    "scope",
                    "issue",
                    "question",
                ),
                observe,
                self._request_advice,
            ),
            _Tool(
                "add_constraint",
                "Record a cross-area constraint every area SME's merges are judged against, "
                "with the reason it holds. A release_freeze stops merges into one branch of "
                "a repository, or every branch when none is named, until it is lifted or "
                "its until passes. A same_release ties pull requests, named owner/name#N, "
                "so they ship in one release.",
                _schema(
                    {
                        "kind": _enum("What the constraint does", list(RULE_KINDS)),
                        "reason": _string("Why it holds, shown to every SME it blocks"),
                        "repo": _string("For a release_freeze, the repository as owner/name"),
                        "branch": _string(
                            "For a release_freeze, the frozen branch; omit to freeze every one"
                        ),
                        "until": _string(
                            "For a release_freeze, when it ends on its own, as ISO 8601 with "
                            "an offset such as 2026-12-24T17:00:00Z; omit to hold until lifted"
                        ),
                        "members": {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 2,
                            "description": "For a same_release, the pull requests as owner/name#N",
                        },
                    },
                    "kind",
                    "reason",
                ),
                propose,
                self._add_constraint,
            ),
            _Tool(
                "lift_constraint",
                "Lift a constraint you recorded, so it no longer blocks merges. Only a "
                "person may lift one another principal recorded.",
                _schema({"constraint": _string("The constraint's id")}, "constraint"),
                propose,
                self._lift_constraint,
            ),
            _Tool(
                "list_constraints",
                "List the recorded constraints, oldest first, with whether each still holds. "
                "Lifted and expired ones are left out unless include_inactive is true.",
                _schema(
                    {
                        "include_inactive": {
                            "type": "boolean",
                            "description": "True to list lifted and expired constraints too",
                        }
                    }
                ),
                observe,
                self._list_constraints,
                writes=False,
            ),
            _Tool(
                "send_advice",
                "Give another SME input on work it owns, such as when a watch of yours "
                "consulted you on its pull request. Advice is input, not a gate: you do not "
                "take the work over. Posts the advice on the issue if you name one and wakes "
                "that SME with it.",
                _schema(
                    {
                        "agent": _string(f"The SME to advise, {SME_IDS}"),
                        "advice": _string("Your input, as Markdown"),
                        "issue": ISSUE,
                        "repo": REPO,
                        "number": NUMBER,
                    },
                    "agent",
                    "advice",
                ),
                observe,
                self._send_advice,
            ),
            _Tool(
                "add_watch",
                "Watch for work other SMEs do that you may have something to say about. When "
                "a pull request matches, you are consulted once per head and may answer with "
                "send_advice. A path watch is a glob such as src/**/routes/*.py, optionally "
                "in one repo; a label, issue key, project id or keyword watch matches the "
                "pull request and its linked issues.",
                _schema(
                    {
                        "kind": _enum("What the watch matches on", [k.value for k in WatchKind]),
                        "pattern": _string("The glob, label, issue key, project id or keyword"),
                        "repo": _string("For a path watch, the one repository, as owner/name"),
                        "reason": _string("Why you watch it, shown when it fires"),
                    },
                    "kind",
                    "pattern",
                ),
                observe,
                self._add_watch,
            ),
            _Tool(
                "list_watches",
                "List your interest watches.",
                _schema({}),
                observe,
                self._list_watches,
                writes=False,
            ),
            _Tool(
                "remove_watch",
                "Remove one of your interest watches.",
                _schema({"watch_id": _string("The watch's id, from list_watches")}, "watch_id"),
                observe,
                self._remove_watch,
            ),
            _Tool(
                DELEGATE_TOOL,
                "Hand a request to another SME of the tree. Use it to get work done by the "
                "deepest SME that clearly owns the topic, wherever it sits in the tree. The "
                "target runs a turn on the request with its own tools and autonomy. The "
                "call returns a delegation ID at once and does "
                "not wait: the target's final message comes back to you later as a "
                "`delegation_replied` wake naming that ID, so end your turn or carry on "
                "with other work. Write a self-contained request; it cannot ask you "
                f"follow-up questions. A chain of at most {MAX_DELEGATION_DEPTH} "
                "delegations is allowed, and an SME already upstream of you cannot be "
                "asked. Name the issue the work is for, and the target may read it and "
                "comment on it until it answers, even outside its own scope. Use ask "
                "instead for a question that needs no work done, and request_advice for "
                "one that can wait and belongs on an issue.",
                _schema(
                    {
                        "target": _string(f"The SME to ask, {SME_IDS}, or a team or project name"),
                        "request": _string("What you need done, in full"),
                        "issue": _string(
                            "The issue the work is for, such as OMNI-12, if any; you must "
                            "be able to read it"
                        ),
                        "wait_seconds": _wait_seconds(),
                        "for_asks": _for_asks(),
                    },
                    "target",
                    "request",
                ),
                observe,
                self._delegate,
                writes=False,
            ),
            _Tool(
                ASK_SME_TOOL,
                "Put a question to another SME of the tree, anywhere in it, when you need "
                "its knowledge but no work done or deliverable produced. The target runs a "
                "turn to answer it. The call returns a question ID at once and does not "
                "wait: the answer comes back to you later as a `delegation_replied` wake "
                "naming that ID, so end your turn or carry on with other work. Write a "
                "self-contained question; it cannot ask you follow-up questions.",
                _schema(
                    {
                        "target": _string(f"The SME to ask, {SME_IDS}, or a team or project name"),
                        "question": _string("What you want to know, in full"),
                        "wait_seconds": _wait_seconds(),
                        "for_asks": _for_asks(),
                    },
                    "target",
                    "question",
                ),
                observe,
                self._ask_sme,
                writes=False,
            ),
            _Tool(
                "wake_me_in",
                "Ask to be woken again later, such as to check on CI. The duration is "
                "like 30m, 2h, 1d or 1h30m, up to 7 days. A re-wake runs no sooner than "
                f"{_duration(self._context.rewake_floor)} from now; a shorter request "
                "waits until then, and the reply gives the time it will run.",
                _schema(
                    {
                        "duration": _string("How long from now"),
                        "reason": _string("Why, in your words; you will see it on waking"),
                    },
                    "duration",
                    "reason",
                ),
                observe,
                self._wake_me_in,
                writes=False,
            ),
        )

    def _planning_catalog(self) -> tuple[_Tool, ...]:
        """List the planning tools, gated by the planning policy rather than tracker scope.

        Returns:
            The planning tools, search first.
        """
        observe, propose = Autonomy.OBSERVE, Autonomy.PROPOSE
        priorities = [priority.value for priority in IssuePriority]
        reason = _string("Why, posted with the change")
        milestone = _string("The project milestone to put it in, if any")
        names: dict[str, object] = {"type": "array", "items": {"type": "string"}}
        return (
            _Tool(
                "search_issues",
                "Search an opted-in team's issues by words in their title or description, "
                "to find where work belongs or whether it is already filed.",
                _schema(
                    {
                        "team": _string("The team's key, such as OMNI"),
                        "query": _string("The words to search for"),
                    },
                    "team",
                    "query",
                ),
                observe,
                self._search_issues,
                writes=False,
                check=self._check_search,
            ),
            _Tool(
                "file_into_project",
                "File an issue into a project, and optionally one of its milestones, in "
                "any opted-in team, and post what moved on the issue.",
                _schema(
                    {
                        "issue": ISSUE,
                        "project_id": _string("The project to file it into"),
                        "milestone_id": milestone,
                        "reason": reason,
                    },
                    "issue",
                    "project_id",
                ),
                propose,
                self._file_into_project,
                check=self._check_file,
            ),
            _Tool(
                "decompose",
                "Split an issue into sub-issues under it, in its team and project, and "
                "list them on the issue. You may keep working them afterwards.",
                _schema(
                    {
                        "issue": _string("The issue to split"),
                        "sub_issues": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": MAX_SUB_ISSUES,
                            "description": "The sub-issues to file, in order",
                            "items": _schema(
                                {
                                    "title": _string("The sub-issue's title"),
                                    "body": BODY,
                                    "priority": _enum("The sub-issue's priority", priorities),
                                },
                                "title",
                            ),
                        },
                    },
                    "issue",
                    "sub_issues",
                ),
                propose,
                self._decompose,
                check=self._check_decompose,
            ),
            _Tool(
                "create_project",
                "Create a project in opted-in teams, optionally under an initiative, and "
                "post it on the issue it is created for.",
                _schema(
                    {
                        "issue": _string("The issue the project is created for"),
                        "name": _string("The project's name"),
                        "description": _string("The project's description, as Markdown"),
                        "team_keys": {
                            **names,
                            "minItems": 1,
                            "description": "The teams it belongs to; the issue's team if omitted",
                        },
                        "initiative_id": _string("An existing initiative to put it under"),
                    },
                    "issue",
                    "name",
                ),
                propose,
                self._create_project,
                check=self._check_create_project,
            ),
            _Tool(
                "link_initiative",
                "Put a project under an existing initiative, or under a new one you name, "
                "and post the link on the issue it is done for. Give exactly one of "
                "initiative_id and initiative_name. Initiatives are optional: a project "
                "needs none to be planned.",
                _schema(
                    {
                        "issue": _string("The issue the link is made for"),
                        "project_id": _string("The project to link"),
                        "initiative_id": _string("An existing initiative"),
                        "initiative_name": _string("The name of a new initiative to create"),
                        "initiative_description": _string("The new initiative's description"),
                        "initiative_lead_team": _string(
                            "The team key to lead a new initiative; omit for a workspace one"
                        ),
                    },
                    "issue",
                    "project_id",
                ),
                propose,
                self._link_initiative,
                check=self._check_link_initiative,
            ),
            _Tool(
                "mark_duplicate",
                "Mark an issue as a duplicate of an original: relate it as duplicate_of, "
                "comment pointing to the original, then cancel it. Nothing is deleted.",
                _schema(
                    {
                        "issue": _string("The duplicate issue"),
                        "original": _string("The issue it duplicates, which stays open"),
                        "reason": reason,
                    },
                    "issue",
                    "original",
                ),
                propose,
                self._mark_duplicate,
                check=self._check_mark_duplicate,
            ),
            _Tool(
                "pull_into_project",
                "Pull other issues of opted-in teams into a project, and optionally one of "
                "its milestones, and post what moved on each issue.",
                _schema(
                    {
                        "project_id": _string("The project to pull them into"),
                        "issues": {
                            **names,
                            "minItems": 1,
                            "description": "The keys of the issues to pull in",
                        },
                        "milestone_id": milestone,
                        "reason": reason,
                    },
                    "project_id",
                    "issues",
                ),
                propose,
                self._pull_into_project,
                check=self._check_pull,
            ),
            _Tool(
                "edit_issue",
                "Edit an issue's title, description, priority, labels or estimate, and post "
                "what changed on the issue. Labels replace the issue's labels.",
                _schema(
                    {
                        "issue": ISSUE,
                        "title": _string("The new title"),
                        "body": _string("The new description, as Markdown"),
                        "priority": _enum("The new priority", priorities),
                        "labels": {**names, "description": "The label names to set"},
                        "estimate": _string("The new estimate, such as M or 3"),
                    },
                    "issue",
                ),
                propose,
                self._edit_issue,
                check=self._check_edit,
            ),
            _Tool(
                "set_initiative_lead_team",
                "Set the team that leads an initiative or sub-initiative, or omit lead_team "
                "to make it a workspace initiative led by no team, and post the change on the "
                "issue it is done for.",
                _schema(
                    {
                        "issue": _string("The issue the change is made for"),
                        "initiative_id": _string("The initiative"),
                        "lead_team": _string("The key of the team to lead it, if any"),
                    },
                    "issue",
                    "initiative_id",
                ),
                propose,
                self._set_initiative_lead_team,
                check=self._check_initiative_lead_team,
            ),
        )

    def _direct_planning_catalog(self) -> tuple[_Tool, ...]:
        """List the planning tools as the SME calls them, outside a restructure.

        Returns:
            The planning tools, each plan step tool also refusing a cross-area write.
        """
        return tuple(
            replace(spec, check=self._direct_check(spec)) if spec.name in STEP_TOOLS else spec
            for spec in self._planning_catalog()
        )

    def _direct_check(self, spec: _Tool) -> Callable[[Arguments], Awaitable[None]]:
        """Wrap a plan step tool's check to also refuse writes other SMEs must be consulted on.

        Args:
            spec: The planning tool.

        Returns:
            Its own check, then a refusal of any write touching another SME's area.
        """
        own = spec.check

        async def check(arguments: Arguments) -> None:
            """Run the tool's own check, then refuse a write another SME must be consulted on."""
            if own is not None:
                await own(arguments)
            owners = await self._plan_owners((PlanStep(spec.name, arguments),))
            if owners:
                msg = (
                    f"{spec.name} touches the area of {_ids(owners)}; call propose_restructure "
                    "with this write as a step so they are consulted first"
                )
                raise ToolDeniedError(msg)

        return check

    def _restructure_catalog(self) -> tuple[_Tool, ...]:
        """List the restructure tools, offered with the planning tools.

        Returns:
            The restructure tools, in the order a restructure uses them.
        """
        observe, propose = Autonomy.OBSERVE, Autonomy.PROPOSE
        origin = _string("The issue the restructure is for, where its plan is posted")
        step = _schema(
            {
                "tool": _enum("The planning tool that makes this write", list(STEP_TOOLS)),
                "arguments": {
                    "type": "object",
                    "description": "The tool's arguments, as that tool takes them. A "
                    f"project_id of {NEW_PROJECT_PREFIX}<name> names the project an earlier "
                    "create_project step of this plan creates",
                },
            },
            "tool",
            "arguments",
        )
        return (
            _Tool(
                "propose_restructure",
                "Propose a restructure: planning writes such as moving issues between "
                "projects, new projects, sub-issues or duplicates, as one plan posted on the "
                "issue it is for. If it touches only your own projects it is applied at "
                "once. Otherwise each SME owning a touched project is asked for advice, and "
                "you are woken when they answer and when the consultation window closes; "
                "then call apply_restructure. Silence counts as consent; an objection holds "
                "the plan until you propose a revision or call escalate_restructure. A new "
                "proposal on the same issue replaces the pending one.",
                _schema(
                    {
                        "issue": origin,
                        "summary": _string("What the plan does and why, as Markdown"),
                        "steps": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": MAX_PLAN_STEPS,
                            "description": "The planning writes, in the order to make them",
                            "items": step,
                        },
                    },
                    "issue",
                    "summary",
                    "steps",
                ),
                propose,
                self._propose_restructure,
                check=self._check_propose,
            ),
            _Tool(
                "respond_to_restructure",
                "Answer a restructure plan that touches your projects, when its proposer "
                "asks your advice: consent, or object with your reason. An objection holds "
                "the plan; silence until the window closes counts as consent.",
                _schema(
                    {
                        "issue": origin,
                        "verdict": _enum("Your answer", [verdict.value for verdict in Verdict]),
                        "reason": _string("Why, posted with your answer"),
                    },
                    "issue",
                    "verdict",
                    "reason",
                ),
                observe,
                self._respond_to_restructure,
            ),
            _Tool(
                "apply_restructure",
                "Apply your pending restructure plan on an issue once every owner consented "
                "or the consultation window closed with no objection, or once the owner "
                "chose to apply it. Refused, with who and what it waits on, before then.",
                _schema({"issue": origin}, "issue"),
                propose,
                self._apply_restructure,
            ),
            _Tool(
                "escalate_restructure",
                "Ask the human owner to settle your restructure plan after an owning SME "
                "objected and a revision cannot meet the objection. Recommend applying it "
                "as proposed or dropping it, and say why; apply_restructure follows their "
                "answer.",
                _schema(
                    {
                        "issue": origin,
                        "recommend": _enum(
                            "What you recommend",
                            [recommendation.value for recommendation in Recommendation],
                        ),
                        "reasoning": _string("Why you recommend it"),
                    },
                    "issue",
                    "recommend",
                    "reasoning",
                ),
                observe,
                self._escalate_restructure,
            ),
        )

    async def _issue(self, key: IssueKey, *, read_only: bool = False) -> Issue:
        """Fetch an issue the SME may touch.

        Args:
            key: The issue's key.
            read_only: Whether the call only reads the issue or comments on it, which
                the issues a delegation names also allow.

        Returns:
            The issue.

        Raises:
            IssueNotFoundError: If the tracker has no issue with that key.
            ToolDeniedError: If the issue is outside the SME's tracker scope and the SME
                was not summoned to it, nor created it or had it opened this turn, or it
                is open to the SME only to read and comment on and the call does more.
        """
        try:
            issue = await self._context.tracker.get_issue(key)
        except KeyError:
            msg = f"issue {key} does not exist in the tracker"
            raise IssueNotFoundError(msg) from None
        named = {key.casefold(), issue.key.casefold()}
        touchable = (self._context.summoned, self._created, self._opened)
        if any(not named.isdisjoint(k.casefold() for k in keys) for keys in touchable):
            return issue
        if self._context.reaches_issue(issue):
            return issue
        readable = (self._context.readable, self._readable)
        if any(not named.isdisjoint(k.casefold() for k in keys) for keys in readable):
            if read_only:
                return issue
            msg = (
                f"issue {key} is outside this SME's tracker scope; the delegation you are "
                "answering lets you read it and comment on it only"
            )
            raise ToolDeniedError(msg)
        msg = f"issue {key} is outside this SME's tracker scope"
        raise ToolDeniedError(msg)

    async def _issue_key(self, arguments: Arguments, *, read_only: bool = False) -> IssueKey:
        """Read the `issue` argument and check the SME may touch it.

        Args:
            arguments: The call's arguments, with `issue`.
            read_only: Whether the call only reads the issue or comments on it.

        Returns:
            The issue's key, as the tracker spells it.
        """
        key = IssueKey(text(arguments, "issue"))
        return (await self._issue(key, read_only=read_only)).key

    async def _get_issue(self, arguments: Arguments) -> str:
        """Read an issue.

        Args:
            arguments: `issue`.

        Returns:
            The issue.
        """
        return render(await self._issue(IssueKey(text(arguments, "issue")), read_only=True))

    async def _list_comments(self, arguments: Arguments) -> str:
        """Read an issue's comments.

        Args:
            arguments: `issue`.

        Returns:
            The comments, oldest first.
        """
        key = await self._issue_key(arguments, read_only=True)
        return render(await self._context.tracker.list_comments(key))

    async def _comment_on_issue(self, arguments: Arguments) -> str:
        """Post a comment on an issue.

        Args:
            arguments: `issue`, `body` and optionally `parent_id`.

        Returns:
            The posted comment.
        """
        key = await self._issue_key(arguments, read_only=True)
        parent_id = optional_text(arguments, "parent_id")
        if parent_id is not None:
            parent_id = await self._thread_root(key, parent_id)
        comment = await self._context.tracker.comment(
            key, text(arguments, "body"), parent_id=parent_id
        )
        return render(comment)

    async def _thread_root(self, key: IssueKey, comment_id: str) -> str:
        """Find the top-level comment of the thread a comment belongs to.

        Trackers hold threads one level deep, so a reply to a reply goes to its root.

        Args:
            key: The issue the comment is on.
            comment_id: The comment to reply to.

        Returns:
            The comment's parent when it is a reply, else the comment itself.
        """
        for comment in await self._context.tracker.list_comments(key):
            if comment.comment_id == comment_id:
                return comment.parent_id or comment_id
        return comment_id

    async def _set_issue_status(self, arguments: Arguments) -> str:
        """Move an issue.

        Args:
            arguments: `issue` and `category`.

        Returns:
            The issue after the move.
        """
        issue = await self._context.tracker.set_status(
            await self._issue_key(arguments), choice(arguments, "category", StatusCategory)
        )
        return render(issue)

    async def _route_issue(self, arguments: Arguments) -> str:
        """Move an issue to a project the SME routes to and say why on the issue.

        Args:
            arguments: `issue`, `project_id` and `reason`.

        Returns:
            The moved issue, the posted note and the SME that now owns the issue.

        Raises:
            ToolDeniedError: If the issue or the project is outside the SME's tracker
                scope, or the issue is already in the project.
        """
        issue = await self._issue(IssueKey(text(arguments, "issue")))
        project_id = self._route_target(text(arguments, "project_id"))
        if issue.project_id == project_id:
            msg = f"issue {issue.key} is already in project {project_id}"
            raise ToolDeniedError(msg)
        owner = sme_id(TrackerScope(TrackerScopeKind.PROJECT, project_id))
        moved = await self._context.tracker.move_to_project(issue.key, project_id)
        origin = f"project `{issue.project_id}`" if issue.project_id else "no project"
        note = (
            f"**Routed** by `{self._context.agent_id}` from {origin} to project "
            f"`{project_id}`, owned by `{owner}`\n\n{text(arguments, 'reason')}"
        )
        comment = await self._context.tracker.comment(issue.key, note)
        self._wake_owner(issue.key, project_id, "Routed", owner=owner)
        return render({"issue": moved, "comment": comment, "owner": owner})

    def _route_target(self, target: str) -> str:
        """Resolve the project `route_issue` names to one the SME may route into.

        Args:
            target: A project id, the agent id of its SME, such as `project-<id>`, or the
                id of a manifest scope that reports to it; ids match case-insensitively.

        Returns:
            The project id, as the SME's route projects spell it.

        Raises:
            ToolDeniedError: If the target names none of the SME's route projects. The
                message lists them.
        """
        routable = self._context.route_projects
        by_id = {project.casefold(): project for project in routable}
        candidates = [target]
        tracker = sme_tracker(AgentId(target))
        if tracker is not None and tracker.kind is TrackerScopeKind.PROJECT:
            candidates.append(tracker.id)
        candidates.extend(
            scope.tracker.id
            for scope in self._context.manifest.scopes
            if scope.id.casefold() == target.casefold()
            and scope.tracker.kind is TrackerScopeKind.PROJECT
        )
        for candidate in candidates:
            found = by_id.get(candidate.casefold())
            if found is not None:
                return found
        kind = "area projects" if self._context.hub else "child projects"
        if not routable:
            msg = f"project {target} is not one of this SME's {kind}: it has none"
            raise ToolDeniedError(msg)
        listed = ", ".join(sorted(routable)[:MAX_ROUTE_CHOICES])
        more = len(routable) - MAX_ROUTE_CHOICES
        tail = f" and {more} more" if more > 0 else ""
        msg = f"project {target} is not one of this SME's {kind}; route to one of: {listed}{tail}"
        raise ToolDeniedError(msg)

    async def _attach_link(self, arguments: Arguments) -> str:
        """Attach a link to an issue.

        Args:
            arguments: `issue`, `url` and `title`.

        Returns:
            A confirmation.
        """
        key = await self._issue_key(arguments)
        await self._context.tracker.attach_link(
            key, text(arguments, "url"), text(arguments, "title")
        )
        return render({"attached": key})

    async def _check_create_issue(self, arguments: Arguments) -> None:
        """Refuse an issue outside the SME's scope, unestimated, without priority or unplaced.

        Args:
            arguments: `estimate` and `priority`, and optionally `project_id`, `team`,
                `milestone_id`, `status`, `triage` and `blocks`.
        """
        await self._filing(arguments)

    async def _filing(self, arguments: Arguments) -> _Filing:
        """Resolve where a standalone issue is filed, its estimate, milestone and priority.

        Args:
            arguments: `estimate` and `priority`, and optionally `project_id`, `team`,
                `milestone_id`, `status`, `triage` and `blocks`.

        Returns:
            The filing.

        Raises:
            ToolDeniedError: If the call names both a status and triage.
        """
        project_id, team = await self._own_project_team(arguments)
        estimate = _issue_estimate(arguments)
        priority = _issue_priority(arguments)
        if "status" in arguments and flag(arguments, "triage", default=False):
            msg = "name a status or pass triage true, not both"
            raise ToolDeniedError(msg)
        milestone_id = await self._filing_milestone(
            project_id, optional_text(arguments, "milestone_id")
        )
        blocks = await self._blocked(arguments)
        return _Filing(project_id, team, estimate, milestone_id, priority, blocks)

    async def _blocked(self, arguments: Arguments) -> tuple[IssueKey, ...]:
        """Resolve the issues a new issue blocks, under the scope rules of `relate_issues`.

        Args:
            arguments: Optionally `blocks`.

        Returns:
            Each blocked issue's key as the tracker spells it, once, in order; none when
            `blocks` is absent or empty.
        """
        if not arguments.get("blocks"):
            return ()
        keys = [(await self._issue(IssueKey(key))).key for key in strings(arguments, "blocks")]
        return tuple(dict.fromkeys(keys))

    async def _filing_milestone(self, project_id: str | None, named: str | None) -> str | None:
        """Resolve the project milestone a standalone issue goes into.

        Args:
            project_id: The project, or None for a team-level issue.
            named: The milestone the SME named, or None to take the project's only open one.

        Returns:
            The named milestone, else the project's only open milestone, or None when
            the issue has no project or the project has no open milestone.

        Raises:
            ToolDeniedError: If a milestone is named for a team-level issue or is not one
                of the project's, or none is named and the project has several open.
        """
        if project_id is None:
            if named is not None:
                msg = "a team-level issue has no project, so omit milestone_id"
                raise ToolDeniedError(msg)
            return None
        milestones = await self._context.tracker.list_milestones(project_id)
        open_milestones = [milestone for milestone in milestones if not milestone.completed]
        if named is not None:
            if named not in {milestone.milestone_id for milestone in milestones}:
                listing = _milestone_list(open_milestones) or "none open"
                msg = (
                    f"milestone {named} is not one of project {project_id}'s milestones; "
                    f"pass milestone_id as one of {listing}"
                )
                raise ToolDeniedError(msg)
            return named
        if len(open_milestones) > 1:
            msg = (
                f"project {project_id} has several open milestones; pass milestone_id as "
                f"one of {_milestone_list(open_milestones)}"
            )
            raise ToolDeniedError(msg)
        return open_milestones[0].milestone_id if open_milestones else None

    async def _own_project_team(self, arguments: Arguments) -> tuple[str | None, str]:
        """Resolve the project and team a standalone issue is filed in.

        Args:
            arguments: Optionally `project_id` and `team`.

        Returns:
            The project's ID, or None for a team hub's team-level issue, and the team key
            to file in.

        Raises:
            ToolDeniedError: If the project is outside the SME's tracker scope, or the team
                is not one of the project's, or none is named and the project has several,
                or no project is named by an SME that is not a team hub.
        """
        project_id = optional_text(arguments, "project_id")
        team = optional_text(arguments, "team")
        if project_id is None:
            return None, self._team_level(team)
        if not await self._context.reaches_project(project_id):
            hint = (
                "it is a team key, so omit project_id to file a team-level issue"
                if self._names_own_team(project_id)
                else (
                    "file the issue in your own project and move it with "
                    "propose_restructure, or ask the hub SME"
                )
            )
            msg = f"project {project_id} is not one of this SME's projects; {hint}"
            raise ToolDeniedError(msg)
        teams = (await self._project(project_id)).team_keys
        if team is None:
            own = self._context.own_team
            if own is not None and own in teams:
                return project_id, own
            if len(teams) != 1:
                msg = f"project {project_id} has teams {_ids(teams)}; name one with team"
                raise ToolDeniedError(msg)
            team = next(iter(teams))
        elif team not in teams:
            msg = f"team {team} is not one of project {project_id}'s teams {_ids(teams)}"
            raise ToolDeniedError(msg)
        return project_id, team

    def _names_own_team(self, name: str) -> bool:
        """Tell whether a name is the team hub SME's own team key.

        Args:
            name: The name, such as a `project_id` argument.

        Returns:
            True for a team hub naming its team, in any case.
        """
        own = self._context.own_team
        return own is not None and own.casefold() == name.casefold()

    def _team_level(self, team: str | None) -> str:
        """Resolve the team a team-level issue with no project is filed in.

        Args:
            team: The named team, or None for the SME's own.

        Returns:
            The team hub's own team key.

        Raises:
            ToolDeniedError: If the SME is not a team hub, or names another team.
        """
        own = self._context.own_team
        if own is None:
            msg = "name the project to file the issue in with project_id"
            raise ToolDeniedError(msg)
        if team is not None and team.casefold() != own.casefold():
            msg = f"team {team} is not this SME's team {own}"
            raise ToolDeniedError(msg)
        return own

    async def _create_issue(self, arguments: Arguments) -> str:
        """File a standalone issue in a project or, for a team hub, its team.

        An issue with no status named lands in the team's first unstarted status, such
        as Todo, rather than the team's default, which is often Triage; `triage` files it
        into triage instead. Bypasses and QA findings file into triage on their own paths.

        Args:
            arguments: `title`, `estimate` and `priority`, and optionally `project_id`,
                `body`, `milestone_id`, `status`, `triage`, `blocks` and `team`.

        Returns:
            The created issue, with its estimate, milestone and the issues it blocks.
        """
        filing = await self._filing(arguments)
        status = optional_text(arguments, "status")
        triage = flag(arguments, "triage", default=False)
        draft = IssueDraft(
            team_key=filing.team,
            title=text(arguments, "title"),
            body=optional_text(arguments, "body") or "",
            priority=filing.priority,
            triage=triage,
            project_id=filing.project_id,
            estimate=filing.estimate,
            milestone_id=filing.milestone_id,
            status=status,
        )
        tracker = self._context.tracker
        created = await tracker.create_issue(draft)
        todo = StatusCategory.UNSTARTED
        if status is None and not triage and created.status.category is not todo:
            created = await tracker.set_status(created.key, todo)
        await self._adopt(created.key)
        for blocked in filing.blocks:
            await tracker.relate_issues(created.key, blocked, RelationKind.BLOCKS)
        self._wake_owner(created.key, filing.project_id, "Filed")
        return render(
            {
                "issue": created,
                "estimate": filing.estimate,
                "milestone_id": filing.milestone_id,
                "blocks": list(filing.blocks),
            }
        )

    async def _check_create_sub_issue(self, arguments: Arguments) -> None:
        """Refuse filing an unestimated sub-issue.

        Args:
            arguments: `estimate`.
        """
        _issue_estimate(arguments)

    async def _create_sub_issue(self, arguments: Arguments) -> str:
        """File a sub-issue under an issue.

        Args:
            arguments: `issue`, `title` and `estimate`, and optionally `body`, `priority`
                and `project_id`.

        Returns:
            The created sub-issue, with its estimate.
        """
        estimate = _issue_estimate(arguments)
        parent = await self._issue(IssueKey(text(arguments, "issue")))
        created = await self._file_issue(parent, arguments, under=True, estimate=estimate)
        return render({"issue": created, "estimate": estimate})

    async def _check_file_follow_up(self, arguments: Arguments) -> None:
        """Refuse filing an unestimated follow-up, or one with no milestone where one is due.

        Args:
            arguments: `issue` and `estimate`, and optionally `project_id` and
                `milestone_id`.
        """
        _issue_estimate(arguments)
        origin = await self._issue(IssueKey(text(arguments, "issue")))
        await self._filing_milestone(
            await self._landing_project(origin, arguments),
            optional_text(arguments, "milestone_id"),
        )

    async def _file_follow_up(self, arguments: Arguments) -> str:
        """File a follow-up issue and relate it to the issue it came from.

        Args:
            arguments: `issue`, `title` and `estimate`, and optionally `body`, `priority`,
                `project_id`, `milestone_id`, `status` and `relation`.

        Returns:
            The created follow-up, its estimate and milestone, and how it relates to its
            origin.
        """
        estimate = _issue_estimate(arguments)
        origin = await self._issue(IssueKey(text(arguments, "issue")))
        relation = (
            _link_kind(arguments, "relation")
            if "relation" in arguments
            else RelationKind.RELATES_TO
        )
        follow_up = await self._file_issue(
            origin, arguments, under=False, estimate=estimate, placed=True
        )
        await self._context.tracker.relate_issues(follow_up.key, origin.key, relation)
        return render(
            {
                "issue": follow_up,
                "estimate": estimate,
                "milestone_id": follow_up.milestone_id,
                "relation": relation,
                "origin": origin.key,
            }
        )

    async def _relate_issues(self, arguments: Arguments) -> str:
        """Relate two issues the SME may touch.

        Args:
            arguments: `issue`, `target` and `kind`.

        Returns:
            A confirmation.
        """
        issue = await self._issue_key(arguments)
        target = (await self._issue(IssueKey(text(arguments, "target")))).key
        kind = _link_kind(arguments, "kind")
        await self._context.tracker.relate_issues(issue, target, kind)
        return render({"issue": issue, "kind": kind, "target": target})

    @staticmethod
    def _allow(decision: PlanningDecision) -> None:
        """Turn a planning refusal into a denial.

        Args:
            decision: The planning policy's decision.

        Raises:
            ToolDeniedError: If the decision refuses, with its reason.
        """
        if not decision.allowed:
            msg = f"the planning policy refuses this: {decision.reason}"
            raise ToolDeniedError(msg)

    @property
    def _planning(self) -> PlanningPolicy:
        """The planning policy the planning tools are gated by."""
        return self._context.planning_policy

    async def _planned_issue(self, key: IssueKey) -> Issue:
        """Fetch an issue for a planning tool, which is not held to the SME's own scope.

        Args:
            key: The issue's key.

        Returns:
            The issue.

        Raises:
            IssueNotFoundError: If the tracker has no issue with that key.
        """
        try:
            issue = await self._context.tracker.get_issue(key)
        except KeyError:
            msg = f"issue {key} does not exist in the tracker"
            raise IssueNotFoundError(msg) from None
        return issue

    async def _plan_move(self, key: IssueKey, project_id: str | None = None) -> Issue:
        """Check the planning policy allows touching an issue, or moving it to a project.

        Args:
            key: The issue's key.
            project_id: The project it would move to, or None to leave it where it is.

        Returns:
            The issue.

        Raises:
            ToolDeniedError: If its team is not opted in, the SME's autonomy is below
                propose, or its project or the target is marked `omni:off`.
        """
        issue = await self._planned_issue(key)
        projects = (issue.project_id,) if project_id is None else (issue.project_id, project_id)
        self._allow(self._planning.move(self._context.autonomy, issue.team_key, projects))
        return issue

    async def _project(self, project_id: str) -> TrackerProject:
        """Find a project on the tracker.

        Args:
            project_id: The project's ID.

        Returns:
            The project.

        Raises:
            IssueNotFoundError: If the tracker lists no such project.
        """
        for project in await self._context.tracker.list_projects():
            if project.project_id == project_id:
                return project
        msg = f"project {project_id} does not exist in the tracker"
        raise IssueNotFoundError(msg)

    def _moved_note(self, verb: str, issue: Issue, arguments: Arguments) -> str:
        """Write the note a planning move posts on the moved issue.

        Args:
            verb: What the move was, such as "Filed".
            issue: The issue before the move.
            arguments: `project_id`, and optionally `milestone_id` and `reason`.

        Returns:
            The note, as Markdown.
        """
        origin = f"project `{issue.project_id}`" if issue.project_id else "no project"
        target = f"project `{text(arguments, 'project_id')}`"
        milestone_id = optional_text(arguments, "milestone_id")
        if milestone_id is not None:
            target = f"{target}, milestone `{milestone_id}`"
        note = f"**{verb}** by `{self._context.agent_id}` from {origin} into {target}"
        reason = optional_text(arguments, "reason")
        return note if reason is None else f"{note}\n\n{reason}"

    async def _check_search(self, arguments: Arguments) -> None:
        """Refuse a search of a team that is not opted in.

        Args:
            arguments: `team` and `query`.
        """
        self._allow(self._planning.search(text(arguments, "team")))

    async def _search_issues(self, arguments: Arguments) -> str:
        """Search a team's issues.

        Args:
            arguments: `team` and `query`.

        Returns:
            The matching issues, best match first.

        Raises:
            IssueNotFoundError: If the tracker has no such team.
        """
        team = text(arguments, "team")
        try:
            found = await self._context.tracker.search_issues(team, text(arguments, "query"))
        except KeyError:
            msg = f"team {team} does not exist in the tracker"
            raise IssueNotFoundError(msg) from None
        return render(list(found))

    async def _check_file(self, arguments: Arguments) -> None:
        """Refuse filing an issue the planning policy does not allow to move.

        Args:
            arguments: `issue` and `project_id`.
        """
        await self._plan_move(IssueKey(text(arguments, "issue")), text(arguments, "project_id"))

    async def _file_into_project(self, arguments: Arguments) -> str:
        """Move an issue into a project and milestone, and say so on the issue.

        Args:
            arguments: `issue`, `project_id`, and optionally `milestone_id` and `reason`.

        Returns:
            The moved issue and the posted note.

        Raises:
            ToolDeniedError: If the issue is already in the project and no milestone is
                named.
        """
        issue = await self._planned_issue(IssueKey(text(arguments, "issue")))
        project_id = text(arguments, "project_id")
        milestone_id = optional_text(arguments, "milestone_id")
        if issue.project_id == project_id and milestone_id is None:
            msg = f"issue {issue.key} is already in project {project_id}"
            raise ToolDeniedError(msg)
        tracker = self._context.tracker
        moved = await tracker.move_to_project(issue.key, project_id, milestone_id=milestone_id)
        note = self._moved_note("Filed", issue, arguments)
        comment = await tracker.comment(issue.key, note)
        self._wake_owner(issue.key, project_id, "Filed")
        return render({"issue": moved, "milestone_id": milestone_id, "comment": comment})

    async def _check_decompose(self, arguments: Arguments) -> None:
        """Refuse splitting an issue the planning policy does not allow to touch.

        Args:
            arguments: `issue` and `sub_issues`.
        """
        parent = await self._plan_move(IssueKey(text(arguments, "issue")))
        _sub_issue_drafts(arguments, parent)

    async def _decompose(self, arguments: Arguments) -> str:
        """File sub-issues under an issue and list them on it.

        Args:
            arguments: `issue` and `sub_issues`.

        Returns:
            The created sub-issues and the posted note.
        """
        parent = await self._planned_issue(IssueKey(text(arguments, "issue")))
        tracker = self._context.tracker
        created: list[Issue] = []
        for draft in _sub_issue_drafts(arguments, parent):
            child = await tracker.create_issue(draft)
            await self._adopt(child.key)
            created.append(child)
        listing = "\n".join(f"- {child.key}: {child.title}" for child in created)
        note = (
            f"**Decomposed** by `{self._context.agent_id}` into {len(created)} "
            f"sub-issue(s)\n\n{listing}"
        )
        comment = await tracker.comment(parent.key, note)
        return render({"sub_issues": created, "comment": comment})

    @staticmethod
    def _project_teams(arguments: Arguments, issue: Issue) -> tuple[str, ...]:
        """Read the teams a new project belongs to.

        Args:
            arguments: Optionally `team_keys`.
            issue: The issue the project is created for.

        Returns:
            The named teams, or the issue's team.
        """
        return strings(arguments, "team_keys") if "team_keys" in arguments else (issue.team_key,)

    async def _check_create_project(self, arguments: Arguments) -> None:
        """Refuse creating a project in a team the planning policy does not allow.

        Args:
            arguments: `issue`, `name`, and optionally `team_keys`.
        """
        issue = await self._plan_move(IssueKey(text(arguments, "issue")))
        text(arguments, "name")
        for team in self._project_teams(arguments, issue):
            self._allow(
                self._planning.create(self._context.autonomy, team, TrackerScopeKind.PROJECT)
            )

    async def _create_project(self, arguments: Arguments) -> str:
        """Create a project and say so on the issue it is created for.

        Args:
            arguments: `issue`, `name`, and optionally `description`, `team_keys` and
                `initiative_id`.

        Returns:
            The created project and the posted note.

        Raises:
            IssueNotFoundError: If the tracker has no such team or initiative.
        """
        issue = await self._planned_issue(IssueKey(text(arguments, "issue")))
        draft = ProjectDraft(
            name=text(arguments, "name"),
            team_keys=self._project_teams(arguments, issue),
            description=optional_text(arguments, "description") or "",
            initiative_id=optional_text(arguments, "initiative_id"),
        )
        try:
            project = await self._context.tracker.create_project(draft)
        except KeyError as error:
            msg = f"the tracker has no team or initiative {error}"
            raise IssueNotFoundError(msg) from None
        note = (
            f"**Created project** `{project.project_id}` ({project.name}) by "
            f"`{self._context.agent_id}` in {_ids(draft.team_keys)}"
        )
        if draft.initiative_id is not None:
            note = f"{note}, under initiative `{draft.initiative_id}`"
        comment = await self._context.tracker.comment(issue.key, note)
        return render({"project": project, "comment": comment})

    async def _check_link_initiative(self, arguments: Arguments) -> None:
        """Refuse linking a project the planning policy does not allow to change.

        Args:
            arguments: `issue`, `project_id`, and `initiative_id` or `initiative_name`.

        Raises:
            ValueError: If neither or both of `initiative_id` and `initiative_name` are
                given.
            ToolDeniedError: If the project belongs to no team.
        """
        await self._plan_move(IssueKey(text(arguments, "issue")))
        existing = optional_text(arguments, "initiative_id")
        if (existing is None) == (optional_text(arguments, "initiative_name") is None):
            msg = "give exactly one of initiative_id and initiative_name"
            raise ValueError(msg)
        project = await self._project(text(arguments, "project_id"))
        if not project.team_keys:
            msg = f"project {project.project_id} belongs to no team"
            raise ToolDeniedError(msg)
        autonomy = self._context.autonomy
        for team in sorted(project.team_keys):
            self._allow(self._planning.move(autonomy, team, (project.project_id,)))
            if existing is None:
                self._allow(self._planning.create(autonomy, team, TrackerScopeKind.INITIATIVE))
        lead = optional_text(arguments, "initiative_lead_team")
        if lead is not None:
            if existing is not None:
                msg = (
                    "initiative_lead_team applies only to a new initiative; "
                    "use set_initiative_lead_team for an existing one"
                )
                raise ValueError(msg)
            self._allow(self._planning.create(autonomy, lead, TrackerScopeKind.INITIATIVE))

    async def _initiative(self, arguments: Arguments) -> tuple[TrackerInitiative, bool]:
        """Find the named initiative, or create the new one.

        Args:
            arguments: `initiative_id`, or `initiative_name` and optionally
                `initiative_description` and `initiative_lead_team`.

        Returns:
            The initiative, and whether it was created.

        Raises:
            IssueNotFoundError: If the tracker lists no initiative with that ID.
        """
        tracker = self._context.tracker
        initiative_id = optional_text(arguments, "initiative_id")
        if initiative_id is None:
            created = await tracker.create_initiative(
                text(arguments, "initiative_name"),
                description=optional_text(arguments, "initiative_description") or "",
                lead_team_key=optional_text(arguments, "initiative_lead_team"),
            )
            return created, True
        return await self._listed_initiative(initiative_id), False

    async def _listed_initiative(self, initiative_id: str) -> TrackerInitiative:
        """Find an initiative the tracker lists, top level or nested.

        Args:
            initiative_id: The initiative.

        Returns:
            The initiative.

        Raises:
            IssueNotFoundError: If the tracker lists no initiative with that ID.
        """
        for initiative in await self._context.tracker.list_initiatives():
            if initiative.initiative_id == initiative_id:
                return initiative
        msg = f"initiative {initiative_id} does not exist in the tracker"
        raise IssueNotFoundError(msg)

    async def _check_initiative_lead_team(self, arguments: Arguments) -> None:
        """Refuse a lead team change the planning policy does not allow, or that changes nothing.

        Both the team giving up the lead and the team taking it must be ones the SME may
        create an initiative in.

        Args:
            arguments: `issue`, `initiative_id`, and optionally `lead_team`.

        Raises:
            ToolDeniedError: If the policy refuses a team, or the lead would not change.
        """
        await self._plan_move(IssueKey(text(arguments, "issue")))
        initiative = await self._listed_initiative(text(arguments, "initiative_id"))
        lead = optional_text(arguments, "lead_team")
        if lead == initiative.lead_team_key:
            led = "a workspace initiative" if lead is None else f"led by {lead}"
            msg = f"initiative {initiative.initiative_id} is already {led}"
            raise ToolDeniedError(msg)
        autonomy = self._context.autonomy
        teams = {team for team in (lead, initiative.lead_team_key) if team is not None}
        for team in sorted(teams):
            self._allow(self._planning.create(autonomy, team, TrackerScopeKind.INITIATIVE))

    async def _set_initiative_lead_team(self, arguments: Arguments) -> str:
        """Set or clear an initiative's lead team and say so on the issue it is done for.

        Args:
            arguments: `issue`, `initiative_id`, and optionally `lead_team`.

        Returns:
            The initiative after the change and the posted note.
        """
        issue = await self._planned_issue(IssueKey(text(arguments, "issue")))
        tracker = self._context.tracker
        lead = optional_text(arguments, "lead_team")
        try:
            initiative = await tracker.set_initiative_lead_team(
                text(arguments, "initiative_id"), lead
            )
        except KeyError as error:
            msg = f"no such initiative or team: {error}"
            raise IssueNotFoundError(msg) from None
        led = "a workspace initiative" if lead is None else f"led by team `{lead}`"
        note = (
            f"**Lead team** of initiative `{initiative.initiative_id}` ({initiative.name}) "
            f"set to {led} by `{self._context.agent_id}`"
        )
        comment = await tracker.comment(issue.key, note)
        return render({"initiative": initiative, "comment": comment})

    async def _link_initiative(self, arguments: Arguments) -> str:
        """Put a project under an initiative and say so on the issue it is done for.

        Args:
            arguments: `issue`, `project_id`, and `initiative_id` or `initiative_name`
                with optionally `initiative_description`.

        Returns:
            The project after the link, the initiative and the posted note.
        """
        issue = await self._planned_issue(IssueKey(text(arguments, "issue")))
        project = await self._project(text(arguments, "project_id"))
        initiative, created = await self._initiative(arguments)
        tracker = self._context.tracker
        linked = await tracker.update_project(
            project.project_id, initiative_id=initiative.initiative_id
        )
        kind = "new initiative" if created else "initiative"
        note = (
            f"**Linked** project `{project.project_id}` ({project.name}) to {kind} "
            f"`{initiative.initiative_id}` ({initiative.name}) by `{self._context.agent_id}`"
        )
        comment = await tracker.comment(issue.key, note)
        return render({"project": linked, "initiative": initiative, "comment": comment})

    async def _check_mark_duplicate(self, arguments: Arguments) -> None:
        """Refuse marking a duplicate the planning policy does not allow to touch.

        Args:
            arguments: `issue` and `original`.

        Raises:
            ValueError: If the issue and the original are the same issue.
        """
        duplicate = await self._plan_move(IssueKey(text(arguments, "issue")))
        original = await self._plan_move(IssueKey(text(arguments, "original")))
        if duplicate.key == original.key:
            msg = f"issue {duplicate.key} cannot duplicate itself"
            raise ValueError(msg)

    async def _mark_duplicate(self, arguments: Arguments) -> str:
        """Relate a duplicate to its original, point to the original, then cancel it.

        The duplicate is never deleted or archived. A tracker that closes a duplicate on
        the relation already cancelled it, so it is not moved again.

        Args:
            arguments: `issue`, `original`, and optionally `reason`.

        Returns:
            The cancelled duplicate, its original and the posted note.
        """
        tracker = self._context.tracker
        duplicate = await self._planned_issue(IssueKey(text(arguments, "issue")))
        original = await self._planned_issue(IssueKey(text(arguments, "original")))
        await tracker.relate_issues(duplicate.key, original.key, RelationKind.DUPLICATE_OF)
        note = (
            f"**Duplicate** of {original.key}, marked by `{self._context.agent_id}`. "
            f"Follow {original.key} instead; this issue is cancelled, not deleted."
        )
        reason = optional_text(arguments, "reason")
        if reason is not None:
            note = f"{note}\n\n{reason}"
        comment = await tracker.comment(duplicate.key, note)
        current = await tracker.get_issue(duplicate.key)
        if current.status.category is not StatusCategory.CANCELLED:
            current = await tracker.set_status(duplicate.key, StatusCategory.CANCELLED)
        return render({"issue": current, "duplicate_of": original.key, "comment": comment})

    async def _check_pull(self, arguments: Arguments) -> None:
        """Refuse pulling in any issue the planning policy does not allow to move.

        Args:
            arguments: `project_id` and `issues`.
        """
        project_id = text(arguments, "project_id")
        for key in strings(arguments, "issues"):
            await self._plan_move(IssueKey(key), project_id)

    async def _pull_into_project(self, arguments: Arguments) -> str:
        """Move issues into a project and milestone, and say so on each.

        Args:
            arguments: `project_id`, `issues`, and optionally `milestone_id` and `reason`.

        Returns:
            The moved issues and the keys of those already there, which are left alone.
        """
        tracker = self._context.tracker
        project_id = text(arguments, "project_id")
        milestone_id = optional_text(arguments, "milestone_id")
        moved: list[Issue] = []
        skipped: list[IssueKey] = []
        for key in dict.fromkeys(strings(arguments, "issues")):
            issue = await self._planned_issue(IssueKey(key))
            if issue.project_id == project_id and milestone_id is None:
                skipped.append(issue.key)
                continue
            moved.append(
                await tracker.move_to_project(issue.key, project_id, milestone_id=milestone_id)
            )
            await tracker.comment(issue.key, self._moved_note("Pulled", issue, arguments))
            self._wake_owner(issue.key, project_id, "Pulled")
        return render({"moved": moved, "already_there": skipped})

    async def _check_edit(self, arguments: Arguments) -> None:
        """Refuse an edit the planning policy does not allow, or one that changes nothing.

        Args:
            arguments: `issue`, and the fields to change.
        """
        await self._plan_move(IssueKey(text(arguments, "issue")))
        _IssueEdit.read(arguments)

    async def _edit_issue(self, arguments: Arguments) -> str:
        """Edit an issue and post what changed on it.

        Args:
            arguments: `issue`, and optionally `title`, `body`, `priority`, `labels` and
                `estimate`.

        Returns:
            The edited issue and the posted note.
        """
        key = (await self._planned_issue(IssueKey(text(arguments, "issue")))).key
        edit = _IssueEdit.read(arguments)
        tracker = self._context.tracker
        edited = await tracker.update_issue(
            key,
            title=edit.title,
            body=edit.body,
            priority=edit.priority,
            labels=edit.labels,
            estimate=edit.estimate,
        )
        note = f"**Edited** by `{self._context.agent_id}`: set {'; '.join(edit.changes)}"
        comment = await tracker.comment(key, note)
        return render({"issue": edited, "comment": comment})

    async def _consultation(self, key: IssueKey) -> Consultation | None:
        """Read the latest restructure plan on an issue and what became of it.

        Args:
            key: The origin issue.

        Returns:
            The consultation, or None if the issue has no plan.
        """
        tracker = self._context.tracker
        found = records(await tracker.list_comments(key), await tracker.whoami())
        return consultation(found)

    async def _own_plan(self, key: IssueKey) -> Consultation:
        """Read the latest restructure plan on an issue, which this SME must have proposed.

        Args:
            key: The origin issue.

        Returns:
            The consultation on it.

        Raises:
            ToolDeniedError: If the issue has no plan, or another SME proposed it.
        """
        current = await self._consultation(key)
        if current is None:
            msg = f"{key} has no restructure plan; propose one with propose_restructure"
            raise ToolDeniedError(msg)
        if current.plan.agent != self._context.agent_id:
            plan = current.plan
            msg = f"revision {plan.revision} on {key} was proposed by `{plan.agent}`"
            raise ToolDeniedError(msg)
        return current

    async def _answer(self, key: IssueKey, current: Consultation) -> DecisionAnswer | None:
        """Read the human owner's answer to an escalated plan.

        Args:
            key: The origin issue.
            current: The consultation on the plan.

        Returns:
            The answer, or None if the plan was not escalated or nobody answered yet.
        """
        escalation = current.escalation
        if escalation is None or escalation.comment_id is None:
            return None
        receipt = EscalationReceipt(
            EscalationKind.DECISION, TRACKER_CHANNEL, key, escalation.comment_id
        )
        return await self._notifier().read_answer(receipt)

    async def _check_propose(self, arguments: Arguments) -> None:
        """Refuse a plan whose steps the planning policy or their own tools would refuse.

        Args:
            arguments: `issue`, `summary` and `steps`.
        """
        await self._plan_move(IssueKey(text(arguments, "issue")))
        text(arguments, "summary")
        named: set[str] = set()
        for step in _plan_steps(arguments):
            await self._check_step(step, named)

    async def _check_step(self, step: PlanStep, named: set[str]) -> None:
        """Check one step of a plan with its tool's own check.

        A step that targets a project an earlier step creates is checked on the issues it
        moves, since the project does not exist yet; its tool checks it in full on apply.

        Args:
            step: The step.
            named: The `new:` names of the projects earlier steps create; a
                `create_project` step adds its own.

        Raises:
            ValueError: If the step targets a new project no earlier step creates.
        """
        spec = self._step_tool(step.tool)
        target = step.arguments.get("project_id")
        if isinstance(target, str) and target.startswith(NEW_PROJECT_PREFIX):
            if target not in named:
                msg = f"{target} names no project an earlier create_project step creates"
                raise ValueError(msg)
            for key in _step_issues(step):
                await self._plan_move(key)
        elif spec.check is not None:
            await spec.check(step.arguments)
        if step.tool == "create_project":
            named.add(f"{NEW_PROJECT_PREFIX}{text(step.arguments, 'name')}")

    def _step_tool(self, name: str) -> _Tool:
        """Find the planning tool a plan step names.

        Args:
            name: The tool's name.

        Returns:
            The tool.

        Raises:
            ValueError: If no planning tool a plan may use has that name.
        """
        if name in STEP_TOOLS:
            for spec in self._planning_catalog():
                if spec.name == name:
                    return spec
        msg = f"a plan step's tool must be one of: {', '.join(STEP_TOOLS)}"
        raise ValueError(msg)

    async def _touched(self, step: PlanStep) -> set[str]:
        """Find the existing projects a plan step changes.

        Args:
            step: The step.

        Returns:
            The projects of the issues it moves, splits or cancels, and the project it
            files into or links; none for a new project.
        """
        projects: set[str] = set()
        anchored = step.tool in {"create_project", "link_initiative"}
        for key in () if anchored else _step_issues(step):
            issue = await self._planned_issue(key)
            if issue.project_id:
                projects.add(issue.project_id)
        target = step.arguments.get("project_id")
        if isinstance(target, str) and target and not target.startswith(NEW_PROJECT_PREFIX):
            projects.add(target)
        return projects

    async def _plan_owners(self, steps: Sequence[PlanStep]) -> tuple[str, ...]:
        """Find the other SMEs that own what some plan steps touch.

        Args:
            steps: The steps.

        Returns:
            The owning SMEs' ids, sorted, without this SME.
        """
        projects: set[str] = set()
        initiatives: set[str] = set()
        for step in steps:
            projects |= await self._touched(step)
            initiative_id = step.arguments.get("initiative_id")
            if isinstance(initiative_id, str) and initiative_id:
                initiatives.add(initiative_id)
        return await self._owners(projects, initiatives)

    async def _owners(self, projects: set[str], initiatives: set[str]) -> tuple[str, ...]:
        """Find the other SMEs that own any of some projects, or an initiative over them.

        Args:
            projects: The projects.
            initiatives: The initiatives named outright.

        Returns:
            The owning SMEs' ids, sorted, without this SME.
        """
        scopes = self._context.manifest.scopes
        owners = {
            sme_id(scope.tracker)
            for scope in scopes
            if scope.tracker.kind is TrackerScopeKind.PROJECT and scope.tracker.id in projects
        }
        initiative_kind = TrackerScopeKind.INITIATIVE
        led = {scope.tracker.id for scope in scopes if scope.tracker.kind is initiative_kind}
        if led and projects:
            for initiative in await self._context.tracker.list_initiatives():
                if initiative.project_ids & projects:
                    initiatives.add(initiative.initiative_id)
        owners.update(
            sme_id(TrackerScope(initiative_kind, initiative_id))
            for initiative_id in led & initiatives
        )
        owners.discard(self._context.agent_id)
        return tuple(sorted(owners))

    async def _next_round(self, key: IssueKey, previous: Consultation | None) -> int:
        """Count which round of revisions a new plan on an issue is.

        Args:
            key: The origin issue.
            previous: The consultation on the issue's latest plan, if any.

        Returns:
            The previous plan's round plus one after an objection, its round when it is
            still pending, and 1 otherwise.

        Raises:
            ToolDeniedError: If the latest plan was objected to `MAX_ROUNDS` times in a row,
                or waits on the human owner's answer.
        """
        if previous is None:
            return 1
        plan = previous.plan
        state = previous.state(self._clock())
        if state is ConsultState.OBJECTED:
            if plan.round >= MAX_ROUNDS:
                msg = (
                    f"revision {plan.revision} on {key} is objected to after {plan.round} "
                    "rounds; call escalate_restructure to ask the owner"
                )
                raise ToolDeniedError(msg)
            return plan.round + 1
        if state is ConsultState.ESCALATED:
            if await self._answer(key, previous) is None:
                msg = f"revision {plan.revision} on {key} waits on the owner's answer"
                raise ToolDeniedError(msg)
            return 1
        if state is ConsultState.APPLIED:
            return 1
        return plan.round

    async def _propose_restructure(self, arguments: Arguments) -> str:
        """Post a restructure plan, then apply it or consult the SMEs owning what it touches.

        Args:
            arguments: `issue`, `summary` and `steps`.

        Returns:
            The posted plan and either what was applied or who was consulted until when.
        """
        key = (await self._planned_issue(IssueKey(text(arguments, "issue")))).key
        steps = _plan_steps(arguments)
        previous = await self._consultation(key)
        round_ = await self._next_round(key, previous)
        owners = await self._plan_owners(steps)
        delay = max(self._context.manifest.planning.consult_timeout, self._context.rewake_floor)
        plan = RestructureRecord(
            kind=RecordKind.PLAN,
            revision=1 if previous is None else previous.plan.revision + 1,
            agent=self._context.agent_id,
            round=round_,
            owners=owners,
            due_at=due_time(self._clock(), delay) if owners else None,
            steps=steps,
        )
        note = _plan_note(key, plan, text(arguments, "summary"))
        try:
            comment = await self._context.tracker.comment(key, note)
        except KeyError:
            msg = (
                f"{key} takes no comments, most likely because it is archived, so the plan "
                "cannot be posted on it; anchor the plan on an open issue instead, filing one "
                "for the restructure if none fits"
            )
            raise ToolDeniedError(msg) from None
        if not owners:
            done = await self._run_plan(key, plan)
            return render({"comment": comment, "consulted": [], "applied": done})
        self._consult(key, plan, comment.comment_id, comment.created_at)
        return render({"comment": comment, "consulted": list(owners), "due_at": plan.due_at})

    def _consult(
        self, key: IssueKey, plan: RestructureRecord, comment_id: str, at: datetime
    ) -> None:
        """Queue an advice request to each owner, and this SME's wake when the window closes.

        Args:
            key: The origin issue.
            plan: The plan, with its owners and window.
            comment_id: The comment the plan was posted in.
            at: When it was posted.
        """
        due_at = plan.due_at or at
        for owner in plan.owners:
            self._requests.append(
                Event(
                    event_id=event_key(ADVICE.reason, ADVICE.source, comment_id, owner),
                    agent_id=AgentId(owner),
                    reason=ADVICE.reason,
                    occurred_at=at,
                    subject=(
                        f"Restructure revision {plan.revision} on {key} from "
                        f"`{plan.agent}` touches your project(s). Read its plan on {key}, "
                        "then answer with respond_to_restructure: consent, or object with "
                        f"your reason. Silence until {due_at.isoformat()} counts as consent."
                    ),
                    issue=key,
                    pull_request=None,
                    source=ADVICE.source,
                )
            )
        self._rewakes.append(
            Rewake(
                agent_id=self._context.agent_id,
                due_at=due_at,
                note=(
                    f"The consultation on restructure revision {plan.revision} of {key} "
                    f"closed. Call apply_restructure on {key}; silence counts as consent."
                ),
            )
        )

    async def _run_plan(self, key: IssueKey, plan: RestructureRecord) -> list[str]:
        """Make a plan's writes in order with their tools, and mark the plan applied.

        Args:
            key: The origin issue.
            plan: The plan.

        Returns:
            What each step did.

        Raises:
            Exception: Whatever a step raised, after the plan is marked as applied up to
                that step so it is not run twice.
        """
        created: dict[str, str] = {}
        done: list[str] = []
        for index, step in enumerate(plan.steps, start=1):
            spec = self._step_tool(step.tool)
            try:
                arguments = _bind(step, created)
                if spec.check is not None:
                    await spec.check(arguments)
                output = await spec.run(arguments)
            except Exception as error:
                reason = redact_text(f"step {index} ({step.tool}): {error}", self._context.redactor)
                await self._mark_applied(key, plan, done, reason)
                raise
            if step.tool == "create_project":
                created[f"{NEW_PROJECT_PREFIX}{text(arguments, 'name')}"] = _created_id(output)
            done.append(f"{step.tool}: {output}")
        await self._mark_applied(key, plan, done, "")
        return done

    async def _mark_applied(
        self, key: IssueKey, plan: RestructureRecord, done: Sequence[str], failure: str
    ) -> None:
        """Post that a plan was applied, or applied up to a failed step.

        Args:
            key: The origin issue.
            plan: The plan.
            done: What each step that ran did.
            failure: The step that failed and why, or empty if every step ran.
        """
        record = RestructureRecord(
            RecordKind.APPLIED, plan.revision, self._context.agent_id, reason=failure
        )
        heading = "Restructure partly applied" if failure else "Restructure applied"
        lines = [
            (
                f"**{heading}**: revision {plan.revision} by `{plan.agent}`, "
                f"{len(done)} of {len(plan.steps)} step(s)"
            )
        ]
        if failure:
            lines.extend(["", f"Stopped at {failure}. Propose a new plan for the rest."])
        lines.extend(["", record.render()])
        await self._context.tracker.comment(key, "\n".join(lines))

    async def _respond_to_restructure(self, arguments: Arguments) -> str:
        """Post an owner's consent or objection to a plan, and wake its proposer.

        Args:
            arguments: `issue`, `verdict` and `reason`.

        Returns:
            The posted answer and the SME it wakes.

        Raises:
            ToolDeniedError: If the issue's latest plan does not consult this SME, or was
                already applied or escalated.
        """
        key = (await self._planned_issue(IssueKey(text(arguments, "issue")))).key
        verdict = choice(arguments, "verdict", Verdict)
        reason = text(arguments, "reason")
        me = self._context.agent_id
        current = await self._consultation(key)
        if current is None or me not in current.plan.owners:
            msg = f"no restructure plan on {key} asks `{me}` for advice"
            raise ToolDeniedError(msg)
        plan = current.plan
        state = current.state(self._clock())
        if state in {ConsultState.APPLIED, ConsultState.ESCALATED}:
            msg = f"revision {plan.revision} on {key} was already {state.value}"
            raise ToolDeniedError(msg)
        consent = verdict is Verdict.CONSENT
        record = RestructureRecord(
            RecordKind.VERDICT, plan.revision, me, consent=consent, reason=reason
        )
        verb = "consents to" if consent else "objects to"
        note = f"**`{me}` {verb}** restructure revision {plan.revision} from `{plan.agent}`"
        comment = await self._context.tracker.comment(
            key, f"{note}\n\n{reason}\n\n{record.render()}"
        )
        follow = (
            "apply_restructure once every owner consents or the window closes"
            if consent
            else "revise it with propose_restructure, or call escalate_restructure"
        )
        self._requests.append(
            Event(
                event_id=event_key(
                    WakeReason.ADVICE_REQUESTED, RESTRUCTURE_SOURCE, comment.comment_id
                ),
                agent_id=AgentId(plan.agent),
                reason=WakeReason.ADVICE_REQUESTED,
                occurred_at=comment.created_at,
                subject=(
                    f"`{me}` {verb} restructure revision {plan.revision} on {key}: {reason}. "
                    f"Next: {follow}."
                ),
                issue=key,
                pull_request=None,
                source=RESTRUCTURE_SOURCE,
            )
        )
        return render({"comment": comment, "wakes": plan.agent})

    async def _ready(self, key: IssueKey, current: Consultation) -> None:
        """Refuse to apply a plan its consultation has not cleared.

        Args:
            key: The origin issue.
            current: The consultation on the plan.

        Raises:
            ToolDeniedError: If the plan was applied, is objected to, still waits on an
                owner, or was escalated and the owner has not chosen to apply it.
        """
        plan = current.plan
        state = current.state(self._clock())
        label = f"revision {plan.revision} on {key}"
        if state is ConsultState.APPLIED:
            msg = f"{label} was already applied"
        elif state is ConsultState.OBJECTED:
            objections = "; ".join(f"`{v.agent}`: {v.reason}" for v in current.objections)
            msg = (
                f"{label} is objected to ({objections}); revise it with "
                "propose_restructure, or call escalate_restructure"
            )
        elif state is ConsultState.WAITING:
            due_at = "" if plan.due_at is None else plan.due_at.isoformat()
            msg = f"{label} waits on {_ids(current.awaiting)} until {due_at}"
        elif state is ConsultState.ESCALATED:
            msg = await self._escalated(key, current)
        else:
            return
        if msg:
            raise ToolDeniedError(msg)

    async def _escalated(self, key: IssueKey, current: Consultation) -> str:
        """Read the human owner's answer to an escalated plan.

        Args:
            key: The origin issue.
            current: The consultation on the plan.

        Returns:
            Why the plan may not be applied, or empty if the owner chose to apply it.
        """
        label = f"revision {current.plan.revision} on {key}"
        answer = await self._answer(key, current)
        if answer is None:
            return f"{label} waits on the owner's answer"
        chosen = None if answer.option is None else answer.option.label
        if chosen == APPLY_OPTION:
            return ""
        if chosen == DROP_OPTION:
            return f"the owner chose to drop {label}"
        return (
            f"the owner answered {label} in their own words: {answer.text}. Follow it, such "
            "as by proposing a revision."
        )

    async def _apply_restructure(self, arguments: Arguments) -> str:
        """Apply this SME's pending plan on an issue once its consultation cleared it.

        Args:
            arguments: `issue`.

        Returns:
            The plan's revision and what each step did.
        """
        key = (await self._planned_issue(IssueKey(text(arguments, "issue")))).key
        current = await self._own_plan(key)
        await self._ready(key, current)
        done = await self._run_plan(key, current.plan)
        return render({"revision": current.plan.revision, "applied": done})

    async def _escalate_restructure(self, arguments: Arguments) -> str:
        """Ask the human owner to apply or drop a plan an owning SME objects to.

        Args:
            arguments: `issue`, `recommend` and `reasoning`.

        Returns:
            Where the decision was asked.

        Raises:
            ToolDeniedError: If the plan is not objected to.
        """
        key = (await self._planned_issue(IssueKey(text(arguments, "issue")))).key
        current = await self._own_plan(key)
        plan = current.plan
        state = current.state(self._clock())
        if state is not ConsultState.OBJECTED:
            msg = f"only an objected plan is escalated; revision {plan.revision} is {state.value}"
            raise ToolDeniedError(msg)
        labels = (APPLY_OPTION, DROP_OPTION)
        if choice(arguments, "recommend", Recommendation) is Recommendation.DROP:
            labels = (DROP_OPTION, APPLY_OPTION)
        objections = "; ".join(f"`{v.agent}`: {v.reason}" for v in current.objections)
        request = DecisionRequest(
            issue=key,
            question=(
                f"Restructure revision {plan.revision} on {key} touches projects other SMEs "
                f"own, and they object ({objections}). Apply it as proposed, or drop it?"
            ),
            options=(
                DecisionOption(labels[0], text(arguments, "reasoning"), recommended=True),
                DecisionOption(labels[1]),
            ),
            blocked=f"Restructure revision {plan.revision} on {key}",
            meanwhile="The plan stays unapplied; other work goes on.",
        )
        receipt = await self._notifier().escalate(request)
        await self._watch(key)
        record = RestructureRecord(
            RecordKind.ESCALATED, plan.revision, plan.agent, comment_id=receipt.comment_id
        )
        await self._context.tracker.comment(
            key,
            f"**Restructure escalated**: revision {plan.revision} waits on the owner's "
            f"decision\n\n{record.render()}",
        )
        return render(receipt)

    def _notifier(self) -> Notifier:
        """The notifier the SME escalates through.

        Returns:
            The context's notifier, or one through the tracker with the manifest's queue
            and answerers.
        """
        if self._context.notifier is not None:
            return self._context.notifier
        settings = self._context.manifest.escalation
        return TrackerNotifier(
            self._context.tracker, settings.human_action_queue, settings.answerers
        )

    async def _watch(self, key: IssueKey) -> None:
        """Record an issue as summoned to the SME, so its replies keep waking it.

        Args:
            key: The issue.
        """
        ledger = self._context.ledger
        if ledger is not None:
            await ledger.record(self._context.agent_id, key, self._clock())

    async def _escalate_decision(self, arguments: Arguments) -> str:
        """Ask the owner a decision on an issue.

        Args:
            arguments: `issue`, `question`, `recommended`, `recommended_reasoning`,
                `alternatives`, `blocked` and `meanwhile`.

        Returns:
            Where the decision was asked.
        """
        key = await self._issue_key(arguments)
        recommended = DecisionOption(
            text(arguments, "recommended"),
            text(arguments, "recommended_reasoning"),
            recommended=True,
        )
        alternatives = tuple(DecisionOption(label) for label in strings(arguments, "alternatives"))
        request = DecisionRequest(
            issue=key,
            question=text(arguments, "question"),
            options=(recommended, *alternatives),
            blocked=text(arguments, "blocked"),
            meanwhile=text(arguments, "meanwhile"),
        )
        receipt = await self._notifier().escalate(request)
        await self._watch(key)
        return render(receipt)

    async def _read_decision(self, arguments: Arguments) -> str:
        """Read the owner's answer to a decision.

        Args:
            arguments: `issue` and `comment_id`.

        Returns:
            The answer, or that nobody has answered yet.
        """
        key = await self._issue_key(arguments)
        receipt = EscalationReceipt(
            EscalationKind.DECISION, TRACKER_CHANNEL, key, text(arguments, "comment_id")
        )
        answer = await self._notifier().read_answer(receipt)
        if answer is None:
            return render({"answered": False})
        return render({"answered": True, "answer": answer})

    async def _request_human_action(self, arguments: Arguments) -> str:
        """File a human action that blocks the issues it unblocks.

        Args:
            arguments: `issue`, `title`, `steps`, `why`, and optionally `unblocks`.

        Returns:
            The filed human-action issue.
        """
        origin = await self._issue_key(arguments)
        unblocks = (
            tuple([IssueKey(key) for key in strings(arguments, "unblocks")])
            if "unblocks" in arguments
            else (origin,)
        )
        for key in unblocks:
            await self._issue(key)
        request = HumanActionRequest(
            origin=origin,
            title=text(arguments, "title"),
            steps=strings(arguments, "steps"),
            why=text(arguments, "why"),
            unblocks=unblocks,
        )
        receipt = await self._notifier().escalate(request)
        self._created.append(receipt.issue)
        await self._watch(receipt.issue)
        return render(receipt)

    async def _landing_project(self, origin: Issue, arguments: Arguments) -> str | None:
        """Resolve the project an issue filed from an origin issue lands in.

        Args:
            origin: The issue the new one comes from.
            arguments: Optionally `project_id`.

        Returns:
            The named project, else the origin's, or None when neither is set.

        Raises:
            ToolDeniedError: If a named project is outside the SME's tracker scope.
        """
        project_id = optional_text(arguments, "project_id")
        if project_id is None:
            return origin.project_id
        if not await self._context.reaches_project(project_id):
            msg = f"project {project_id} is not one of this SME's projects"
            raise ToolDeniedError(msg)
        return project_id

    async def _file_issue(
        self,
        origin: Issue,
        arguments: Arguments,
        *,
        under: bool,
        estimate: str | None = None,
        placed: bool = False,
    ) -> Issue:
        """Create an issue in an origin issue's team, and adopt it as summoned.

        Args:
            origin: The issue the new one comes from, already checked to be in reach.
            arguments: `title`, and optionally `body`, `priority`, `project_id`,
                `milestone_id` and `status`.
            under: Whether to file it as the origin's sub-issue.
            estimate: The new issue's T-shirt estimate, or None for none.
            placed: Whether it must go into a milestone as `create_issue` places one: the
                named one, else the project's only open one, refusing when there are
                several to pick from.

        Returns:
            The created issue.

        Raises:
            ToolDeniedError: If a named project is outside the SME's tracker scope, or a
                named milestone is not one of the project's, or a placed issue names none
                where the project has several open.
        """
        project_id = await self._landing_project(origin, arguments)
        named = optional_text(arguments, "milestone_id")
        milestone_id = (
            await self._filing_milestone(project_id, named)
            if placed
            else await self._named_milestone(project_id, named)
        )
        priority = (
            choice(arguments, "priority", IssuePriority)
            if "priority" in arguments
            else IssuePriority.NONE
        )
        draft = IssueDraft(
            team_key=origin.team_key,
            title=text(arguments, "title"),
            body=optional_text(arguments, "body") or "",
            priority=priority,
            project_id=project_id,
            estimate=estimate,
            parent=origin.key if under else None,
            milestone_id=milestone_id,
            status=optional_text(arguments, "status"),
        )
        created = await self._context.tracker.create_issue(draft)
        await self._adopt(created.key)
        self._wake_owner(created.key, project_id, "Filed")
        return created

    async def _named_milestone(self, project_id: str | None, named: str | None) -> str | None:
        """Check that a milestone named for a new issue is one of its project's.

        Args:
            project_id: The project the issue lands in, or None for none.
            named: The milestone the SME named, or None for none.

        Returns:
            The named milestone, or None when none is named.

        Raises:
            ToolDeniedError: If the issue has no project or the milestone is not one of
                the project's.
        """
        if named is None:
            return None
        if project_id is None:
            msg = "the issue lands in no project, so omit milestone_id"
            raise ToolDeniedError(msg)
        milestones = await self._context.tracker.list_milestones(project_id)
        if named not in {milestone.milestone_id for milestone in milestones}:
            listing = _milestone_list(m for m in milestones if not m.completed) or "none open"
            msg = (
                f"milestone {named} is not one of project {project_id}'s milestones; "
                f"pass milestone_id as one of {listing}"
            )
            raise ToolDeniedError(msg)
        return named

    def _wake_owner(
        self, key: IssueKey, project_id: str | None, verb: str, *, owner: AgentId | None = None
    ) -> None:
        """Queue a wake for the SME of the project an issue was just filed or moved into.

        The project's SME is the one a manifest scope names for it, unless the caller
        knows it, as `route_issue` does for the live SMEs it routes to. Nothing is queued
        when the project has no SME or it is this SME.

        Args:
            key: The issue.
            project_id: The project it now sits in, or None for none.
            verb: What put it there, such as "Filed".
            owner: The project's SME when the caller knows it, else None to look it up.
        """
        if project_id is None:
            return
        if owner is None:
            owners = [
                sme_id(scope.tracker)
                for scope in self._context.manifest.scopes
                if scope.tracker.kind is TrackerScopeKind.PROJECT and scope.tracker.id == project_id
            ]
            if not owners:
                return
            owner = owners[0]
        me = self._context.agent_id
        if owner == me:
            return
        at = self._clock()
        self._requests.append(
            Event(
                event_id=event_key(
                    WakeReason.ISSUE_ENTERED_SCOPE, FILED_SOURCE, key, owner, at.isoformat()
                ),
                agent_id=owner,
                reason=WakeReason.ISSUE_ENTERED_SCOPE,
                occurred_at=at,
                subject=(
                    f"{verb} {key} into your project `{project_id}` by `{me}`. Read it and "
                    "take it on, or route it on if it is not yours."
                ),
                issue=key,
                pull_request=None,
                source=FILED_SOURCE,
            )
        )

    async def _adopt(self, key: IssueKey) -> None:
        """Note an issue the SME created, so it may touch it now and in later turns.

        Args:
            key: The created issue.
        """
        self._created.append(key)
        ledger = self._context.ledger
        if ledger is not None:
            await ledger.record(self._context.agent_id, key, self._clock())

    async def _list_milestones(self, arguments: Arguments) -> str:
        """List a project's milestones.

        Args:
            arguments: `project_id`.

        Returns:
            Each milestone's id, name, target date and whether it is completed.

        Raises:
            ToolDeniedError: If the project is outside the SME's tracker scope.
        """
        project_id = text(arguments, "project_id")
        if not await self._context.reaches_documents(project_id):
            msg = f"project {project_id} is outside this SME's tracker scope"
            raise ToolDeniedError(msg)
        milestones = await self._context.tracker.list_milestones(project_id)
        return render(
            [
                {
                    "milestone_id": milestone.milestone_id,
                    "name": milestone.name,
                    "target_date": milestone.target_date,
                    "completed": milestone.completed,
                }
                for milestone in milestones
            ]
        )

    async def _list_documents(self, arguments: Arguments) -> str:
        """Read a project's documents.

        Args:
            arguments: `project_id`.

        Returns:
            The documents, with their content.

        Raises:
            ToolDeniedError: If the project is outside the SME's tracker scope.
        """
        project_id = text(arguments, "project_id")
        if not await self._context.reaches_documents(project_id):
            msg = f"project {project_id} is outside this SME's tracker scope"
            raise ToolDeniedError(msg)
        return render(await self._context.tracker.list_documents(project_id))

    def _repo(self, arguments: Arguments) -> RepoAccess:
        """Look up the repository a call names.

        Args:
            arguments: The call's arguments, with `repo`.

        Returns:
            The repository's access.

        Raises:
            MissingRepoAccessError: If the GitHub App cannot reach the repository.
        """
        name = text(arguments, "repo")
        try:
            return self._context.repo(name)
        except KeyError:
            raise MissingRepoAccessError(name) from None

    async def _report_missing(self, repo: str, arguments: Arguments) -> str:
        """Report a repository the GitHub App cannot reach, once per ticket.

        The report goes on the issue the call names, or else on the turn's ticket, when
        the SME may touch it.

        Args:
            repo: The repository, as `owner/name`.
            arguments: The refused call's arguments.

        Returns:
            The structured result for the model, naming what the App needs and where the
            missing access was reported.
        """
        named = arguments.get("issue")
        key = (
            IssueKey(named)
            if isinstance(named, str) and named
            else next(iter(self._context.tickets), None)
        )
        reported: IssueKey | None = None
        if key is not None:
            try:
                await self._issue(key)
                marker = (key, repo.casefold())
                if marker not in self._missing and not already_reported(
                    repo, await self._context.tracker.list_comments(key)
                ):
                    await self._context.tracker.comment(
                        key, comment_body(repo, self._context.app_slug)
                    )
                self._missing.add(marker)
                reported = key
            except Exception:  # noqa: BLE001
                reported = None
        return render(
            {
                "missing_access": MissingAccess(
                    repo=repo, needs=needs(repo, self._context.app_slug), reported_on=reported
                ),
                "next": "Carry on with the parts of the task that do not need this repository.",
            }
        )

    async def _pull_request(self, arguments: Arguments) -> tuple[RepoAccess, PullRequest]:
        """Fetch the pull request a call names.

        Args:
            arguments: The call's arguments, with `repo` and `number`.

        Returns:
            The repository's access and the pull request.
        """
        access = self._repo(arguments)
        return access, await access.forge.get_pull_request(integer(arguments, "number"))

    async def _get_pull_request(self, arguments: Arguments) -> str:
        """Read a pull request.

        Args:
            arguments: `repo` and `number`.

        Returns:
            The pull request.
        """
        _, pull_request = await self._pull_request(arguments)
        return render(pull_request)

    async def _list_reviews(self, arguments: Arguments) -> str:
        """Read a pull request's reviews.

        Args:
            arguments: `repo` and `number`.

        Returns:
            The reviews, oldest first.
        """
        access = self._repo(arguments)
        return render(await access.forge.list_reviews(integer(arguments, "number")))

    async def _list_checks(self, arguments: Arguments) -> str:
        """Read the checks on a pull request's head.

        Args:
            arguments: `repo` and `number`.

        Returns:
            The head commit, its combined check state and each check.
        """
        access, pull_request = await self._pull_request(arguments)
        checks = await access.forge.list_checks(pull_request.head_sha)
        return render(
            {"sha": pull_request.head_sha, "state": combine_checks(checks), "checks": checks}
        )

    async def _read_check_log(self, arguments: Arguments) -> str:
        """Read a filtered, bounded account of why a check on a pull request's head failed.

        Args:
            arguments: `repo`, `number` and `check`.

        Returns:
            The check's conclusion, summary, flagged lines and log excerpt, with a note
            when its log could not be read. Secrets are masked in all of them before the
            SME sees them, since it may quote them in pull requests and tickets.

        Raises:
            ToolDeniedError: If no check of that name ran on the head, or the forge gave
                no identifier to read it by.
        """
        access, pull_request = await self._pull_request(arguments)
        name = text(arguments, "check")
        check_ids = [
            run.check_id
            for run in await access.forge.list_checks(pull_request.head_sha)
            if run.name == name and run.check_id is not None
        ]
        if not check_ids:
            msg = f"no readable check named {name!r} ran on {pull_request.head_sha}"
            raise ToolDeniedError(msg)
        report = await access.forge.check_report(check_ids[-1])
        known = self._context.redactor
        excerpt = None if report.log is None else filter_log(report.log)
        summary = filter_log(report.summary, max_lines=40, context=40).lines
        return render(
            {
                "sha": pull_request.head_sha,
                "check": report.name,
                "conclusion": report.conclusion,
                "title": redact_text(report.title, known),
                "summary": [redact_text(line, known) for line in summary],
                "annotations": [
                    replace(annotation, message=redact_text(annotation.message, known))
                    for annotation in report.annotations
                ],
                "log": None
                if excerpt is None
                else [redact_text(line, known) for line in excerpt.lines],
                "log_lines": None if excerpt is None else excerpt.total_lines,
                "log_matched_errors": None if excerpt is None else excerpt.matched,
                "log_truncated": None if excerpt is None else excerpt.truncated,
                "note": (
                    "the log could not be read; work from the summary and annotations"
                    if excerpt is None
                    else None
                ),
            }
        )

    async def _list_review_threads(self, arguments: Arguments) -> str:
        """Read a pull request's inline review threads.

        Args:
            arguments: `repo` and `number`.

        Returns:
            The threads.
        """
        access = self._repo(arguments)
        return render(await access.forge.list_review_threads(integer(arguments, "number")))

    async def _thread(self, arguments: Arguments) -> tuple[RepoAccess, PullRequest, str]:
        """Find a review thread a call names, and check it is on the named pull request.

        Args:
            arguments: `repo`, `number` and `thread_id`.

        Returns:
            The repository's access, the pull request and the thread's id.

        Raises:
            ToolDeniedError: If the pull request has no such thread.
        """
        access, pull_request = await self._pull_request(arguments)
        thread_id = text(arguments, "thread_id")
        threads = await access.forge.list_review_threads(pull_request.number)
        if all(thread.thread_id != thread_id for thread in threads):
            msg = f"pull request #{pull_request.number} has no review thread {thread_id}"
            raise ToolDeniedError(msg)
        return access, pull_request, thread_id

    async def _reply_to_review_thread(self, arguments: Arguments) -> str:
        """Reply in a review thread.

        Args:
            arguments: `repo`, `number`, `thread_id` and `body`.

        Returns:
            The thread replied in.
        """
        access, _, thread_id = await self._thread(arguments)
        await access.forge.reply_to_review_thread(thread_id, _forge_text(arguments, "body"))
        return render({"replied": thread_id})

    async def _resolve_review_thread(self, arguments: Arguments) -> str:
        """Resolve a review thread on the SME's own pull request.

        Args:
            arguments: `repo`, `number` and `thread_id`.

        Returns:
            The thread resolved.
        """
        access, pull_request, thread_id = await self._thread(arguments)
        self._own_open(access, pull_request, "resolve its review threads")
        await access.forge.resolve_review_thread(thread_id)
        return render({"resolved": thread_id})

    async def _comment_on_pull_request(self, arguments: Arguments) -> str:
        """Post a comment on a pull request.

        Args:
            arguments: `repo`, `number` and `body`.

        Returns:
            A confirmation.
        """
        access = self._repo(arguments)
        number = integer(arguments, "number")
        await access.forge.comment_on_pull_request(number, _forge_text(arguments, "body"))
        return render({"commented": number})

    async def _review_pull_request(self, arguments: Arguments) -> str:
        """Leave a review comment.

        Args:
            arguments: `repo`, `number` and `body`.

        Returns:
            The review.
        """
        access = self._repo(arguments)
        review = await access.forge.submit_review(
            integer(arguments, "number"), _forge_text(arguments, "body"), event="COMMENT"
        )
        return render(review)

    async def _sign_off(self, arguments: Arguments) -> str:
        """Give or withhold sign-off as a review that carries a sign-off record.

        The record names the SME's scopes that own a changed path and the pull request's
        head. The forge refuses an approval or change request on a pull request its own
        identity opened, so there the verdict is a comment review and lives only in the
        record.

        With `issue`, the verdict is also posted there. The issue must be in the SME's
        tracker scope or be named by the pull request's title or head branch, and is
        checked before anything is written.

        Args:
            arguments: `repo`, `number`, `approve`, `body` and optionally `issue`.

        Returns:
            The review, and the tracker comment if one was posted.

        Raises:
            ToolDeniedError: If none of the SME's scopes owns a path the pull request
                changes, or the issue is neither in scope nor named by the pull request.
        """
        access, pull_request = await self._pull_request(arguments)
        approve = flag(arguments, "approve", default=False)
        body = _forge_text(arguments, "body")
        repo = text(arguments, "repo")
        files = await access.forge.list_files(pull_request.number)
        split = ownership(self._context.manifest, repo, files, self._scopes)
        if not split.own:
            msg = (
                f"scopes {_ids(scope.id for scope in self._scopes)} own none of the paths "
                f"pull request #{pull_request.number} changes in {repo}"
            )
            raise ToolDeniedError(msg)
        issue = optional_text(arguments, "issue")
        key = None if issue is None else await self._verdict_issue(IssueKey(issue), pull_request)
        record = SignoffRecord(
            scopes=tuple(sorted(split.own)),
            sha=pull_request.head_sha,
            approve=approve,
            agent=self._context.agent_id,
        )
        own_pull_request = pull_request.author.actor_id == access.identity.actor_id
        event: ReviewVerdict = "APPROVE" if approve else "REQUEST_CHANGES"
        review = await access.forge.submit_review(
            pull_request.number,
            f"{body.rstrip()}\n\n{record.render()}",
            event="COMMENT" if own_pull_request else event,
        )
        if key is None:
            return render(review)
        verdict = "Signed off" if approve else "Changes requested"
        lines = [
            f"**{verdict}** by `{self._context.agent_id}` for scopes {_ids(record.scopes)}",
            f"Pull request: {pull_request.url}",
            f"Head: `{record.sha}`",
            "",
            body,
        ]
        comment = await self._context.tracker.comment(key, "\n".join(lines))
        return render({"review": review, "comment": comment})

    async def _verdict_issue(self, key: IssueKey, pull_request: PullRequest) -> IssueKey:
        """Check that a sign-off verdict may be posted on an issue.

        Args:
            key: The issue named in the call.
            pull_request: The pull request being signed off.

        Returns:
            The issue's key.

        Raises:
            ToolDeniedError: If the issue is neither in the SME's tracker scope nor named
                by the pull request's title or head branch.
        """
        if names_issue(pull_request, key):
            return key
        return (await self._issue(key)).key

    async def _create_branch(self, arguments: Arguments) -> str:
        """Create a branch in its own worktree.

        Args:
            arguments: `repo`, `branch` and optionally `base`.

        Returns:
            The branch and its worktree's path.
        """
        access = self._repo(arguments)
        branch = text(arguments, "branch")
        path = await access.workspace.create_worktree(
            worktree_path(access.worktrees, branch),
            branch,
            base=optional_text(arguments, "base"),
        )
        return render({"branch": branch, "worktree": str(path)})

    async def _push_branch(self, arguments: Arguments) -> str:
        """Commit a branch's worktree, verify the commit and push it.

        A worktree with nothing new to commit is verified and pushed at its current
        commit, so a push refused by the gate can be retried.

        Args:
            arguments: `repo`, `branch`, `message`, and optionally `number` and `issue`.

        Returns:
            The branch, the pushed commit and the evidence, if any was gathered.
        """
        access = self._repo(arguments)
        repo = text(arguments, "repo")
        branch = text(arguments, "branch")
        issue = optional_text(arguments, "issue")
        if "number" in arguments:
            self._within_repair_cap(repo, integer(arguments, "number"))
        await self._branch_within_repair_cap(access, repo, branch)
        if issue is not None:
            await self._issue(IssueKey(issue))
        path = await self._attached(access, branch)
        try:
            sha = await access.workspace.commit(path, text(arguments, "message"))
        except ValueError:
            sha = await access.workspace.head(path)
        paths = await access.workspace.changed_paths(path, None)
        split = self._claim(repo, paths, cross_scope=flag(arguments, "cross_scope", default=False))
        verified = await self._verify(
            "push_branch",
            _Change(
                repo=repo,
                access=access,
                worktree=path,
                base=None,
                worktree_sha=sha,
                head_sha=sha,
            ),
            paths,
        )
        await access.workspace.push(path, branch)
        evidence = verified.evidence
        if evidence is not None:
            if "number" in arguments:
                await access.forge.comment_on_pull_request(integer(arguments, "number"), evidence)
            if issue is not None:
                await self._context.tracker.comment(IssueKey(issue), evidence)
        requested: list[str] = []
        if "number" in arguments and split.others:
            pull_request = await access.forge.get_pull_request(integer(arguments, "number"))
            requested = await self._ask_signers(
                _Ask(
                    repo=repo,
                    pull_request=pull_request,
                    sha=sha,
                    scopes=split.others,
                    issue=None if issue is None else IssueKey(issue),
                )
            )
        return render(
            {
                "branch": branch,
                "sha": sha,
                "evidence": evidence,
                "signoffs_needed": sorted(split.others),
                "signoffs_requested": requested,
                "merge": self._merge_outlook(split.others),
            }
        )

    async def _open_pull_request(self, arguments: Arguments) -> str:
        """Verify a branch's worktree, then open a pull request linked to its issue.

        The body carries the evidence and names the issue, and the issue gets a link back
        to the pull request. A subagent working on the branch is linked to it too. A keyed
        title whose first word is lowercase is capitalised first, when the house rules key it.

        Args:
            arguments: `repo`, `issue`, `title`, `body`, `head`, `base` and optionally
                `draft`.

        Returns:
            The opened pull request, and why the back-link failed if it did.

        Raises:
            ToolDeniedError: If the title or body breaks the repository's house rules,
                the body with the evidence appended is too long for the forge, or the
                branch changes paths the SME may not change.
        """
        access = self._repo(arguments)
        repo = text(arguments, "repo")
        linked_issue = await self._issue(IssueKey(text(arguments, "issue")))
        issue = linked_issue.key
        head = text(arguments, "head")
        base = text(arguments, "base")
        conventions = self._context.manifest.merge_conventions(repo)
        title = conventions.normalised_title(_forge_text(arguments, "title"), issue)
        body = _forge_text(arguments, "body")
        self._meet_house_rules(repo, PullRequestDraft(title, body, head, base), issue)
        path = await self._attached(access, head)
        sha = await access.workspace.head(path)
        paths = await access.workspace.changed_paths(path, base)
        split = self._claim(repo, paths, cross_scope=flag(arguments, "cross_scope", default=False))
        verified = await self._verify(
            "open_pull_request",
            _Change(
                repo=repo,
                access=access,
                worktree=path,
                base=base,
                worktree_sha=sha,
                head_sha=sha,
            ),
            paths,
        )
        evidence = verified.evidence
        if evidence is not None:
            body = f"{body.rstrip()}\n\n{evidence}"
        body = link_issue(body, linked_issue)
        if len(body) > PR_BODY_LIMIT:
            msg = (
                f"the body with its evidence is {len(body)} characters, "
                f"over the forge's limit of {PR_BODY_LIMIT}"
            )
            raise ToolDeniedError(msg)
        linked = await open_linked_pull_request(
            access.forge,
            self._context.tracker,
            linked_issue,
            PullRequestDraft(
                title=title,
                body=body,
                head_ref=head,
                base_ref=base,
                draft=flag(arguments, "draft", default=True),
            ),
        )
        opened = linked.pull_request
        if access.subagents is not None:
            await access.subagents.link_pull_request(head, opened.number, opened.url)
        if evidence is not None:
            await self._context.tracker.comment(issue, evidence)
        requested = await self._ask_signers(
            _Ask(repo=repo, pull_request=opened, sha=sha, scopes=split.others, issue=issue)
        )
        return render(
            {
                "pull_request": opened,
                "back_link_error": linked.back_link_error,
                "signoffs_needed": sorted(split.others),
                "signoffs_requested": requested,
                "merge": self._merge_outlook(split.others),
            }
        )

    def _meet_house_rules(self, repo: str, draft: PullRequestDraft, issue: IssueKey) -> None:
        """Refuse a pull request title or body that breaks the repository's house rules.

        Args:
            repo: The repository, as `owner/name`.
            draft: The title, body and branches to check.
            issue: The issue the pull request works on.

        Raises:
            ToolDeniedError: If any house rule is broken, naming each one.
        """
        conventions = self._context.manifest.merge_conventions(repo)
        problems = conventions.house_rule_problems(draft, issue)
        if problems:
            msg = f"{repo}'s house rules are not met: " + "; ".join(problems)
            raise ToolDeniedError(msg)

    async def _edit_pull_request(self, arguments: Arguments) -> str:
        """Change the title or body of the SME's own open pull request.

        A new keyed title whose first word is lowercase is capitalised first, when the
        house rules key it.

        Args:
            arguments: `repo`, `number`, `issue` and at least one of `title` and `body`.

        Returns:
            The pull request afterwards.

        Raises:
            ToolDeniedError: If neither a title nor a body is given, the pull request is
                not the SME's own and open, the result breaks the repository's house
                rules, or the body is too long for the forge.
        """
        title = _optional_forge_text(arguments, "title")
        body = _optional_forge_text(arguments, "body")
        if title is None and body is None:
            msg = "give a title, a body or both"
            raise ToolDeniedError(msg)
        access, pull_request = await self._pull_request(arguments)
        repo = text(arguments, "repo")
        self._own_open(access, pull_request, "be edited")
        files = await access.forge.list_files(pull_request.number)
        if not ownership(self._context.manifest, repo, files, self._scopes).own:
            msg = (
                f"pull request #{pull_request.number} changes no path this SME's scopes "
                "own, so it is another SME's"
            )
            raise ToolDeniedError(msg)
        linked_issue = await self._issue(IssueKey(text(arguments, "issue")))
        if title is not None:
            conventions = self._context.manifest.merge_conventions(repo)
            title = conventions.normalised_title(title, linked_issue.key)
        if body is not None:
            body = link_issue(body, linked_issue)
            if len(body) > PR_BODY_LIMIT:
                msg = (
                    f"the body is {len(body)} characters, over the forge's limit of {PR_BODY_LIMIT}"
                )
                raise ToolDeniedError(msg)
        self._meet_house_rules(
            repo,
            PullRequestDraft(
                title=pull_request.title if title is None else title,
                body=pull_request.body if body is None else body,
                head_ref=pull_request.head_ref,
                base_ref=pull_request.base_ref,
            ),
            linked_issue.key,
        )
        edited = await access.forge.update_pull_request(pull_request.number, title=title, body=body)
        return render({"pull_request": edited})

    async def _request_review(self, arguments: Arguments) -> str:
        """Ask people to review a pull request.

        Args:
            arguments: `repo`, `number` and `reviewers`.

        Returns:
            The pull request and who was asked.
        """
        access = self._repo(arguments)
        number = integer(arguments, "number")
        reviewers = strings(arguments, "reviewers")
        await access.forge.request_review(number, reviewers)
        return render({"number": number, "requested": reviewers})

    async def _mark_ready_for_review(self, arguments: Arguments) -> str:
        """Take the SME's own draft pull request out of draft.

        Args:
            arguments: `repo` and `number`.

        Returns:
            The pull request's number and whether it was a draft before the call.

        Raises:
            ToolDeniedError: If the pull request is not open, or is not the SME's own:
                opened by another author, from a fork, or changing no path the SME's
                scopes own.
        """
        access, pull_request = await self._pull_request(arguments)
        repo = text(arguments, "repo")
        if pull_request.author.actor_id != access.identity.actor_id or pull_request.is_fork:
            msg = f"only pull requests opened by {access.identity.name} may be marked ready"
            raise ToolDeniedError(msg)
        if pull_request.state is not PullRequestState.OPEN:
            msg = f"pull request #{pull_request.number} is {pull_request.state}, not open"
            raise ToolDeniedError(msg)
        files = await access.forge.list_files(pull_request.number)
        if not ownership(self._context.manifest, repo, files, self._scopes).own:
            msg = (
                f"pull request #{pull_request.number} changes no path this SME's scopes "
                "own, so it is another SME's"
            )
            raise ToolDeniedError(msg)
        was_draft = pull_request.draft
        if was_draft:
            await access.forge.mark_ready_for_review(pull_request.number)
        return render({"ready": pull_request.number, "was_draft": was_draft})

    def _own_open(self, access: RepoAccess, pull_request: PullRequest, action: str) -> None:
        """Refuse to repair a pull request that is not the SME's own and open.

        Args:
            access: The repository's access.
            pull_request: The pull request.
            action: What the SME tried, for the refusal.

        Raises:
            ToolDeniedError: If another author opened it, it comes from a fork, or it is
                not open.
        """
        if pull_request.author.actor_id != access.identity.actor_id or pull_request.is_fork:
            msg = f"only pull requests opened by {access.identity.name} may {action}"
            raise ToolDeniedError(msg)
        if pull_request.state is not PullRequestState.OPEN:
            msg = f"pull request #{pull_request.number} is {pull_request.state}, not open"
            raise ToolDeniedError(msg)

    def _within_repair_cap(self, repo: str, number: int) -> None:
        """Refuse another repair on a pull request whose capped repairs passed the cap.

        Args:
            repo: The repository, as `owner/name`.
            number: The pull request number.

        Raises:
            ToolDeniedError: If the pull request is over the repair attempt cap.
        """
        key = (repo.casefold(), number)
        attempts = self._context.exhausted_repairs.get(key)
        if attempts is None:
            return
        if key in self._context.escalated_repairs:
            msg = (
                f"{repo}#{number} is past the repair attempt cap ({attempts} attempts) and "
                "was already escalated; leave it for a person and do not escalate it again"
            )
            raise ToolDeniedError(msg)
        msg = (
            f"{repo}#{number} reached the repair attempt cap after {attempts} attempts; "
            "stop repairing it and escalate on its tracker issue with comment_on_issue"
        )
        raise ToolDeniedError(msg)

    async def _branch_within_repair_cap(self, access: RepoAccess, repo: str, branch: str) -> None:
        """Refuse a push to the head branch of a pull request past the repair attempt cap.

        The pull request is found from the branch, so leaving out `number` does not get
        around the cap.

        Args:
            access: The repository's access.
            repo: The repository, as `owner/name`.
            branch: The branch to be pushed.

        Raises:
            ToolDeniedError: If the branch is the head of a pull request past the cap.
        """
        for capped_repo, number in self._context.exhausted_repairs:
            if capped_repo != repo.casefold():
                continue
            pull_request = await access.forge.get_pull_request(number)
            if pull_request.head_ref == branch:
                self._within_repair_cap(repo, number)

    async def _head_worktree(self, access: RepoAccess, pull_request: PullRequest) -> Path:
        """Find or make the worktree on a pull request's head branch, brought up to it.

        Args:
            access: The repository's access.
            pull_request: The pull request.

        Returns:
            The worktree's directory.
        """
        path = await self._attached(access, pull_request.head_ref)
        return await access.workspace.checkout_worktree(path, pull_request.head_ref)

    @staticmethod
    def _at_head(pull_request: PullRequest, sha: str) -> None:
        """Refuse to rebase a worktree that is not at the pull request's head.

        A rebase of anything else would replace commits on the branch that the worktree
        never had, such as a reviewer's suggestion, even under a lease.

        Args:
            pull_request: The pull request.
            sha: The commit the worktree is at, or the rebase started from.

        Raises:
            ToolDeniedError: If it is not the pull request's head.
        """
        if sha != pull_request.head_sha:
            msg = (
                f"the worktree for {pull_request.head_ref} is at {sha}, but pull request "
                f"#{pull_request.number}'s head is {pull_request.head_sha}; bring the "
                "worktree to the head first (push_branch its own commits, or abort and "
                "start again once it is in step), so no pushed commit is lost"
            )
            raise ToolDeniedError(msg)

    async def _checkout_branch(self, arguments: Arguments) -> str:
        """Give the SME a worktree on its own pull request's head branch.

        Args:
            arguments: `repo` and `number`.

        Returns:
            The branch and its worktree's path.
        """
        access, pull_request = await self._pull_request(arguments)
        self._own_open(access, pull_request, "be checked out")
        path = await self._head_worktree(access, pull_request)
        return render({"branch": pull_request.head_ref, "worktree": str(path)})

    async def _rebase_branch(self, arguments: Arguments) -> str:
        """Rebase the SME's own pull request onto its base, verify it and replace its head.

        Args:
            arguments: `repo`, `number` and optionally `action`: `start`, `continue` or
                `abort`.

        Returns:
            The conflicts to resolve, the restored commit after an abort, or the new head
            and its evidence once the branch is replaced.
        """
        access, pull_request = await self._pull_request(arguments)
        repo = text(arguments, "repo")
        self._own_open(access, pull_request, "be rebased")
        action = optional_text(arguments, "action") or "start"
        if action == "abort":
            path = self._worktree(access, pull_request.head_ref)
            return render({"aborted": await access.workspace.abort_rebase(path)})
        self._within_repair_cap(repo, pull_request.number)
        outcome: RebaseOutcome
        if action == "continue":
            path = self._worktree(access, pull_request.head_ref)
            outcome = await access.workspace.continue_rebase(path)
        else:
            path = await self._head_worktree(access, pull_request)
            self._at_head(pull_request, await access.workspace.head(path))
            outcome = await access.workspace.rebase(path, pull_request.base_ref)
        self._at_head(pull_request, outcome.started_from)
        if outcome.sha is None:
            return render(
                {
                    "conflicts": outcome.conflicts,
                    "worktree": str(path),
                    "next": "resolve the conflicts in the worktree, then rebase_branch "
                    "with action continue, or abort",
                }
            )
        paths = await access.workspace.changed_paths(path, pull_request.base_ref)
        verified = await self._verify(
            "rebase_branch",
            _Change(
                repo=repo,
                access=access,
                worktree=path,
                base=None,
                worktree_sha=outcome.sha,
                head_sha=outcome.sha,
            ),
            paths,
        )
        await access.workspace.force_push(
            path, pull_request.head_ref, expected_sha=outcome.started_from
        )
        evidence = verified.evidence
        if evidence is not None:
            await access.forge.comment_on_pull_request(pull_request.number, evidence)
        return render(
            {
                "branch": pull_request.head_ref,
                "replaced": outcome.started_from,
                "sha": outcome.sha,
                "evidence": evidence,
            }
        )

    async def _merge_pull_request(self, arguments: Arguments) -> str:
        """Merge the SME's own pull request once Omnissiah's gates and the forge allow it.

        Args:
            arguments: `repo`, `number` and `issue`.

        Returns:
            The merged pull request's number, the commit merged and the method used, and
            the subagent whose worktree the merge released, when one worked on its branch.

        Raises:
            ToolDeniedError: If merging in the repository has stopped, the pull request is
                not the SME's own or is a draft, the issue is outside the SME's tracker
                scope, it changes a path no scope owns or no path the SME's scopes own,
                another owning scope has not signed off its head, a check has not passed, a
                required check is missing, the verification gate is closed for its head,
                or the forge does not report it as mergeable in time.
        """
        repo = text(arguments, "repo")
        access, pull_request = await self._pull_request(arguments)
        await self._require_merging(repo, access)
        await self._require_unconstrained(repo, access, pull_request)
        pull_request = await self._computed(access, pull_request)
        if pull_request.author.actor_id != access.identity.actor_id:
            msg = f"only pull requests opened by {access.identity.name} may be merged"
            raise ToolDeniedError(msg)
        if pull_request.draft:
            msg = f"pull request #{pull_request.number} is a draft; only a ready one merges"
            raise ToolDeniedError(msg)
        issue = await self._issue_key(arguments)
        await self._require_signoffs(repo, access, pull_request)
        checks = await access.forge.list_checks(pull_request.head_sha)
        state = combine_checks(checks)
        if state is not ChecksState.SUCCESS:
            msg = f"checks on {pull_request.head_sha} are {state}, not success"
            raise ToolDeniedError(msg)
        missing = access.required_checks - {check.name for check in checks}
        if missing:
            msg = f"required checks have not run: {', '.join(sorted(missing))}"
            raise ToolDeniedError(msg)
        merge_state = pull_request.merge_state
        if merge_state is not None and merge_state not in MERGEABLE_STATES:
            msg = (
                f"the forge reports pull request #{pull_request.number} as {merge_state}, "
                "not mergeable"
            )
            raise ToolDeniedError(msg)
        path = self._worktree(access, pull_request.head_ref)
        verified = await self._verify(
            "merge_pull_request",
            _Change(
                repo=repo,
                access=access,
                worktree=path,
                base=pull_request.base_ref,
                worktree_sha=await access.workspace.head(path),
                head_sha=pull_request.head_sha,
            ),
            await access.workspace.changed_paths(path, pull_request.base_ref),
        )
        if verified.evidence is not None:
            await access.forge.comment_on_pull_request(pull_request.number, verified.evidence)
        async with self._merge_lock(repo):
            await self._require_merging(repo, access)
            await self._require_unconstrained(repo, access, pull_request)
            method = access.merge.method_for(pull_request)
            await access.forge.merge(
                pull_request.number, method=method, expected_head_sha=pull_request.head_sha
            )
            return render(await self._after_merge(repo, access, pull_request, issue, method))

    async def _after_merge(
        self,
        repo: str,
        access: RepoAccess,
        merged: PullRequest,
        issue: IssueKey,
        method: MergeMethod,
    ) -> dict[str, object]:
        """Do everything a merge sets off, each step whether or not an earlier one failed.

        The rule-suite check runs before the stack is tidied, so a bypass or an unverified
        merge stops the repository before a later step can fail.

        Args:
            repo: The repository as `owner/name`.
            access: The repository's access.
            merged: The pull request as it was merged.
            issue: The issue the merge was for.
            method: How it merged.

        Returns:
            What the merge tool reports: the merge, each step's outcome, and `failed`, each
            step that raised and why, when any did.
        """
        result: dict[str, object] = {
            "merged": merged.number,
            "sha": merged.head_sha,
            "method": method,
        }
        failed: dict[str, str] = {}

        async def step[T](name: str, work: Awaitable[T]) -> T | None:
            """Run one step, recording a failure instead of raising it.

            Args:
                name: The step, as `failed` names it.
                work: The step.

            Returns:
                What the step returned, or None when it raised.
            """
            try:
                return await work
            except Exception as error:  # noqa: BLE001
                failed[name] = f"{type(error).__name__}: {error}"
                return None

        await step(
            "comment",
            self._context.tracker.comment(
                issue,
                f"**Merged** {merged.url} into `{merged.base_ref}` with {method} at "
                f"`{merged.head_sha}`",
            ),
        )
        result["rules"] = await step("rules", self._check_rules(repo, access, merged, issue))
        tidied = await step("tidy", self._tidy_stack(access, merged))
        if tidied is not None:
            result.update(tidied)
        result["woke"] = await step("wake", self._release_waits(repo, merged.number))
        released = await step("release", self._release_merged_subagent(access, merged.head_ref))
        if released is not None:
            result["released"] = released
        if failed:
            result["failed"] = failed
        return result

    def _merge_lock(self, repo: str) -> AbstractAsyncContextManager[None]:
        """Hold a repository's merge lock, so its merges and their checks run one at a time.

        Args:
            repo: The repository as `owner/name`.

        Returns:
            The lock, or a no-op without a merge ledger.
        """
        merges = self._context.merges
        return contextlib.nullcontext() if merges is None else merges.lock(repo)

    async def _require_merging(self, repo: str, access: RepoAccess) -> None:
        """Check that merging in a repository has not stopped.

        A stop for an unverified merge lifts once the forge's rule suites show that merge
        passed, and becomes a bypass stop once they show it bypassed.

        Args:
            repo: The repository as `owner/name`.
            access: The repository's access.

        Raises:
            ToolDeniedError: If a bypass of the forge's rules, or a merge whose rules could
                not be verified, stopped merging there.
        """
        merges = self._context.merges
        halt = None if merges is None else await merges.halted(repo)
        if merges is None or halt is None:
            return
        if halt.kind is HaltKind.UNVERIFIED:
            outcome = await self._reverify(repo, access, halt)
            if outcome is RuleSuiteResult.PASS:
                await merges.clear(repo)
                return
            halt = await merges.halted(repo) or halt
        msg = f"merging in {repo} has stopped until it is cleared: {halt.reason}"
        raise ToolDeniedError(msg)

    async def _require_unconstrained(
        self, repo: str, access: RepoAccess, pull_request: PullRequest
    ) -> None:
        """Check that no active hub constraint forbids merging a pull request.

        Args:
            repo: The repository as `owner/name`.
            access: The repository's access, for its release branches.
            pull_request: The pull request about to merge.

        Raises:
            ToolDeniedError: If a constraint blocks the merge, or the constraint store
                cannot be read, so the merge fails closed.
        """
        store = self._context.constraints
        if store is None:
            return
        try:
            found = await merge_blocks(
                self._context, self._clock, repo, pull_request, access.merge.release_heads
            )
            recorded = {} if not found else {item.id: item for item in await store.constraints()}
        except Exception as error:
            msg = (
                f"the hub's constraints cannot be read ({type(error).__name__}: {error}), so "
                "no merge goes ahead until they can. Comment this on the issue and defer."
            )
            raise ToolDeniedError(msg) from error
        if found:
            raise ToolDeniedError(denial(found, recorded))

    async def _add_constraint(self, arguments: Arguments) -> str:
        """Record a cross-area constraint as the hub.

        Args:
            arguments: `kind`, `reason`, and the rule's fields.

        Returns:
            The recorded constraint.

        Raises:
            ToolDeniedError: If the SME is not the workspace hub.
            ValueError: If the rule's fields are missing or malformed, or the reason is blank.
        """
        store = self._hub_constraints()
        rule = rule_from_arguments(arguments)
        reason = text(arguments, "reason")
        added = await store.add(rule, reason, self._principal())
        self._notes.append(f"recorded constraint {added.id}: {reason}")
        return render(render_constraint(added, self._clock()))

    async def _lift_constraint(self, arguments: Arguments) -> str:
        """Lift a constraint as the hub.

        Args:
            arguments: `constraint`, the constraint's id.

        Returns:
            The lifted constraint.

        Raises:
            ToolDeniedError: If the SME is not the workspace hub, or may not lift it.
            KeyError: If there is no such constraint.
        """
        store = self._hub_constraints()
        constraint_id = text(arguments, "constraint")
        try:
            lifted = await store.lift(constraint_id, self._principal())
        except LiftRefusedError as error:
            raise ToolDeniedError(str(error)) from error
        self._notes.append(f"lifted constraint {lifted.id}: {lifted.reason}")
        return render(render_constraint(lifted, self._clock()))

    async def _list_constraints(self, arguments: Arguments) -> str:
        """List the recorded constraints as the hub.

        Args:
            arguments: `include_inactive`, optionally.

        Returns:
            The constraints, oldest first.

        Raises:
            ToolDeniedError: If the SME is not the workspace hub.
        """
        store = self._hub_constraints()
        everything = flag(arguments, "include_inactive", default=False)
        now = self._clock()
        return render(
            [
                render_constraint(item, now)
                for item in await store.constraints()
                if everything or item.active(now)
            ]
        )

    def _hub_constraints(self) -> ConstraintStore:
        """Return the constraint store, for the workspace hub SME only.

        Returns:
            The store.

        Raises:
            ToolDeniedError: If the SME is not the hub, or no store is configured.
        """
        store = self._context.constraints
        if not self._context.hub or store is None:
            msg = "only the workspace hub SME records, lists and lifts constraints"
            raise ToolDeniedError(msg)
        return store

    def _principal(self) -> Principal:
        """Name the SME as the principal its constraint writes are recorded under.

        Returns:
            The SME, as an agent.
        """
        return Principal(self._context.agent_id, PrincipalKind.AGENT)

    async def _reverify(
        self, repo: str, access: RepoAccess, halt: MergeHalt
    ) -> RuleSuiteResult | None:
        """Read the rule suites of the merge an unverified stop names once more.

        Args:
            repo: The repository as `owner/name`.
            access: The repository's access.
            halt: The unverified stop.

        Returns:
            `pass` when the merge passed, `bypass` when it bypassed and a bypass stop has
            replaced the unverified one, or None while it still cannot be verified.
        """
        try:
            merged = await access.forge.get_pull_request(halt.pull_request)
            sha = halt.merge_sha or merged.merge_commit_sha
            if sha is None:
                return None
            outcome = _judge(await access.forge.rule_suites(halt.base_ref), sha)
            if outcome is RuleSuiteResult.BYPASS:
                await self._report_bypass(repo, merged, halt.issue, sha)
        except Exception:  # noqa: BLE001
            return None
        return outcome if outcome in {RuleSuiteResult.PASS, RuleSuiteResult.BYPASS} else None

    async def _computed(self, access: RepoAccess, pull_request: PullRequest) -> PullRequest:
        """Wait for the forge to compute a pull request's mergeability, if it has not.

        Args:
            access: The repository's access.
            pull_request: The pull request as last read.

        Returns:
            The pull request with its mergeability computed.

        Raises:
            ToolDeniedError: If the forge still has not computed it in time.
        """
        if pull_request.merge_state is not MergeState.UNKNOWN:
            return pull_request
        try:
            return await self._mergeability(access.forge, pull_request.number)
        except TimeoutError as error:
            raise ToolDeniedError(str(error)) from None

    async def _tidy_stack(self, access: RepoAccess, merged: PullRequest) -> dict[str, object]:
        """Retarget pull requests stacked on a merged branch, then delete it if configured.

        The branch is deleted only when the conventions say so, it is not a release
        branch, it lives in the repository, and every stacked pull request was retargeted,
        since deleting a base branch closes the pull requests still based on it.

        Args:
            access: The repository's access.
            merged: The merged pull request.

        Returns:
            `retargeted`, the stacked pull requests moved onto the merged one's base,
            `deleted`, the branch deleted or None, and `stuck`, the stacked pull requests
            that could not be retargeted, when there are any.
        """
        conventions = access.merge
        stacked = await access.forge.list_pull_requests(base_ref=merged.head_ref)
        retargeted: list[int] = []
        stuck: dict[int, str] = {}
        for child in stacked:
            try:
                await access.forge.retarget(child.number, merged.base_ref)
            except Exception as error:  # noqa: BLE001
                stuck[child.number] = type(error).__name__
            else:
                retargeted.append(child.number)
        deletable = (
            conventions.delete_branch
            and not stuck
            and not merged.is_fork
            and merged.head_ref not in conventions.release_heads
        )
        if deletable:
            await access.forge.delete_branch(merged.head_ref)
        tidied: dict[str, object] = {
            "retargeted": retargeted,
            "deleted": merged.head_ref if deletable else None,
        }
        if stuck:
            tidied["stuck"] = stuck
        return tidied

    async def _check_rules(
        self, repo: str, access: RepoAccess, merged: PullRequest, issue: IssueKey
    ) -> str:
        """Check the forge's rule suites for a merge, and stop merging unless they passed.

        A bypass files an urgent issue in the triage of the issue's team and stops every
        SME merging in the repository until a person clears it. A merge whose rules cannot
        be verified, because the forge refuses to show its rule suites, does not report
        the merge commit, records no suite for it in time or reports a result other than
        pass, also stops merging there, until a later merge attempt reads a pass for it.

        Args:
            repo: The repository as `owner/name`.
            access: The repository's access.
            merged: The pull request as it was merged.
            issue: The issue told about the merge.

        Returns:
            `pass` or `bypass` as the forge judged the merge, or `unverified`.
        """
        sha: str | None = None
        try:
            sha = (await access.forge.get_pull_request(merged.number)).merge_commit_sha
            if sha is None:
                why = "the forge did not report the merge commit"
                return await self._unverified(repo, merged, issue, None, why)
            outcome = await self._recorded(access, merged.base_ref, sha)
        except Exception as error:  # noqa: BLE001
            why = f"the forge refused: {type(error).__name__}: {error}"
            return await self._unverified(repo, merged, issue, sha, why)
        if outcome is None:
            why = f"no rule suite recorded `{sha}` after {sum(RULE_SUITE_DELAYS_SECONDS):g}s"
            return await self._unverified(repo, merged, issue, sha, why)
        if outcome is RuleSuiteResult.BYPASS:
            await self._report_bypass(repo, merged, issue, sha)
            return outcome.value
        if outcome is not RuleSuiteResult.PASS:
            why = f"the forge judged `{sha}` {outcome.value}"
            return await self._unverified(repo, merged, issue, sha, why)
        return outcome.value

    async def _recorded(
        self, access: RepoAccess, base_ref: str, sha: str
    ) -> RuleSuiteResult | None:
        """Read a merge's rule-suite outcome, waiting a bounded time for the forge to record it.

        Args:
            access: The repository's access.
            base_ref: The branch the merge landed on.
            sha: The merge commit.

        Returns:
            The outcome, or None when no suite names the merge commit by the last read.
        """
        outcome = _judge(await access.forge.rule_suites(base_ref), sha)
        for delay in RULE_SUITE_DELAYS_SECONDS:
            if outcome is not None:
                break
            await self._sleep(delay)
            outcome = _judge(await access.forge.rule_suites(base_ref), sha)
        return outcome

    async def _unverified(
        self, repo: str, merged: PullRequest, issue: IssueKey, sha: str | None, why: str
    ) -> str:
        """Stop merging in a repository whose last merge's rules could not be verified.

        Args:
            repo: The repository as `owner/name`.
            merged: The merged pull request.
            issue: The issue told about the merge.
            sha: The merge commit, or None when the forge did not report it.
            why: Why the check could not be made.

        Returns:
            `unverified`.
        """
        reason = f"Omnissiah could not verify the forge's rules held for {merged.url}: {why}"
        merges = self._context.merges
        if merges is not None:
            await merges.halt(
                repo,
                MergeHalt(
                    kind=HaltKind.UNVERIFIED,
                    reason=reason,
                    base_ref=merged.base_ref,
                    pull_request=merged.number,
                    issue=issue,
                    merge_sha=sha,
                ),
            )
        await self._context.tracker.comment(
            issue,
            f"**Unverified merge**: {reason}. Merging in {repo} is stopped until the forge's "
            "rule suites show it passed. Check the repository's rule insights.",
        )
        return "unverified"

    async def _report_bypass(
        self, repo: str, merged: PullRequest, issue: IssueKey, sha: str
    ) -> None:
        """File an issue about a merge that bypassed the forge's rules and stop merging.

        Args:
            repo: The repository as `owner/name`.
            merged: The merged pull request.
            issue: The issue told about the merge.
            sha: The merge commit.
        """
        reason = f"the merge of {merged.url} at `{sha}` bypassed the forge's rules"
        origin = await self._issue(issue)
        filed = await self._context.tracker.create_issue(
            IssueDraft(
                team_key=origin.team_key,
                title=f"Merge of {repo}#{merged.number} bypassed the forge's rules",
                body=(
                    f"The forge records {reason}. A merge by Omnissiah must never bypass "
                    f"branch rules, so every SME stopped merging in {repo} until a person "
                    "finds out why and clears the stop."
                ),
                priority=IssuePriority.URGENT,
                project_id=origin.project_id,
                triage=True,
            )
        )
        self._created.append(filed.key)
        merges = self._context.merges
        if merges is not None:
            await merges.halt(
                repo,
                MergeHalt(
                    kind=HaltKind.BYPASS,
                    reason=f"{reason}; see {filed.key}",
                    base_ref=merged.base_ref,
                    pull_request=merged.number,
                    issue=issue,
                    merge_sha=sha,
                ),
            )
        await self._context.tracker.comment(
            issue, f"**Merging stopped** in {repo}: {reason}. Filed {filed.key}."
        )

    async def _release_waits(self, repo: str, merged: int) -> list[int]:
        """Wake the SMEs whose deferred pull requests waited on one that merged.

        The waits are dropped only once their events are handed on, so a failure in
        between wakes an SME twice rather than never.

        Args:
            repo: The repository as `owner/name`.
            merged: The pull request that merged.

        Returns:
            The deferred pull requests woken.
        """
        merges = self._context.merges
        if merges is None:
            return []
        waits = await merges.waiting_on(repo, merged)
        if not waits:
            return []
        now = self._clock()
        events = [released_event(wait, merged, now) for wait in waits]
        wakes = self._context.wakes
        if wakes is None:
            self._requests.extend(events)
        else:
            await wakes(events)
        await merges.forget(waits)
        return [wait.number for wait in waits]

    async def _merge_context(self, arguments: Arguments) -> str:
        """Gather what deciding whether to merge a pull request needs.

        Args:
            arguments: `repo`, `number`, and optionally `issue`.

        Returns:
            The pull request's mergeability, stack, dependencies, review threads, the
            repository's conventions and merge stop, what argues for waiting, and the open
            pull requests to wait on.
        """
        repo = text(arguments, "repo")
        access, pull_request = await self._pull_request(arguments)
        with contextlib.suppress(ToolDeniedError):
            pull_request = await self._computed(access, pull_request)
        named = optional_text(arguments, "issue")
        issue_body = "" if named is None else (await self._issue(IssueKey(named))).body
        forge = access.forge
        below = await forge.list_pull_requests(head_ref=pull_request.base_ref)
        above = await forge.list_pull_requests(base_ref=pull_request.head_ref)
        dependencies: list[tuple[str, int, str]] = []
        for dependency in merge_dependencies(pull_request.body, issue_body):
            target = repo if dependency.repo is None else dependency.repo
            state = await self._state_of(target, dependency.number)
            dependencies.append((target, dependency.number, state))
        threads = await forge.unresolved_review_threads(pull_request.number)
        merges = self._context.merges
        halted = None if merges is None else await merges.halted(repo)
        blockers: list[str] = []
        waiting_for: list[int] = []
        if halted is not None:
            blockers.append(f"merging in {repo} has stopped: {halted.reason}")
        try:
            constrained = await merge_blocks(
                self._context, self._clock, repo, pull_request, access.merge.release_heads
            )
        except Exception as error:  # noqa: BLE001
            blockers.append(f"the hub's constraints cannot be read: {type(error).__name__}")
        else:
            blockers.extend(
                f"constraint {block.constraint_id}: {block.reason}" for block in constrained
            )
        if pull_request.merge_state is not None and (
            pull_request.merge_state not in MERGEABLE_STATES
        ):
            blockers.append(f"the forge reports it {pull_request.merge_state}")
        for base in below:
            blockers.append(f"stacked on #{base.number}, which has not merged")
            waiting_for.append(base.number)
        for target, number, state in dependencies:
            if state != PullRequestState.MERGED:
                blockers.append(f"must merge after {target}#{number}, which is {state}")
                if target == repo and state == PullRequestState.OPEN:
                    waiting_for.append(number)
        if threads:
            blockers.append(f"{threads} review threads are unresolved")
        pending = await self._pending_signoffs(repo, access, pull_request)
        if pending:
            blockers.append(
                f"sign-off is pending from scopes {_ids(pending)} at {pull_request.head_sha}"
            )
        conventions = access.merge
        return render(
            {
                "pull_request": {
                    "number": pull_request.number,
                    "state": pull_request.state,
                    "draft": pull_request.draft,
                    "base_ref": pull_request.base_ref,
                    "head_ref": pull_request.head_ref,
                    "head_sha": pull_request.head_sha,
                    "merge_state": pull_request.merge_state,
                },
                "stack": {
                    "below": [base.number for base in below],
                    "above": [child.number for child in above],
                    "base_merged": not below,
                },
                "dependencies": [
                    {"repo": target, "number": number, "state": state}
                    for target, number, state in dependencies
                ],
                "unresolved_review_threads": threads,
                "halted": None if halted is None else halted.reason,
                "conventions": {
                    "method": conventions.method_for(pull_request),
                    "release": pull_request.head_ref in conventions.release_heads,
                    "delete_branch": conventions.delete_branch,
                },
                "blockers": blockers,
                "waiting_for": list(dict.fromkeys(waiting_for)),
                "signoffs_pending": sorted(pending),
                "merge": self._merge_outlook(pending),
            }
        )

    async def _state_of(self, repo: str, number: int) -> str:
        """Read the state of a pull request another one depends on.

        Args:
            repo: The repository as `owner/name`.
            number: The pull request number.

        Returns:
            Its state, `missing` when the forge has no such pull request, or `unknown`
            when the repository is out of reach.
        """
        try:
            access = self._context.repo(repo)
        except KeyError:
            return "unknown"
        try:
            return (await access.forge.get_pull_request(number)).state.value
        except KeyError:
            return "missing"

    async def _fetch_own_open(self, arguments: Arguments) -> tuple[RepoAccess, PullRequest]:
        """Fetch the SME's own open pull request a call names.

        Args:
            arguments: The call's arguments, with `repo` and `number`.

        Returns:
            The repository's access and the pull request.

        Raises:
            ToolDeniedError: If the pull request is not Omnissiah's or is not open.
        """
        access, pull_request = await self._pull_request(arguments)
        if pull_request.author.actor_id != access.identity.actor_id:
            msg = f"only pull requests opened by {access.identity.name} are yours to decide"
            raise ToolDeniedError(msg)
        if pull_request.state is not PullRequestState.OPEN:
            msg = f"pull request #{pull_request.number} is {pull_request.state}, not open"
            raise ToolDeniedError(msg)
        return access, pull_request

    async def _defer_merge(self, arguments: Arguments) -> str:
        """Hold the SME's own pull request until others merge, and record why.

        Args:
            arguments: `repo`, `number`, `reason`, `waiting_for`, and optionally `issue`.

        Returns:
            The deferred pull request, what it waits on, and whether the wait is durable.

        Raises:
            ToolDeniedError: If it waits on itself or on a pull request that is not open,
                which would never wake it.
        """
        repo = text(arguments, "repo")
        access, pull_request = await self._fetch_own_open(arguments)
        reason = _forge_text(arguments, "reason")
        waiting_for = integers(arguments, "waiting_for")
        if pull_request.number in waiting_for:
            msg = f"pull request #{pull_request.number} cannot wait on itself"
            raise ToolDeniedError(msg)
        for number in waiting_for:
            try:
                state = (await access.forge.get_pull_request(number)).state
            except KeyError:
                msg = f"{repo} has no pull request #{number}"
                raise ToolDeniedError(msg) from None
            if state is not PullRequestState.OPEN:
                msg = f"#{number} is {state}; wait only on open pull requests"
                raise ToolDeniedError(msg)
        named = optional_text(arguments, "issue")
        issue = None if named is None else await self._issue_key({"issue": named})
        after = ", ".join(f"#{number}" for number in waiting_for)
        await access.forge.comment_on_pull_request(
            pull_request.number, f"**Merge deferred** until {after} merge: {reason}"
        )
        if issue is not None:
            await self._context.tracker.comment(
                issue, f"**Merge deferred**: {pull_request.url} waits on {after}. {reason}"
            )
        merges = self._context.merges
        if merges is not None:
            await merges.defer(
                MergeWait(
                    agent_id=self._context.agent_id,
                    repo=repo,
                    number=pull_request.number,
                    waiting_for=waiting_for,
                    reason=reason,
                    deferred_at=self._clock(),
                    issue=issue,
                )
            )
        return render(
            {
                "deferred": pull_request.number,
                "waiting_for": list(waiting_for),
                "rewake": merges is not None,
            }
        )

    async def _decline_merge(self, arguments: Arguments) -> str:
        """Decide not to merge the SME's own pull request, and record why.

        With `superseded_by`, it also closes the pull request with a comment linking the
        open pull request that replaces it.

        Args:
            arguments: `repo`, `number`, `reason`, and optionally `issue` and
                `superseded_by`.

        Returns:
            The declined pull request, and the replacement it was closed for, if any.
        """
        access, pull_request = await self._fetch_own_open(arguments)
        reason = _forge_text(arguments, "reason")
        named = optional_text(arguments, "issue")
        issue = None if named is None else await self._issue_key({"issue": named})
        replacement = None
        if arguments.get("superseded_by") is not None:
            replacement = await self._replacement(access, pull_request, arguments)
        await access.forge.comment_on_pull_request(
            pull_request.number, f"**Merge declined**: {reason}"
        )
        if issue is not None:
            await self._context.tracker.comment(
                issue, f"**Merge declined** for {pull_request.url}: {reason}"
            )
        if replacement is None:
            return render({"declined": pull_request.number})
        await access.forge.comment_on_pull_request(
            pull_request.number,
            f"Superseded by #{replacement.number} ({replacement.url}); closing this one.",
        )
        await access.forge.close_pull_request(pull_request.number)
        return render({"declined": pull_request.number, "closed_for": replacement.number})

    async def _replacement(
        self, access: RepoAccess, pull_request: PullRequest, arguments: Arguments
    ) -> PullRequest:
        """Check that a declined pull request may be closed for the one that supersedes it.

        Args:
            access: The repository's access.
            pull_request: The declined pull request.
            arguments: The call's arguments, with `superseded_by`.

        Returns:
            The open pull request that replaces it.

        Raises:
            ToolDeniedError: If the declined pull request is not the SME's own, open and
                not from a fork, or the replacement is itself, missing or not open.
        """
        self._own_open(access, pull_request, "be closed")
        number = integer(arguments, "superseded_by")
        if number == pull_request.number:
            msg = f"pull request #{number} cannot supersede itself"
            raise ToolDeniedError(msg)
        try:
            replacement = await access.forge.get_pull_request(number)
        except KeyError:
            msg = f"{text(arguments, 'repo')} has no pull request #{number}"
            raise ToolDeniedError(msg) from None
        if replacement.state is not PullRequestState.OPEN:
            msg = f"#{number} is {replacement.state}; only an open pull request supersedes"
            raise ToolDeniedError(msg)
        return replacement

    async def _release_merged_subagent(self, access: RepoAccess, branch: str) -> str | None:
        """Release the worktree of the finished subagent whose branch just merged.

        The GitHub poller drops changes the App made, so a merge done here never reaches
        the release that follows a merged pull request's event. The merge releases the
        worktree itself instead.

        Args:
            access: The repository's access.
            branch: The merged pull request's head branch.

        Returns:
            The released subagent's name, or None when no finished subagent has the branch.
        """
        pool = access.subagents
        name = None if pool is None else pool.find_branch(branch)
        if pool is None or name is None or not pool.report(name).finished:
            return None
        await pool.release(name, WorktreeOutcome.MERGED)
        return name

    @property
    def _scopes(self) -> tuple[Scope, ...]:
        """The manifest scopes this SME acts for."""
        return caller_scopes(self._context.manifest, self._context.agent_id)

    def _claim(self, repo: str, paths: Sequence[str], *, cross_scope: bool) -> Ownership:
        """Check that the SME may change every path a change touches.

        Args:
            repo: The repository as `owner/name`.
            paths: The changed paths.
            cross_scope: Whether the SME declared the change cross-scope.

        Returns:
            How the paths divide among the scopes.

        Raises:
            ToolDeniedError: If a path has no owning scope, or, unless the change is
                cross-scope, a path is owned only by other scopes.
        """
        split = ownership(self._context.manifest, repo, paths, self._scopes)
        if split.unowned:
            msg = f"no scope owns {_ids(split.unowned)} in {repo}; add it to the manifest first"
            raise ToolDeniedError(msg)
        if split.foreign and not cross_scope:
            msg = (
                f"{_ids(split.foreign)} in {repo} belong to scopes {_ids(split.others)}, not "
                "this SME's; set cross_scope to change them and ask those scopes to sign off"
            )
            raise ToolDeniedError(msg)
        return split

    async def _require_signoffs(
        self, repo: str, access: RepoAccess, pull_request: PullRequest
    ) -> None:
        """Check that the SME owns a pull request and every other owning scope signed off.

        Args:
            repo: The repository as `owner/name`.
            access: The repository's access.
            pull_request: The pull request to merge.

        Raises:
            ToolDeniedError: If it changes a path no scope owns, no path the SME's scopes
                own, or another scope that owns a changed path has no standing sign-off at
                its head.
        """
        files = await access.forge.list_files(pull_request.number)
        split = ownership(self._context.manifest, repo, files, self._scopes)
        if split.unowned:
            msg = f"no scope owns {_ids(split.unowned)} in {repo}"
            raise ToolDeniedError(msg)
        if not split.own:
            msg = (
                f"pull request #{pull_request.number} changes no path this SME's scopes "
                "own, so it is another SME's to merge"
            )
            raise ToolDeniedError(msg)
        if not split.others:
            return
        reviews = await access.forge.list_reviews(pull_request.number)
        missing = split.others - approvals(
            reviews, access.identity, pull_request.head_sha, self._context.manifest
        )
        if missing:
            msg = (
                f"scopes {_ids(missing)} own paths pull request #{pull_request.number} "
                f"changes and have not signed off {pull_request.head_sha}; sign-off is "
                "pending, not an autonomy limit, so merge once they sign off"
            )
            raise ToolDeniedError(msg)

    async def _pending_signoffs(
        self, repo: str, access: RepoAccess, pull_request: PullRequest
    ) -> frozenset[str]:
        """Find the other owning scopes that have not signed a pull request off at its head.

        Args:
            repo: The repository as `owner/name`.
            access: The repository's access.
            pull_request: The pull request.

        Returns:
            The scope ids whose sign-off is still pending.
        """
        files = await access.forge.list_files(pull_request.number)
        split = ownership(self._context.manifest, repo, files, self._scopes)
        if not split.others:
            return frozenset()
        reviews = await access.forge.list_reviews(pull_request.number)
        return frozenset(
            split.others
            - approvals(reviews, access.identity, pull_request.head_sha, self._context.manifest)
        )

    def _merge_outlook(self, pending: Iterable[str]) -> str:
        """Say who may merge and what the merge waits on, keeping sign-off apart from autonomy.

        Args:
            pending: The scopes whose sign-off the merge still needs.

        Returns:
            One sentence for the model.
        """
        waiting = sorted(pending)
        autonomy = self._context.autonomy.value
        if not self._context.allows(Autonomy.ACT):
            tail = f", after scopes {_ids(waiting)} sign off" if waiting else ""
            return (
                f"this SME's autonomy is {autonomy}, so it does not merge; a human or another "
                f"process merges once the checks pass{tail}"
            )
        if waiting:
            return (
                f"this SME's autonomy ({autonomy}) lets it merge; the merge waits on sign-off "
                f"from scopes {_ids(waiting)} at the head, then on the checks"
            )
        return f"this SME's autonomy ({autonomy}) lets it merge once the checks pass"

    async def _verify(self, action: str, change: _Change, paths: Sequence[str]) -> _Verified:
        """Run the checks a change requires and pass it through the verification gate.

        The checks run only when the worktree is at `head_sha`; otherwise the gate closes
        on the stale evidence without running anything. Passing evidence is reused within
        the turn for the same repository, commit and checks. The decision is audited.

        Args:
            action: The tool that asked, for the audit trail.
            change: The change to verify.
            paths: The paths the change touches.

        Returns:
            The evidence and the open gate's decision.

        Raises:
            ToolDeniedError: If the gate is closed, listing its problems and the evidence.
        """
        repo, head_sha = change.repo, change.head_sha
        manifest = self._context.manifest
        scopes = manifest.owners(repo, paths)
        plan = plan_checks(manifest, scopes, repo)
        record = None
        if plan:
            record = await self._evidence(change, plan)
        decision = gate(plan, record, head_sha, unmapped_scopes(manifest, scopes, repo))
        detail = json.dumps(
            {
                "action": action,
                "scopes": sorted(scope.id for scope in scopes),
                "sha": head_sha,
                "allowed": decision.allowed,
                "problems": list(decision.problems),
            },
            sort_keys=True,
        )
        await self._audit.record(
            AuditEvent(
                agent_id=self._context.agent_id,
                tool=GATE_TOOL,
                outcome=AuditOutcome.DONE if decision.allowed else AuditOutcome.DENIED,
                at=self._clock(),
                target=f"{repo} {head_sha}",
                detail=redact_text(detail, self._context.redactor),
                shadow=self._context.shadowed,
            )
        )
        if not decision.allowed:
            lines = ["the verification gate is closed:"]
            lines.extend(f"- {problem}" for problem in decision.problems)
            if record is not None and record.evidence:
                lines.extend(["", render_evidence(record, decision)])
            raise ToolDeniedError("\n".join(lines))
        return _Verified(record, decision)

    async def _evidence(
        self, change: _Change, plan: tuple[VerificationCheck, ...]
    ) -> VerificationRecord | None:
        """Gather the evidence for a plan, reusing passing evidence from this turn.

        Failing evidence is not reused, so a retry after a flaky check runs it again.

        Args:
            change: The change to verify.
            plan: The checks to run.

        Returns:
            The evidence, an empty record for the worktree's commit when it is not
            `head_sha`, or None when the context has no verifier.
        """
        if change.worktree_sha != change.head_sha:
            return VerificationRecord(sha=change.worktree_sha, evidence=())
        verifier = self._context.verifier
        if verifier is None:
            return None
        key = (change.repo.casefold(), change.worktree_sha, plan)
        record = self._records.get(key)
        if record is None:
            record = await verifier.verify(plan, change.worktree, change.worktree_sha)
            if gate(plan, record, change.worktree_sha).allowed:
                self._records[key] = record
        return record

    async def _ask_signers(self, ask: _Ask) -> list[str]:
        """Ask every other owning scope's SME to sign off a pull request's head.

        Each SME gets one `signoff_requested` event naming its scopes, keyed by the
        repository, pull request and head, so asking twice for the same head is one
        request. With an issue, the request is also posted there.

        Args:
            ask: The pull request, its head and the scopes to ask.

        Returns:
            The ids of the scopes asked, sorted.
        """
        asked: list[str] = []
        pull_request = ask.pull_request
        event_id = event_key(
            WakeReason.SIGNOFF_REQUESTED,
            SIGNOFF_SOURCE,
            ask.repo.casefold(),
            pull_request.number,
            ask.sha,
        )
        for target, scope_ids in signers(self._context.manifest, ask.scopes).items():
            if target == self._context.agent_id or (target, event_id) in self._asked:
                continue
            self._asked.add((target, event_id))
            subject = (
                f"Sign off {ask.repo}#{pull_request.number} at {ask.sha} for scopes "
                f"{_ids(scope_ids)}"
            )
            occurred_at = self._clock()
            if ask.issue is not None:
                sender = f"`{self._context.agent_id}`"
                lines = [
                    f"**{SIGNOFF.heading}** from {sender} to scopes {_ids(scope_ids)}",
                    f"Pull request: {pull_request.url}",
                    f"Head: `{ask.sha}`",
                ]
                comment = await self._context.tracker.comment(ask.issue, "\n".join(lines))
                occurred_at = comment.created_at
            self._requests.append(
                Event(
                    event_id=event_id,
                    agent_id=target,
                    reason=WakeReason.SIGNOFF_REQUESTED,
                    occurred_at=occurred_at,
                    subject=subject,
                    issue=ask.issue,
                    pull_request=pull_request.number,
                    source=SIGNOFF_SOURCE,
                )
            )
            asked.extend(scope_ids)
        return sorted(asked)

    async def _route(
        self,
        arguments: Arguments,
        route: _Route,
        message: str,
        pull_request: PullRequest | None,
    ) -> str:
        """Post a request to another scope's SME on an issue, and queue its wake.

        Args:
            arguments: The call's arguments, with `scope` and `issue`.
            route: Sign-off or advice.
            message: What is asked.
            pull_request: The pull request the request is about, if any.

        Returns:
            The posted comment and the SME it wakes.

        Raises:
            ToolDeniedError: If the scope names no SME or names this SME, or the issue is
                outside the SME's tracker scope.
        """
        named = text(arguments, "scope")
        manifest = self._context.manifest
        scope = resolve_scope(manifest, named)
        if scope is None:
            raise ToolDeniedError(unknown_sme(named, manifest, self._context.agent_id))
        scope_id = scope.id
        target = sme_id(scope.tracker)
        if target == self._context.agent_id:
            msg = f"scope {named!r} belongs to this SME"
            raise ToolDeniedError(msg)
        key = await self._issue_key(arguments)
        lines = [f"**{route.heading}** from `{self._context.agent_id}` to scope `{scope_id}`"]
        if pull_request is not None:
            lines.append(f"Pull request: {pull_request.url}")
        lines.append("")
        lines.append(message)
        comment = await self._context.tracker.comment(key, "\n".join(lines))
        self._requests.append(
            Event(
                event_id=event_key(route.reason, route.source, comment.comment_id),
                agent_id=target,
                reason=route.reason,
                occurred_at=comment.created_at,
                subject=message,
                issue=key,
                pull_request=None if pull_request is None else pull_request.number,
                source=route.source,
            )
        )
        return render({"comment": comment, "wakes": target})

    async def _request_signoff(self, arguments: Arguments) -> str:
        """Ask another scope's SME for sign-off.

        Args:
            arguments: `scope`, `issue`, `summary`, and optionally `repo` with `number`.

        Returns:
            The posted request and the SME it wakes.
        """
        pull_request = None
        if "repo" in arguments or "number" in arguments:
            _, pull_request = await self._pull_request(arguments)
        return await self._route(arguments, SIGNOFF, text(arguments, "summary"), pull_request)

    async def _request_advice(self, arguments: Arguments) -> str:
        """Ask another scope's SME a question.

        Args:
            arguments: `scope`, `issue` and `question`.

        Returns:
            The posted question and the SME it wakes.
        """
        return await self._route(arguments, ADVICE, text(arguments, "question"), None)

    async def _send_advice(self, arguments: Arguments) -> str:
        """Give another SME input on its work, and queue its wake.

        Args:
            arguments: `agent`, `advice`, and optionally `issue`, `repo` and `number`.

        Returns:
            The posted advice, if any, and the SME it wakes.

        Raises:
            ToolDeniedError: If the agent names no SME or names this SME.
        """
        named = text(arguments, "agent")
        manifest = self._context.manifest
        scope = resolve_scope(manifest, named)
        target = AgentId(named) if scope is None else sme_id(scope.tracker)
        if scope is None and sme_tracker(target) is None:
            raise ToolDeniedError(unknown_sme(named, manifest, self._context.agent_id))
        if target == self._context.agent_id:
            msg = "an SME does not advise itself"
            raise ToolDeniedError(msg)
        advice = text(arguments, "advice")
        repo = optional_text(arguments, "repo")
        number = integer(arguments, "number") if "number" in arguments else None
        where = f" on {repo}#{number}" if repo is not None and number is not None else ""
        key = None
        comment = None
        occurred = self._clock()
        if "issue" in arguments:
            key = await self._issue_key(arguments)
            heading = f"**Advice** from `{self._context.agent_id}` to `{target}`{where}"
            comment = await self._context.tracker.comment(key, f"{heading}\n\n{advice}")
            occurred = comment.created_at
            event_id = event_key(WakeReason.ADVICE_GIVEN, ADVICE_GIVEN_SOURCE, comment.comment_id)
        else:
            event_id = event_key(
                WakeReason.ADVICE_GIVEN,
                ADVICE_GIVEN_SOURCE,
                self._context.agent_id,
                target,
                occurred.astimezone(UTC).isoformat(),
            )
        self._requests.append(
            Event(
                event_id=event_id,
                agent_id=target,
                reason=WakeReason.ADVICE_GIVEN,
                occurred_at=occurred,
                subject=f"Advice from `{self._context.agent_id}`{where}: {advice}",
                issue=key,
                pull_request=number,
                source=ADVICE_GIVEN_SOURCE,
            )
        )
        return render({"comment": comment, "wakes": target})

    def _watch_store(self) -> WatchStore:
        """Find where this SME keeps its watches.

        Returns:
            The watch store.

        Raises:
            ToolDeniedError: If no watch store is wired.
        """
        store = self._context.watches
        if store is None:
            msg = "this SME keeps no watches"
            raise ToolDeniedError(msg)
        return store

    async def _add_watch(self, arguments: Arguments) -> str:
        """Add one of this SME's interest watches.

        Args:
            arguments: `kind`, `pattern`, and optionally `repo` and `reason`.

        Returns:
            The stored watch.

        Raises:
            ToolDeniedError: If the watch is malformed.
        """
        draft = WatchDraft(
            kind=choice(arguments, "kind", WatchKind),
            pattern=text(arguments, "pattern"),
            repo=optional_text(arguments, "repo"),
            reason=optional_text(arguments, "reason") or "",
        )
        try:
            normalized = normalize_watch(draft)
        except ValueError as error:
            raise ToolDeniedError(str(error)) from None
        store = self._watch_store()
        return render(await store.add(self._context.agent_id, normalized, self._clock()))

    async def _list_watches(self, arguments: Arguments) -> str:
        """List this SME's interest watches.

        Args:
            arguments: None.

        Returns:
            The watches, oldest first.
        """
        del arguments
        return render(list(await self._watch_store().watches(self._context.agent_id)))

    async def _remove_watch(self, arguments: Arguments) -> str:
        """Remove one of this SME's interest watches.

        Args:
            arguments: `watch_id`.

        Returns:
            Whether the watch was removed.

        Raises:
            ToolDeniedError: If the SME keeps no such watch.
        """
        watch_id = text(arguments, "watch_id")
        if not await self._watch_store().remove(self._context.agent_id, watch_id):
            msg = f"you keep no watch {watch_id!r}"
            raise ToolDeniedError(msg)
        return render({"removed": watch_id})

    async def _delegate(self, arguments: Arguments) -> str:
        """Hand a request to another SME without waiting for its answer, unless asked to.

        Args:
            arguments: `target`, `request` and optionally `issue` and `wait_seconds`.

        Returns:
            The delegation's handle, or the target's answer when it came within the wait.
        """
        return await self._send(arguments, "request", DelegationKind.DELEGATE)

    async def _ask_sme(self, arguments: Arguments) -> str:
        """Put a question to another SME without waiting for its answer, unless asked to.

        Args:
            arguments: `target`, `question` and optionally `wait_seconds`.

        Returns:
            The question's handle, or the target's answer when it came within the wait.
        """
        return await self._send(arguments, "question", DelegationKind.ASK)

    async def _send(self, arguments: Arguments, field: str, kind: DelegationKind) -> str:
        """Send a delegation of either kind to another SME.

        Args:
            arguments: `target`, the field holding what is asked, and optionally `issue`,
                `wait_seconds` and `for_asks`.
            field: The argument holding what is asked.
            kind: What it asks of the target.

        Returns:
            The delegation's handle, or the target's answer when it came within the wait.

        Raises:
            ToolDeniedError: If the turn has nothing to delegate through, the SME may not
                read the issue it names, a guardrail refuses the target, the target cannot
                take a turn now, or its turn ended without an answer within the wait.
        """
        delegation = self._context.delegation
        if delegation is None:
            msg = "this turn cannot delegate"
            raise ToolDeniedError(msg)
        request = redact_text(text(arguments, field), self._context.redactor)
        wait = timedelta(seconds=_seconds(arguments, "wait_seconds"))
        target = text(arguments, "target")
        named = optional_text(arguments, "issue")
        issue: IssueKey | None = None
        if named is not None:
            issue = (await self._issue(IssueKey(named), read_only=True)).key
        serves = strings(arguments, "for_asks") if arguments.get("for_asks") else ()
        try:
            result = await delegate(
                delegation,
                self._context.agent_id,
                target,
                request,
                kind=kind,
                wait=wait,
                issue=issue,
                serves=serves,
            )
        except (DelegationRefusedError, DelegationFailedError) as error:
            raise ToolDeniedError(str(error)) from error
        return result.describe()

    def _worktree(self, access: RepoAccess, branch: str) -> Path:
        """Find a branch's worktree: a subagent's, or the one create_branch made.

        Args:
            access: The repository's access.
            branch: The branch.

        Returns:
            The worktree's directory.
        """
        pool = access.subagents
        name = None if pool is None else pool.find_branch(branch)
        if pool is not None and name is not None:
            worktree = pool.report(name).worktree
            if worktree is not None:
                return worktree.path
        return worktree_path(access.worktrees, branch)

    async def _attached(self, access: RepoAccess, branch: str) -> Path:
        """Find a branch's worktree, recreating it from the branch when it is gone.

        A worktree the clone lost, pruned, never had for this SME, or that belonged to
        a subagent since finished or swept on a restart is made again under the SME's
        own worktrees, from the branch as pushed or, unpushed, as the clone has it.

        Args:
            access: The repository's access.
            branch: The branch.

        Returns:
            The worktree's directory: a subagent's still on disk, or the SME's own.
        """
        own = worktree_path(access.worktrees, branch)
        preferred = self._worktree(access, branch)
        return await access.workspace.attach_worktree(
            own, branch, prefer=None if preferred == own else preferred
        )

    def _pool(self, arguments: Arguments) -> tuple[str, SubagentPool]:
        """Look up the subagent pool for the repository a call names.

        Args:
            arguments: The call's arguments, with `repo`.

        Returns:
            The repository as named, and its pool.

        Raises:
            ToolDeniedError: If the SME has no subagents in the repository.
        """
        pool = self._repo(arguments).subagents
        repo = text(arguments, "repo")
        if pool is None:
            msg = f"no subagents are configured for {repo}"
            raise ToolDeniedError(msg)
        return repo, pool

    async def _spawn_subagent(self, arguments: Arguments) -> str:
        """Start a subagent, gated by the checks the SME's own scopes require.

        Args:
            arguments: `repo`, `name`, `task`, and optionally `base` and `issue`.

        Returns:
            The subagent's report, with a note that it is queued and the SME is woken when
            it finishes.

        Raises:
            ToolDeniedError: If the name is taken or cannot name a worktree, or the named
                issue is outside the SME's reach.
        """
        named = optional_text(arguments, "issue")
        issue = None if named is None else (await self._issue(IssueKey(named))).key
        repo, pool = self._pool(arguments)
        manifest = self._context.manifest
        own = [
            scope for scope in manifest.scopes if sme_id(scope.tracker) == self._context.agent_id
        ]
        spec = SubagentSpec(
            name=text(arguments, "name"),
            prompt=text(arguments, "task"),
            base=optional_text(arguments, "base"),
            checks=plan_checks(manifest, own, repo),
        )
        try:
            report = pool.spawn(spec)
        except ValueError as error:
            raise ToolDeniedError(str(error)) from error
        self._spawned.append((repo, spec.name, issue))
        fields: dict[str, object] = json.loads(render(report))
        fields["note"] = SPAWNED_NOTE
        return json.dumps(fields, ensure_ascii=False)

    async def _message_subagent(self, arguments: Arguments) -> str:
        """Send a subagent a message.

        Args:
            arguments: `repo`, `name` and `message`.

        Returns:
            The subagent's report.

        Raises:
            ToolDeniedError: If there is no such subagent, or it has finished.
        """
        _, pool = self._pool(arguments)
        try:
            report = await pool.message(text(arguments, "name"), text(arguments, "message"))
        except (UnknownSubagentError, SubagentFinishedError) as error:
            raise ToolDeniedError(str(error)) from error
        return render(report)

    async def _list_subagents(self, arguments: Arguments) -> str:
        """List a repository's subagents.

        Args:
            arguments: `repo`.

        Returns:
            Every subagent's report.
        """
        _, pool = self._pool(arguments)
        return render(pool.reports)

    async def _stop_subagent(self, arguments: Arguments) -> str:
        """Stop a subagent.

        Args:
            arguments: `repo` and `name`.

        Returns:
            The subagent's report.

        Raises:
            ToolDeniedError: If there is no such subagent.
        """
        _, pool = self._pool(arguments)
        try:
            report = await pool.stop(text(arguments, "name"))
        except UnknownSubagentError as error:
            raise ToolDeniedError(str(error)) from error
        return render(report)

    async def _wake_me_in(self, arguments: Arguments) -> str:
        """Ask to be woken again later.

        Args:
            arguments: `duration` and `reason`.

        Returns:
            When the SME will be woken, held to its re-wake floor.
        """
        now = self._clock()
        rewake = wake_me_in(
            self._context.agent_id,
            parse_duration(text(arguments, "duration")),
            text(arguments, "reason"),
            now=now,
        )
        floor = now + self._context.rewake_floor
        if rewake.due_at < floor:
            rewake = replace(rewake, due_at=floor)
        self._rewakes.append(rewake)
        return render({"due_at": rewake.due_at})


def _judge(suites: Iterable[RuleSuite], sha: str) -> RuleSuiteResult | None:
    """Judge a merge from the rule suites the forge recorded for its commit.

    Args:
        suites: The rule suites of the branch the merge landed on.
        sha: The merge commit.

    Returns:
        `bypass` if any suite for the commit bypassed, else `pass` if any passed, else the
        first other result, or None when no suite names the commit.
    """
    results = [suite.result for suite in suites if suite.after_sha == sha]
    for decisive in (RuleSuiteResult.BYPASS, RuleSuiteResult.PASS):
        if decisive in results:
            return decisive
    return results[0] if results else None

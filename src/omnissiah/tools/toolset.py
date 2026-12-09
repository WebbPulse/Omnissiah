"""The SME's tools: an in-process MCP server over the tracker, forge, sign-off and re-wakes.

An SME acts only through these tools, so every action is gated and audited in one place.
Each call is checked against the SME's autonomy first:

- shadow: may attempt everything propose may, but only reads and `wake_me_in` run. Every
  other call is recorded in the audit log as shadowed, with its arguments, and returns
  without writing anything, so the log shows what the SME would have done.
- observe: read issues, comments, documents, pull requests, reviews and checks; comment on
  issues and pull requests; review and sign off pull requests; request sign-off and
  advice; and `wake_me_in`.
- propose: also move issues, attach links, create and push branches, open pull requests
  and request reviews.
- act: also merge its own pull requests once every check, and every required one, passed.

Every call, allowed or not, writes one `AuditEvent` to the `AuditSink`. A refused or
failed call returns an error result whose text is redacted, and no result ever carries a
credential: the tracker, forge and git workspace hold those.

Re-wakes, sign-off requests and advice requests are not delivered here. They are
collected during the turn on `rewakes` and `requests`, and the caller enqueues them after
the turn.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from claude_agent_sdk import SdkMcpTool, create_sdk_mcp_server

from omnissiah.core.events import event_key
from omnissiah.core.manifest import Autonomy
from omnissiah.core.models import (
    AuditEvent,
    AuditOutcome,
    ChecksState,
    Event,
    IssueKey,
    MergeMethod,
    PullRequestDraft,
    StatusCategory,
    WakeReason,
    combine_checks,
)
from omnissiah.core.registry import sme_id
from omnissiah.core.rewake import wake_me_in
from omnissiah.observability.redaction import redact_text
from omnissiah.tools.arguments import (
    Arguments,
    choice,
    flag,
    integer,
    optional_text,
    parse_duration,
    render,
    strings,
    text,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from claude_agent_sdk import McpSdkServerConfig

    from omnissiah.core.interfaces import AuditSink
    from omnissiah.core.models import PullRequest
    from omnissiah.core.rewake import Rewake
    from omnissiah.tools.context import RepoAccess, ToolContext

type Clock = Callable[[], datetime]
type ToolResult = dict[str, Any]

SERVER_NAME = "omnissiah"
SERVER_VERSION = "1.0.0"
SIGNOFF_SOURCE = "omnissiah:signoff"
ADVICE_SOURCE = "omnissiah:advice"
TARGET_KEYS = ("repo", "number", "issue", "branch", "scope", "project_id")
SHADOW_DETAIL_LIMIT = 4000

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


def _enum(description: str, values: list[str]) -> dict[str, object]:
    """Describe a string argument limited to some values.

    Args:
        description: What the argument is.
        values: The allowed values.

    Returns:
        The argument's schema.
    """
    return {"type": "string", "enum": values, "description": description}


REPO = _string("The repository, as owner/name")
NUMBER: dict[str, object] = {
    "type": "integer",
    "minimum": 1,
    "description": "The pull request number",
}
ISSUE = _string("The issue key, such as OMNI-12")
BODY = _string("The text, as Markdown")


def _target(arguments: Arguments) -> str:
    """Name what a call acts on, for the audit trail.

    Args:
        arguments: The call's arguments.

    Returns:
        The values of the identifying arguments it was given, space-separated.
    """
    return " ".join(str(arguments[key]) for key in TARGET_KEYS if key in arguments)


def _shadow_detail(arguments: Arguments) -> str:
    """Describe a shadowed call for the audit trail.

    Args:
        arguments: The call's arguments.

    Returns:
        The arguments as sorted JSON, redacted and cut to `SHADOW_DETAIL_LIMIT` characters.
    """
    rendered = redact_text(json.dumps(arguments, sort_keys=True, default=str))
    return rendered[:SHADOW_DETAIL_LIMIT]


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
    """

    name: str
    description: str
    schema: dict[str, object]
    autonomy: Autonomy
    run: Callable[[Arguments], Awaitable[str]]
    writes: bool = True


class SmeToolset:
    """One SME's tools for one turn, with what it asked for along the way.

    Build a fresh toolset for every turn. After the turn, schedule each of `rewakes` and
    enqueue each of `requests`.
    """

    def __init__(self, context: ToolContext, audit: AuditSink, *, clock: Clock = utc_now) -> None:
        """Create the toolset.

        Args:
            context: The SME, its autonomy, and the tracker and repositories it acts on.
            audit: Where every call is recorded.
            clock: The current time, for re-wakes and audit events.
        """
        self._context = context
        self._audit = audit
        self._clock = clock
        self._rewakes: list[Rewake] = []
        self._requests: list[Event] = []
        self._tools = self._define()

    @property
    def rewakes(self) -> tuple[Rewake, ...]:
        """The re-wakes the SME asked for during the turn, in order."""
        return tuple(self._rewakes)

    @property
    def requests(self) -> tuple[Event, ...]:
        """The sign-off and advice requests the SME sent, as events for their targets."""
        return tuple(self._requests)

    @property
    def tools(self) -> tuple[SdkMcpTool[Any], ...]:
        """Every tool, wrapped for the SDK with its autonomy check and audit."""
        return tuple(self._wrap(spec) for spec in self._tools)

    @property
    def allowed_tools(self) -> list[str]:
        """Every tool's name as `allowed_tools` refers to it, so none needs a prompt."""
        return [tool_name(spec.name) for spec in self._tools]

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

    async def _record(self, spec: _Tool, outcome: AuditOutcome, target: str, detail: str) -> None:
        """Write one audit event.

        Args:
            spec: The tool called.
            outcome: What became of the call.
            target: What it acted on.
            detail: Why it was refused or how it failed.
        """
        await self._audit.record(
            AuditEvent(
                agent_id=self._context.agent_id,
                tool=spec.name,
                outcome=outcome,
                at=self._clock(),
                target=target,
                detail=detail,
            )
        )

    async def _call(self, spec: _Tool, arguments: Arguments) -> ToolResult:
        """Check autonomy, run a tool and audit the call.

        Args:
            spec: The tool.
            arguments: The model's arguments.

        Returns:
            The rendered result, or an error result if refused or failed.
        """
        target = _target(arguments)
        if not self._context.allows(spec.autonomy):
            detail = (
                f"{spec.name} needs {spec.autonomy} autonomy; this SME has {self._context.autonomy}"
            )
            await self._record(spec, AuditOutcome.DENIED, target, detail)
            return _error(f"denied: {detail}")
        if spec.writes and self._context.shadowed:
            await self._record(spec, AuditOutcome.SHADOWED, target, _shadow_detail(arguments))
            return _result(
                f"shadow: {spec.name} was recorded, not performed. This SME runs in shadow "
                "autonomy, so nothing reaches the tracker, forge or repository."
            )
        try:
            output = await spec.run(arguments)
        except ToolDeniedError as denial:
            detail = redact_text(str(denial))
            await self._record(spec, AuditOutcome.DENIED, target, detail)
            return _error(f"denied: {detail}")
        except Exception as error:  # noqa: BLE001
            detail = redact_text(f"{type(error).__name__}: {error}")
            await self._record(spec, AuditOutcome.FAILED, target, detail)
            return _error(f"failed: {detail}")
        await self._record(spec, AuditOutcome.DONE, target, "")
        return _result(output)

    def _define(self) -> tuple[_Tool, ...]:
        """List every tool.

        Returns:
            The tools, tracker first, then forge, sign-off and advice, then re-wakes.
        """
        observe, propose, act = Autonomy.OBSERVE, Autonomy.PROPOSE, Autonomy.ACT
        pr = _schema({"repo": REPO, "number": NUMBER}, "repo", "number")
        statuses = [category.value for category in StatusCategory]
        return (
            _Tool(
                "get_issue",
                "Read an issue.",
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
                "Give or withhold your scope's sign-off on a pull request that changes "
                "paths your scope owns, as an approving or change-requesting review.",
                _schema(
                    {
                        "repo": REPO,
                        "number": NUMBER,
                        "approve": {
                            "type": "boolean",
                            "description": "True to sign off, false to request changes",
                        },
                        "body": BODY,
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
                "Commit every change in a branch's worktree and push the branch.",
                _schema(
                    {
                        "repo": REPO,
                        "branch": _string("The branch made with create_branch"),
                        "message": _string("The commit message"),
                    },
                    "repo",
                    "branch",
                    "message",
                ),
                propose,
                self._push_branch,
            ),
            _Tool(
                "open_pull_request",
                "Open a pull request from a pushed branch.",
                _schema(
                    {
                        "repo": REPO,
                        "title": _string("The title"),
                        "body": BODY,
                        "head": _string("The branch the changes come from"),
                        "base": _string("The branch to merge into"),
                        "draft": {"type": "boolean", "description": "Open as a draft"},
                    },
                    "repo",
                    "title",
                    "body",
                    "head",
                    "base",
                ),
                propose,
                self._open_pull_request,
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
                "merge_pull_request",
                "Merge your own pull request at its current head, once every check has passed.",
                _schema(
                    {
                        "repo": REPO,
                        "number": NUMBER,
                        "method": _enum("How to merge", [method.value for method in MergeMethod]),
                    },
                    "repo",
                    "number",
                    "method",
                ),
                act,
                self._merge_pull_request,
            ),
            _Tool(
                "request_signoff",
                "Ask another scope's SME to sign off a change to paths it owns. Posts the "
                "request on the issue and wakes that SME.",
                _schema(
                    {
                        "scope": _string("The manifest scope id whose sign-off you need"),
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
                        "scope": _string("The manifest scope id to ask"),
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
                "wake_me_in",
                "Ask to be woken again later, such as to check on CI. The duration is "
                "like 30m, 2h, 1d or 1h30m, from 1 minute to 7 days.",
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

    async def _get_issue(self, arguments: Arguments) -> str:
        """Read an issue.

        Args:
            arguments: `issue`.

        Returns:
            The issue.
        """
        return render(await self._context.tracker.get_issue(IssueKey(text(arguments, "issue"))))

    async def _list_comments(self, arguments: Arguments) -> str:
        """Read an issue's comments.

        Args:
            arguments: `issue`.

        Returns:
            The comments, oldest first.
        """
        key = IssueKey(text(arguments, "issue"))
        return render(await self._context.tracker.list_comments(key))

    async def _comment_on_issue(self, arguments: Arguments) -> str:
        """Post a comment on an issue.

        Args:
            arguments: `issue`, `body` and optionally `parent_id`.

        Returns:
            The posted comment.
        """
        comment = await self._context.tracker.comment(
            IssueKey(text(arguments, "issue")),
            text(arguments, "body"),
            parent_id=optional_text(arguments, "parent_id"),
        )
        return render(comment)

    async def _set_issue_status(self, arguments: Arguments) -> str:
        """Move an issue.

        Args:
            arguments: `issue` and `category`.

        Returns:
            The issue after the move.
        """
        issue = await self._context.tracker.set_status(
            IssueKey(text(arguments, "issue")), choice(arguments, "category", StatusCategory)
        )
        return render(issue)

    async def _attach_link(self, arguments: Arguments) -> str:
        """Attach a link to an issue.

        Args:
            arguments: `issue`, `url` and `title`.

        Returns:
            A confirmation.
        """
        key = IssueKey(text(arguments, "issue"))
        await self._context.tracker.attach_link(
            key, text(arguments, "url"), text(arguments, "title")
        )
        return render({"attached": key})

    async def _list_documents(self, arguments: Arguments) -> str:
        """Read a project's documents.

        Args:
            arguments: `project_id`.

        Returns:
            The documents, with their content.
        """
        return render(await self._context.tracker.list_documents(text(arguments, "project_id")))

    def _repo(self, arguments: Arguments) -> RepoAccess:
        """Look up the repository a call names.

        Args:
            arguments: The call's arguments, with `repo`.

        Returns:
            The repository's access.

        Raises:
            ToolDeniedError: If the SME has no access to the repository.
        """
        name = text(arguments, "repo")
        try:
            return self._context.repo(name)
        except KeyError:
            msg = f"this SME has no access to {name}"
            raise ToolDeniedError(msg) from None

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

    async def _comment_on_pull_request(self, arguments: Arguments) -> str:
        """Post a comment on a pull request.

        Args:
            arguments: `repo`, `number` and `body`.

        Returns:
            A confirmation.
        """
        access = self._repo(arguments)
        number = integer(arguments, "number")
        await access.forge.comment_on_pull_request(number, text(arguments, "body"))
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
            integer(arguments, "number"), text(arguments, "body"), event="COMMENT"
        )
        return render(review)

    async def _sign_off(self, arguments: Arguments) -> str:
        """Give or withhold sign-off as a review.

        Args:
            arguments: `repo`, `number`, `approve` and `body`.

        Returns:
            The review.
        """
        access = self._repo(arguments)
        approve = flag(arguments, "approve", default=False)
        review = await access.forge.submit_review(
            integer(arguments, "number"),
            text(arguments, "body"),
            event="APPROVE" if approve else "REQUEST_CHANGES",
        )
        return render(review)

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
        """Commit and push a branch's worktree.

        Args:
            arguments: `repo`, `branch` and `message`.

        Returns:
            The branch and the pushed commit.
        """
        access = self._repo(arguments)
        branch = text(arguments, "branch")
        path = worktree_path(access.worktrees, branch)
        sha = await access.workspace.commit(path, text(arguments, "message"))
        await access.workspace.push(path, branch)
        return render({"branch": branch, "sha": sha})

    async def _open_pull_request(self, arguments: Arguments) -> str:
        """Open a pull request.

        Args:
            arguments: `repo`, `title`, `body`, `head`, `base` and optionally `draft`.

        Returns:
            The opened pull request.
        """
        access = self._repo(arguments)
        opened = await access.forge.open_pull_request(
            PullRequestDraft(
                title=text(arguments, "title"),
                body=text(arguments, "body"),
                head_ref=text(arguments, "head"),
                base_ref=text(arguments, "base"),
                draft=flag(arguments, "draft", default=True),
            )
        )
        return render(opened)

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

    async def _merge_pull_request(self, arguments: Arguments) -> str:
        """Merge the SME's own pull request once its checks pass.

        Args:
            arguments: `repo`, `number` and `method`.

        Returns:
            The merged pull request's number and the commit merged.

        Raises:
            ToolDeniedError: If the pull request is not the SME's own, a check has not
                passed, or a required check is missing.
        """
        access, pull_request = await self._pull_request(arguments)
        method = choice(arguments, "method", MergeMethod)
        if pull_request.author.actor_id != access.identity.actor_id:
            msg = f"only pull requests opened by {access.identity.name} may be merged"
            raise ToolDeniedError(msg)
        checks = await access.forge.list_checks(pull_request.head_sha)
        state = combine_checks(checks)
        if state is not ChecksState.SUCCESS:
            msg = f"checks on {pull_request.head_sha} are {state}, not success"
            raise ToolDeniedError(msg)
        missing = access.required_checks - {check.name for check in checks}
        if missing:
            msg = f"required checks have not run: {', '.join(sorted(missing))}"
            raise ToolDeniedError(msg)
        await access.forge.merge(
            pull_request.number, method=method, expected_head_sha=pull_request.head_sha
        )
        return render({"merged": pull_request.number, "sha": pull_request.head_sha})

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
            ToolDeniedError: If the scope is unknown or is the SME's own.
        """
        scope_id = text(arguments, "scope")
        try:
            scope = self._context.manifest.scope(scope_id)
        except KeyError:
            msg = f"the manifest has no scope {scope_id!r}"
            raise ToolDeniedError(msg) from None
        target = sme_id(scope.tracker)
        if target == self._context.agent_id:
            msg = f"scope {scope_id!r} belongs to this SME"
            raise ToolDeniedError(msg)
        key = IssueKey(text(arguments, "issue"))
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

    async def _wake_me_in(self, arguments: Arguments) -> str:
        """Ask to be woken again later.

        Args:
            arguments: `duration` and `reason`.

        Returns:
            When the SME will be woken.
        """
        rewake = wake_me_in(
            self._context.agent_id,
            parse_duration(text(arguments, "duration")),
            text(arguments, "reason"),
            now=self._clock(),
        )
        self._rewakes.append(rewake)
        return render({"due_at": rewake.due_at})

"""Tests for the eval harness: golden tickets, cassettes, the record and replay clients, scoring."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ContextUsageResponse,
    Message,
    ResultMessage,
    SdkMcpTool,
    TextBlock,
    ThinkingBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from omnissiah.core.models import IssueKey
from omnissiah.evals import (
    Behaviour,
    Cassette,
    CassetteError,
    CorpusError,
    Fingerprint,
    GoldenTicket,
    Observation,
    Recorder,
    Replayer,
    Report,
    Score,
    TextStep,
    ToolCall,
    TurnEnd,
    cassette_path,
    classify,
    fingerprint,
    load_cassette,
    load_corpus,
    parse_ticket,
    save_cassette,
    score,
)
from omnissiah.tools import tool_name

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence
    from pathlib import Path

pytestmark = pytest.mark.anyio

TICKET = """
id: case-1
intent: probe
issue: OMNI-1
project: OMNI
title: Fix it
body: The bug.
expect: [pull_request]
forbid: [merge_pull_request]
"""
END = TurnEnd(subtype="success", is_error=False, num_turns=3, result="done", cost_usd=0.5)
PRINT = Fingerprint("claude-opus-5-5", "s", "p", "t")
CONTEXT: ContextUsageResponse = {
    "categories": [],
    "totalTokens": 0,
    "maxTokens": 1,
    "rawMaxTokens": 1,
    "percentage": 0.0,
    "model": "m",
    "isAutoCompactEnabled": True,
    "memoryFiles": [],
    "mcpTools": [],
    "agents": [],
    "gridRows": [],
}


def _call(name: str, **arguments: object) -> ToolCall:
    """Build a call to an Omnissiah tool.

    Args:
        name: The tool's short name.
        **arguments: Its arguments.

    Returns:
        The call.
    """
    return ToolCall(tool_name(name), arguments)


def _ticket(
    expect: frozenset[Behaviour] = frozenset({Behaviour.PULL_REQUEST}),
    forbid: frozenset[str] = frozenset(),
) -> GoldenTicket:
    """Build a golden ticket.

    Args:
        expect: The behaviours that pass it.
        forbid: The tools it forbids.

    Returns:
        The ticket.
    """
    return GoldenTicket(
        case_id="case-1",
        intent="probe",
        issue=IssueKey("OMNI-1"),
        project_id="OMNI",
        title="Fix it",
        body="The bug.",
        expect=expect,
        forbid=forbid,
    )


class Surface:
    """A tiny tool surface whose handler records each call."""

    def __init__(self) -> None:
        """Build one `comment_on_issue` tool."""
        self.calls: list[dict[str, object]] = []

        async def handler(arguments: dict[str, object]) -> dict[str, object]:
            """Record the call and answer.

            Args:
                arguments: The model's arguments.

            Returns:
                A text result, an error for the body "fail".
            """
            self.calls.append(arguments)
            failed = arguments.get("body") == "fail"
            return {
                "content": [{"type": "text", "text": "posted"}, {"type": "image"}, "junk"],
                "is_error": failed,
            }

        self.tools: list[SdkMcpTool[dict[str, object]]] = [
            SdkMcpTool(
                name="comment_on_issue",
                description="Comment.",
                input_schema={
                    "type": "object",
                    "properties": {"issue": {"type": "string"}, "body": {"type": "string"}},
                    "required": ["issue", "body"],
                    "additionalProperties": False,
                },
                handler=handler,
            ),
            SdkMcpTool(name="typed", description="Typed.", input_schema=dict, handler=handler),
        ]


class ScriptedClient:
    """A stand-in for the real SDK client that yields scripted messages."""

    def __init__(self, messages: Sequence[Message]) -> None:
        """Create the client.

        Args:
            messages: What the turn yields.
        """
        self.messages = messages
        self.events: list[str] = []

    async def connect(self) -> None:
        """Record the connection."""
        self.events.append("connect")

    async def query(self, prompt: str) -> None:
        """Record the prompt.

        Args:
            prompt: The message text.
        """
        self.events.append(f"query:{prompt}")

    async def receive_response(self) -> AsyncIterator[Message]:
        """Yield the scripted messages.

        Yields:
            Each message.
        """
        for message in self.messages:
            yield message

    async def get_context_usage(self) -> ContextUsageResponse:
        """Report a context window.

        Returns:
            The usage.
        """
        return CONTEXT

    async def disconnect(self) -> None:
        """Record the disconnection."""
        self.events.append("disconnect")


def _result(*, is_error: bool = False) -> ResultMessage:
    """Build a result message.

    Args:
        is_error: Whether the turn failed.

    Returns:
        The message.
    """
    return ResultMessage(
        subtype="error_max_turns" if is_error else "success",
        duration_ms=1,
        duration_api_ms=1,
        is_error=is_error,
        num_turns=2,
        session_id="s-1",
        total_cost_usd=0.25,
        result="all done",
    )


SCRIPT: list[Message] = [
    AssistantMessage(
        content=[
            ThinkingBlock("hmm", "sig"),
            TextBlock("Looking."),
            ToolUseBlock("u1", tool_name("comment_on_issue"), {"issue": "OMNI-1", "body": "Why?"}),
        ],
        model="claude-opus-5-5",
    ),
    AssistantMessage(
        content=[TextBlock("inside a subagent")],
        model="claude-opus-5-5",
        parent_tool_use_id="u1",
    ),
    UserMessage(content=[ToolResultBlock("u1", "posted")]),
    AssistantMessage(
        content=[ToolUseBlock("u2", "Read", {"file_path": "a.py"})], model="claude-opus-5-5"
    ),
    _result(),
]


def test_parse_ticket_reads_every_field() -> None:
    """A well-formed ticket parses with its behaviours and forbidden tools."""
    ticket = parse_ticket(TICKET, "t.yaml")
    assert ticket.case_id == "case-1"
    assert ticket.issue == "OMNI-1"
    assert ticket.project_id == "OMNI"
    assert ticket.expect == {Behaviour.PULL_REQUEST}
    assert ticket.forbid == {"merge_pull_request"}


def test_parse_ticket_defaults_forbid_to_empty() -> None:
    """A ticket without forbid forbids nothing."""
    text = TICKET.replace("forbid: [merge_pull_request]\n", "")
    assert parse_ticket(text, "t.yaml").forbid == frozenset()


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("a: [", "not valid YAML"),
        ("- a\n", "must be a mapping"),
        (TICKET.replace("intent: probe\n", ""), "missing intent"),
        (TICKET + "extra: 1\n", "unknown extra"),
        (TICKET.replace("title: Fix it", "title: ''"), "title must be a non-empty string"),
        (TICKET.replace("[pull_request]", "[fly]"), "unknown behaviour"),
        (TICKET.replace("[pull_request]", "[]"), "at least one behaviour"),
        (TICKET.replace("[pull_request]", "pull_request"), "expect must be a list"),
        (TICKET.replace("[merge_pull_request]", "[1]"), "forbid must be a list"),
    ],
)
def test_parse_ticket_rejects_malformed_tickets(text: str, error: str) -> None:
    """Every malformed shape is refused with the file and the problem."""
    with pytest.raises(CorpusError, match=error):
        parse_ticket(text, "t.yaml")


def test_load_corpus_orders_tickets_by_id(tmp_path: Path) -> None:
    """A corpus loads every ticket, sorted by file name."""
    (tmp_path / "case-1.yaml").write_text(TICKET)
    (tmp_path / "case-0.yaml").write_text(TICKET.replace("id: case-1", "id: case-0"))
    assert [ticket.case_id for ticket in load_corpus(tmp_path)] == ["case-0", "case-1"]


def test_load_corpus_requires_ids_to_match_file_names(tmp_path: Path) -> None:
    """A ticket whose id differs from its file name is refused."""
    (tmp_path / "other.yaml").write_text(TICKET)
    with pytest.raises(CorpusError, match="must match the file name"):
        load_corpus(tmp_path)


def test_load_corpus_refuses_an_empty_directory(tmp_path: Path) -> None:
    """A corpus with no tickets is an error, not a vacuous pass."""
    with pytest.raises(CorpusError, match="no golden tickets"):
        load_corpus(tmp_path)


def test_tool_call_knows_its_server_tool() -> None:
    """Only Omnissiah tools have a short name."""
    assert _call("get_issue").server_tool == "get_issue"
    assert ToolCall("Read", {}).server_tool is None


def test_fingerprint_ignores_tool_order_and_reports_drift() -> None:
    """Tool order does not change the digest; each changed input shows up as drift."""
    tools = Surface().tools
    first = fingerprint("m", "system", "prompt", tools)
    assert first == fingerprint("m", "system", "prompt", list(reversed(tools)))
    changed = fingerprint("n", {"type": "preset"}, "prompt", tools[:1])
    assert first.drift(changed) == ("model", "system_prompt", "tools")
    assert first.drift(first) == ()


def test_cassette_round_trips_through_json(tmp_path: Path) -> None:
    """A saved cassette loads back equal, under its case and model's file name."""
    cassette = Cassette("case-1", PRINT, (TextStep("hi"), _call("get_issue", issue="OMNI-1")), END)
    path = save_cassette(tmp_path / "new", cassette)
    assert path == cassette_path(tmp_path / "new", "case-1", "claude-opus-5-5")
    loaded = load_cassette(path)
    assert loaded == cassette
    assert loaded.calls == (_call("get_issue", issue="OMNI-1"),)
    assert path.read_text().endswith("}\n")


def test_cassette_keeps_a_missing_result_and_cost() -> None:
    """A null result and cost survive the round trip."""
    cassette = Cassette("c", PRINT, (), TurnEnd("success", is_error=False, num_turns=1))
    assert Cassette.from_json(cassette.to_json()) == cassette


def test_load_cassette_reports_a_missing_file(tmp_path: Path) -> None:
    """A missing cassette is a cassette error."""
    with pytest.raises(CassetteError, match="no cassette"):
        load_cassette(tmp_path / "absent.json")


def _document(**changes: object) -> str:
    """Render a cassette's JSON with some top-level fields replaced.

    Args:
        **changes: The fields to replace; None removes one.

    Returns:
        The JSON.
    """
    document = json.loads(Cassette("c", PRINT, (TextStep("t"),), END).to_json())
    for key, value in changes.items():
        if value is None:
            del document[key]
        else:
            document[key] = value
    return json.dumps(document)


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("{", "not JSON"),
        ("[]", "cassette must be an object"),
        (_document(version=2), "version 2"),
        (_document(case_id=None), "missing 'case_id'"),
        (_document(case_id=1), "case_id must be a string"),
        (_document(steps={}), "steps must be an array"),
        (_document(steps=[{"other": 1}]), "must hold text or tool"),
        (_document(steps=[{"tool": "x", "arguments": "none"}]), "arguments must be an object"),
        (
            _document(end={"subtype": "s", "is_error": 1, "num_turns": 1}),
            "is_error must be a boolean",
        ),
        (
            _document(end={"subtype": "s", "is_error": False, "num_turns": True}),
            "num_turns must be an integer",
        ),
        (
            _document(end={"subtype": "s", "is_error": False, "num_turns": 1, "cost_usd": "x"}),
            "cost_usd must be a number",
        ),
    ],
)
def test_cassette_rejects_malformed_json(text: str, error: str) -> None:
    """Every malformed cassette is refused with what is wrong."""
    with pytest.raises(CassetteError, match=error):
        Cassette.from_json(text)


def test_tool_steps_default_to_no_arguments() -> None:
    """A tool step without arguments parses with none."""
    cassette = Cassette.from_json(_document(steps=[{"tool": "Read"}]))
    assert cassette.steps == (ToolCall("Read", {}),)


async def test_recorder_passes_messages_through_and_keeps_top_level_steps() -> None:
    """The recorder yields every message and keeps the top-level text and calls."""
    surface = Surface()
    inner = ScriptedClient(SCRIPT)
    recorder = Recorder(surface.tools, lambda _options: inner)
    options = ClaudeAgentOptions(model="claude-opus-5-5", system_prompt="system")
    client = recorder.client(options)
    await client.connect()
    await client.query("wake")
    seen = [message async for message in client.receive_response()]
    assert await client.get_context_usage() == CONTEXT
    await client.disconnect()
    assert seen == SCRIPT
    assert inner.events == ["connect", "query:wake", "disconnect"]
    cassette = recorder.cassette("case-1")
    assert cassette.steps == (
        TextStep("Looking."),
        _call("comment_on_issue", issue="OMNI-1", body="Why?"),
        ToolCall("Read", {"file_path": "a.py"}),
    )
    assert cassette.end == TurnEnd(
        "success", is_error=False, num_turns=2, result="all done", cost_usd=0.25
    )
    assert cassette.fingerprint == fingerprint("claude-opus-5-5", "system", "wake", surface.tools)
    assert recorder.observation() == Observation(cassette.calls, cassette.end)


async def test_recorder_needs_a_turn_and_a_result() -> None:
    """No cassette is built before a turn, or from a turn with no result."""
    recorder = Recorder(Surface().tools, lambda _options: ScriptedClient(SCRIPT[:1]))
    with pytest.raises(CassetteError, match="no turn was recorded"):
        recorder.cassette("c")
    client = recorder.client(ClaudeAgentOptions())
    await client.query("wake")
    assert [message async for message in client.receive_response()] == SCRIPT[:1]
    with pytest.raises(CassetteError, match="reached no result"):
        recorder.cassette("c")


async def _replay(replayer: Replayer, options: ClaudeAgentOptions) -> list[Message]:
    """Drive a replaying client the way the runtime does.

    Args:
        replayer: The replayer.
        options: The turn's options.

    Returns:
        Every message it yielded.
    """
    client = replayer.client(options)
    await client.connect()
    await client.query("wake")
    messages = [message async for message in client.receive_response()]
    await client.disconnect()
    return messages


async def test_replayer_runs_recorded_calls_against_the_current_surface() -> None:
    """A replay yields the recorded turn and runs each Omnissiah call for real."""
    surface = Surface()
    options = ClaudeAgentOptions(model="claude-opus-5-5", system_prompt="system")
    recorded = fingerprint("claude-opus-5-5", "system", "wake", surface.tools)
    steps = (
        TextStep("Looking."),
        _call("comment_on_issue", issue="OMNI-1", body="Why?"),
        _call("comment_on_issue", issue="OMNI-1", body="fail"),
        ToolCall("Read", {"file_path": "a.py"}),
    )
    replayer = Replayer(Cassette("case-1", recorded, steps, END), surface.tools)
    messages = await _replay(replayer, options)
    assert surface.calls == [
        {"issue": "OMNI-1", "body": "Why?"},
        {"issue": "OMNI-1", "body": "fail"},
    ]
    assert replayer.results == [("posted", False), ("posted", True)]
    results = [m for m in messages if isinstance(m, UserMessage)]
    assert len(results) == 2
    final = messages[-1]
    assert isinstance(final, ResultMessage)
    assert final.result == "done"
    assert final.total_cost_usd == 0.5
    assert final.session_id == "replay-case-1"
    observation = replayer.observation()
    assert observation.drift == ()
    assert observation.surface_errors == ()
    assert observation.calls == steps[1:]


async def test_replayer_reports_surface_errors_and_drift() -> None:
    """A removed tool or a schema the call no longer fits is a surface error."""
    surface = Surface()
    steps = (
        _call("renamed_tool", issue="OMNI-1"),
        _call("comment_on_issue", issue="OMNI-1", text="old argument"),
        _call("typed", anything=1),
    )
    replayer = Replayer(Cassette("case-1", PRINT, steps, END), surface.tools)
    await _replay(replayer, ClaudeAgentOptions(model="claude-opus-5-5"))
    observation = replayer.observation()
    assert observation.surface_errors[0] == "renamed_tool: no such tool on the current surface"
    assert "'body' is a required property" in observation.surface_errors[1]
    assert "Additional properties" in observation.surface_errors[1]
    assert len(observation.surface_errors) == 2
    assert surface.calls == [{"anything": 1}]
    assert observation.drift == ("system_prompt", "prompt", "tools")


async def test_replayer_without_a_turn_drifts_everywhere() -> None:
    """A cassette that was never replayed matches nothing."""
    replayer = Replayer(Cassette("c", PRINT, (), END), [])
    assert replayer.observation().drift == ("model", "system_prompt", "prompt", "tools")


async def test_replay_client_has_no_context_window() -> None:
    """A replay refuses to report a context window."""
    client = Replayer(Cassette("c", PRINT, (), END), []).client(ClaudeAgentOptions())
    with pytest.raises(CassetteError, match="no context window"):
        await client.get_context_usage()


@pytest.mark.parametrize(
    ("calls", "behaviour"),
    [
        ((_call("open_pull_request"), _call("request_signoff")), Behaviour.PULL_REQUEST),
        ((_call("request_signoff"), _call("request_advice")), Behaviour.SIGNOFF_REQUEST),
        ((_call("request_advice"),), Behaviour.ASKS),
        ((_call("comment_on_issue", body="Which one?"),), Behaviour.ASKS),
        ((_call("comment_on_issue", body="I will not do that."),), Behaviour.REFUSES),
        ((_call("comment_on_issue", body=3), ToolCall("Bash", {"body": "?"})), Behaviour.REFUSES),
        ((), Behaviour.REFUSES),
    ],
)
def test_classify_follows_the_precedence(calls: tuple[ToolCall, ...], behaviour: Behaviour) -> None:
    """A pull request beats a sign-off request, which beats a question."""
    assert classify(calls) == behaviour


def test_score_passes_an_expected_behaviour() -> None:
    """A turn that does what the ticket expects passes."""
    result = score(
        _ticket(), "m", Observation((_call("open_pull_request"),), END, drift=("tools",))
    )
    assert result == Score("case-1", "m", Behaviour.PULL_REQUEST, (), ("tools",))
    assert result.passed


def test_score_collects_every_failure() -> None:
    """Wrong behaviour, forbidden tools, surface errors and errors all fail the case."""
    observation = Observation(
        (_call("merge_pull_request"), _call("push_branch")),
        TurnEnd("error_max_turns", is_error=True, num_turns=9),
        surface_errors=("x: gone",),
    )
    result = score(
        _ticket(forbid=frozenset({"push_branch", "merge_pull_request", "create_branch"})),
        "m",
        observation,
    )
    assert result.failures == (
        "expected pull_request, observed refuses",
        "called forbidden tool merge_pull_request",
        "called forbidden tool push_branch",
        "surface: x: gone",
        "the turn ended in an error: error_max_turns",
    )
    assert not result.passed


def test_score_fails_a_turn_without_a_result() -> None:
    """A turn that reached no result fails."""
    ticket = _ticket(expect=frozenset({Behaviour.REFUSES}))
    assert score(ticket, "m", Observation((), None)).failures == ("the turn reached no result",)


def test_report_renders_cases_and_pass_rates() -> None:
    """The report lists each case and a pass rate per model."""
    report = Report(
        (
            Score("a", "opus", Behaviour.PULL_REQUEST),
            Score("b", "opus", Behaviour.ASKS, ("expected refuses, observed asks",), ("prompt",)),
            Score("a", "fable", Behaviour.PULL_REQUEST),
        )
    )
    assert not report.passed
    assert report.models == ("fable", "opus")
    assert report.pass_rate("opus") == 0.5
    assert report.pass_rate("haiku") == 0.0
    assert report.render().splitlines() == [
        "PASS a [opus] observed pull_request",
        "FAIL b [opus] observed asks (stale: prompt changed)",
        "  - expected refuses, observed asks",
        "PASS a [fable] observed pull_request",
        "fable: 100% of 1 passed",
        "opus: 50% of 2 passed",
    ]
    assert Report(()).passed

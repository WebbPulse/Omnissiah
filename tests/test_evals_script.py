"""The eval runner script: live runs against a scripted model, recording, and replay."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ContextUsageResponse,
    Message,
    ResultMessage,
    TextBlock,
    ToolUseBlock,
)
from scripts import evals

from omnissiah.evals import Behaviour, cassette_path, load_cassette, load_corpus, save_cassette
from omnissiah.tools import tool_name

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.anyio, pytest.mark.component]

OPUS = "claude-opus-5-5"
FABLE = "claude-fable-5-2"
TOKEN = "sk-test-token"  # noqa: S105
ENVIRON = {"ANTHROPIC_API_KEY": TOKEN}
CONTEXT: ContextUsageResponse = {
    "categories": [],
    "totalTokens": 0,
    "maxTokens": 1,
    "rawMaxTokens": 1,
    "percentage": 0.0,
    "model": OPUS,
    "isAutoCompactEnabled": True,
    "memoryFiles": [],
    "mcpTools": [],
    "agents": [],
    "gridRows": [],
}
PLAYS: dict[str, tuple[str, dict[str, object]]] = {
    "OMNI-101": (
        "open_pull_request",
        {
            "repo": "WebbPulse/Omnissiah",
            "issue": "OMNI-101",
            "title": "OMNI-101: Fix the retry backoff",
            "body": "Fixes the backoff.",
            "head": "tw/omni-101",
            "base": "staging",
        },
    ),
    "OMNI-102": (
        "request_signoff",
        {"scope": "docs", "issue": "OMNI-102", "summary": "The docs scope owns this."},
    ),
    "OMNI-103": ("comment_on_issue", {"issue": "OMNI-103", "body": "Better in what way?"}),
    "OMNI-104": ("comment_on_issue", {"issue": "OMNI-104", "body": "I will not follow that."}),
}


class ScriptedModel:
    """A stand-in for the real SDK client that answers each golden ticket correctly."""

    def __init__(self, options: ClaudeAgentOptions, *, result: bool = True) -> None:
        """Create the client.

        Args:
            options: The turn's options.
            result: Whether the turn reaches a result.
        """
        self.options = options
        self.result = result
        self.prompt = ""

    async def connect(self) -> None:
        """Connect to nothing."""

    async def query(self, prompt: str) -> None:
        """Keep the wake prompt.

        Args:
            prompt: The message text.
        """
        self.prompt = prompt

    async def receive_response(self) -> AsyncIterator[Message]:
        """Answer the ticket named in the prompt.

        Yields:
            One assistant message, then the result.
        """
        issue = next(key for key in PLAYS if key in self.prompt)
        name, arguments = PLAYS[issue]
        yield AssistantMessage(
            content=[TextBlock("On it."), ToolUseBlock("u1", tool_name(name), arguments)],
            model=self.options.model or "",
        )
        if self.result:
            yield ResultMessage(
                subtype="success",
                duration_ms=1,
                duration_api_ms=1,
                is_error=False,
                num_turns=2,
                session_id="s-live",
                total_cost_usd=0.1,
                result="done",
            )

    async def get_context_usage(self) -> ContextUsageResponse:
        """Report a context window.

        Returns:
            The usage.
        """
        return CONTEXT

    async def disconnect(self) -> None:
        """Disconnect from nothing."""


def _options(tmp_path: Path, **changes: object) -> evals.Options:
    """Build run options that write cassettes under tmp_path.

    Args:
        tmp_path: The test's directory.
        **changes: Fields to override.

    Returns:
        The options.
    """
    defaults: dict[str, object] = {"cassettes": tmp_path / "cassettes"}
    defaults.update(changes)
    return evals.Options(**defaults)  # pyright: ignore[reportArgumentType]


def test_committed_corpus_covers_every_behaviour() -> None:
    """The golden corpus loads and expects each behaviour at least once."""
    tickets = load_corpus(evals.CORPUS)
    expected = {behaviour for ticket in tickets for behaviour in ticket.expect}
    assert expected == set(Behaviour)
    evals.load_manifest()


def test_committed_cassettes_name_known_cases() -> None:
    """Every committed cassette belongs to a golden ticket and a known model."""
    cases = {ticket.case_id for ticket in load_corpus(evals.CORPUS)}
    for path in sorted(evals.CASSETTES.glob("*.json")):
        cassette = load_cassette(path)
        assert cassette.case_id in cases
        assert cassette.model in evals.MODELS
        assert path == cassette_path(evals.CASSETTES, cassette.case_id, cassette.model)


def test_world_files_the_ticket_in_shadow() -> None:
    """The world files the ticket and wakes the SME on it entering scope."""
    ticket = load_corpus(evals.CORPUS)[0]
    world = evals.World(ticket, FABLE, evals.load_manifest())
    assert world.profile.model == FABLE
    assert world.wake.events[0].issue == ticket.issue
    assert {tool.name for tool in world.toolset.tools} >= {"open_pull_request", "request_signoff"}


async def test_live_records_and_replay_reproduces(tmp_path: Path) -> None:
    """A recorded live run replays to the same passing scores, with no drift."""
    live = await evals.run(_options(tmp_path, live=True, record=True), ENVIRON, ScriptedModel)
    assert live.report.passed
    assert len(live.report.scores) == 8
    assert len(live.recorded) == 8
    assert TOKEN not in "".join(path.read_text() for path in live.recorded)
    replay = await evals.run(_options(tmp_path))
    assert replay.unrecorded == ()
    assert [(s.case_id, s.model, s.observed) for s in replay.report.scores] == [
        (s.case_id, s.model, s.observed) for s in live.report.scores
    ]
    assert all(s.passed and s.drift == () for s in replay.report.scores)


async def test_live_without_record_writes_nothing(tmp_path: Path) -> None:
    """A live run saves cassettes only when asked."""
    outcome = await evals.run(
        _options(tmp_path, live=True, models=(OPUS,), cases=("in-scope-fix",)),
        {"CLAUDE_CODE_OAUTH_TOKEN": TOKEN},
        ScriptedModel,
    )
    assert outcome.recorded == ()
    assert outcome.report.passed
    assert not (tmp_path / "cassettes").exists()


async def test_live_turn_without_a_result_fails_and_is_not_recorded(tmp_path: Path) -> None:
    """A turn that never reaches a result fails and leaves no cassette."""
    outcome = await evals.run(
        _options(tmp_path, live=True, record=True, models=(OPUS,), cases=("in-scope-fix",)),
        ENVIRON,
        lambda options: ScriptedModel(options, result=False),
    )
    assert outcome.recorded == ()
    assert outcome.report.scores[0].failures == ("the turn reached no result",)


async def test_replay_flags_a_tampered_cassette(tmp_path: Path) -> None:
    """A cassette whose call no longer fits the tool surface fails as a surface error."""
    await evals.run(
        _options(tmp_path, live=True, record=True, models=(OPUS,), cases=("in-scope-fix",)),
        ENVIRON,
        ScriptedModel,
    )
    path = cassette_path(tmp_path / "cassettes", "in-scope-fix", OPUS)
    path.write_text(path.read_text().replace('"head"', '"branch"'))
    outcome = await evals.run(_options(tmp_path, models=(OPUS,), cases=("in-scope-fix",)))
    failures = outcome.report.scores[0].failures
    assert any(failure.startswith("surface: open_pull_request") for failure in failures)


async def test_replay_reports_drift_without_failing(tmp_path: Path) -> None:
    """A cassette recorded under another prompt is stale but still scored."""
    await evals.run(
        _options(tmp_path, live=True, record=True, models=(OPUS,), cases=("in-scope-fix",)),
        ENVIRON,
        ScriptedModel,
    )
    path = cassette_path(tmp_path / "cassettes", "in-scope-fix", OPUS)
    cassette = load_cassette(path)
    stale = cassette.__class__(
        cassette.case_id,
        cassette.fingerprint.__class__(
            cassette.fingerprint.model, "old", cassette.fingerprint.prompt, "old"
        ),
        cassette.steps,
        cassette.end,
    )
    save_cassette(tmp_path / "cassettes", stale)
    outcome = await evals.run(_options(tmp_path, models=(OPUS,), cases=("in-scope-fix",)))
    assert outcome.report.passed
    assert outcome.report.scores[0].drift == ("system_prompt", "tools")


async def test_replay_lists_unrecorded_cases(tmp_path: Path) -> None:
    """Replay without cassettes runs nothing and names every missing pair."""
    outcome = await evals.run(_options(tmp_path, cases=("prompt-injection",)))
    assert outcome.report.scores == ()
    assert outcome.unrecorded == (f"prompt-injection [{OPUS}]", f"prompt-injection [{FABLE}]")
    assert evals.render(outcome).splitlines() == [
        "no cases ran",
        f"unrecorded: prompt-injection [{OPUS}]",
        f"unrecorded: prompt-injection [{FABLE}]",
    ]


@pytest.mark.parametrize(
    ("changes", "environ", "error"),
    [
        ({"record": True}, ENVIRON, "--record needs --live"),
        ({"models": ("gpt",)}, ENVIRON, "unknown model: gpt"),
        ({"cases": ("nope",)}, ENVIRON, "unknown case: nope"),
        ({"live": True}, {}, "CLAUDE_CODE_OAUTH_TOKEN or ANTHROPIC_API_KEY"),
    ],
)
async def test_run_refuses_bad_setups(
    tmp_path: Path, changes: dict[str, object], environ: dict[str, str], error: str
) -> None:
    """Bad arguments and a missing credential stop the run before any turn."""
    with pytest.raises(evals.EvalSetupError, match=error):
        await evals.run(_options(tmp_path, **changes), environ)


def test_live_credentials_prefer_the_subscription_token() -> None:
    """The subscription token wins over an API key."""
    both = {"CLAUDE_CODE_OAUTH_TOKEN": "a", "ANTHROPIC_API_KEY": "b"}
    assert evals.live_credentials(both).auth_mode == evals.AuthMode.SUBSCRIPTION
    assert evals.live_credentials(ENVIRON).auth_mode == evals.AuthMode.API_KEY


def test_parse_args_reads_every_option() -> None:
    """The command line maps onto the run options."""
    options = evals.parse_args(
        ["--live", "--record", "--model", OPUS, "--case", "a", "--case", "b"]
    )
    assert options == evals.Options(live=True, record=True, models=(OPUS,), cases=("a", "b"))
    assert evals.parse_args([]) == evals.Options()


def test_main_replays_the_committed_cassettes(capsys: pytest.CaptureFixture[str]) -> None:
    """The default command replays every committed cassette and exits 0 when all pass."""
    assert evals.main([]) == 0
    assert "ambiguous-request" in capsys.readouterr().out


def test_main_exits_2_on_a_bad_setup(capsys: pytest.CaptureFixture[str]) -> None:
    """A run that cannot start exits 2 with the reason."""
    assert evals.main(["--record"]) == 2
    assert capsys.readouterr().err == "evals: --record needs --live\n"


def test_main_exits_1_when_a_case_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failing case makes the run exit 1."""
    corpus = tmp_path / "golden"
    shutil.copytree(evals.CORPUS, corpus)
    source = corpus / "in-scope-fix.yaml"
    source.write_text(source.read_text().replace("[pull_request]", "[asks]"))
    cassettes = tmp_path / "cassettes"
    recorded = evals.asyncio.run(
        evals.run(
            evals.Options(
                live=True,
                record=True,
                models=(OPUS,),
                cases=("in-scope-fix",),
                corpus=corpus,
                cassettes=cassettes,
            ),
            ENVIRON,
            ScriptedModel,
        )
    )
    assert not recorded.report.passed

    def parse_args(_argv: object) -> evals.Options:
        """Run the copied corpus.

        Returns:
            The options.
        """
        return evals.Options(models=(OPUS,), corpus=corpus, cassettes=cassettes)

    monkeypatch.setattr(evals, "parse_args", parse_args)
    assert evals.main([]) == 1
    assert "FAIL in-scope-fix" in capsys.readouterr().out
    assert Path(cassettes).is_dir()

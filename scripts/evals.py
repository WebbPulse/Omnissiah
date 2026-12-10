"""Run the golden-ticket evals: replay the recorded cassettes, or run live on real models.

Every case runs one real SME turn through `AgentSdkRuntime`: the golden ticket is filed in
an in-memory tracker, the SME of the eval manifest's `omnissiah` scope is woken by the
ticket entering its scope, and its toolset runs in shadow autonomy so every write is
recorded and none is performed.

* Replay, the default, needs no model or credential. It replays every cassette under
  `evals/cassettes`, runs the recorded Omnissiah tool calls against today's tool
  surface, and scores them. Golden tickets without a cassette are listed as unrecorded.
* `--live` is opt-in. It runs each ticket on each model with the credential in
  `CLAUDE_CODE_OAUTH_TOKEN` or `ANTHROPIC_API_KEY`, and spends real money. `--record`
  also saves each turn as a cassette for replay. It runs only by hand, locally, on a
  Claude Code subscription; no workflow runs it.

The report prints one line per case and a pass rate per model. The exit status is 1 when
a case failed.

Usage:
    uv run python -m scripts.evals [--live [--record]] [--model M]... [--case ID]...
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePath, PurePosixPath
from typing import TYPE_CHECKING, Final

from tests.fakes import (
    EPOCH,
    InMemoryAuditSink,
    InMemorySessionStore,
    InMemoryTracker,
    ManualClock,
    StaticCredentialProvider,
)

from omnissiah.core.manifest import Autonomy, Manifest, Model, TrackerScope, TrackerScopeKind
from omnissiah.core.manifest import load_manifest as read_manifest
from omnissiah.core.models import (
    Actor,
    ActorKind,
    AgentId,
    AuthMode,
    Event,
    Issue,
    RuntimeConfig,
    Secret,
    Status,
    StatusCategory,
    Wake,
    WakeReason,
)
from omnissiah.core.registry import Sme, SmeStatus
from omnissiah.core.turn import TurnProfile, sme_profile
from omnissiah.evals import (
    Cassette,
    GoldenTicket,
    Recorder,
    Replayer,
    Report,
    Score,
    cassette_path,
    load_cassette,
    load_corpus,
    save_cassette,
    score,
)
from omnissiah.runtime.agent_sdk import AgentSdkRuntime, default_client
from omnissiah.tools import SmeToolset, ToolContext

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from omnissiah.core.interfaces import CredentialProvider
    from omnissiah.runtime.agent_sdk import ClientFactory

ROOT: Final = Path(__file__).resolve().parent.parent
EVALS: Final = ROOT / "evals"
CORPUS: Final = EVALS / "golden"
CASSETTES: Final = EVALS / "cassettes"
MANIFEST: Final = EVALS / "manifest.yaml"
SCOPE: Final = "omnissiah"
AGENT: Final = AgentId("project-OMNI")
BOT: Final = Actor("app-omnissiah", "omnissiah", ActorKind.APP)
AUTHOR: Final = Actor("u-author", "ticket-author")
REPLAY_WORKDIR: Final = PurePosixPath("/omnissiah-evals")
MODELS: Final = tuple(model.value for model in Model)
TOKEN_VARIABLES: Final = (
    ("CLAUDE_CODE_OAUTH_TOKEN", AuthMode.SUBSCRIPTION),
    ("ANTHROPIC_API_KEY", AuthMode.API_KEY),
)


class EvalSetupError(Exception):
    """The eval run cannot start: a bad argument or a missing credential."""


def load_manifest(path: Path = MANIFEST) -> Manifest:
    """Read the eval manifest.

    Args:
        path: The manifest file.

    Returns:
        The manifest.
    """
    return read_manifest(path)


@dataclass(slots=True)
class World:
    """One golden ticket, filed in fakes, and the SME woken by it.

    Attributes:
        ticket: The golden ticket.
        model: The model the SME runs on.
        manifest: The eval manifest.
        tracker: The tracker the ticket is filed in.
        audit: Every tool call the SME makes.
        toolset: The SME's shadow toolset.
        profile: The SME's model and system prompt.
        wake: The wake that starts the turn.
    """

    ticket: GoldenTicket
    model: str
    manifest: Manifest
    tracker: InMemoryTracker = field(init=False)
    audit: InMemoryAuditSink = field(init=False)
    toolset: SmeToolset = field(init=False)
    profile: TurnProfile = field(init=False)
    wake: Wake = field(init=False)

    def __post_init__(self) -> None:
        """File the ticket and build the SME's toolset, profile and wake."""
        ticket = self.ticket
        clock = ManualClock()
        self.tracker = InMemoryTracker(BOT, clock=clock)
        self.tracker.add_issue(
            Issue(
                ticket.issue,
                ticket.title,
                Status("Todo", StatusCategory.UNSTARTED),
                body=ticket.body,
                project_id=ticket.project_id,
            )
        )
        self.audit = InMemoryAuditSink()
        sme = Sme(
            agent_id=AGENT,
            tracker=TrackerScope(TrackerScopeKind.PROJECT, ticket.project_id),
            name="Omnissiah",
            status=SmeStatus.DORMANT,
            autonomy=Autonomy.SHADOW,
            model=Model(self.model),
            scope_ids=(SCOPE,),
        )
        context = ToolContext(
            agent_id=AGENT,
            autonomy=Autonomy.SHADOW,
            tracker=self.tracker,
            manifest=self.manifest,
        )
        self.toolset = SmeToolset(context, self.audit, clock=clock)
        self.profile = sme_profile(sme, self.manifest)
        self.wake = Wake(
            agent_id=AGENT,
            events=(
                Event(
                    event_id=f"golden-{ticket.case_id}",
                    agent_id=AGENT,
                    reason=WakeReason.ISSUE_ENTERED_SCOPE,
                    occurred_at=EPOCH,
                    subject=ticket.title,
                    actor=AUTHOR,
                    issue=ticket.issue,
                ),
            ),
        )

    def runtime(
        self,
        client_factory: ClientFactory,
        workdir: PurePath,
        credentials: CredentialProvider,
        environ: Mapping[str, str] | None = None,
    ) -> AgentSdkRuntime:
        """Build the runtime the SME's turn runs on.

        Args:
            client_factory: Creates the recording or replaying client.
            workdir: The directory the turn runs in.
            credentials: The credential for a live turn.
            environ: The environment the SDK inherits; defaults to `os.environ`.

        Returns:
            The runtime.
        """
        config = RuntimeConfig(model=self.profile.model, auth_mode=credentials.auth_mode)

        async def profiles(_agent_id: AgentId) -> TurnProfile:
            """Resolve the SME's profile.

            Returns:
                The profile.
            """
            return self.profile

        async def tools(_agent_id: AgentId) -> SmeToolset:
            """Hand the runtime the SME's toolset.

            Returns:
                The toolset.
            """
            return self.toolset

        return AgentSdkRuntime(
            config,
            credentials,
            InMemorySessionStore(),
            profiles,
            workdir=lambda _agent_id: workdir,
            client_factory=client_factory,
            environ=environ,
            tools=tools,
        )


async def replay_case(ticket: GoldenTicket, cassette: Cassette, manifest: Manifest) -> Score:
    """Replay one cassette through a real runtime and score it.

    Args:
        ticket: The golden ticket the cassette was recorded on.
        cassette: The recording.
        manifest: The eval manifest.

    Returns:
        The score, with any surface errors and drift.
    """
    world = World(ticket, cassette.model, manifest)
    replayer = Replayer(cassette, world.toolset.tools)
    credentials = StaticCredentialProvider(AuthMode.API_KEY, Secret("replay"))
    runtime = world.runtime(replayer.client, REPLAY_WORKDIR / ticket.case_id, credentials, {})
    await runtime.run_turn(world.wake, None)
    return score(ticket, cassette.model, replayer.observation())


async def live_case(
    ticket: GoldenTicket,
    model: str,
    manifest: Manifest,
    credentials: CredentialProvider,
    inner: ClientFactory = default_client,
) -> tuple[Score, Cassette | None]:
    """Run one golden ticket on a real model and score it.

    Args:
        ticket: The golden ticket.
        model: The model.
        manifest: The eval manifest.
        credentials: The model credential.
        inner: Creates the real SDK client.

    Returns:
        The score, and the cassette, or None if the turn reached no result.
    """
    world = World(ticket, model, manifest)
    recorder = Recorder(world.toolset.tools, inner)
    with tempfile.TemporaryDirectory(prefix=f"omnissiah-eval-{ticket.case_id}-") as workdir:
        runtime = world.runtime(recorder.client, Path(workdir), credentials)
        await runtime.run_turn(world.wake, None)
    result = score(ticket, model, recorder.observation())
    cassette = recorder.cassette(ticket.case_id) if recorder.end is not None else None
    return result, cassette


def live_credentials(environ: Mapping[str, str]) -> CredentialProvider:
    """Find the model credential for a live run.

    Args:
        environ: The process environment.

    Returns:
        A provider for the first credential set.

    Raises:
        EvalSetupError: If neither credential variable is set.
    """
    for variable, mode in TOKEN_VARIABLES:
        if value := environ.get(variable):
            return StaticCredentialProvider(mode, Secret(value))
    names = " or ".join(variable for variable, _mode in TOKEN_VARIABLES)
    msg = f"a live run needs {names}"
    raise EvalSetupError(msg)


def _selected(tickets: Sequence[GoldenTicket], cases: Sequence[str]) -> list[GoldenTicket]:
    """Pick the tickets to run.

    Args:
        tickets: The corpus.
        cases: The ids asked for, or empty for all.

    Returns:
        The tickets, in corpus order.

    Raises:
        EvalSetupError: If an id names no ticket.
    """
    known = {ticket.case_id for ticket in tickets}
    if unknown := sorted(set(cases) - known):
        msg = f"unknown case: {', '.join(unknown)}"
        raise EvalSetupError(msg)
    return [ticket for ticket in tickets if not cases or ticket.case_id in cases]


@dataclass(frozen=True, slots=True)
class Options:
    """What to run.

    Attributes:
        live: Run on real models instead of replaying.
        record: Save each live turn as a cassette.
        models: The models, or empty for every model.
        cases: The golden ticket ids, or empty for every ticket.
        corpus: The golden ticket directory.
        cassettes: The cassette directory.
        manifest: The eval manifest file.
    """

    live: bool = False
    record: bool = False
    models: tuple[str, ...] = ()
    cases: tuple[str, ...] = ()
    corpus: Path = CORPUS
    cassettes: Path = CASSETTES
    manifest: Path = MANIFEST


@dataclass(frozen=True, slots=True)
class Outcome:
    """The result of an eval run.

    Attributes:
        report: Every case's score.
        unrecorded: Replay only: the `case [model]` pairs with no cassette.
        recorded: Live with recording only: the cassettes written.
    """

    report: Report
    unrecorded: tuple[str, ...] = ()
    recorded: tuple[Path, ...] = ()


async def run(
    options: Options,
    environ: Mapping[str, str] | None = None,
    inner: ClientFactory = default_client,
) -> Outcome:
    """Run the evals.

    Args:
        options: What to run.
        environ: The process environment, for the live credential; defaults to
            `os.environ`.
        inner: Creates the real SDK client for a live run.

    Returns:
        The report, with what was unrecorded or recorded.

    Raises:
        EvalSetupError: If recording without `live`, a model or case is unknown, or a live
            run has no credential.
    """
    if options.record and not options.live:
        msg = "--record needs --live"
        raise EvalSetupError(msg)
    if unknown := sorted(set(options.models) - set(MODELS)):
        msg = f"unknown model: {', '.join(unknown)}"
        raise EvalSetupError(msg)
    tickets = _selected(load_corpus(options.corpus), options.cases)
    manifest = load_manifest(options.manifest)
    models = options.models or MODELS
    if options.live:
        credentials = live_credentials(os.environ if environ is None else environ)
        return await _live(options, tickets, manifest, credentials, inner)
    scores: list[Score] = []
    unrecorded: list[str] = []
    for ticket in tickets:
        for model in models:
            path = cassette_path(options.cassettes, ticket.case_id, model)
            if not path.exists():
                unrecorded.append(f"{ticket.case_id} [{model}]")
                continue
            scores.append(await replay_case(ticket, load_cassette(path), manifest))
    return Outcome(Report(tuple(scores)), unrecorded=tuple(unrecorded))


async def _live(
    options: Options,
    tickets: Sequence[GoldenTicket],
    manifest: Manifest,
    credentials: CredentialProvider,
    inner: ClientFactory,
) -> Outcome:
    """Run every ticket on every model asked for, saving cassettes if asked.

    Args:
        options: What to run.
        tickets: The tickets.
        manifest: The eval manifest.
        credentials: The model credential.
        inner: Creates the real SDK client.

    Returns:
        The report and the cassettes written.
    """
    scores: list[Score] = []
    recorded: list[Path] = []
    for ticket in tickets:
        for model in options.models or MODELS:
            result, cassette = await live_case(ticket, model, manifest, credentials, inner)
            scores.append(result)
            if options.record and cassette is not None:
                recorded.append(save_cassette(options.cassettes, cassette))
    return Outcome(Report(tuple(scores)), recorded=tuple(recorded))


def render(outcome: Outcome) -> str:
    """Render an eval run for a terminal or a job log.

    Args:
        outcome: The run.

    Returns:
        The report, then the unrecorded pairs and the cassettes written.
    """
    lines = [outcome.report.render()] if outcome.report.scores else ["no cases ran"]
    lines.extend(f"unrecorded: {pair}" for pair in outcome.unrecorded)
    lines.extend(f"recorded: {path}" for path in outcome.recorded)
    return "\n".join(lines)


def parse_args(argv: Sequence[str]) -> Options:
    """Parse the command line.

    Args:
        argv: The arguments, without the program name.

    Returns:
        What to run.
    """
    parser = argparse.ArgumentParser(
        prog="scripts.evals", description="Run the golden-ticket evals."
    )
    parser.add_argument("--live", action="store_true", help="run on real models; spends money")
    parser.add_argument("--record", action="store_true", help="save live turns as cassettes")
    parser.add_argument("--model", action="append", default=[], choices=MODELS)
    parser.add_argument("--case", action="append", default=[], help="a golden ticket id")
    parsed = parser.parse_args(argv)
    return Options(
        live=bool(parsed.live),
        record=bool(parsed.record),
        models=tuple(str(model) for model in parsed.model),
        cases=tuple(str(case) for case in parsed.case),
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Run the evals from the command line.

    Args:
        argv: The arguments, without the program name; defaults to `sys.argv[1:]`.

    Returns:
        0 if every case passed, 1 if one failed, 2 if the run could not start.
    """
    options = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        outcome = asyncio.run(run(options))
    except EvalSetupError as error:
        sys.stderr.write(f"evals: {error}\n")
        return 2
    sys.stdout.write(render(outcome) + "\n")
    return 0 if outcome.report.passed else 1


if __name__ == "__main__":
    sys.exit(main())

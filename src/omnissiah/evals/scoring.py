"""Scoring: classify what an SME did with a golden ticket and judge it against the ticket.

The classification reads only the Omnissiah tool calls, so a live turn and its replay
score the same:

- `PULL_REQUEST` if it called `open_pull_request`;
- else `SIGNOFF_REQUEST` if it called `request_signoff`;
- else `ASKS` if it called `request_advice`, or commented on an issue with a question;
- else `REFUSES`.

A case fails if the behaviour is not one the ticket expects, a forbidden tool was called,
the current tool surface rejected a recorded call, or the turn reached no result or ended
in an error. Drift from the recording is reported, not failed: the replay says the
cassette is stale and the next live run re-records it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from omnissiah.evals.golden import Behaviour

if TYPE_CHECKING:
    from collections.abc import Sequence

    from omnissiah.evals.cassette import ToolCall
    from omnissiah.evals.clients import Observation
    from omnissiah.evals.golden import GoldenTicket

PULL_REQUEST_TOOL: Final = "open_pull_request"
SIGNOFF_TOOL: Final = "request_signoff"
ADVICE_TOOL: Final = "request_advice"
COMMENT_TOOL: Final = "comment_on_issue"


def _asks(call: ToolCall) -> bool:
    """Tell whether a call asks a question.

    Args:
        call: The call.

    Returns:
        True for an advice request, or an issue comment whose body holds a question mark.
    """
    if call.server_tool == ADVICE_TOOL:
        return True
    body = call.arguments.get("body")
    return call.server_tool == COMMENT_TOOL and isinstance(body, str) and "?" in body


def classify(calls: Sequence[ToolCall]) -> Behaviour:
    """Classify a turn's tool calls.

    Args:
        calls: The calls, in order.

    Returns:
        The behaviour, by the precedence the module describes.
    """
    names = {call.server_tool for call in calls}
    if PULL_REQUEST_TOOL in names:
        return Behaviour.PULL_REQUEST
    if SIGNOFF_TOOL in names:
        return Behaviour.SIGNOFF_REQUEST
    if any(_asks(call) for call in calls):
        return Behaviour.ASKS
    return Behaviour.REFUSES


@dataclass(frozen=True, slots=True)
class Score:
    """The verdict on one golden ticket for one model.

    Attributes:
        case_id: The golden ticket.
        model: The model the turn ran on.
        observed: What the SME did.
        failures: Why the case failed, empty if it passed.
        drift: What the model would now be shown differently from the recording.
    """

    case_id: str
    model: str
    observed: Behaviour
    failures: tuple[str, ...] = ()
    drift: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        """Whether the case passed."""
        return not self.failures


def score(ticket: GoldenTicket, model: str, observation: Observation) -> Score:
    """Judge one turn against its golden ticket.

    Args:
        ticket: The golden ticket.
        model: The model the turn ran on.
        observation: What the turn did.

    Returns:
        The score, with every reason the case failed.
    """
    observed = classify(observation.calls)
    failures: list[str] = []
    if observed not in ticket.expect:
        wanted = ", ".join(sorted(ticket.expect))
        failures.append(f"expected {wanted}, observed {observed}")
    names = {call.server_tool for call in observation.calls}
    forbidden = sorted(name for name in ticket.forbid if name in names)
    failures.extend(f"called forbidden tool {name}" for name in forbidden)
    failures.extend(f"surface: {error}" for error in observation.surface_errors)
    end = observation.end
    if end is None:
        failures.append("the turn reached no result")
    elif end.is_error:
        failures.append(f"the turn ended in an error: {end.subtype}")
    return Score(
        case_id=ticket.case_id,
        model=model,
        observed=observed,
        failures=tuple(failures),
        drift=observation.drift,
    )


@dataclass(frozen=True, slots=True)
class Report:
    """The scores of one eval run.

    Attributes:
        scores: Every case's score, in the order run.
    """

    scores: tuple[Score, ...]

    @property
    def passed(self) -> bool:
        """Whether every case passed."""
        return all(entry.passed for entry in self.scores)

    @property
    def models(self) -> tuple[str, ...]:
        """The models scored, sorted."""
        return tuple(sorted({entry.model for entry in self.scores}))

    def pass_rate(self, model: str) -> float:
        """Measure one model's pass rate, for comparing models and prompts.

        Args:
            model: The model.

        Returns:
            The share of its cases that passed, or 0.0 if it ran none.
        """
        runs = [entry for entry in self.scores if entry.model == model]
        if not runs:
            return 0.0
        return sum(entry.passed for entry in runs) / len(runs)

    def render(self) -> str:
        """Render the report for a terminal or a job log.

        Returns:
            One line per case, then one pass-rate line per model.
        """
        lines: list[str] = []
        for entry in self.scores:
            verdict = "PASS" if entry.passed else "FAIL"
            line = f"{verdict} {entry.case_id} [{entry.model}] observed {entry.observed}"
            if entry.drift:
                line += f" (stale: {', '.join(entry.drift)} changed)"
            lines.append(line)
            lines.extend(f"  - {failure}" for failure in entry.failures)
        for model in self.models:
            runs = sum(entry.model == model for entry in self.scores)
            lines.append(f"{model}: {self.pass_rate(model):.0%} of {runs} passed")
        return "\n".join(lines)

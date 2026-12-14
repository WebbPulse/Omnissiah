"""Verification gates: the evidence an SME gathers before it opens a pull request.

A scope's manifest says which checks it requires and how to run them locally. Before an
SME opens or updates a pull request it runs every such check in its worktree, through a
`Verifier`, and gets back a `VerificationRecord` for the commit it verified. `gate`
decides from that record whether the pull request may be opened, and `render_evidence`
turns the record into a markdown block for the pull request body and the ticket.

Everything here is pure. Running the commands is the `Verifier`'s job, outside core.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from omnissiah.core.manifest import Manifest, Scope, VerificationCheck

SHORT_SHA_LENGTH = 12
_BACKTICK_RUN = re.compile(r"`+")


class CheckStatus(StrEnum):
    """How one check run ended.

    Attributes:
        PASSED: The command exited with status 0.
        FAILED: The command exited with a non-zero status.
        TIMED_OUT: The command ran past its timeout and was killed.
        ERROR: The command could not be started.
    """

    PASSED = "passed"
    FAILED = "failed"
    TIMED_OUT = "timed out"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class CheckEvidence:
    """What one check run produced.

    Attributes:
        name: The check name.
        command: The command that ran, redacted.
        cwd: The repository-relative directory it ran in, or an empty string for the root.
        status: How the run ended.
        exit_code: The exit status, or None if the command timed out or never started.
        duration_seconds: How long the run took.
        output: Combined stdout and stderr, redacted and truncated, or why it could not
            start.
        output_truncated: Whether part of the output was dropped.
    """

    name: str
    command: tuple[str, ...]
    cwd: str
    status: CheckStatus
    exit_code: int | None
    duration_seconds: float
    output: str
    output_truncated: bool = False

    def proves(self, check: VerificationCheck) -> bool:
        """Tell whether this evidence is a run of the given check definition.

        Args:
            check: The check definition.

        Returns:
            True when the name, command and directory all match.
        """
        return (self.name, self.command, self.cwd) == (check.name, check.command, check.cwd)


@dataclass(frozen=True, slots=True)
class VerificationRecord:
    """The evidence from verifying one commit.

    Attributes:
        sha: The commit that was checked out in the worktree.
        evidence: One entry per check run, in run order.
    """

    sha: str
    evidence: tuple[CheckEvidence, ...]


@dataclass(frozen=True, slots=True)
class GateDecision:
    """Whether a pull request may be opened or updated.

    Attributes:
        allowed: True when every required check has passing evidence for the head commit.
        problems: Why the gate is closed, one line each. Empty when it is open.
    """

    allowed: bool
    problems: tuple[str, ...] = ()


def plan_checks(
    manifest: Manifest, scopes: Iterable[Scope], repo: str
) -> tuple[VerificationCheck, ...]:
    """Collect the local checks a change must pass for every scope it touches.

    Args:
        manifest: The manifest that defines the checks.
        scopes: The scopes that own the changed paths.
        repo: The repository as `owner/name`.

    Returns:
        Each distinct check definition once, ordered by scope id and then by each scope's
        `checks` order. Two scopes that define a check name differently both get their run.
    """
    plan: list[VerificationCheck] = []
    for scope in sorted(scopes, key=lambda scope: scope.id):
        for check in manifest.verification_checks(scope, repo):
            if check not in plan:
                plan.append(check)
    return tuple(plan)


def unmapped_scopes(manifest: Manifest, scopes: Iterable[Scope], repo: str) -> tuple[str, ...]:
    """Find the scopes that require checks but define no local command for any of them.

    A scope that maps some of its required checks to local commands leaves the rest to the
    forge. A scope that maps none of them would have nothing verified before a push, so
    each such scope is a reason to close the gate.

    Args:
        manifest: The manifest that defines the checks.
        scopes: The scopes that own the changed paths.
        repo: The repository as `owner/name`.

    Returns:
        One problem line per such scope, ordered by scope id, naming its required checks.
    """
    problems: list[str] = []
    for scope in sorted(scopes, key=lambda scope: scope.id):
        if not scope.checks or manifest.verification_checks(scope, repo):
            continue
        names = ", ".join(_inline_code(name) for name in scope.checks)
        target = "it" if len(scope.checks) == 1 else "any of them"
        problems.append(
            f"scope {scope.id} requires {names} but the manifest defines no local command "
            f"for {target} in {repo}; add a `verification` entry for its checks"
        )
    return tuple(problems)


def gate(
    checks: Sequence[VerificationCheck],
    record: VerificationRecord | None,
    head_sha: str,
    unmapped: Sequence[str] = (),
) -> GateDecision:
    """Decide whether a pull request may be opened or updated.

    Args:
        checks: The checks the change requires, from `plan_checks`.
        record: The evidence gathered, or None if nothing was verified.
        head_sha: The commit the pull request would point at.
        unmapped: The problems from `unmapped_scopes`: scopes whose required checks have
            no local command. Any one closes the gate.

    Returns:
        An open gate when nothing is unmapped and there is nothing to check, or when the
        record is for `head_sha` and the latest run of every required check passed.
        Otherwise a closed gate with every problem found.
    """
    decision = _gate_evidence(checks, record, head_sha)
    if not unmapped:
        return decision
    return GateDecision(allowed=False, problems=(*unmapped, *decision.problems))


def _gate_evidence(
    checks: Sequence[VerificationCheck], record: VerificationRecord | None, head_sha: str
) -> GateDecision:
    """Judge the evidence for the planned checks alone.

    Args:
        checks: The checks the change requires.
        record: The evidence gathered, or None if nothing was verified.
        head_sha: The commit the pull request would point at.

    Returns:
        The decision `gate` makes when no scope is unmapped.
    """
    if not checks:
        return GateDecision(allowed=True)
    if record is None:
        return GateDecision(allowed=False, problems=("no verification evidence was gathered",))
    if record.sha != head_sha:
        return GateDecision(
            allowed=False,
            problems=(
                f"evidence is for {_short(record.sha)}, not the head commit {_short(head_sha)}",
            ),
        )
    problems: list[str] = []
    for check in checks:
        runs = [evidence for evidence in record.evidence if evidence.proves(check)]
        if not runs:
            problems.append(f"{check.name}: no evidence")
            continue
        latest = runs[-1]
        if latest.status is not CheckStatus.PASSED:
            problems.append(f"{check.name}: {_outcome(latest)}")
    return GateDecision(allowed=not problems, problems=tuple(problems))


def render_evidence(record: VerificationRecord, decision: GateDecision) -> str:
    """Render verification evidence as a markdown block for a pull request or ticket.

    Args:
        record: The evidence.
        decision: The gate's decision on it.

    Returns:
        A heading, the gate's verdict, a table of checks and the output of each check
        that did not pass, folded into a `<details>` block.
    """
    verdict = "passed" if decision.allowed else "blocked"
    lines = [
        "### Verification evidence",
        "",
        f"Gate {verdict} for commit {_inline_code(_short(record.sha))}.",
    ]
    lines.extend(f"- {problem}" for problem in decision.problems)
    if not record.evidence:
        lines.extend(["", "No checks ran."])
        return "\n".join(lines) + "\n"
    lines.extend(["", "| Check | Result | Exit | Duration | Command |", "|---|---|---|---|---|"])
    lines.extend(
        "| {} | {} | {} | {:.1f}s | {} |".format(
            _cell(_inline_code(evidence.name)),
            evidence.status.value,
            "-" if evidence.exit_code is None else evidence.exit_code,
            evidence.duration_seconds,
            _cell(_inline_code(_command_line(evidence))),
        )
        for evidence in record.evidence
    )
    for evidence in record.evidence:
        if evidence.status is CheckStatus.PASSED:
            continue
        fence = "`" * max(3, _longest_backtick_run(evidence.output) + 1)
        note = " (truncated)" if evidence.output_truncated else ""
        lines.extend(
            [
                "",
                f"<details><summary>{_escape_html(evidence.name)} output{note}</summary>",
                "",
                f"{fence}text",
                evidence.output.rstrip("\n"),
                fence,
                "",
                "</details>",
            ]
        )
    return "\n".join(lines) + "\n"


def _outcome(evidence: CheckEvidence) -> str:
    """Describe a run that did not pass.

    Args:
        evidence: The run.

    Returns:
        A short phrase such as `failed with exit code 1`.
    """
    if evidence.status is CheckStatus.FAILED:
        return f"failed with exit code {evidence.exit_code}"
    if evidence.status is CheckStatus.TIMED_OUT:
        return f"timed out after {evidence.duration_seconds:.0f}s"
    return "could not start"


def _short(sha: str) -> str:
    """Shorten a commit SHA for display.

    Args:
        sha: The full SHA.

    Returns:
        Its first `SHORT_SHA_LENGTH` characters.
    """
    return sha[:SHORT_SHA_LENGTH]


def _command_line(evidence: CheckEvidence) -> str:
    """Render the command as a shell would read it, with its directory if not the root.

    Args:
        evidence: The run.

    Returns:
        The quoted command line.
    """
    command = shlex.join(evidence.command)
    return f"cd {shlex.quote(evidence.cwd)} && {command}" if evidence.cwd else command


def _longest_backtick_run(text: str) -> int:
    """Measure the longest run of backticks in text.

    Args:
        text: The text.

    Returns:
        The length of the longest run, or 0 if there is none.
    """
    return max((len(run) for run in _BACKTICK_RUN.findall(text)), default=0)


def _inline_code(text: str) -> str:
    """Wrap text in a markdown code span that its own backticks cannot close.

    Args:
        text: The text.

    Returns:
        The code span.
    """
    ticks = "`" * (_longest_backtick_run(text) + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{ticks}{pad}{text}{pad}{ticks}"


def _cell(text: str) -> str:
    """Make text safe inside a markdown table cell.

    Args:
        text: The cell content.

    Returns:
        The content with pipes escaped and newlines flattened.
    """
    return text.replace("|", "\\|").replace("\n", " ")


def _escape_html(text: str) -> str:
    """Escape text for an HTML element's content.

    Args:
        text: The text.

    Returns:
        The text with `&`, `<` and `>` escaped.
    """
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

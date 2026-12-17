"""Tests for verification gates: manifest check definitions, the plan, the gate and evidence."""

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from omnissiah.core.manifest import (
    DEFAULT_CHECK_TIMEOUT_SECONDS,
    ManifestError,
    VerificationCheck,
    parse_manifest,
)
from omnissiah.core.verification import (
    CheckEvidence,
    CheckStatus,
    GateDecision,
    VerificationRecord,
    gate,
    plan_checks,
    render_evidence,
    unmapped_scopes,
)
from tests.fakes import ScriptedVerifier

if TYPE_CHECKING:
    from omnissiah.core.interfaces import Verifier

pytestmark = pytest.mark.anyio

REPO = "WebbPulse/web"
SHA = "0123456789abcdef0123456789abcdef01234567"
OTHER_SHA = "fedcba9876543210fedcba9876543210fedcba98"

MANIFEST = """\
version: 1
scopes:
  - id: web
    tracker: {kind: project, id: WEB}
    repos:
      - repo: WebbPulse/web
        paths: ["**"]
    checks: [lint, test, ci-only]
    autonomy: act
    model: claude-opus-5-5
  - id: ui
    tracker: {kind: initiative, id: PLATFORM}
    repos:
      - repo: WebbPulse/web
        paths: ["packages/ui/**"]
        verification:
          test:
            command: [npm, test]
            cwd: packages/ui
            timeout_seconds: 120
    checks: [test, lint]
    autonomy: propose
    model: claude-opus-5-5
verification:
  lint: {command: [uv, run, ruff, check]}
  test: {command: [uv, run, pytest], timeout_seconds: 300}
"""

WITHOUT_DEFINITIONS = MANIFEST.split("verification:\n  lint", maxsplit=1)[0]

LINT = VerificationCheck("lint", ("uv", "run", "ruff", "check"))
TEST = VerificationCheck("test", ("uv", "run", "pytest"), 300)
UI_TEST = VerificationCheck("test", ("npm", "test"), 120, "packages/ui")


def _evidence(
    check: VerificationCheck, status: CheckStatus = CheckStatus.PASSED, output: str = ""
) -> CheckEvidence:
    """Build evidence for a check.

    Args:
        check: The check that ran.
        status: How it ended.
        output: What it printed.

    Returns:
        The evidence, with exit code 0 for a pass, 2 for a failure and None otherwise.
    """
    exit_code = {CheckStatus.PASSED: 0, CheckStatus.FAILED: 2}.get(status)
    return CheckEvidence(check.name, check.command, check.cwd, status, exit_code, 1.25, output)


def test_manifest_parses_shared_and_repo_definitions() -> None:
    """Definitions load with defaults, normalized directories and per-repo overrides."""
    manifest = parse_manifest(MANIFEST)
    assert manifest.verification == (LINT, TEST)
    assert LINT.timeout_seconds == DEFAULT_CHECK_TIMEOUT_SECONDS
    assert manifest.scope("ui").repos[0].verification == (UI_TEST,)
    assert manifest.verification_checks(manifest.scope("web"), REPO) == (LINT, TEST)
    assert manifest.verification_checks(manifest.scope("ui"), "webbpulse/WEB") == (UI_TEST, LINT)
    assert manifest.verification_checks(manifest.scope("web"), "WebbPulse/other") == (LINT, TEST)


def test_manifest_without_verification_still_parses() -> None:
    """Existing manifests with no definitions stay valid and verify nothing locally."""
    manifest = parse_manifest(WITHOUT_DEFINITIONS)
    assert manifest.verification == ()
    assert manifest.verification_checks(manifest.scope("web"), REPO) == ()


@pytest.mark.parametrize(
    ("definition", "expected"),
    [
        ("{command: []}", "verification.lint.command"),
        ("{command: [ruff], timeout_seconds: 0}", "verification.lint.timeout_seconds"),
        ("{command: [ruff], cwd: ../elsewhere}", "not a valid working directory"),
        ("{command: [ruff], cwd: /abs}", "not a valid working directory"),
        ("{command: [ruff], shell: true}", "Additional properties"),
        ("{}", "'command' is a required property"),
    ],
)
def test_manifest_rejects_bad_definitions(definition: str, expected: str) -> None:
    """Invalid check definitions are reported with their location."""
    text = WITHOUT_DEFINITIONS + f"verification:\n  lint: {definition}\n"
    with pytest.raises(ManifestError, match=expected):
        parse_manifest(text)


def test_plan_dedupes_and_keeps_conflicting_definitions() -> None:
    """The plan orders by scope id and runs both definitions of a name that differ."""
    manifest = parse_manifest(MANIFEST)
    scopes = manifest.owners(REPO, ["packages/ui/button.tsx", "app/main.py"])
    assert plan_checks(manifest, scopes, REPO) == (UI_TEST, LINT, TEST)
    assert plan_checks(manifest, [], REPO) == ()


def test_unmapped_scopes_names_scopes_with_no_local_command() -> None:
    """A scope whose required checks all lack a definition is named with its checks."""
    paths = ["packages/ui/button.tsx", "app/main.py"]
    partial = parse_manifest(WITHOUT_DEFINITIONS + "verification:\n  lint: {command: [ruff]}\n")
    assert unmapped_scopes(partial, partial.owners(REPO, paths), REPO) == ()
    bare = parse_manifest(WITHOUT_DEFINITIONS)
    assert unmapped_scopes(bare, bare.owners(REPO, paths), REPO) == (
        (
            "scope web requires `lint`, `test`, `ci-only` but the manifest defines no local "
            f"command for any of them in {REPO}; add a `verification` entry for its checks"
        ),
    )


def test_unmapped_scopes_skips_scopes_requiring_nothing() -> None:
    """A scope with no required checks is never reported."""
    manifest = parse_manifest(WITHOUT_DEFINITIONS.replace("[lint, test, ci-only]", "[]"))
    assert unmapped_scopes(manifest, manifest.owners(REPO, ["app/main.py"]), REPO) == ()


def test_gate_closes_on_an_unmapped_scope() -> None:
    """An unmapped scope closes the gate even with nothing planned or passing evidence."""
    problem = "scope web requires `ci-only` but the manifest defines no local command for it"
    assert gate((), None, SHA, (problem,)) == GateDecision(allowed=False, problems=(problem,))
    record = VerificationRecord(SHA, (_evidence(LINT),))
    assert gate((LINT,), record, SHA, (problem,)).problems == (problem,)
    assert gate((LINT, TEST), record, SHA, (problem,)).problems == (problem, "test: no evidence")


def test_gate_opens_when_every_check_passes_on_the_head() -> None:
    """Passing evidence for every planned check on the head commit opens the gate."""
    record = VerificationRecord(SHA, (_evidence(LINT), _evidence(TEST)))
    assert gate((LINT, TEST), record, SHA) == GateDecision(allowed=True)


def test_gate_with_nothing_to_check_is_open() -> None:
    """A change that requires no local checks is not blocked."""
    assert gate((), None, SHA).allowed


def test_gate_blocks_missing_evidence() -> None:
    """No record, or a record without a planned check, closes the gate."""
    assert gate((LINT,), None, SHA) == GateDecision(
        allowed=False, problems=("no verification evidence was gathered",)
    )
    decision = gate((LINT, UI_TEST), VerificationRecord(SHA, (_evidence(TEST),)), SHA)
    assert decision.problems == ("lint: no evidence", "test: no evidence")


def test_gate_blocks_evidence_for_another_commit() -> None:
    """Evidence gathered before the last commit does not count."""
    decision = gate((LINT,), VerificationRecord(OTHER_SHA, (_evidence(LINT),)), SHA)
    assert not decision.allowed
    assert decision.problems == ("evidence is for fedcba987654, not the head commit 0123456789ab",)


def test_gate_blocks_failures_and_trusts_the_latest_run() -> None:
    """Every non-passing check is listed, and a later rerun supersedes an earlier one."""
    record = VerificationRecord(
        SHA,
        (
            _evidence(LINT, CheckStatus.FAILED),
            _evidence(LINT),
            _evidence(TEST, CheckStatus.TIMED_OUT),
            _evidence(UI_TEST, CheckStatus.ERROR),
        ),
    )
    decision = gate((LINT, TEST, UI_TEST), record, SHA)
    assert decision.problems == ("test: timed out after 1s", "test: could not start")
    failing = VerificationRecord(SHA, (_evidence(LINT), _evidence(LINT, CheckStatus.FAILED)))
    assert gate((LINT,), failing, SHA).problems == ("lint: failed with exit code 2",)


def test_render_lists_checks_and_folds_failing_output() -> None:
    """The markdown names the verdict, tabulates checks and shows only failing output."""
    record = VerificationRecord(
        SHA,
        (
            _evidence(LINT, output="all good"),
            _evidence(UI_TEST, CheckStatus.FAILED, output="E   assert 1 == 2\n```\n"),
        ),
    )
    text = render_evidence(record, gate((LINT, UI_TEST), record, SHA))
    assert text.startswith("### Verification evidence\n\nGate blocked for commit `0123456789ab`.")
    assert "- test: failed with exit code 2" in text
    assert "| `lint` | passed | 0 | 1.2s | `uv run ruff check` |" in text
    assert "| `test` | failed | 2 | 1.2s | `cd packages/ui && npm test` |" in text
    assert "all good" not in text
    assert (
        "<details><summary>test output</summary>\n\n````text\nE   assert 1 == 2\n```\n````" in text
    )


def test_render_escapes_table_and_html() -> None:
    """Pipes, backticks and HTML in names and commands cannot break the markdown."""
    check = VerificationCheck("a|<b>", ("grep", "-E", "x|`y`"))
    record = VerificationRecord(SHA, (_evidence(check, CheckStatus.FAILED, "out"),))
    text = render_evidence(record, gate((check,), record, SHA))
    assert "| `a\\|<b>` | failed |" in text
    assert "``grep -E 'x\\|`y`'``" in text
    assert "<summary>a\\|&lt;b&gt; output</summary>" not in text
    assert "<summary>a|&lt;b&gt; output</summary>" in text


def test_render_with_no_checks() -> None:
    """An empty record renders a short note instead of an empty table."""
    record = VerificationRecord(SHA, ())
    assert render_evidence(record, gate((), record, SHA)).endswith("\nNo checks ran.\n")


async def test_scripted_verifier_satisfies_protocol() -> None:
    """The fake implements `Verifier` and its evidence feeds the gate."""
    verifier: Verifier = ScriptedVerifier({"test": CheckStatus.FAILED})
    record = await verifier.verify((LINT, TEST), Path("/work"), SHA)
    assert [evidence.status for evidence in record.evidence] == [
        CheckStatus.PASSED,
        CheckStatus.FAILED,
    ]
    assert gate((LINT, TEST), record, SHA).problems == ("test: failed with exit code 1",)

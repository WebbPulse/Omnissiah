# Omnissiah

Event-driven SME orchestrator agents on the Claude Agent SDK. Tracked in Standupless under the OMNI team.

## Architecture

- `src/omnissiah/core/`: the interfaces (`EventSource`, `Tracker`, `Forge`, `SessionStore`, `LockQueue`, `CredentialProvider`, `Runtime`, `Budget`) as `typing.Protocol`, plus domain models and pure scheduling and session logic. Core imports nothing from `adapters`, `local`, `cloud`, `cli` or `claude_agent_sdk`, so both deployment modes share it. Enforced by banned-api rules in `src/omnissiah/core/ruff.toml`, by the `core-layering` import-linter contract in `pyproject.toml`, and again by `tests/test_smoke.py`.
- `tests/fakes.py`: in-memory implementations of every core Protocol, type-checked against them by pyright. Use them in tests instead of mocks.
- `saas/`: the `omnissiah-saas` uv workspace member (package `omnissiah_saas`), the hosted SaaS layer. It is the only place allowed to depend on `webbpulse`, imports `omnissiah` only through non-underscore modules (the `saas-public-interface` contract in `saas/pyproject.toml`), and has its own `saas` CI job; run its tools from `saas/`. The `core-wheel` job asserts the built `omnissiah` wheel and its locked dependency set contain no `webbpulse` or `omnissiah-saas` distribution.
- `adapters/`: concrete trackers and forges. `local/` and `cloud/`: the two deployment modes, wiring adapters to core. `cli/`: the `omnissiah` entry point.

## Invariants

- No WebbPulse packages or modules, and no private indexes. Nothing under `src/omnissiah` may import `webbpulse` or the SaaS layer `omnissiah_saas`: the `saas-boundary` import-linter contract (the `import-boundary` CI job) and the banned-api in `src/omnissiah/ruff.toml` fail the build on it. The project will be productionized elsewhere, so `uv.lock` must resolve from `pypi.org` alone.
- The license is proprietary; the repo is public for viewing only. Keep `license = "LicenseRef-Proprietary"` and the `License :: Other/Proprietary License` classifier. Never add an OSI license, SPDX open-source identifier or third-party license header.
- The version comment after a pinned action SHA (`# vX.Y.Z`) is load-bearing: Dependabot reads it.
- Typer reads a command's docstring as its help text, so give each command an explicit `help=`.
- Zero model-token spend in automation (OMNI-223). No test, CI job, deploy, smoke or e2e run calls a real model: tests use the fakes or recorded cassettes, and `tests/model_guard.py` (autouse in `tests/conftest.py`) fails any test that reaches the Agent SDK CLI transport, a Bedrock runtime client or the Anthropic SDK. The GitHub Actions role holds no Bedrock action (`terraform/tests/zero_token_spend.tftest.hcl`). In the cloud, `model_invocation_enabled` (`OMNISSIAH_MODEL_INVOCATION_ENABLED`) is false by default, so the router starts no turns and the turn task opens no model client; Bedrock stays wired but idle, under a $5/month Bedrock budget in each account.
- Evals (`scripts/evals.py`, `evals/`): replay of the committed cassettes runs in pytest on every CI run and spends nothing. Live runs (`--live`) run only by hand, locally, on a Claude Code subscription; no workflow runs them.

## Standards

- Tests: `uv run pytest tests/test_<area>.py -k <name>` for what you changed; CI runs the suite.
- Suites: every test is `unit`, `component`, `functional` or `e2e` (registered in `tests/conftest.py`). Undeclared modules default to `unit` and `tests/e2e` to `e2e`; mark a module `component` (one subsystem against fakes) or `functional` (the whole local process) in its `pytestmark`. CI runs `-m "unit or component or functional"`.
- Docstrings: Google style, enforced by ruff `D` with `convention = "google"`. Test functions need only the summary line.
- Typing: pyright `typeCheckingMode = "strict"` over `src` and `tests`.
- Lint and format: `uv run ruff check`, `uv run ruff format --check`, `uv run bandit -r src`, `actionlint`, `uvx zizmor .github`. The ruff `select` is an explicit list; the target is `ALL` with deliberate excludes.
- CI (`ci.yml`) runs all of the above plus pyright and pytest as blocking checks.

## Tracker hygiene for agents

- File an issue only for a product change. Do mechanical steps yourself (fast-forwarding a branch, re-running CI, closing a duplicate PR, rebasing), or ask for them in your reply.
- File into Todo or Backlog with a priority, an estimate and a project, never into Triage. Use Triage only when no scope owns the work or a person must decide.
- When the issue you file blocks other work, record a `blocks` relation. If it falls in your scope, delegate it to a subagent and open the PR in the same turn; otherwise route it to the owning SME through root.

## CI safety (OMNI-9)

The repo is public, so a fork PR is untrusted code.

- Never use `pull_request_target` or ChatOps triggers. PR CI runs only under `pull_request`, which gives fork code no secrets and a read-only token.
- Every workflow starts with `permissions: {}`; each job grants itself only what it needs.
- Pin every action to a full commit SHA with a `# vX.Y.Z` comment. Resolve SHAs with `gh api` and dereference annotated tags.
- `persist-credentials: false` on every checkout. No `secrets: inherit`. Secrets live only in Environments.
- No PR workflow references an environment. Secret-holding work (deploys, evals) runs only on push to a protected branch or on `workflow_dispatch`.
- Treat `workflow_run` artifacts as untrusted. Don't gate on `github.actor`. Treat a PR whose head repo differs from the base repo, or is null, as a fork.
- zizmor and actionlint findings are fixed, not suppressed.

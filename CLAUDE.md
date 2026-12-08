# Omnissiah

Event-driven SME orchestrator agents on the Claude Agent SDK. Work is tracked in Standupless under the OMNI team; read the ticket before starting.

## Architecture

- `src/omnissiah/core/`: the interfaces (`EventSource`, `Tracker`, `Forge`, `SessionStore`, `LockQueue`, `CredentialProvider`, `Runtime`, `Budget`) as `typing.Protocol`, plus domain models and pure scheduling and session logic. Core imports nothing from `adapters`, `local`, `cloud`, `cli` or `claude_agent_sdk`, so that both deployment modes share it. Ruff enforces this through the banned-api rules in `src/omnissiah/core/ruff.toml`, and `tests/test_smoke.py` checks it again.
- `tests/fakes.py`: in-memory implementations of every core Protocol, type-checked against them by pyright. Use them in tests instead of mocks.
- `adapters/`: concrete trackers and forges.
- `local/` and `cloud/`: the two deployment modes, which wire adapters to core.
- `cli/`: the `omnissiah` entry point.

## Rules

- **No code comments.** Code should explain itself through its names. Only load-bearing comments are allowed: `# noqa`, `# type: ignore`, and the version comment after a pinned action SHA, which Dependabot reads.
- **Google-style docstrings on every function, method, class and module**, including Protocols, dataclasses, CLI commands and tests: a summary line, then `Args:`, `Returns:` and `Raises:` as they apply. Test functions need only the summary line. The docstring is where intent and contracts live now that comments are banned, and ruff's `D` rules (`convention = "google"`) enforce it. Typer reads a command's docstring as its help text, so give each command an explicit `help=`.
- **No WebbPulse packages or modules, and no private indexes.** The project will be productionized somewhere else, so it depends only on public PyPI packages. `uv.lock` must resolve from `pypi.org` alone.
- **The license is proprietary.** The repo is public, but only for viewing. Keep `license = "LicenseRef-Proprietary"` and the `License :: Other/Proprietary License` classifier. Never add an OSI license, an SPDX open-source identifier or a third-party license header.
- **No Claude attribution in commits.** No `Co-Authored-By` lines and no "Generated with" footer.

## Branches

- `feature → staging → main`. Branch from `origin/staging` and open the PR into `staging`. A release is a PR from `staging` into `main`. `main` is production.
- Release PRs are **merge commits**, never squash. A squash leaves `staging` and `main` with different histories, and every later release then conflicts.
- Hotfixes branch from `main`, PR into `main`, and are back-merged into `staging` straight away.
- Never commit straight to `staging` or `main`, and never force-push them. Both are protected.
- Stacked PRs bottom out on `staging`. Each PR body opens with `Stack N/M — builds on #X. Merge after #X.`

## Worktrees

- The main checkout stays on `main` and stays clean, because it is what everyone reads. All edits happen in a worktree:
  `git worktree add .claude/worktrees/<slug> -b tw/<slug> origin/staging`
- `.claude/worktrees/` is listed in `.git/info/exclude`. Ruff, pyright and the linters already skip it. Scope any `grep` or `find` so that it does not search a second copy of the tree.

## Before pushing

```
uv run ruff check
uv run ruff format --check
uv run pyright
uv run bandit -r src
uv run pytest
actionlint && zizmor .github
```

CI runs all of these as blocking checks. Evals are not wired up yet. When they arrive they run only on push to `staging` and on `workflow_dispatch`, never on a PR.

## CI safety (OMNI-9)

The repo is public, so a fork PR is untrusted code.

- **Never use `pull_request_target`**, and never use ChatOps triggers. PR CI runs only under `pull_request`, which gives fork code no secrets and a read-only token.
- **Every workflow starts with `permissions: {}`.** Each job grants itself only what it needs, so a compromised step can't write to the repo.
- **Pin every action to a full commit SHA**, with a `# vX.Y.Z` comment after it. A tag can be moved to point at other code, and a commit SHA cannot. Resolve SHAs with `gh api` and dereference annotated tags.
- Use `persist-credentials: false` on every checkout. Don't use `secrets: inherit`. Secrets live only in Environments.
- No PR workflow references an environment. Secret-holding work (deploys, evals) runs only on push to a protected branch or on `workflow_dispatch`.
- Treat `workflow_run` artifacts as untrusted. Don't gate on `github.actor`. Treat a PR whose head repo differs from the base repo, or is null, as a fork.
- zizmor and actionlint are blocking. Fix their findings rather than suppressing them.

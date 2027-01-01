# <img src="assets/logo.svg" alt="" width="32" height="32" align="top"> Omnissiah

Omnissiah gives each project in your issue tracker its own long-lived Claude agent. Assign or mention the agent on a ticket and it plans the work, writes the change in a git worktree, runs the checks and opens a pull request. It is for engineering teams that track work in Linear or Standupless and keep their code on GitHub.

Each agent is a subject-matter expert (an SME) that owns a scope: a tracker workspace, team or project, plus the repository paths that belong to it. An SME hands tickets to subagents, works on several in parallel, and asks another SME to sign off when a change crosses into its scope. SMEs are idle at rest and wake only on events such as a mention, an assignment or a pull request review. You choose how far each one may go, from reading only to merging its own pull requests.

It is built on the Claude Agent SDK, in Python, with a React interface for the local install.

## Status

Pre-alpha, and not open for use by others: the source is public for viewing only (see [License](#license)).

- **Local mode** runs on one machine with `omnissiah up`. It is set up to work on Omnissiah's own tickets (`dogfood/omni/`) and on a sandbox repository (`dogfood/prototype/`).
- **Cloud mode** deploys to AWS from this repository, but it starts no agent turns by default: `model_invocation_enabled` in `terraform/variables.tf` is false until someone turns it on.
- **`saas/`** holds the code for a hosted version, which builds on the same package.

## Contents

- [Architecture](#architecture), [the SME tree](#the-sme-tree) and [the two packages](#two-packages)
- [Develop and test](#develop-and-test)
- [Running locally](#running-locally): config, credentials, tracker setup and commands
- [The manifest](#the-manifest): scopes, checks, dogfooding, areas and the prototype
- [Branches and deploys](#branches-and-deploys)

## Architecture

| Part | Where | What it does |
|---|---|---|
| Core runtime | `src/omnissiah/core/` | The domain models and the interfaces both deployment modes implement (`Tracker`, `Forge`, `Runtime`, `LockQueue`, `SessionStore`, `Notifier` and others, in `interfaces.py`). Also the manifest (`manifest.py`, `manifest.schema.json`), the SME registry (`registry.py`), the SME tree (`sme_tree.py`), team-scope derivation (`team_scopes.py`), the workspace hub's routing (`hub.py`), scheduling, traffic shaping, budgets, re-wakes and the versioned prompts (`prompts/`). Import-linter forbids core from importing adapters, `local`, `cloud`, the CLI, the Agent SDK or OpenTelemetry. |
| Agent runtime | `src/omnissiah/runtime/` | Runs one SME turn per wake on the Claude Agent SDK, resuming the SME's session and mirroring the transcript into the session store. |
| SME tools | `src/omnissiah/tools/` | The toolset each SME turn gets, served in process, each tool checking autonomy and auditing its own calls. |
| Verification | `src/omnissiah/verification/` | Runs a scope's checks in its worktree, in a sandbox, before it opens or updates a pull request. |
| Linear adapter | `src/omnissiah/adapters/linear/` | The `Tracker` and local-mode event source over Linear's GraphQL agent API, plus app-actor token minting (`app_token.py`). |
| Standupless adapter | `src/omnissiah/adapters/standupless/` | The `Tracker` and event poller over the Standupless public HTTP API. |
| GitHub forge adapter | `src/omnissiah/adapters/github/` | GitHub App authentication, the `GitHubForge`, git clone and worktree work, and the pull request poller. |
| AWS adapters | `src/omnissiah/adapters/aws/` | KMS, Parameter Store and Secrets Manager. |
| Local mode | `src/omnissiah/local/` | `omnissiah up`: pollers, a SQLite queue and lock, the supervisor, and every local store under the data directory. `local/http/` is the loopback JSON API behind the local UI. |
| CLI | `src/omnissiah/cli/` | The `omnissiah` Typer application. |
| MCP server | `src/omnissiah/mcp/` | The operator controls as a stdio MCP server, over the local install or a cloud deployment. |
| Local UI | `frontend/` | A React and Vite app, built into `src/omnissiah/local/ui_static/` and served by `omnissiah ui`. |
| Cloud mode | `src/omnissiah/cloud/` | `ingress/`: a Lambda behind API Gateway that verifies, normalizes and enqueues tracker and GitHub webhooks to SQS. `router/`: per-agent queues fed from the ingress queue, wake scheduling and turn starts. `turn_task/`: one Fargate task per SME turn, on Bedrock. State lives in DynamoDB and S3. |
| Infrastructure | `terraform/`, `Dockerfile` | The AWS deployment and the turn-runtime image. |
| Tenancy | `src/omnissiah/tenancy/` | Vendored org tenancy and org-bound envelope encryption, refreshed by `scripts/sync_tenancy.py` and never edited in place. |
| Hosted layer | `saas/` (package `omnissiah_saas`) | Hosting, tenancy, billing and the control plane. See "Two packages". |
| Observability | `src/omnissiah/observability/` | Structured JSON logs, secret redaction, OpenTelemetry tracing and the audit mirror. |
| Evals | `src/omnissiah/evals/`, `evals/`, `scripts/evals.py` | Golden tickets (`evals/golden/`), record and replay of SME turns, and scoring. |

## The SME tree

Every SME's agent ID is `<kind>-<tracker id>`, such as `team-OMNI`. The tree comes from tracker state; the manifest says only which scopes exist (`src/omnissiah/core/sme_tree.py`):

- **Workspace hub** (root). A manifest scope with `tracker: {kind: workspace, id: <name>}` configures it, and a manifest holds at most one. It is the SME a human talks to. It routes work that spans areas or that no area owns, and keeps the cross-area constraints. Its `repos` may be empty. A manifest without one gets a stand-in root that no SME serves.
- **Team hub.** A scope with `tracker: {kind: team, id: <TEAM KEY>}` opts the whole team in and opens the team hub SME, `team-<KEY>`, under the root. It takes the team's issues that belong to no project. A manifest may opt in several teams, one team scope each; two scopes on the same team key, matched case-insensitively, are rejected.
- **Project SME.** A scope with `tracker: {kind: project, id: <id>}`, written in the manifest or derived from a team scope. It sits under the initiative scope that holds its project if there is one, otherwise under the team scope it was derived from or whose team the project belongs to, otherwise under the root.

Initiative scopes (`kind: initiative`) sit between team hubs and projects, under their parent initiative's scope or their team's hub.

### How a team scope derives project SMEs

`derive_project_scopes` in `src/omnissiah/core/team_scopes.py` runs on every registry sync. For each opted-in team scope and each tracker project:

- The team scope **covers** the project when the project belongs to the team, is neither archived nor canceled, and does not carry the label `omni:off`. Team keys and labels match case-insensitively. Coverage reads the tracker's fixed status type, never the editable status name, and an unknown type counts as active.
- A covered project gets a derived scope with the id `<team scope id>--<project id>`, lower-cased with unsafe characters replaced. It reports to the project and inherits the team scope's repositories, checks, autonomy, model, traffic, turn limits and daily budget, but no QA charter.
- A **completed** project stays covered. Its scope is marked completed, so its SME stays registered as a consultant on the code it shipped instead of being retired. A scope written in the manifest for such a project is marked the same way.
- Derivation is pure and idempotent. A project that an opted-in scope already reports to, whether written or derived, or whose derived id is taken, derives nothing more.
- A project that is canceled, archived or leaves the tracker's listing loses its derived scope, and its SME is retired. A project that gains `omni:off` loses its scope, and its SME is paused by the manifest.
- Derived scopes co-own the team scope's repositories and count as one owner with it (`Scope.owner_id`), so they never need each other's sign-off.

The registry (`src/omnissiah/core/registry.py`) also holds one ad-hoc SME, `adhoc-summons`. A summons wakes it when the issue sits outside every enabled scope. A tracker project that no scope names still gets an SME, which starts paused.

## Two packages

The repository is a uv workspace with two distributions:

- **`omnissiah`** (`src/omnissiah`): the self-installable tool. It installs from pypi.org alone and never depends on or imports WebbPulse packages or the SaaS layer. The `core-wheel` CI job builds its wheel and fails if the wheel, its requirements or its locked dependency set contain a `webbpulse` or `omnissiah-saas` distribution. The `saas-boundary` import-linter contract enforces the same on imports.
- **`omnissiah-saas`** (`saas/`, package `omnissiah_saas`): the hosted layer. It depends on `omnissiah` and is the only place allowed to depend on WebbPulse packages. The `saas` CI job lints, type-checks and tests it on its own.

A plain `uv sync` installs only `omnissiah`. Run `uv sync` inside `saas/` to work on the SaaS layer.

## Develop and test

Python 3.13 and uv. `uv sync` installs the package with the `dev` group (test and lint tools). The one entry point is `omnissiah` (`omnissiah.cli:main`), so from a checkout run it as `uv run omnissiah …`.

These are the commands CI (`.github/workflows/ci.yml`) runs; `all-checks-passed` requires every job:

| Check | Command |
|---|---|
| Lint and format | `uv run ruff check` and `uv run ruff format --check` |
| Import boundaries | `uv run lint-imports --no-cache` |
| Types | `uv run pyright` |
| Tests, with the 95% coverage floor | `uv run pytest -m "unit or component or functional" --cov` |
| Smoke | `uv run pytest tests/test_up_smoke.py tests/test_smoke.py --durations=0` |
| Security lint | `uv run bandit -r src` |
| Workflow lint | `uv run zizmor --format=github .github`, plus actionlint |
| Lockfile | `uv lock --check` |
| Dependency pins | `uv run python scripts/dependency_pins.py --repo-root . --allowlist .github/dependency-pins.toml` |
| Terraform (in `terraform/`) | `terraform fmt -check -recursive -diff`, `terraform init -backend=false -input=false -lockfile=readonly`, `terraform validate`, `terraform test`, `tflint`, checkov |
| SaaS layer (in `saas/`) | the same ruff, pyright, lint-imports, `pytest --cov` and bandit commands |

CI also runs the organization's repository standards check and builds the turn-runtime image and the `omnissiah` wheel.

Every test is one of `unit`, `component`, `functional` or `e2e` (`tests/conftest.py`); tests under `tests/e2e` are `e2e` and run after a deploy, not on pull requests.

The golden-ticket evals replay recorded turns with no model or credential:

```
uv run python -m scripts.evals
```

`--live` runs them on real models with `CLAUDE_CODE_OAUTH_TOKEN` or `ANTHROPIC_API_KEY` and spends real money; `--record` also saves each turn as a cassette. No workflow runs `--live`.

### The UI

`frontend/` needs Node.js 22 or later and pnpm at the version `frontend/package.json` pins (through corepack):

| Task | Command (in `frontend/`) |
|---|---|
| Install | `pnpm install --frozen-lockfile` |
| Dev server | `pnpm run dev` |
| Build into the Python package | `pnpm run build` |
| Lint, format check, types | `pnpm run lint`, `pnpm run format:check`, `pnpm run type-check` |
| Unit tests | `pnpm run test` |
| Browser tests | `pnpm run test:e2e` (CI runs `bash e2e/ci.sh`) |
| Regenerate the API types | `pnpm run generate:api` |

## Running locally

From a source checkout, start the local config UI with one command:

```
uv run omnissiah ui
```

The first run builds the UI from `frontend/`, running pnpm through corepack, else npx, else a pnpm on `PATH`. It needs Node.js 22 or later and only the public npm registry. Later runs rebuild only when a frontend source changes; `--no-build` skips that check. An installed wheel ships the built UI and never builds. The UI listens on 127.0.0.1 (`--host`, `--port`, `--no-open`), and the printed URL carries a session token that is new on every launch.

Local mode reads `~/.config/omnissiah/config.toml` (or `$XDG_CONFIG_HOME/omnissiah/config.toml`, or the file `$OMNISSIAH_CONFIG` or `--config`/`-c` names) and keeps its state under `~/.local/share/omnissiah` (`$XDG_DATA_HOME`, or `data_dir`). With a `[github]` App configured, each SME's clones and worktrees go under `~/.cache/omnissiah/repos` (`$XDG_CACHE_HOME`). Set `github.workspace_dir` to move them anywhere outside the data directory. Config and manifest edits apply to a running `up` without a restart.

With Linear:

```toml
manifest = "manifest.yaml"

[tracker]
kind = "linear"
linear_auth = "app"

[github]
app_id = "<app id>"
app_slug = "<app slug>"
private_key_file = "~/.config/omnissiah/github-app.pem"
```

With Standupless, swap the `[tracker]` table:

```toml
[tracker]
kind = "standupless"
workspace_id = "<workspace id>"
```

### Local config keys

Defined in `src/omnissiah/local/config.py`. The file holds no secrets, and a key whose name looks like a secret is refused. Every key can be overridden by `OMNISSIAH_` plus the dotted key in upper case with dots as underscores, such as `OMNISSIAH_TRACKER_KIND` or `OMNISSIAH_AUTH_MODE`.

| Key | Meaning |
|---|---|
| `manifest` | The scope manifest file. Required. |
| `data_dir` | The state directory. |
| `daily_budget_usd` | The global daily ceiling across every SME. None means no ceiling. |
| `strict_scope_budgets` | Make scope budgets that exceed the ceiling a start-up error instead of a warning. |
| `audit_retention_days` | How long the local audit trail keeps each action; 30 by default. |
| `repair_max_attempts` | How many wakes may repair or rebase one pull request before the SME must escalate; 3 by default. |
| `tracker.kind` | `linear` or `standupless`. |
| `tracker.linear_auth` | `api_key` (the default), `oauth` or `app`. |
| `tracker.workspace_id` | The Standupless workspace. Required for Standupless. |
| `tracker.api_url` | A Standupless API other than the hosted one. |
| `tracker.keychain_account` | The keychain account holding the tracker credential. |
| `tracker.credential_env` | The environment variable that holds it when the keychain has none. |
| `tracker.require_agent` | Refuse a tracker credential that acts as a person rather than an app or agent. |
| `auth.mode` | How turns authenticate to Claude: `oauth_token` (the default), `api_key` or `bedrock`. |
| `auth.aws_region` | The region for `bedrock`, unless `AWS_REGION` is set. |
| `auth.keychain_service`, `auth.keychain_account` | Where the Claude token lives; `omnissiah` and `claude-oauth-token` by default. |
| `github.app_id`, `github.app_slug`, `github.private_key_file` | The GitHub App the SMEs act as. Together they turn on the pull request poller. |
| `github.workspace_dir` | Where clones and worktrees go. |
| `github.trusted_logins` | Comma-separated GitHub logins whose pull request comments and reviews wake an SME. The repository's owner, members and collaborators always do; nobody else does unless listed here. |

### Credentials

Credentials come from the keychain first and an environment variable second, under service `omnissiah` by default:

| Account | Holds | Fallback variable |
|---|---|---|
| `claude-oauth-token` | The Claude login token from `claude setup-token` | `CLAUDE_CODE_OAUTH_TOKEN` |
| `linear-client-id` | The Linear OAuth app's client ID, with `linear_auth = "app"` | `LINEAR_CLIENT_ID` |
| `linear-client-secret` | The Linear OAuth app's client secret, with `linear_auth = "app"` | `LINEAR_CLIENT_SECRET` |
| `linear-api-token` | A Linear personal API key or OAuth access token, with `linear_auth = "api_key"` or `"oauth"` | `LINEAR_API_KEY` |
| `standupless-api-token` | The Standupless API token | `STANDUPLESS_API_TOKEN` |

`tracker.keychain_account` and `tracker.credential_env` replace the tracker's account and variable, and `auth.keychain_account` the Claude one. With `auth.mode = "api_key"` the Claude credential is `ANTHROPIC_API_KEY` instead.

Add each one without echoing it, and paste the value at the prompt (add `-U` to replace an existing entry):

```
security add-generic-password -s omnissiah -a claude-oauth-token -w
security add-generic-password -s omnissiah -a linear-client-id -w
security add-generic-password -s omnissiah -a linear-client-secret -w
security add-generic-password -s omnissiah -a standupless-api-token -w
```

Before each keychain read, `omnissiah` prints `reading <service>/<account> from the keychain…` to stderr. On macOS it always reads the macOS Keychain, whatever backend `~/.config/python_keyring/keyringrc.cfg` names, unless `PYTHON_KEYRING_BACKEND` names another. `omnissiah up --unattended` reads through `/usr/bin/security` with a deadline and fails fast instead of waiting on a keychain prompt.

### Other environment variables

| Variable | Effect |
|---|---|
| `OMNISSIAH_TRACES_EXPORTER` | Trace exporter: `none` (the default), `console` or `otlp`. |
| `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, `OTEL_EXPORTER_OTLP_ENDPOINT` | Where `otlp` sends traces; `http://localhost:4318` by default. |
| `OMNISSIAH_MODEL_INVOCATION_ENABLED` | Cloud only. Turns start, and spend model tokens, only when it is `true`. |

The cloud Lambdas and turn task read their tables, queues, buckets and roles from environment variables that `terraform/` sets; see `src/omnissiah/cloud/*/entrypoint.py`.

### Setting up the Linear app

SMEs wake on Linear agent sessions, which Linear opens only for an OAuth app acting as itself. A personal API key (`linear_auth = "api_key"`, the default) can read and write issues but receives no agent sessions, so mentions and delegation never wake an SME.

Store the OAuth app's client ID as `linear-client-id` and its client secret as `linear-client-secret`, and set `linear_auth = "app"`. `omnissiah up` then mints its own app-actor token with the client-credentials grant and the scopes `read`, `write`, `app:assignable`, `app:mentionable`, `initiative:read` and `initiative:write`. A client-credentials token lasts 30 days, so `up` mints a new one after 29 days, and again whenever Linear rejects the current one. The token lives only in memory.

To manage the token yourself instead, mint one with the same grant, store its `access_token` as `linear-api-token`, set `linear_auth = "oauth"`, and replace it before it expires:

```
curl -u <client id> https://api.linear.app/oauth/token \
  -d grant_type=client_credentials \
  -d scope=read,write,app:assignable,app:mentionable,initiative:read,initiative:write
```

### Setting up the Standupless agent

A person's key acts as that person, so their own delegations and assignments read as self-authored and wake nothing. Give Omnissiah a Standupless agent's API key, store it in the account the config reads, and set `require_agent = true` under `[tracker]`. `omnissiah config check` then fails, and `omnissiah up` refuses to start, when the key acts as a person.

The key needs `issues:read`, `projects:read`, `teams:read`, `members:read` and `notifications:read`, which `omnissiah config check` probes with `GET` requests only, failing on each one missing. It also needs `issues:write`, `comments:write` and `projects:write`, which it cannot probe without writing, so it lists them as not probed.

### Commands

Every command that reads the config takes `--config`/`-c`.

| Task | Command |
|---|---|
| Check the config, manifest and credentials | `omnissiah config check` |
| Print the manifest's JSON Schema | `omnissiah manifest schema` (`-o <file>` to write it) |
| Validate a manifest in a repository's CI | `git ls-files \| omnissiah validate manifest.yaml --repo <owner/name> --files - --project <ID>` |
| Rehearse `up`: each scope's SME and the App's reach, changing nothing | `omnissiah plan` |
| Start, in the foreground | `omnissiah up` |
| Run `up --unattended` as a launchd or systemd user service | `omnissiah service install` / `omnissiah service uninstall` |
| Stop | Ctrl-C, or `SIGTERM`. Turns in flight finish first. |
| See every SME, its queue and lease | `omnissiah status` |
| Wake an SME now | `omnissiah wake <agent id> -m "why"` |
| Ask an SME and print its reply | `omnissiah ask <agent id> "question"` (`--follow` to keep talking) |
| Pause one SME, or all of them | `omnissiah pause <agent id>` or `omnissiah pause all` |
| Resume | `omnissiah resume <agent id>` or `omnissiah resume all` |
| Stop every SME and cancel running turns | `omnissiah kill-switch on -m "why"`; `kill-switch off`, `kill-switch status` |
| Change a scope's autonomy from the next turn | `omnissiah autonomy <scope id> shadow` (or `observe`, `propose`, `act`; `manifest` clears it) |
| Opt a scope out or back in by setting its `enabled` flag | `omnissiah scope disable <scope id>` or `omnissiah scope enable <scope id>` |
| List every scope, whether it is opted in, its autonomy and its source, and whether it is paused | `omnissiah scopes` |
| Set the global daily cap, keeping the file's comments | `omnissiah config set daily-budget 12.5` (or `off`) |
| Give a scope its own daily budget under the cap | `omnissiah scope budget <scope id> 5` (or `off`) |
| Show the cap, each scope's budget and today's spend | `omnissiah budgets` |
| Manage cross-area constraints | `omnissiah constraints list`, `add`, `lift` |
| Talk to the workspace's root SME | `omnissiah chat` |
| Print a timeline for a chat thread, issue or SME | `omnissiah trace <thread id, issue key or agent id>`; `--errors` groups failed tool calls |
| Print how to resume an SME's latest session | `omnissiah attach <agent id>` |
| Read the log | `omnissiah logs --sme <agent id> -f`; `--audit` for the audit trail |
| Cloud only: build and publish an org's routing table | `omnissiah routing-table` (`--dry-run` to print it instead) |

The structured log is `logs/omnissiah.jsonl` under the data directory. Every tool an SME calls is written there with its outcome and its target.

### Driving it from Claude Code

`omnissiah mcp` serves the operator controls as a stdio MCP server: `status`, `wake`, `ask`, `pause`, `resume`, `autonomy`, `scope_enabled`, `logs`, `attach`, `config_check` and `plan`. They work whether or not `omnissiah up` is running. Register it once:

```
claude mcp add omnissiah -- omnissiah mcp
```

Add `--config <file>` to point it at another config, or `--cloud <deployment file>` to drive a cloud deployment instead. `attach`, `plan` and `scope_enabled` have no cloud equivalent and say so.

## The manifest

A YAML file validated against `src/omnissiah/core/manifest.schema.json` (`omnissiah manifest schema` prints it). Top level:

| Field | Meaning |
|---|---|
| `version` | Always `1`. Required. |
| `scopes` | The scopes. Required, at least one. |
| `verification` | How to run checks locally, by check name: `command`, `timeout_seconds` (600 by default), `cwd`. |
| `adhoc` | The ad-hoc SME's `autonomy` (`propose` by default), `model` and `turn_limits`. |
| `escalation` | `answerers` (the tracker actor ids whose replies answer a decision) and `human_action_queue` (`team`, `title_prefix`, `project`, `labels`, `priority`). |
| `merge` | Per repository (`owner/name`): `method` (`merge`, `squash` or `rebase`), `release_heads`, `release_method`, `delete_branch`, `title_issue_key`, `body_lines`. |
| `planning` | `consult_minutes` (15 by default) and `opted_out_teams`. |

Each scope:

| Field | Meaning |
|---|---|
| `id` | A unique lower-case slug. Required. |
| `tracker` | `{kind, id}`, `kind` being `project`, `initiative`, `team` or `workspace`. Required. |
| `repos` | `{repo, paths, verification}` rules. Required; empty only for a workspace scope. |
| `checks` | The checks that must pass before the scope's changes land. Required. |
| `model` | `claude-opus-5-5` or `claude-fable-5-2`. Required. |
| `autonomy` | `shadow`, `observe` (the default), `propose` or `act`. |
| `description` | A summary; a workspace scope's is the hub's standing directive. |
| `enabled` | Opt the scope in or out; true by default. |
| `daily_budget_usd` | The scope's own daily budget, beneath the global ceiling. |
| `traffic` | `debounce_seconds`, `max_delay_seconds`, `max_wakes_per_hour`, `min_rewake_seconds`. |
| `turn_limits` | `max_budget_usd` per turn; 5 by default. |
| `qa_charter` | Opts the scope into exploratory QA. |

A path belongs to the scope whose matching glob is most specific; ties are co-owned.

### Local checks

A scope's `checks` are names. Before an SME pushes a branch or opens or updates a pull request, it runs each required check that has a `verification` entry of the same name, in its worktree, and the gate refuses the change unless all of them pass on the head commit. A required check with no entry, such as a CI aggregate like `all-checks-passed`, is verified on the forge only. A scope that requires checks but defines a local command for none of them has nothing to verify, so the gate refuses its changes and names the scope and the unmapped checks. A scope with `checks: []` is not gated.

So list the local checks next to the CI aggregate and define a command for each. For this repository:

```yaml
scopes:
  - id: omni
    tracker: {kind: team, id: OMNI}
    repos: [{repo: WebbPulse/Omnissiah, paths: ["**"]}]
    checks: [all-checks-passed, ruff, ruff-format, pyright, pytest]
    model: claude-opus-5-5
verification:
  ruff: {command: [uv, run, ruff, check]}
  ruff-format: {command: [uv, run, ruff, format, --check]}
  pyright: {command: [uv, run, pyright], timeout_seconds: 900}
  pytest:
    command: [uv, run, pytest, -m, "unit or component or functional"]
    timeout_seconds: 1800
```

`dogfood/omni/manifest.yaml` is a real example: a workspace scope and one `team` scope for OMNI that owns `WebbPulse/Omnissiah`, so every OMNI project gets a derived SME.

### Dogfooding on the OMNI team

`dogfood/omni/` holds the config and manifest that run Omnissiah's own Standupless team: the workspace hub, the OMNI team hub and one derived SME per OMNI project. The workspace hub runs at `propose` and owns no code. The team hub runs at `act`, which the project SMEs inherit, and together they co-own this repository. At `act` an SME may merge its own pull requests once the required checks pass; the repository's rulesets still apply. To run it:

1. Store `claude-oauth-token` and `standupless-api-token` in the keychain, as above. The Standupless key must be an agent's key; the config sets `require_agent = true`, so a person's key fails `config check` and `up`.
2. Save the GitHub App's private key to `~/.config/omnissiah/github-app.pem`, readable only by you. The App needs these repository permissions: `contents: write`, `pull_requests: write`, `checks: read`, `actions: read`, `administration: read`, `issues: read` and `metadata: read`; `issues: read` is what lets the App receive `issue_comment` webhooks. `src/omnissiah/adapters/github/app_manifest.json` is a GitHub App manifest that requests exactly these and the webhook events Omnissiah reads, and `omnissiah plan` names each permission an installation lacks or holds too low; grant it in the App's settings under Permissions & events, then accept the new permissions on the installation. Without `administration: read` no merge can be checked against the rulesets, so the first merge stops merging in its repository as `unverified`; clear that stop with `POST /api/merge-halts/{owner}/{name}/clear` once the permission is granted.
3. `omnissiah config check -c dogfood/omni/config.toml` confirms the config and credentials.
4. `omnissiah plan -c dogfood/omni/config.toml` reads the OMNI projects, shows the SME each scope attaches to and confirms the App can reach the repository. It writes nothing and starts no turn.
5. `omnissiah up -c dogfood/omni/config.toml` starts the SMEs.
6. Label a project `omni:off` to drop its derived scope and pause its SME, or run `omnissiah autonomy <scope id> observe` to rein a scope in.

The same steps run a Linear team: point a config's `[tracker]` at Linear and name a Linear team key in a `team` scope.

### Areas: one team, several repositories

An area maps tracker teams to the repositories they own. The ownership config lives in Omnissiah's own config store under the data directory, never in a product repository, and every write keeps who made it, when, and the config before and after.

1. `omnissiah ownership schema` prints the format. `examples/ownership/webbpulse-areas.example.yaml` is an example, not a default.
2. `omnissiah ownership set areas.yaml -c config.toml` validates the file against the manifest and stores it as the next version. Overlapping paths in one repository are refused unless both rules say `shared: true`.
3. `omnissiah ownership show` prints the current version, `omnissiah ownership history` lists the versions, and `omnissiah ownership revert <version>` restores one.

The same config holds the operating rules every SME starts each turn with: `rules.workspace` for every SME, an area's `rules` for its SMEs, and `rules.gotchas`. Sources are re-read when their cache expires (`rules.cache_seconds`, 30 by default), and a source over `rules.max_bytes` (32 KiB by default) is refused, never truncated. It also grants tools: a profile under `tools.profiles` names `binaries`, `mcp_servers`, `env` and `secrets`, and `tools.scopes` maps scopes to profiles. A profile widens an SME only at `propose` autonomy or above and not in shadow.

A pull request's paths pick the area that owns the repository. The project that works it is the project of an issue it links, else the project whose footprint (paths touched by its linked pull requests, kept in `footprints.sqlite3` under the data directory, dropping paths untouched for 90 days) overlaps it most, else the team SME. A stored ownership version with the removed `scopes`, `default_scope` or a repository's `scope` keys is stored again without them by `omnissiah up`, authored by `omnissiah-migration`.

### Prototype: one SME on the sandbox repository

`dogfood/prototype/` holds narrow configs for a first live run. Each runs one project scope at `propose` against `WebbPulse/omnissiah-e2e-sandbox`, and keeps its state in its own `omnissiah-prototype` data and clone directories, apart from the OMNI dogfood.

| Config | Tracker | Keychain accounts (service `omnissiah`) | Fallback variable |
|---|---|---|---|
| `standupless.toml` | Standupless production | `claude-oauth-token`, `standupless-prod-agent-token` | `STANDUPLESS_PROD_API_TOKEN` |
| `standupless-staging.toml` | Standupless staging (`https://api.staging.standupless.dev`) | `claude-oauth-token`, `standupless-staging-agent-token` | `STANDUPLESS_STAGING_API_TOKEN` |
| `linear.toml` | Linear, `linear_auth = "app"` | `claude-oauth-token`, `linear-client-id`, `linear-client-secret` | `LINEAR_CLIENT_ID`, `LINEAR_CLIENT_SECRET` |

1. Store each account the config needs, and save the App's private key to `~/.config/omnissiah/github-app.pem`.
2. `omnissiah config check -c dogfood/prototype/standupless.toml` (or another config) confirms the config, the credentials and, for Standupless, the key's scopes. The first keychain read from a new interpreter raises a macOS access prompt and waits until it is answered.
3. `omnissiah plan -c dogfood/prototype/standupless.toml` should show the one scope attached to one SME.
4. `omnissiah up -c dogfood/prototype/standupless.toml` starts it.

Both Standupless prototypes set `require_agent = true` and never read the default `standupless-api-token`, which may hold an operator's personal key. `manifest-standupless-staging.yaml` names its project by the placeholder `PENDING-STAGING-PROTOTYPE-SANDBOX-PROJECT-ID`; until it is replaced with the staging project's ID, `omnissiah plan` reports the scope as not an open project.

## Commit hook

`.githooks/pre-commit` formats staged files on commit. Turn it on once per clone:

```
git config core.hooksPath .githooks
```

It runs `ruff format` and `ruff check --fix` on staged Python files (from `saas/` for the SaaS layer) and the frontend's `prettier --write` on staged files under `frontend/`, then re-stages what it changed. A partially staged file is left alone with a notice, so unstaged hunks never ride along. A missing `uv` or `frontend/node_modules` skips that tool, and remaining lint errors never block the commit; CI enforces them.

## Branches and deploys

`main` is production and `staging` is pre-production. Feature branches open PRs into `staging`, and a release is a merge-commit PR into `main` from a `release/<date>-<commit>` branch cut from `staging`.

A push to either branch runs two workflows against that environment's AWS account:

1. `deploy.yml` waits for the WebbPulse Terraform control plane to apply the commit, publishes the turn-runtime image, then deploys and smoke-tests the webhook ingress and the router. On `main` it also deploys the status page generator.
2. `e2e.yml` waits for that deploy and runs `tests/e2e` against real trackers and GitHub. No deploy or test calls a real model.

## License

Proprietary. All rights reserved. See [LICENSE](LICENSE).

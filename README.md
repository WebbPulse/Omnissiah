# Omnissiah

Event-driven SME orchestrator agents. Every tracker project and initiative gets a durable agent that owns a scope of code, delegates its tickets to subagents, fans work out across worktrees, and asks other SMEs to sign off when a change crosses into their scope. Agents are dormant at rest and wake only on events.

## Status

Pre-alpha. Nothing here is usable yet.

## Shape

- **Trackers:** Linear first, with Standupless for dogfooding, both behind one `Tracker` interface.
- **Runtime:** a Python backend on the Claude Agent SDK.
- **Durable state:** the tracker itself, plus each SME's resumed and compacted session. Agents keep no hand-written memory files.
- **Wakes:** an issue entering scope, a comment or mention, PR feedback or CI results, a sign-off request, or a timed re-wake. At most one instance of each SME runs at a time.
- **Merges:** GitHub decides. Agents act through a GitHub App, and humans remain the required code owners.
- **Local mode:** polling, a SQLite queue and lock, a CLI (`up`, `status`, `wake`, `attach`, `logs`, `pause`, `resume`, `autonomy`) and an MCP server.
- **Cloud mode:** API Gateway, Lambda and SQS for events; DynamoDB and S3 for state; one Fargate task per agent turn; a single global daily budget.

## Two packages

The repository is a uv workspace with two distributions:

- **`omnissiah`** (`src/omnissiah`): the self-installable tool. It installs from pypi.org alone and never depends on or imports WebbPulse packages or the SaaS layer. The `core-wheel` CI job builds its wheel and fails if the wheel, its requirements or its locked dependency set contain a `webbpulse` or `omnissiah-saas` distribution.
- **`omnissiah-saas`** (`saas/`, package `omnissiah_saas`): the hosted layer for hosting, tenancy, billing and the control plane. It depends on `omnissiah`, reaches it only through public (non-underscore) modules, and is the only place allowed to depend on WebbPulse packages. The `saas` CI job lints, type-checks and tests it on its own.

A plain `uv sync` installs only `omnissiah`; run `uv sync` inside `saas/` to work on the SaaS layer.

## Running locally

From a source checkout, start the local config UI with one command:

```
uv run omnissiah ui
```

The first run builds the UI from `frontend/`, using pnpm at the version `frontend/package.json` pins through corepack or npx. It needs Node.js 22 or later and only the public npm registry. Later runs rebuild only when a frontend source changes; `--no-build` skips that check. An installed wheel ships the built UI and never builds.

Local mode reads `~/.config/omnissiah/config.toml` (or the file `$OMNISSIAH_CONFIG` or `--config` names) and keeps its state under `~/.local/share/omnissiah`. With a `[github]` App configured, each SME's clones and worktrees go under `~/.cache/omnissiah/repos`. Set `github.workspace_dir` to move them anywhere outside the data directory.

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

Credentials come from the macOS keychain, under service `omnissiah`:

| Account | Holds | Fallback variable |
|---|---|---|
| `claude-oauth-token` | The Claude login token from `claude setup-token` | `CLAUDE_CODE_OAUTH_TOKEN` |
| `linear-client-id` | The Linear OAuth app's client ID, with `linear_auth = "app"` | `LINEAR_CLIENT_ID` |
| `linear-client-secret` | The Linear OAuth app's client secret, with `linear_auth = "app"` | `LINEAR_CLIENT_SECRET` |
| `linear-api-token` | A Linear OAuth access token or personal API key, with `linear_auth = "oauth"` or `"api_key"` | `LINEAR_API_KEY` |
| `standupless-api-token` | The Standupless API token, for a Standupless tracker | `STANDUPLESS_API_TOKEN` |

Add each one without echoing it, and paste the value at the prompt:

```
security add-generic-password -s omnissiah -a claude-oauth-token -w
security add-generic-password -s omnissiah -a linear-client-id -w
security add-generic-password -s omnissiah -a linear-client-secret -w
security add-generic-password -s omnissiah -a standupless-api-token -w
```

### Setting up the Standupless agent

SMEs wake when an issue is delegated or assigned to the identity Omnissiah acts as, when that identity is mentioned, and on Standupless agent sessions. A person's key acts as that person, so their own delegations and assignments read as self-authored and wake nothing. Give Omnissiah a Standupless agent of its own:

1. In Standupless, under Settings, Agents, create an agent (a workspace admin can), or reuse the workspace's `omnissiah` agent, and add it to each team whose issues it should pick up.
2. On that agent, mint an API key with the scopes below. Minting needs a signed-in admin; an API key cannot mint one.
3. Store the key in the keychain account the config reads, `standupless-api-token` unless `tracker.keychain_account` names another.
4. Set `require_agent = true` under `[tracker]`. `omnissiah config check` then fails, and `omnissiah up` refuses to start, when the key's `/users/me` reports a person rather than `kind` `app`, naming the keychain account to fix.

Nothing in local mode needs to act as a person, so no personal key is read. Keep a personal key only for your own CLI or MCP use, in an account the config does not name.

A Standupless key needs the scopes `issues:read`, `issues:write`, `comments:write`, `projects:read`, `teams:read`, `members:read` and `notifications:read`; Standupless has no `comments:read`. `omnissiah config check` reads once with each read scope, using only `GET` requests, and fails naming every one the key lacks. It cannot check the write scopes without writing, so it lists them as not probed.

Before each keychain read, `omnissiah` prints `reading <service>/<account> from the keychain…` to stderr. On macOS it always reads the macOS Keychain, whatever backend `~/.config/python_keyring/keyringrc.cfg` names, unless `PYTHON_KEYRING_BACKEND` names another. A backend that cannot be loaded is reported in one line naming where its name came from.

### Driving it from Claude Code

`omnissiah mcp` serves the operator controls as a stdio MCP server: `status`, `wake` (with a message the SME sees), `pause`, `resume`, `autonomy`, `scope_enabled`, `logs`, `attach`, `config_check` and `plan`. They call the same functions as the CLI commands and work whether or not `omnissiah up` is running. Register it once:

```
claude mcp add omnissiah -- omnissiah mcp
```

Add `--config <file>` after `omnissiah mcp` to point it at a config other than the default.

### Setting up the Linear app

SMEs wake on Linear agent sessions, which Linear opens only for an OAuth app acting as itself. A personal API key (`linear_auth = "api_key"`, the default) can read and write issues but receives no agent sessions, so mentions and delegation never wake an SME.

1. In Linear, under Settings, API, create an OAuth application and turn on client credentials.
2. Store its client ID as `linear-client-id` and its client secret as `linear-client-secret`, and set `linear_auth = "app"`.

`omnissiah up` then mints its own app-actor token with the scopes `read`, `write`, `app:assignable`, `app:mentionable`, `initiative:read` and `initiative:write`. A client-credentials token lasts 30 days, so `up` mints a new one after 29 days, and once more whenever Linear rejects the current one. The token lives only in memory and is scrubbed from logs. The app appears in Linear as a user that can be mentioned and delegated issues.

To manage the token yourself instead, mint one with the same grant, store its `access_token` as `linear-api-token`, set `linear_auth = "oauth"`, and replace it before it expires:

```
curl -u <client id> https://api.linear.app/oauth/token \
  -d grant_type=client_credentials \
  -d scope=read,write,app:assignable,app:mentionable,initiative:read,initiative:write
```

`tracker.keychain_account` and `auth.keychain_account` change the account names.

| Task | Command |
|---|---|
| Check the config and credentials | `omnissiah config check` |
| Validate a manifest in a repository's CI | `git ls-files \| omnissiah validate manifest.yaml --repo <owner/name> --files - --project <ID>` |
| Rehearse `up`: each scope's SME and the App's reach, changing nothing | `omnissiah plan` |
| Start, in the foreground | `omnissiah up` |
| Stop | Ctrl-C, or `SIGTERM`. Turns in flight finish first. |
| See every SME, its queue and lease | `omnissiah status` |
| Wake an SME now | `omnissiah wake <agent id> -m "why"` |
| Pause one SME, or all of them | `omnissiah pause <agent id>` or `omnissiah pause all` |
| Resume | `omnissiah resume <agent id>` or `omnissiah resume all` |
| Change a scope's autonomy from the next turn | `omnissiah autonomy <scope id> shadow` (or `observe`, `propose`, `act`, `manifest` to clear) |
| Opt a scope out without deleting it, or back in, by setting its `enabled` flag | `omnissiah scope disable <scope id>` or `omnissiah scope enable <scope id>` |
| List every manifest scope with whether it is opted in, its autonomy, where that comes from, and whether it is paused | `omnissiah scopes` |
| Set the global daily cap, keeping the config file's comments | `omnissiah config set daily-budget 12.5` (or `off` to remove it) |
| Give a scope its own daily budget under the global cap; its SME pauses with one comment per issue at the cap and resumes at midnight UTC | `omnissiah scope budget <scope id> 5` (or `off` to remove it) |
| Show the global cap, each scope's budget and today's spend against each | `omnissiah budgets` |
| Open an SME's latest session | `omnissiah attach <agent id>` |
| Read the log, including every tool call | `omnissiah logs --sme <agent id> -f` |

The structured log is `~/.local/share/omnissiah/logs/omnissiah.jsonl`. Every tool an SME calls is written there with `"audit": true`, its outcome and its target.

### Dogfooding on the OMNI team

`dogfood/omni/` holds the config and manifest that run Omnissiah's own Standupless team: one scope per OMNI project, each owning its slice of this repository, all at `propose`: agents may open any pull request, review and CI gates still apply, and no agent merges its own. Agents act only as their own identities, never a person's keys. To run it:

1. Store `claude-oauth-token` and `standupless-api-token` in the keychain, as above. The Standupless token must be an agent API key, whose `/users/me` reports `kind` `app`, not a person's key; the config sets `require_agent = true`, so a person's key fails `config check` and `up`.
2. Save the Omnissiah Agent GitHub App's private key from 1Password to `~/.config/omnissiah/github-app.pem`, readable only by you.
3. `omnissiah config check -c dogfood/omni/config.toml` confirms the config and credentials.
4. `omnissiah plan -c dogfood/omni/config.toml` reads the OMNI projects and shows the SME each scope attaches to, and confirms the App can reach the repository. It writes nothing and starts no turn.
5. `omnissiah up -c dogfood/omni/config.toml` starts the SMEs.
6. Drop a scope to `observe` with `omnissiah autonomy <scope id> observe` if its pull requests need reining in.

The same steps run a Linear team: point a config's `[tracker]` at Linear and name Linear project IDs in its manifest.

### Areas: one team, several repositories

An area maps tracker teams to the repositories they own, so a team that spans several repositories needs no repository of its own. The ownership config lives in Omnissiah's own config store under the data directory, never in a product repository. Only its owner or a designated writer changes it, an SME never does, and every write keeps who made it, when, and the config before and after.

1. `omnissiah ownership schema` prints the format. `examples/ownership/webbpulse-areas.example.yaml` is an example of a platform area spanning several repositories; it is not a default.
2. `omnissiah ownership set areas.yaml -c config.toml` validates the file against the manifest and stores it as the next version. Two areas claiming overlapping paths in one repository are refused unless both rules say `shared: true`.
3. `omnissiah ownership history` lists the versions, and `omnissiah ownership revert <version>` restores one.

The same config names the operator's operating rules, the house rules every SME starts each turn with. `rules.workspace` applies to every SME, an area's `rules` to that area's SMEs, and `rules.gotchas` holds operational notes. Each entry is a `file` (absolute or `~/` path), an HTTPS `url`, or a tracker `document` with its `project`. They are layered into the system prompt in that order, ahead of the scope's directive. Sources are re-read when their cache expires (`rules.cache_seconds`, 30 by default), so an edit applies without a restart. A source over `rules.max_bytes` (32 KiB by default) is refused, never truncated.

The config also grants tools. By default an SME runs in the minimal environment: Omnissiah's own tools, the file tools its autonomy allows, and an allowlisted process environment. A named profile under `tools.profiles` widens that with `binaries` (programs the SME may run through the shell tool, one plain command at a time, with no operators, substitutions, redirections or program paths), `mcp_servers` (extra MCP servers, such as a browser, each an argument vector started over stdio), `env` (literal, non-secret variables) and `secrets` (variables filled at each turn from a reference: `env: NAME` reads Omnissiah's own environment, `command: [...]` runs a credential helper such as `security find-generic-password -w -s <item>`). `tools.scopes` maps a scope to a profile; an SME gets the union of its scopes' profiles and nothing more. A profile only widens an SME at `propose` autonomy or above and not in shadow; below that floor the SME keeps the minimal environment. Credential values never appear in the config, and they are masked in shell and granted-server results before the model sees them, in the stored transcript and in the logs, and commands that print a token (`auth token`, `--show-token`, `print-access-token`, `get-authorization-token`) are refused. `PATH`, `HOME`, the Claude, Anthropic and Omnissiah variables, and variables that make a shell, the loader, git, ssh or a language runtime run other code (`BASH_ENV`, `LD_*`, `DYLD_*`, `NODE_OPTIONS`, `PYTHON*`, `GIT_SSH_COMMAND` and the like) cannot be granted, and neither can programs that run other programs: shells, interpreters, `env`, `xargs`, `find`, `sudo`. A granted `git` or `gh` is held to an argument allowlist: `git` runs only listed subcommands, with no `-c`, `--config-env`, `--upload-pack`, `--receive-pack`, `--exec`, `--output`, `--ext-diff` or `<transport>::` remote and only read-only `git config`; `gh` runs only listed commands, with no `alias`, `extension`, `--hostname`, or git arguments passed through `repo clone`. Both are also held to the file tools' roots: git runs in a worktree (`git -C <worktree>`) for anything that writes, a clone, init, worktree or download destination must be inside the SME's worktrees, and any path either could read or upload, including `gh api` `@file` fields and `--input`, must be inside its working directory or worktrees, never under `.git` or `~`. A turn granted the shell tool runs git with no system or global configuration and with hooks, pager, editors, fsmonitor, ssh command and credential helpers overridden. The server name `omnissiah` is reserved. `examples/ownership/webbpulse-areas.example.yaml` shows one organisation's profile.

The config holds team to repository ownership only; `scopes`, `default_scope` and a repository's `scope` are refused. A version stored before they were removed is read without them, and `omnissiah up` stores it again without them as the next version, authored by `omnissiah-migration`. A ticket in a project goes to that project's SME, and a ticket on the area's team in no project goes to the team's SME rather than the ad-hoc SME. A pull request's paths pick the area that owns the repository, and the project that works it is learned: the project of an issue the pull request links (by key in its title, body or branch) first, else the project whose footprint, the paths touched by pull requests linked to its issues, overlaps the change most, else the team SME. Footprints live in `footprints.sqlite3` under the data directory and grow as linked pull requests change. They age: a path no linked pull request of the project touched in 90 days drops off.

### Prototype: one SME on the sandbox repository

`dogfood/prototype/` holds narrow configs for a first live run. Each runs one scope with one SME at `propose` against `WebbPulse/omnissiah-e2e-sandbox`, as the Omnissiah Agent GitHub App. Each keeps its state in its own `omnissiah-prototype` data and clone directories, apart from the OMNI dogfood.

| Config | Tracker | Picks up tickets in | Keychain accounts (service `omnissiah`) |
|---|---|---|---|
| `standupless.toml` | Standupless production, as an agent API key | the OMNI project "Prototype sandbox" | `claude-oauth-token`, `standupless-prod-agent-token` |
| `standupless-staging.toml` | Standupless staging (`https://api.staging.standupless.dev`), as an agent API key | the "Prototype sandbox" project in the staging workspace "test" | `claude-oauth-token`, `standupless-staging-agent-token` |
| `linear.toml` | Linear, `linear_auth = "app"` | a project in the Linear `E2E` team | `claude-oauth-token`, `linear-client-id`, `linear-client-secret` |

1. Store each account the config needs, and save the App's private key to `~/.config/omnissiah/github-app.pem`, as for the OMNI dogfood.
2. `omnissiah config check -c dogfood/prototype/standupless.toml` (or `linear.toml`) confirms the config, the credentials and, for Standupless, the key's scopes. The first read of each keychain item from a new interpreter, such as a fresh checkout's `.venv/bin/python`, raises a macOS keychain access prompt, and the command waits until it is answered; the stderr notice names the item. "Always Allow" applies only to that interpreter's path, so a new virtual environment prompts again.
3. `omnissiah plan -c dogfood/prototype/standupless.toml` should show the one scope attached to one SME.
4. `omnissiah up -c dogfood/prototype/standupless.toml` starts it. File a ticket in the scope's project, and the SME answers in comments and opens a draft pull request in the sandbox.

Both Standupless prototypes set `require_agent = true`: the key must be one minted for a Standupless agent, as in "Setting up the Standupless agent", so delegating or assigning a sandbox ticket to that agent wakes the SME. A person's key fails `config check` and `up`.

`standupless.toml` reads the production agent key from keychain account `standupless-prod-agent-token`, or from `STANDUPLESS_PROD_API_TOKEN`, and never from the default `standupless-api-token`, which may hold an operator's personal key. Mint it on the production workspace's `omnissiah` agent, which must be a member of the OMNI team:

```
security add-generic-password -s omnissiah -a standupless-prod-agent-token -w
```

To replace a key already stored there, add `-U` to update the entry in place.

`standupless-staging.toml` runs the same prototype against Standupless staging. It reads the staging agent key from keychain account `standupless-staging-agent-token`, or from `STANDUPLESS_STAGING_API_TOKEN`, and never from `standupless-api-token`, so storing it leaves the production key alone. Mint it on an agent in the staging workspace "test":

```
security add-generic-password -s omnissiah -a standupless-staging-agent-token -w
```

Its manifest names the staging project by a `PENDING-STAGING-PROTOTYPE-SANDBOX-PROJECT-ID` placeholder until the "Prototype sandbox" project exists in the staging workspace. Until then `omnissiah plan` reports the scope as not an open project. Replace the placeholder with that project's ID in `manifest-standupless-staging.yaml`.

## Commit hook

`.githooks/pre-commit` formats staged files on commit. Turn it on once per clone:

```
git config core.hooksPath .githooks
```

It runs `ruff format` and `ruff check --fix` on staged Python files (from `saas/` for the SaaS layer) and the frontend's `prettier --write` on staged files under `frontend/`, then re-stages what it changed. A partially staged file is left alone with a notice, so unstaged hunks never ride along. A missing `uv` or `frontend/node_modules` skips that tool, and remaining lint errors never block the commit; CI enforces them.

## Branches

`main` is production and `staging` is pre-production. Feature branches open PRs into `staging`, and a release is a merge-commit PR from `staging` into `main`.

## License

Proprietary. All rights reserved. See [LICENSE](LICENSE).

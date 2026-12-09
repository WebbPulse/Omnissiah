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

## Running locally

Local mode reads `~/.config/omnissiah/config.toml` (or the file `$OMNISSIAH_CONFIG` or `--config` names) and keeps its state under `~/.local/share/omnissiah`. With a `[github]` App configured, each SME's clones and worktrees go under `~/.cache/omnissiah/repos`. Set `github.workspace_dir` to move them anywhere outside the data directory.

With Linear:

```toml
manifest = "manifest.yaml"

[tracker]
kind = "linear"
linear_auth = "oauth"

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
| `linear-api-token` | The Linear OAuth access token, or a personal API key, for a Linear tracker | `LINEAR_API_KEY` |
| `standupless-api-token` | The Standupless API token, for a Standupless tracker | `STANDUPLESS_API_TOKEN` |

Add each one without echoing it, and paste the value at the prompt:

```
security add-generic-password -s omnissiah -a claude-oauth-token -w
security add-generic-password -s omnissiah -a linear-api-token -w
security add-generic-password -s omnissiah -a standupless-api-token -w
```

### Setting up the Linear app

SMEs wake on Linear agent sessions, which Linear opens only for an OAuth app acting as itself. A personal API key (`linear_auth = "api_key"`, the default) can read and write issues but receives no agent sessions, so mentions and delegation never wake an SME.

1. In Linear, under Settings, API, create an OAuth application and turn on client credentials.
2. Mint an app-actor token with the scopes `read`, `write`, `app:assignable`, `app:mentionable` and `initiative:read`. curl prompts for the client secret:

   ```
   curl -u <client id> https://api.linear.app/oauth/token \
     -d grant_type=client_credentials \
     -d scope=read,write,app:assignable,app:mentionable,initiative:read
   ```

3. Store the response's `access_token` as `linear-api-token`, and set `linear_auth = "oauth"`.

The app then appears in Linear as a user that can be mentioned and delegated issues. A client-credentials token expires after 30 days; mint and store a new one before then.

`tracker.keychain_account` and `auth.keychain_account` change the account names.

| Task | Command |
|---|---|
| Check the config and credentials | `omnissiah config check` |
| Validate a manifest in a repository's CI | `git ls-files \| omnissiah validate manifest.yaml --repo <owner/name> --files - --project <ID>` |
| Start, in the foreground | `omnissiah up` |
| Stop | Ctrl-C, or `SIGTERM`. Turns in flight finish first. |
| See every SME, its queue and lease | `omnissiah status` |
| Wake an SME now | `omnissiah wake <agent id> -m "why"` |
| Pause one SME, or all of them | `omnissiah pause <agent id>` or `omnissiah pause all` |
| Resume | `omnissiah resume <agent id>` or `omnissiah resume all` |
| Change a scope's autonomy from the next turn | `omnissiah autonomy <scope id> shadow` (or `observe`, `propose`, `act`, `manifest` to clear) |
| Open an SME's latest session | `omnissiah attach <agent id>` |
| Read the log, including every tool call | `omnissiah logs --sme <agent id> -f` |

The structured log is `~/.local/share/omnissiah/logs/omnissiah.jsonl`. Every tool an SME calls is written there with `"audit": true`, its outcome and its target.

## Branches

`main` is production and `staging` is pre-production. Feature branches open PRs into `staging`, and a release is a merge-commit PR from `staging` into `main`.

## License

Proprietary. All rights reserved. See [LICENSE](LICENSE).

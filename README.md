# omnissiah

Event-driven SME orchestrator agents. Every tracker project and initiative gets a durable agent that owns a scope of code, delegates its tickets to subagents, fans work out across worktrees, and asks other SMEs to sign off when a change crosses into their scope. Agents are dormant at rest and wake only on events.

## Status

Pre-alpha. Nothing here is usable yet.

## Shape

- **Trackers:** Linear first, with Standupless for dogfooding, both behind one `Tracker` interface.
- **Runtime:** a Python backend on the Claude Agent SDK.
- **Durable state:** the tracker itself, plus each SME's resumed and compacted session. Agents keep no hand-written memory files.
- **Wakes:** an issue entering scope, a comment or mention, PR feedback or CI results, a sign-off request, or a timed re-wake. At most one instance of each SME runs at a time.
- **Merges:** GitHub decides. Agents act through a GitHub App, and humans remain the required code owners.
- **Local mode:** polling, a SQLite queue and lock, a CLI (`up`, `status`, `wake`, `attach`, `logs`) and an MCP server.
- **Cloud mode:** API Gateway, Lambda and SQS for events; DynamoDB and S3 for state; one Fargate task per agent turn; a single global daily budget.

## Branches

`main` is production and `staging` is pre-production. Feature branches open PRs into `staging`, and a release is a merge-commit PR from `staging` into `main`.

## License

Proprietary. All rights reserved. See [LICENSE](LICENSE).

/**
 * The cards on an agent's page: its state and lease, queue, spend today, scopes and the
 * subagents it spawned.
 */

import type { ReactElement, ReactNode } from 'react';
import { Link } from 'react-router-dom';

import { paths } from '../../app/paths';
import type { Agent, ScopeLabel, SpendSummary } from '../../api/agents';
import {
  AgentStatusBadge,
  AutonomyMeter,
  KindIcon,
  Money,
  Mono,
  Panel,
  ProgressBar,
  RelativeTime,
} from '../../ui';
import { Badge } from '../../vendor/webbpulse-ui/src';
import { formatCountdown, isDeferred, kindLabel, runningSubagents, treeKind } from './format';
import { SubagentsPanel } from './Subagents';

/** Props for {@link AgentCards}. */
export interface AgentCardsProps {
  /** The agent. */
  agent: Agent;
  /** Today's spend across every agent, or null while it loads or when it failed. */
  spend: SpendSummary | null;
  /** The current time in epoch milliseconds, for the lease countdown and deferred wakes. */
  now: number;
}

/**
 * Renders one labelled fact in a card.
 *
 * @param props - The label and the value.
 * @returns The row.
 */
function Fact({ label, children }: { label: string; children: ReactNode }): ReactElement {
  return (
    <div className="flex items-center justify-between gap-3 px-4 py-2 text-sm">
      <dt className="shrink-0 text-text-muted">{label}</dt>
      <dd className="min-w-0 text-right text-text">{children}</dd>
    </div>
  );
}

/**
 * Renders a time, or a fallback when there is none.
 *
 * @param props - The ISO 8601 time, or null, and what to show without one.
 * @returns The time.
 */
function When({ at, none }: { at: string | null; none: string }): ReactElement {
  return at === null ? (
    <span className="text-text-faint">{none}</span>
  ) : (
    <RelativeTime value={at} />
  );
}

/**
 * Renders the agent's status, autonomy, kind and whoever holds its lease.
 *
 * @param props - The agent and the current time.
 * @returns The card.
 */
function StateCard({ agent, now }: { agent: Agent; now: number }): ReactElement {
  return (
    <Panel title="State">
      <dl className="divide-y divide-line">
        <Fact label="Status">
          <AgentStatusBadge status={agent.status} runningSubagents={runningSubagents(agent)} />
        </Fact>
        {agent.paused_by !== null && <Fact label="Paused by">{agent.paused_by}</Fact>}
        <Fact label="Autonomy">
          <span className="inline-flex items-center gap-2">
            <AutonomyMeter level={agent.autonomy} />
            {agent.overridden && <Badge variant="outline">Overridden</Badge>}
          </span>
        </Fact>
        <Fact label="Kind">
          <span className="inline-flex items-center gap-1.5">
            <KindIcon kind={treeKind(agent.kind)} />
            {kindLabel(agent.kind)}
          </span>
        </Fact>
        {agent.lease_holder === null ? (
          <Fact label="Lease">
            <span className="text-text-faint">Not held</span>
          </Fact>
        ) : (
          <>
            <Fact label="Lease holder">
              <Mono>{agent.lease_holder}</Mono>
            </Fact>
            <Fact label="Lease expires">
              {agent.lease_expires_at === null ? (
                <span className="text-text-faint">Unknown</span>
              ) : (
                <span className="tabular-nums" title={agent.lease_expires_at}>
                  {formatCountdown(agent.lease_expires_at, now)}
                </span>
              )}
            </Fact>
          </>
        )}
      </dl>
    </Panel>
  );
}

/**
 * Renders the agent's pending events, when its next wake may run and when it last woke.
 *
 * @param props - The agent and the current time.
 * @returns The card.
 */
function QueueCard({ agent, now }: { agent: Agent; now: number }): ReactElement {
  const deferred = isDeferred(agent.not_before, now);
  return (
    <Panel title="Queue">
      <dl className="divide-y divide-line">
        <Fact label="Pending events">
          <span className="tabular-nums">{agent.pending_events}</span>
        </Fact>
        {deferred && agent.not_before !== null ? (
          <Fact label="Next wake">
            <RelativeTime value={agent.not_before} />
          </Fact>
        ) : (
          agent.pending_events > 0 && (
            <Fact label="Next wake">
              <span className="text-success">Ready</span>
            </Fact>
          )
        )}
        <Fact label="Last wake">
          <When at={agent.last_wake} none="Never" />
        </Fact>
      </dl>
    </Panel>
  );
}

/**
 * Renders the agent's spend today against the daily cap.
 *
 * @param props - The agent and today's spend.
 * @returns The card.
 */
function SpendCard({ agent, spend }: { agent: Agent; spend: SpendSummary | null }): ReactElement {
  const cap = spend?.cap.daily_budget_usd ?? null;
  const share = spend?.agents.find((item) => item.agent_id === agent.agent_id) ?? null;
  return (
    <Panel title="Spend today">
      <dl className="divide-y divide-line">
        <Fact label="Spent">
          <Money amount={agent.spent_today_usd} />
        </Fact>
        <Fact label="Reserved">
          {share === null ? (
            <span className="text-text-faint">None</span>
          ) : (
            <Money amount={share.reserved_usd} />
          )}
        </Fact>
        <Fact label="Daily cap">
          {cap === null ? <span className="text-text-faint">No cap</span> : <Money amount={cap} />}
        </Fact>
        <Fact label="Last capped">
          <When at={agent.last_capped} none="Never" />
        </Fact>
      </dl>
      {cap !== null && (
        <ProgressBar
          value={agent.spent_today_usd}
          max={cap}
          label="Spend against the daily cap"
          className="mx-4 mt-1 mb-4"
        />
      )}
    </Panel>
  );
}

/**
 * Reads the agent's scopes with their labels, falling back to bare ids from an older API.
 *
 * @param agent - The agent.
 * @returns One label per scope.
 */
function scopeLabels(agent: Agent): readonly ScopeLabel[] {
  if (agent.scopes.length > 0) {
    return agent.scopes;
  }
  return agent.scope_ids.map((scopeId) => ({
    scope_id: scopeId,
    name: null,
    key: null,
    manifest_scope_id: scopeId,
  }));
}

/**
 * Renders one scope: its name, linked to the manifest scope that configures it, and its
 * team key, with the raw scope id as the title.
 *
 * @param props - The scope's label.
 * @returns The row.
 */
function ScopeRow({ scope }: { scope: ScopeLabel }): ReactElement {
  const name = scope.name ?? scope.scope_id;
  return (
    <li
      title={scope.scope_id}
      className="flex items-center justify-between gap-3 px-4 py-2 text-sm"
    >
      {scope.manifest_scope_id === null ? (
        <span className="min-w-0 truncate text-text">{name}</span>
      ) : (
        <Link
          to={paths.scope(scope.manifest_scope_id)}
          className="min-w-0 truncate text-accent hover:underline"
        >
          {name}
        </Link>
      )}
      {scope.key !== null && (
        <Badge variant="outline" className="shrink-0 font-mono">
          {scope.key}
        </Badge>
      )}
    </li>
  );
}

/**
 * Renders the scopes the agent serves.
 *
 * @param props - The agent.
 * @returns The card.
 */
function ScopesCard({ agent }: { agent: Agent }): ReactElement {
  const scopes = scopeLabels(agent);
  return (
    <Panel title="Scopes">
      {scopes.length === 0 ? (
        <p className="px-4 py-3 text-sm text-text-faint">This agent serves no scope.</p>
      ) : (
        <ul aria-label="Scopes" className="divide-y divide-line">
          {scopes.map((scope) => (
            <ScopeRow key={scope.scope_id} scope={scope} />
          ))}
        </ul>
      )}
    </Panel>
  );
}

/**
 * Renders the agent's state, queue, spend, scopes and subagents as cards.
 *
 * @param props - The agent, today's spend and the current time.
 * @returns The cards.
 */
export function AgentCards({ agent, spend, now }: AgentCardsProps): ReactElement {
  return (
    <div className="grid content-start gap-4 p-6 md:grid-cols-2 2xl:grid-cols-4">
      <StateCard agent={agent} now={now} />
      <QueueCard agent={agent} now={now} />
      <SpendCard agent={agent} spend={spend} />
      <ScopesCard agent={agent} />
      <SubagentsPanel agent={agent} />
    </div>
  );
}

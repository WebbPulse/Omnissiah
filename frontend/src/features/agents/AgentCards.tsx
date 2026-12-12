/**
 * The cards on an agent's page: its state, queue, lease, spend today, scopes and the
 * subagents it spawned.
 */

import type { ReactElement, ReactNode } from 'react';
import { Link } from 'react-router-dom';

import { paths } from '../../app/paths';
import type { Agent, SpendSummary } from '../../api/agents';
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
import { formatCountdown, kindLabel, treeKind } from './format';
import { SubagentsPanel } from './Subagents';

/** Props for {@link AgentCards}. */
export interface AgentCardsProps {
  /** The agent. */
  agent: Agent;
  /** Today's spend across every agent, or null while it loads or when it failed. */
  spend: SpendSummary | null;
  /** The current time in epoch milliseconds, for the lease countdown. */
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
    <div className="flex items-baseline justify-between gap-3 py-1.5 text-sm">
      <dt className="text-text-muted">{label}</dt>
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
 * Renders the agent's state, queue, lease, spend, scopes and subagents as cards.
 *
 * @param props - The agent, today's spend and the current time.
 * @returns The cards.
 */
export function AgentCards({ agent, spend, now }: AgentCardsProps): ReactElement {
  const cap = spend?.cap.daily_budget_usd ?? null;
  const share = spend?.agents.find((item) => item.agent_id === agent.agent_id) ?? null;
  return (
    <div className="grid gap-4 p-6 md:grid-cols-2 xl:grid-cols-3">
      <Panel title="State">
        <dl className="divide-y divide-line">
          <Fact label="Status">
            <AgentStatusBadge status={agent.status} />
          </Fact>
          <Fact label="Paused by">
            {agent.paused_by ?? <span className="text-text-faint">Not paused</span>}
          </Fact>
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
        </dl>
      </Panel>
      <Panel title="Queue">
        <dl className="divide-y divide-line">
          <Fact label="Pending events">
            <span className="tabular-nums">{agent.pending_events}</span>
          </Fact>
          <Fact label="Not before">
            <When at={agent.not_before} none="Now" />
          </Fact>
          <Fact label="Last wake">
            <When at={agent.last_wake} none="Never" />
          </Fact>
        </dl>
      </Panel>
      <Panel title="Lease">
        <dl className="divide-y divide-line">
          <Fact label="Holder">
            {agent.lease_holder === null ? (
              <span className="text-text-faint">None</span>
            ) : (
              <Mono>{agent.lease_holder}</Mono>
            )}
          </Fact>
          <Fact label="Expires">
            {agent.lease_expires_at === null ? (
              <span className="text-text-faint">No lease</span>
            ) : (
              <span className="tabular-nums" title={agent.lease_expires_at}>
                {formatCountdown(agent.lease_expires_at, now)}
              </span>
            )}
          </Fact>
        </dl>
      </Panel>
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
            {cap === null ? (
              <span className="text-text-faint">No cap</span>
            ) : (
              <Money amount={cap} />
            )}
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
            className="mt-3"
          />
        )}
      </Panel>
      <Panel title="Scopes">
        {agent.scope_ids.length === 0 ? (
          <p className="text-sm text-text-faint">This agent serves no scope.</p>
        ) : (
          <ul className="flex flex-col gap-1.5 text-sm">
            {agent.scope_ids.map((scopeId) => (
              <li key={scopeId}>
                <Link to={paths.scope(scopeId)} className="text-accent hover:underline">
                  <Mono>{scopeId}</Mono>
                </Link>
              </li>
            ))}
          </ul>
        )}
      </Panel>
      <SubagentsPanel agent={agent} />
    </div>
  );
}

/**
 * The overview page: the kill switch, server health, today's spend, the agents running
 * now, the latest recorded actions and the active constraints, with links into each.
 */

import type { ReactElement, ReactNode } from 'react';
import { Link } from 'react-router-dom';

import { paths } from '../../app/paths';
import type { Agent, AgentList, SpendSummary, Swarm } from '../../api/agents';
import type { AuditEntry } from '../../api/audit';
import type { ConstraintView } from '../../api/constraints';
import { describeError } from '../../data/apiQuery';
import {
  useAgentsQuery,
  useConstraintsQuery,
  useHealthQuery,
  useLatestAuditQuery,
  useSpendQuery,
} from '../../data/queries';
import { useBreadcrumbs } from '../../shell/shellSlots';
import {
  AgentStatusBadge,
  formatUsd,
  Mono,
  Money,
  OutcomeBadge,
  PageHeader,
  PageSkeleton,
  Panel,
  ProgressBar,
  RelativeTime,
  StatusDot,
} from '../../ui';
import { EmptyState, LoadError } from '../../vendor/webbpulse-ui/src';
import { StaleNotice } from '../agents/StaleNotice';

const CRUMBS = [{ label: 'Overview' }];

const LATEST_LIMIT = 8;

const CONSTRAINT_LABELS: Readonly<Record<ConstraintView['kind'], string>> = {
  release_freeze: 'Release freeze',
  same_release: 'Same release',
  unreadable: 'Unreadable',
};

const LINK_CLASS = 'text-sm text-accent hover:underline';

/**
 * Renders one labelled value in a panel's list.
 *
 * @param props - The label and the value.
 * @param props.label - What the value is.
 * @param props.children - The value.
 * @returns The row.
 */
function Fact({ label, children }: { label: string; children: ReactNode }): ReactElement {
  return (
    <div className="flex items-baseline justify-between gap-3">
      <dt className="text-text-muted">{label}</dt>
      <dd className="text-right text-text">{children}</dd>
    </div>
  );
}

/**
 * Renders the kill switch's state as a banner.
 *
 * @param props - The kill switch, or null when it is off.
 * @param props.killSwitch - When and why it was engaged.
 * @returns The banner.
 */
function KillSwitch({ killSwitch }: { killSwitch: AgentList['kill_switch'] }): ReactElement {
  if (killSwitch === null) {
    return (
      <p className="flex items-center gap-2 text-sm text-text-muted">
        <StatusDot tone="success" />
        Kill switch off. Agents start turns as events arrive.
      </p>
    );
  }
  return (
    <div role="alert" className="rounded-lg border border-danger/40 bg-danger/10 px-4 py-3 text-sm">
      <p className="flex items-center gap-2 font-medium text-text">
        <StatusDot tone="danger" />
        Kill switch engaged <RelativeTime value={killSwitch.engaged_at} />
      </p>
      <p className="mt-1 text-text-muted">
        {killSwitch.reason === '' ? 'No reason recorded.' : killSwitch.reason}
      </p>
    </div>
  );
}

/**
 * Renders today's spend against the daily cap.
 *
 * @param props - The summary, or null before it loads.
 * @param props.spend - Today's spend.
 * @returns The panel.
 */
function SpendPanel({ spend }: { spend: SpendSummary | null }): ReactElement {
  const cap = spend?.cap.daily_budget_usd ?? null;
  return (
    <Panel title="Spend today">
      <div className="flex flex-col gap-3 p-4">
        {spend === null ? (
          <p className="text-sm text-text-muted">Spend has not loaded yet.</p>
        ) : (
          <>
            <dl className="flex flex-col gap-1.5 text-sm">
              <Fact label="Spent">
                <Money amount={spend.spent_usd} />
              </Fact>
              <Fact label="Reserved">
                <Money amount={spend.reserved_usd} />
              </Fact>
              <Fact label="Remaining">
                {spend.remaining_usd === null ? 'No cap' : <Money amount={spend.remaining_usd} />}
              </Fact>
              <Fact label="Daily cap">
                {cap === null ? 'Not set' : formatUsd(cap)} ({spend.cap.source})
              </Fact>
              <Fact label="Day">{spend.day}</Fact>
              <Fact label="Resets">
                <RelativeTime value={spend.resets_at} />
              </Fact>
            </dl>
            {cap !== null && (
              <ProgressBar
                value={spend.spent_usd + spend.reserved_usd}
                max={cap}
                label="Spend against the daily cap"
              />
            )}
          </>
        )}
        <Link to={paths.budgets()} className={LINK_CLASS}>
          Manage budgets
        </Link>
      </div>
    </Panel>
  );
}

/**
 * Renders the fleet's size, the swarm with its subagents, the agents running now and the
 * events waiting.
 *
 * @param props - Every agent and the swarm's counts.
 * @param props.agents - The agents.
 * @param props.swarm - How many SMEs and subagents there are, subagents by state.
 * @returns The panel.
 */
function AgentsPanel({ agents, swarm }: { agents: readonly Agent[]; swarm: Swarm }): ReactElement {
  const running = agents.filter((agent) => agent.status === 'running');
  const pending = agents.reduce((total, agent) => total + agent.pending_events, 0);
  return (
    <Panel title="Agents">
      <div className="flex flex-col gap-3 p-4">
        {agents.length === 0 ? (
          <EmptyState
            title="No agents yet"
            message="Agents appear once the manifest names a scope."
          />
        ) : (
          <>
            <dl className="flex flex-col gap-1.5 text-sm">
              <Fact label="Agents">{agents.length}</Fact>
              <Fact label="Running now">{running.length}</Fact>
              <Fact label="Subagents">
                <span title={`${swarm.queued} queued, ${swarm.finished} finished`}>
                  {swarm.subagents} ({swarm.running} running, {swarm.failed} failed)
                </span>
              </Fact>
              <Fact label="Swarm">{swarm.total}</Fact>
              <Fact label="Pending events">{pending}</Fact>
            </dl>
            {running.length > 0 && (
              <ul aria-label="Running now" className="flex flex-col gap-1 text-sm">
                {running.map((agent) => (
                  <li key={agent.agent_id} className="flex items-center justify-between gap-2">
                    <Link to={paths.agent(agent.agent_id)} className="text-text hover:underline">
                      {agent.name}
                    </Link>
                    <AgentStatusBadge status={agent.status} />
                  </li>
                ))}
              </ul>
            )}
          </>
        )}
        <Link to={paths.agents()} className={LINK_CLASS}>
          View every agent
        </Link>
      </div>
    </Panel>
  );
}

/**
 * Renders the most recent recorded actions, newest first.
 *
 * @param props - Each agent's latest action, or null before they load.
 * @param props.entries - The actions.
 * @returns The panel.
 */
function LatestPanel({ entries }: { entries: readonly AuditEntry[] | null }): ReactElement {
  const newest = [...(entries ?? [])].sort((a, b) => b.seq - a.seq).slice(0, LATEST_LIMIT);
  return (
    <Panel title="Latest actions">
      <div className="flex flex-col gap-3 p-4">
        {newest.length === 0 ? (
          <p className="text-sm text-text-muted">
            {entries === null ? 'Actions have not loaded yet.' : 'No actions recorded yet.'}
          </p>
        ) : (
          <ul aria-label="Latest actions" className="flex flex-col gap-1.5 text-sm">
            {newest.map((entry) => (
              <li key={entry.seq} className="flex items-center justify-between gap-2">
                <Link
                  to={paths.activity({ entry: entry.seq })}
                  className="min-w-0 truncate text-text hover:underline"
                >
                  <Mono>{entry.tool}</Mono> by {entry.agent_id}
                </Link>
                <span className="flex shrink-0 items-center gap-2">
                  <OutcomeBadge outcome={entry.outcome} />
                  <RelativeTime value={entry.at} className="text-xs text-text-muted" />
                </span>
              </li>
            ))}
          </ul>
        )}
        <Link to={paths.activity()} className={LINK_CLASS}>
          View all activity
        </Link>
      </div>
    </Panel>
  );
}

/**
 * Renders the constraints in force.
 *
 * @param props - Every constraint, or null before they load.
 * @param props.constraints - The constraints.
 * @returns The panel.
 */
function ConstraintsPanel({
  constraints,
}: {
  constraints: readonly ConstraintView[] | null;
}): ReactElement {
  const active = (constraints ?? []).filter((constraint) => constraint.active);
  return (
    <Panel title="Active constraints">
      <div className="flex flex-col gap-3 p-4">
        {active.length === 0 ? (
          <p className="text-sm text-text-muted">
            {constraints === null ? 'Constraints have not loaded yet.' : 'No constraints in force.'}
          </p>
        ) : (
          <ul aria-label="Active constraints" className="flex flex-col gap-1.5 text-sm">
            {active.map((constraint) => (
              <li key={constraint.id} className="flex flex-col">
                <span className="text-text">
                  {CONSTRAINT_LABELS[constraint.kind]}
                  {typeof constraint.repo === 'string' && (
                    <>
                      {' '}
                      <Mono>{constraint.repo}</Mono>
                    </>
                  )}
                </span>
                <span className="text-text-muted">{constraint.reason}</span>
                {typeof constraint.until === 'string' && (
                  <span className="text-xs text-text-muted">
                    Ends <RelativeTime value={constraint.until} />
                  </span>
                )}
              </li>
            ))}
          </ul>
        )}
        <Link to={paths.constraints()} className={LINK_CLASS}>
          Manage constraints
        </Link>
      </div>
    </Panel>
  );
}

/**
 * Renders whether the local server answers.
 *
 * @param props - Whether it answered last time and whether it has been asked yet.
 * @param props.ok - Whether the last check succeeded.
 * @param props.checking - Whether the first check is still running.
 * @returns The status line.
 */
function HealthLine({ ok, checking }: { ok: boolean; checking: boolean }): ReactElement {
  if (checking) {
    return (
      <p className="flex items-center gap-2 text-sm text-text-muted">
        <StatusDot tone="muted" pulse />
        Checking the server
      </p>
    );
  }
  return (
    <p className="flex items-center gap-2 text-sm text-text-muted">
      <StatusDot tone={ok ? 'success' : 'danger'} />
      {ok ? 'Server answering' : 'Server not answering'}
    </p>
  );
}

/**
 * Renders the overview.
 *
 * @returns The page.
 */
export default function OverviewPage(): ReactElement {
  useBreadcrumbs(CRUMBS);
  const agents = useAgentsQuery();
  const spend = useSpendQuery();
  const latest = useLatestAuditQuery();
  const constraints = useConstraintsQuery();
  const health = useHealthQuery();

  const header = (
    <PageHeader
      title="Overview"
      description="What your agents are doing today."
      actions={
        <HealthLine
          ok={health.data !== null && health.error === null}
          checking={health.isLoading}
        />
      }
    />
  );

  if (agents.data === null && agents.isLoading) {
    return (
      <div className="flex flex-col">
        {header}
        <PageSkeleton rows={4} label="Loading the overview" />
      </div>
    );
  }
  if (agents.data === null) {
    return (
      <div className="flex flex-col">
        {header}
        <div className="px-6">
          <LoadError
            message={describeError(agents.error, 'Could not load the overview.')}
            onRetry={() => {
              void agents.refetch();
            }}
            retrying={agents.isFetching}
          />
        </div>
      </div>
    );
  }

  return (
    <div className="flex flex-col">
      {header}
      {agents.error !== null && <StaleNotice what="the overview" at={agents.lastUpdatedAt} />}
      <div className="flex flex-col gap-4 px-6 pb-6">
        <KillSwitch killSwitch={agents.data.kill_switch} />
        <div className="grid gap-4 md:grid-cols-2">
          <AgentsPanel agents={agents.data.agents} swarm={agents.data.swarm} />
          <SpendPanel spend={spend.data} />
          <LatestPanel entries={latest.data?.entries ?? null} />
          <ConstraintsPanel constraints={constraints.data?.constraints ?? null} />
        </div>
      </div>
    </div>
  );
}

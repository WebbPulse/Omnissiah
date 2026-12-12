/**
 * The agents table view: one sortable row per agent, with its status, autonomy, queue,
 * subagents, lease, spend and latest recorded action.
 */

import type { ReactElement } from 'react';
import { Link } from 'react-router-dom';

import { paths } from '../../app/paths';
import type { Agent } from '../../api/agents';
import type { AuditEntry } from '../../api/audit';
import {
  AgentStatusBadge,
  AutonomyMeter,
  KindIcon,
  Money,
  Mono,
  OutcomeBadge,
  RelativeTime,
} from '../../ui';
import { Badge, Table, type TableColumn } from '../../vendor/webbpulse-ui/src';
import { countByState, describeCounts, formatCountdown, kindLabel, treeKind } from './format';

/** Props for {@link AgentsTable}. */
export interface AgentsTableProps {
  /** The agents to list. */
  agents: readonly Agent[];
  /** Each agent's most recent recorded action, by agent ID. */
  latest: ReadonlyMap<string, AuditEntry>;
  /** The current time in epoch milliseconds, for lease countdowns. */
  now: number;
  /** What to show when no agent matches. */
  emptyState: ReactElement;
}

const AUTONOMY_RANK: Readonly<Record<Agent['autonomy'], number>> = {
  shadow: 0,
  observe: 1,
  propose: 2,
  act: 3,
};

/**
 * Reads a time for sorting, oldest first and missing times last.
 *
 * @param at - The ISO 8601 time, or null.
 * @returns Epoch milliseconds, or zero.
 */
function timeValue(at: string | null): number {
  return at === null ? 0 : Date.parse(at) || 0;
}

/**
 * Builds the table's columns.
 *
 * @param latest - Each agent's latest action.
 * @param now - The current time in epoch milliseconds.
 * @returns The columns.
 */
function columns(latest: ReadonlyMap<string, AuditEntry>, now: number): TableColumn<Agent>[] {
  return [
    {
      key: 'name',
      header: 'Agent',
      sortable: true,
      sortValue: (agent) => agent.name.toLowerCase(),
      cell: (agent) => (
        <span className="flex min-w-0 flex-col">
          <Link
            to={paths.agent(agent.agent_id)}
            data-agent-id={agent.agent_id}
            className="truncate font-medium text-text hover:underline"
          >
            {agent.name}
          </Link>
          <Mono className="truncate text-text-faint">{agent.agent_id}</Mono>
        </span>
      ),
    },
    {
      key: 'kind',
      header: 'Kind',
      sortable: true,
      sortValue: (agent) => agent.kind,
      cell: (agent) => (
        <span className="inline-flex items-center gap-1.5">
          <KindIcon kind={treeKind(agent.kind)} />
          {kindLabel(agent.kind)}
        </span>
      ),
    },
    {
      key: 'status',
      header: 'Status',
      sortable: true,
      sortValue: (agent) => agent.status,
      cell: (agent) => (
        <span className="inline-flex flex-col items-start gap-0.5">
          <AgentStatusBadge status={agent.status} />
          {agent.paused_by !== null && (
            <span className="text-xs text-text-muted">By {agent.paused_by}</span>
          )}
        </span>
      ),
    },
    {
      key: 'autonomy',
      header: 'Autonomy',
      sortable: true,
      sortValue: (agent) => AUTONOMY_RANK[agent.autonomy],
      cell: (agent) => (
        <span className="inline-flex flex-col items-start gap-0.5">
          <AutonomyMeter level={agent.autonomy} />
          {agent.overridden && <Badge variant="outline">Overridden</Badge>}
        </span>
      ),
    },
    {
      key: 'pending',
      header: 'Pending',
      align: 'end',
      sortable: true,
      sortValue: (agent) => agent.pending_events,
      cell: (agent) => <span className="tabular-nums">{agent.pending_events}</span>,
    },
    {
      key: 'subagents',
      header: 'Subagents',
      align: 'end',
      sortable: true,
      sortValue: (agent) => agent.subagents.length,
      cell: (agent) => {
        const counts = countByState(agent.subagents);
        return (
          <span className="inline-flex flex-col items-end leading-tight">
            <span className="tabular-nums" title={describeCounts(counts)}>
              {agent.subagents.length}
            </span>
            {counts.running + counts.queued > 0 && (
              <span className="text-xs text-text-muted">
                {counts.running} running, {counts.queued} queued
              </span>
            )}
          </span>
        );
      },
    },
    {
      key: 'wake',
      header: 'Last wake',
      sortable: true,
      sortValue: (agent) => timeValue(agent.last_wake),
      cell: (agent) =>
        agent.last_wake === null ? (
          <span className="text-text-faint">Never</span>
        ) : (
          <RelativeTime value={agent.last_wake} />
        ),
    },
    {
      key: 'lease',
      header: 'Lease',
      sortable: true,
      sortValue: (agent) => agent.lease_holder ?? '',
      cell: (agent) =>
        agent.lease_holder === null ? (
          <span className="text-text-faint">None</span>
        ) : (
          <span className="flex flex-col leading-tight">
            <Mono>{agent.lease_holder}</Mono>
            {agent.lease_expires_at !== null && (
              <span className="text-xs text-text-muted">
                {formatCountdown(agent.lease_expires_at, now)}
              </span>
            )}
          </span>
        ),
    },
    {
      key: 'spend',
      header: 'Spend today',
      align: 'end',
      sortable: true,
      sortValue: (agent) => agent.spent_today_usd,
      cell: (agent) => <Money amount={agent.spent_today_usd} />,
    },
    {
      key: 'latest',
      header: 'Last action',
      sortable: true,
      sortValue: (agent) => latest.get(agent.agent_id)?.seq ?? 0,
      cell: (agent) => {
        const entry = latest.get(agent.agent_id);
        if (entry === undefined) {
          return <span className="text-text-faint">None yet</span>;
        }
        return (
          <Link
            to={paths.activity({ entry: entry.seq, agent: agent.agent_id })}
            className="inline-flex items-center gap-2 hover:underline"
          >
            <Mono>{entry.tool}</Mono>
            <OutcomeBadge outcome={entry.outcome} />
          </Link>
        );
      },
    },
  ];
}

/**
 * Renders the agents as a sortable table.
 *
 * @param props - The agents, their latest actions and the current time.
 * @returns The table.
 */
export function AgentsTable({ agents, latest, now, emptyState }: AgentsTableProps): ReactElement {
  return (
    <Table
      label="Agents"
      columns={columns(latest, now)}
      rows={agents}
      rowKey={(agent) => agent.agent_id}
      defaultSort={{ key: 'name', direction: 'ascending' }}
      emptyState={emptyState}
    />
  );
}

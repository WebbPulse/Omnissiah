/**
 * The agents table view: one sortable row per agent, with its status, autonomy, queue,
 * subagents, lease, spend and latest recorded action, and one per subagent naming the
 * SME that spawned it.
 */

import type { ReactElement } from 'react';
import { Link } from 'react-router-dom';

import { paths } from '../../app/paths';
import type { Agent, Subagent } from '../../api/agents';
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
import { SubagentIcon, SubagentStateBadge } from './Subagents';
import { SUBAGENT_KIND, subagentKey, type ListRow } from './tree';

/** Props for {@link AgentsTable}. */
export interface AgentsTableProps {
  /** The agents and subagents to list. */
  rows: readonly ListRow[];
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
 * Picks a row's value: one for an SME, another for a subagent.
 *
 * @param row - The row.
 * @param sme - Gives the value for an SME.
 * @param subagent - Gives the value for a subagent and the SME that spawned it.
 * @returns The value.
 */
function pick<T>(
  row: ListRow,
  sme: (agent: Agent) => T,
  subagent: (subagent: Subagent, agent: Agent) => T,
): T {
  return row.type === 'sme' ? sme(row.agent) : subagent(row.subagent, row.agent);
}

/**
 * Orders rows by name, each subagent right after the SME that spawned it.
 *
 * @param row - The row.
 * @returns The value to sort by.
 */
function nameSortValue(row: ListRow): string {
  const parent = row.agent.name.toLowerCase();
  return row.type === 'sme' ? parent : `${parent} / ${row.subagent.name.toLowerCase()}`;
}

/**
 * Renders a subagent's name, linking to it on its SME's page, over its issue and work.
 *
 * @param props - The subagent and the SME that spawned it.
 * @returns The cell's content.
 */
function SubagentName({ subagent, agent }: { subagent: Subagent; agent: Agent }): ReactElement {
  return (
    <span className="flex min-w-0 flex-col">
      <Link
        to={paths.subagent(agent.agent_id, subagent.repo, subagent.name)}
        data-subagent-key={subagentKey(agent, subagent)}
        className="truncate text-text hover:underline"
      >
        {subagent.name}
      </Link>
      <span className="flex min-w-0 gap-1.5 text-xs text-text-faint">
        {subagent.issue !== null && <Mono>{subagent.issue}</Mono>}
        <Mono className="truncate">{subagent.branch ?? subagent.repo}</Mono>
      </span>
    </span>
  );
}

/**
 * Renders a subagent's pull request, or that it has none yet.
 *
 * @param props - The subagent.
 * @returns The cell's content.
 */
function SubagentPullRequest({ subagent }: { subagent: Subagent }): ReactElement {
  if (subagent.pull_request === null) {
    return <span className="text-text-faint">None yet</span>;
  }
  if (subagent.pull_request_url === null) {
    return <Mono>#{subagent.pull_request}</Mono>;
  }
  return (
    <a
      href={subagent.pull_request_url}
      target="_blank"
      rel="noreferrer"
      className="text-accent hover:underline"
    >
      PR #{subagent.pull_request}
    </a>
  );
}

/**
 * Renders an SME's latest recorded action, or that it has none yet.
 *
 * @param props - The SME and its latest action.
 * @returns The cell's content.
 */
function LatestAction({
  agent,
  entry,
}: {
  agent: Agent;
  entry: AuditEntry | undefined;
}): ReactElement {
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
}

/**
 * Mutes a subagent row's cells, so SMEs stand out.
 *
 * @param row - The row.
 * @returns The classes, or undefined for an SME.
 */
function muted(row: ListRow): string | undefined {
  return row.type === 'subagent' ? 'text-xs text-text-muted' : undefined;
}

/**
 * Builds the table's columns.
 *
 * @param latest - Each agent's latest action.
 * @param now - The current time in epoch milliseconds.
 * @returns The columns.
 */
function columns(latest: ReadonlyMap<string, AuditEntry>, now: number): TableColumn<ListRow>[] {
  return [
    {
      key: 'name',
      header: 'Agent',
      sortable: true,
      sortValue: nameSortValue,
      cellClassName: muted,
      cell: (row) =>
        pick(
          row,
          (agent) => (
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
          (subagent, agent) => <SubagentName subagent={subagent} agent={agent} />,
        ),
    },
    {
      key: 'parent',
      header: 'Parent',
      sortable: true,
      sortValue: (row) => (row.type === 'sme' ? '' : row.agent.name.toLowerCase()),
      cellClassName: muted,
      cell: (row) =>
        row.type === 'sme' ? null : (
          <span className="truncate text-text" title={row.agent.agent_id}>
            {row.agent.name}
          </span>
        ),
    },
    {
      key: 'kind',
      header: 'Kind',
      sortable: true,
      sortValue: (row) => (row.type === 'sme' ? row.agent.kind : SUBAGENT_KIND),
      cellClassName: muted,
      cell: (row) =>
        pick(
          row,
          (agent) => (
            <span className="inline-flex items-center gap-1.5">
              <KindIcon kind={treeKind(agent.kind)} />
              {kindLabel(agent.kind)}
            </span>
          ),
          () => (
            <span className="inline-flex items-center gap-1.5">
              <SubagentIcon />
              Subagent
            </span>
          ),
        ),
    },
    {
      key: 'status',
      header: 'Status',
      sortable: true,
      sortValue: (row) => (row.type === 'sme' ? row.agent.status : row.subagent.state),
      cellClassName: muted,
      cell: (row) =>
        pick(
          row,
          (agent) => (
            <span className="inline-flex flex-col items-start gap-0.5">
              <AgentStatusBadge status={agent.status} />
              {agent.paused_by !== null && (
                <span className="text-xs text-text-muted">By {agent.paused_by}</span>
              )}
            </span>
          ),
          (subagent) => <SubagentStateBadge subagent={subagent} />,
        ),
    },
    {
      key: 'autonomy',
      header: 'Autonomy',
      sortable: true,
      sortValue: (row) => (row.type === 'sme' ? AUTONOMY_RANK[row.agent.autonomy] : -1),
      cell: (row) =>
        row.type === 'sme' ? (
          <span className="inline-flex flex-col items-start gap-0.5">
            <AutonomyMeter level={row.agent.autonomy} />
            {row.agent.overridden && <Badge variant="outline">Overridden</Badge>}
          </span>
        ) : null,
    },
    {
      key: 'pending',
      header: 'Pending',
      align: 'end',
      sortable: true,
      sortValue: (row) => (row.type === 'sme' ? row.agent.pending_events : -1),
      cell: (row) =>
        row.type === 'sme' ? (
          <span className="tabular-nums">{row.agent.pending_events}</span>
        ) : null,
    },
    {
      key: 'subagents',
      header: 'Subagents',
      align: 'end',
      sortable: true,
      sortValue: (row) => (row.type === 'sme' ? row.agent.subagents.length : -1),
      cell: (row) => {
        if (row.type !== 'sme') {
          return null;
        }
        const counts = countByState(row.agent.subagents);
        return (
          <span className="inline-flex flex-col items-end leading-tight">
            <span className="tabular-nums" title={describeCounts(counts)}>
              {row.agent.subagents.length}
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
      sortValue: (row) =>
        timeValue(row.type === 'sme' ? row.agent.last_wake : row.subagent.started_at),
      cellClassName: muted,
      cell: (row) =>
        pick(
          row,
          (agent) =>
            agent.last_wake === null ? (
              <span className="text-text-faint">Never</span>
            ) : (
              <RelativeTime value={agent.last_wake} />
            ),
          (subagent) => (
            <span>
              Started <RelativeTime value={subagent.started_at} />
            </span>
          ),
        ),
    },
    {
      key: 'lease',
      header: 'Lease',
      sortable: true,
      sortValue: (row) => (row.type === 'sme' ? (row.agent.lease_holder ?? '') : ''),
      cell: (row) => {
        if (row.type !== 'sme') {
          return null;
        }
        const agent = row.agent;
        return agent.lease_holder === null ? (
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
        );
      },
    },
    {
      key: 'spend',
      header: 'Spend today',
      align: 'end',
      sortable: true,
      sortValue: (row) => (row.type === 'sme' ? row.agent.spent_today_usd : row.subagent.spent_usd),
      cellClassName: muted,
      cell: (row) =>
        pick(
          row,
          (agent) => <Money amount={agent.spent_today_usd} />,
          (subagent) => <Money amount={subagent.spent_usd} />,
        ),
    },
    {
      key: 'latest',
      header: 'Last action',
      sortable: true,
      sortValue: (row) => (row.type === 'sme' ? (latest.get(row.agent.agent_id)?.seq ?? 0) : 0),
      cellClassName: muted,
      cell: (row) =>
        pick(
          row,
          (agent) => <LatestAction agent={agent} entry={latest.get(agent.agent_id)} />,
          (subagent) => <SubagentPullRequest subagent={subagent} />,
        ),
    },
  ];
}

/**
 * Renders the agents and their subagents as a sortable table.
 *
 * @param props - The rows, the agents' latest actions and the current time.
 * @returns The table.
 */
export function AgentsTable({ rows, latest, now, emptyState }: AgentsTableProps): ReactElement {
  return (
    <Table
      label="Agents"
      columns={columns(latest, now)}
      rows={rows}
      rowKey={(row) => row.key}
      defaultSort={{ key: 'name', direction: 'ascending' }}
      emptyState={emptyState}
    />
  );
}

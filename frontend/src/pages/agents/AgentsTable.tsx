/**
 * The agents table: one row per SME, with its status and actions.
 */

import type { ReactElement } from 'react';

import type { Agent, AgentAction } from './api';
import { formatRelative, formatUsd, statusLabel } from './format';

/** Props for {@link AgentsTable}. */
export interface AgentsTableProps {
  /** The SMEs, in the order `omnissiah status` lists them. */
  agents: readonly Agent[];
  /** The reference time for relative times, the server's `as_of`. */
  now: string;
  /** The SME an action is in flight for, if any. */
  busy: string | null;
  /** Runs an action on one SME. */
  onAction: (agentId: string, action: AgentAction) => void;
}

/**
 * Renders a time with its relative label and the exact time as a tooltip.
 *
 * @param props - The time and the reference time.
 * @param props.at - The ISO 8601 time, or null.
 * @param props.now - The reference time.
 * @returns The cell content.
 */
function When({ at, now }: { at: string | null; now: string }): ReactElement {
  if (at === null) {
    return <span>—</span>;
  }
  return (
    <time dateTime={at} title={at}>
      {formatRelative(at, now)}
    </time>
  );
}

/**
 * Describes an SME's lease, if a worker holds one.
 *
 * @param props - The SME and the reference time.
 * @param props.agent - The SME.
 * @param props.now - The reference time.
 * @returns The cell content.
 */
function Lease({ agent, now }: { agent: Agent; now: string }): ReactElement {
  if (agent.lease_holder === null) {
    return <span>—</span>;
  }
  return (
    <span>
      {agent.lease_holder} (expires <When at={agent.lease_expires_at} now={now} />)
    </span>
  );
}

/**
 * Renders one SME's row.
 *
 * @param props - The row's SME, the reference time, and the action handler.
 * @param props.agent - The SME.
 * @param props.now - The reference time.
 * @param props.busy - Whether an action is in flight for any SME.
 * @param props.onAction - Runs an action on the SME.
 * @returns The row.
 */
function AgentRow({
  agent,
  now,
  busy,
  onAction,
}: {
  agent: Agent;
  now: string;
  busy: boolean;
  onAction: (agentId: string, action: AgentAction) => void;
}): ReactElement {
  const retired = agent.status === 'retired';
  const paused = agent.status === 'paused';
  const pauseAction: AgentAction = paused ? 'resume' : 'pause';
  return (
    <tr>
      <th scope="row">
        <span>{agent.name}</span>
        <br />
        <code>{agent.agent_id}</code>
      </th>
      <td>
        <span className={`agents-chip agents-chip-${agent.status}`}>
          {statusLabel(agent.status)}
        </span>
        {agent.paused_by === null ? null : <span> by {agent.paused_by}</span>}
      </td>
      <td>
        {agent.autonomy}
        {agent.overridden ? ' (override)' : null}
      </td>
      <td>{agent.pending_events}</td>
      <td>
        <Lease agent={agent} now={now} />
      </td>
      <td>
        <When at={agent.last_wake} now={now} />
      </td>
      <td>
        <When at={agent.not_before} now={now} />
      </td>
      <td>{formatUsd(agent.spent_today_usd)}</td>
      <td>
        <button
          type="button"
          disabled={busy || retired}
          aria-label={`Wake ${agent.name}`}
          onClick={() => {
            onAction(agent.agent_id, 'wake');
          }}
        >
          Wake
        </button>{' '}
        <button
          type="button"
          disabled={busy || retired}
          aria-label={`${paused ? 'Resume' : 'Pause'} ${agent.name}`}
          onClick={() => {
            onAction(agent.agent_id, pauseAction);
          }}
        >
          {paused ? 'Resume' : 'Pause'}
        </button>
      </td>
    </tr>
  );
}

/**
 * Renders the table of SMEs.
 *
 * @param props - The SMEs, the reference time, and the action handler.
 * @returns The table.
 */
export function AgentsTable({ agents, now, busy, onAction }: AgentsTableProps): ReactElement {
  return (
    <table className="agents-table">
      <thead>
        <tr>
          <th scope="col">Agent</th>
          <th scope="col">Status</th>
          <th scope="col">Autonomy</th>
          <th scope="col">Queued</th>
          <th scope="col">Lease</th>
          <th scope="col">Last wake</th>
          <th scope="col">Not before</th>
          <th scope="col">Spent today</th>
          <th scope="col">Actions</th>
        </tr>
      </thead>
      <tbody>
        {agents.map((agent) => (
          <AgentRow
            key={agent.agent_id}
            agent={agent}
            now={now}
            busy={busy !== null}
            onAction={onAction}
          />
        ))}
      </tbody>
    </table>
  );
}

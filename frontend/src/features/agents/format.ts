/**
 * Formatting for the agents screens: money, relative times, status labels, lease
 * countdowns, subagent counts and the agent named by an older link's fragment.
 */

import type { Agent, AgentStatus, Subagent, SwarmState } from '../../api/agents';
import type { SmeKind } from '../../api/chat';

const USD = new Intl.NumberFormat('en-US', {
  style: 'currency',
  currency: 'USD',
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

const UNITS: readonly (readonly [Intl.RelativeTimeFormatUnit, number])[] = [
  ['day', 86_400],
  ['hour', 3_600],
  ['minute', 60],
  ['second', 1],
];

/** The states the swarm is counted by, in the order the screens list them. */
export const SWARM_STATES = [
  'queued',
  'running',
  'finished',
  'failed',
] as const satisfies readonly SwarmState[];

const RELATIVE = new Intl.RelativeTimeFormat('en', { numeric: 'auto' });

const STATUS_LABELS: Readonly<Record<AgentStatus, string>> = {
  dormant: 'Dormant',
  running: 'Running',
  paused: 'Paused',
  retired: 'Retired',
};

const SWARM_STATE_LABELS: Readonly<Record<SwarmState, string>> = {
  queued: 'Queued',
  running: 'Running',
  finished: 'Finished',
  failed: 'Failed',
};

const KIND_LABELS: Readonly<Record<Agent['kind'], string>> = {
  project: 'Project',
  initiative: 'Initiative',
  team: 'Team',
  workspace: 'Workspace',
  adhoc: 'Ad hoc',
};

const TREE_KINDS: Readonly<Record<Agent['kind'], SmeKind>> = {
  project: 'project',
  initiative: 'initiative',
  team: 'team',
  workspace: 'root',
  adhoc: 'area',
};

const AGENT_FRAGMENT = 'agent-';

/**
 * Formats a dollar amount to the cent.
 *
 * @param amount - The amount in US dollars.
 * @returns The amount, such as `$1.50`.
 */
export function formatUsd(amount: number): string {
  return USD.format(amount);
}

/**
 * Formats a time relative to a reference time, such as `3 minutes ago`.
 *
 * @param at - The ISO 8601 time to describe, or null.
 * @param now - The ISO 8601 reference time, normally the server's `as_of`.
 * @returns The relative time, or an em dash for a missing or unreadable time.
 */
export function formatRelative(at: string | null, now: string): string {
  if (at === null) {
    return '—';
  }
  const then = Date.parse(at);
  const reference = Date.parse(now);
  if (Number.isNaN(then) || Number.isNaN(reference)) {
    return '—';
  }
  const seconds = Math.round((then - reference) / 1000);
  for (const [unit, size] of UNITS) {
    if (Math.abs(seconds) >= size || unit === 'second') {
      return RELATIVE.format(Math.trunc(seconds / size), unit);
    }
  }
  return '—';
}

/**
 * Names a status for display.
 *
 * @param status - The SME status.
 * @returns Its label.
 */
export function statusLabel(status: AgentStatus): string {
  return STATUS_LABELS[status];
}

/**
 * Names a subagent's state for display.
 *
 * @param state - The state the swarm counts it in.
 * @returns Its label.
 */
export function swarmStateLabel(state: SwarmState): string {
  return SWARM_STATE_LABELS[state];
}

/**
 * Names an agent's kind for display.
 *
 * @param kind - The kind of scope the agent serves.
 * @returns Its label.
 */
export function kindLabel(kind: Agent['kind']): string {
  return KIND_LABELS[kind];
}

/**
 * Maps an agent's kind to the tree's kinds, for its icon.
 *
 * @param kind - The kind of scope the agent serves.
 * @returns The matching tree kind.
 */
export function treeKind(kind: Agent['kind']): SmeKind {
  return TREE_KINDS[kind];
}

/**
 * Describes how long a lease has left, to the second.
 *
 * @param expiresAt - When the lease expires.
 * @param now - The current time in epoch milliseconds.
 * @returns Such as `4m 05s left`, or `Expired` once it has passed.
 */
export function formatCountdown(expiresAt: string, now: number): string {
  const end = Date.parse(expiresAt);
  if (Number.isNaN(end)) {
    return 'Unknown';
  }
  const seconds = Math.floor((end - now) / 1000);
  if (seconds <= 0) {
    return 'Expired';
  }
  const hours = Math.floor(seconds / 3_600);
  const minutes = Math.floor((seconds % 3_600) / 60);
  const rest = String(seconds % 60).padStart(2, '0');
  if (hours > 0) {
    return `${hours}h ${String(minutes).padStart(2, '0')}m left`;
  }
  return minutes > 0 ? `${minutes}m ${rest}s left` : `${seconds}s left`;
}

/**
 * Reads the agent an older `/agents#agent-<id>` link pointed at.
 *
 * @param hash - The location's fragment, with or without its `#`.
 * @returns The agent ID, or null when the fragment names none.
 */
export function agentFromHash(hash: string): string | null {
  let fragment: string;
  try {
    fragment = decodeURIComponent(hash.replace(/^#/, ''));
  } catch {
    return null;
  }
  return fragment.startsWith(AGENT_FRAGMENT) && fragment.length > AGENT_FRAGMENT.length
    ? fragment.slice(AGENT_FRAGMENT.length)
    : null;
}

/**
 * Counts subagents by state.
 *
 * @param subagents - The subagents.
 * @returns How many are in each state.
 */
export function countByState(subagents: readonly Subagent[]): Record<SwarmState, number> {
  const counts: Record<SwarmState, number> = { queued: 0, running: 0, finished: 0, failed: 0 };
  for (const subagent of subagents) {
    counts[subagent.state] += 1;
  }
  return counts;
}

/**
 * Describes counts by state, such as `1 queued, 2 running, 0 finished, 0 failed`.
 *
 * @param counts - How many are in each state.
 * @returns The text.
 */
export function describeCounts(counts: Readonly<Record<SwarmState, number>>): string {
  return SWARM_STATES.map((state) => `${counts[state]} ${state}`).join(', ');
}

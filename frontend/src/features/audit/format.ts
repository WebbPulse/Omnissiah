/**
 * Display helpers for the audit screen: outcome labels, times and turn groups.
 */

import type { AuditEntry, AuditOutcome } from '../../api/audit';

const OUTCOME_LABELS: Readonly<Record<AuditOutcome, string>> = {
  done: 'Done',
  denied: 'Denied',
  failed: 'Failed',
  shadowed: 'Shadowed',
};

/** Consecutive actions of one agent's turn. */
export interface TurnGroup {
  /** A key unique within one list of groups. */
  key: string;
  /** The SME. */
  agentId: string;
  /** The turn, or an empty string when the actions' cause is unknown. */
  turn: string;
  /** The actions, newest first. */
  entries: AuditEntry[];
}

/**
 * Names an outcome for display.
 *
 * @param outcome - The outcome.
 * @returns Its label.
 */
export function outcomeLabel(outcome: AuditOutcome): string {
  return OUTCOME_LABELS[outcome];
}

/**
 * Formats an ISO 8601 time to the second, in UTC.
 *
 * @param at - The time.
 * @returns The time, such as `2026-12-10 12:00:01 UTC`, or the input when unreadable.
 */
export function formatAt(at: string): string {
  const time = Date.parse(at);
  if (Number.isNaN(time)) {
    return at;
  }
  return `${new Date(time).toISOString().slice(0, 19).replace('T', ' ')} UTC`;
}

/**
 * Groups actions, newest first, into runs of one agent's turn.
 *
 * @param entries - The actions, newest first.
 * @returns The groups, in the same order.
 */
export function groupByTurn(entries: readonly AuditEntry[]): TurnGroup[] {
  const groups: TurnGroup[] = [];
  for (const entry of entries) {
    const last = groups.at(-1);
    if (last?.agentId === entry.agent_id && last.turn === entry.turn) {
      last.entries.push(entry);
    } else {
      groups.push({
        key: `${entry.agent_id}:${entry.turn}:${entry.seq}`,
        agentId: entry.agent_id,
        turn: entry.turn,
        entries: [entry],
      });
    }
  }
  return groups;
}

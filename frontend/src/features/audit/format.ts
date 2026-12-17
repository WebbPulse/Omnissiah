/**
 * Display helpers for the activity log: outcome labels, times, turn groups and the
 * filters the query string carries.
 */

import { withQuery, type ActivityQuery } from '../../app/paths';
import { OUTCOMES, type AuditEntry, type AuditOutcome } from '../../api/audit';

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

/**
 * Reads a positive whole number from the query string.
 *
 * @param value - The raw value.
 * @returns The number, or undefined when missing or not a positive whole number.
 */
function positive(value: string | null): number | undefined {
  if (value === null || !/^\d+$/.test(value)) {
    return undefined;
  }
  const number = Number(value);
  return number > 0 ? number : undefined;
}

/**
 * Reads the activity filters from a query string, dropping unknown and empty values.
 *
 * @param params - The query string.
 * @returns The filters.
 */
export function parseActivityQuery(params: URLSearchParams): ActivityQuery {
  const query: ActivityQuery = {};
  for (const key of ['agent', 'issue', 'turn'] as const) {
    const value = params.get(key)?.trim() ?? '';
    if (value !== '') {
      query[key] = value;
    }
  }
  const outcome = OUTCOMES.find((item) => item === params.get('outcome'));
  if (outcome !== undefined) {
    query.outcome = outcome;
  }
  const before = positive(params.get('before'));
  if (before !== undefined) {
    query.before = before;
  }
  const entry = positive(params.get('entry'));
  if (entry !== undefined) {
    query.entry = entry;
  }
  return query;
}

/**
 * Writes the activity filters as query string values, in a stable order.
 *
 * @param query - The filters.
 * @param extra - Values that come first, such as a tab.
 * @returns The query string with its leading `?`, or an empty string.
 */
export function activitySearch(
  query: ActivityQuery,
  extra: Readonly<Record<string, string>> = {},
): string {
  return withQuery('', {
    ...extra,
    agent: query.agent,
    issue: query.issue,
    turn: query.turn,
    outcome: query.outcome,
    before: query.before,
    entry: query.entry,
  });
}

/**
 * Says whether an action passes the filters the server does not apply.
 *
 * @param entry - The action.
 * @param query - The filters.
 * @returns True when it should be listed.
 */
export function matchesOutcome(entry: AuditEntry, query: ActivityQuery): boolean {
  return query.outcome === undefined || entry.outcome === query.outcome;
}

/**
 * Shortens a turn ID for display.
 *
 * @param turn - The turn.
 * @returns Its first eight characters, or `None` when empty.
 */
export function shortTurn(turn: string): string {
  return turn === '' ? 'None' : turn.slice(0, 8);
}

/** Changes to the activity filters; null drops a filter. */
export type ActivityPatch = { [Key in keyof ActivityQuery]?: ActivityQuery[Key] | null };

/**
 * Applies changes to the activity filters.
 *
 * @param query - The current filters.
 * @param patch - The changes; null drops a filter.
 * @returns The new filters, without dropped or empty values.
 */
export function patchActivity(query: ActivityQuery, patch: ActivityPatch): ActivityQuery {
  const merged = { ...query, ...patch };
  const next: ActivityQuery = {};
  for (const key of ['agent', 'issue', 'turn'] as const) {
    const value = merged[key]?.trim() ?? '';
    if (value !== '') {
      next[key] = value;
    }
  }
  if (merged.outcome !== undefined && merged.outcome !== null) {
    next.outcome = merged.outcome;
  }
  if (merged.before !== undefined && merged.before !== null) {
    next.before = merged.before;
  }
  if (merged.entry !== undefined && merged.entry !== null) {
    next.entry = merged.entry;
  }
  return next;
}

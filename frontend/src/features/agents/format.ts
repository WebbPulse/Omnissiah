/**
 * Formatting for the agents screen: money, relative times and status labels.
 */

import type { AgentStatus } from '../../api/agents';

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

const RELATIVE = new Intl.RelativeTimeFormat('en', { numeric: 'auto' });

const STATUS_LABELS: Readonly<Record<AgentStatus, string>> = {
  dormant: 'Dormant',
  running: 'Running',
  paused: 'Paused',
  retired: 'Retired',
};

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

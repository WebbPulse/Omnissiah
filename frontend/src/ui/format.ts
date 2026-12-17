/**
 * Shared display formatting for money and relative times.
 */

const USD = new Intl.NumberFormat('en-US', {
  style: 'currency',
  currency: 'USD',
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

const USD_PRECISE = new Intl.NumberFormat('en-US', {
  style: 'currency',
  currency: 'USD',
  minimumFractionDigits: 2,
  maximumFractionDigits: 4,
});

/**
 * Formats a US dollar amount, keeping sub-cent precision for amounts under a dollar.
 *
 * @param amount - The amount in dollars.
 * @returns The formatted amount, such as `$12.40` or `$0.0042`.
 */
export function formatUsd(amount: number): string {
  if (!Number.isFinite(amount)) {
    return '-';
  }
  return Math.abs(amount) < 1 && amount !== 0 ? USD_PRECISE.format(amount) : USD.format(amount);
}

const UNITS: readonly [Intl.RelativeTimeFormatUnit, number][] = [
  ['year', 365 * 24 * 3600],
  ['month', 30 * 24 * 3600],
  ['week', 7 * 24 * 3600],
  ['day', 24 * 3600],
  ['hour', 3600],
  ['minute', 60],
];

const RELATIVE = new Intl.RelativeTimeFormat('en', { numeric: 'auto', style: 'short' });

/**
 * Formats a time relative to now, such as `5 min. ago` or `just now`.
 *
 * @param value - An ISO 8601 timestamp or a Date.
 * @param now - The reference time in milliseconds.
 * @returns The relative time, or an empty string for an unreadable value.
 */
export function formatRelative(value: string | Date, now: number = Date.now()): string {
  const time = typeof value === 'string' ? Date.parse(value) : value.getTime();
  if (Number.isNaN(time)) {
    return '';
  }
  const seconds = Math.round((time - now) / 1000);
  if (Math.abs(seconds) < 45) {
    return 'just now';
  }
  for (const [unit, size] of UNITS) {
    if (Math.abs(seconds) >= size) {
      return RELATIVE.format(Math.round(seconds / size), unit);
    }
  }
  return RELATIVE.format(Math.round(seconds / 60), 'minute');
}

/**
 * Formats an absolute timestamp for a tooltip or title.
 *
 * @param value - An ISO 8601 timestamp or a Date.
 * @returns The local date and time, or an empty string for an unreadable value.
 */
export function formatTimestamp(value: string | Date): string {
  const date = typeof value === 'string' ? new Date(value) : value;
  return Number.isNaN(date.getTime()) ? '' : date.toLocaleString();
}

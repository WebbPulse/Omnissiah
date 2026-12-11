/**
 * Formatting and input parsing for budget amounts and the budget day's reset.
 */

/** Formats US dollar amounts with cents, and sub-cent spend where there is some. */
const USD = new Intl.NumberFormat('en-US', {
  style: 'currency',
  currency: 'USD',
  minimumFractionDigits: 2,
  maximumFractionDigits: 4,
});

/**
 * Formats an amount in US dollars.
 *
 * @param usd - The amount.
 * @returns The amount, such as `$2.50`.
 */
export function formatUsd(usd: number): string {
  return USD.format(usd);
}

/**
 * Pads a number to two digits.
 *
 * @param value - The number.
 * @returns The padded digits.
 */
function twoDigits(value: number): string {
  return String(value).padStart(2, '0');
}

/**
 * Formats a moment in UTC, independent of the browser's time zone.
 *
 * @param iso - An ISO 8601 date-time.
 * @returns The moment, such as `2026-12-11 00:00 UTC`.
 */
export function formatUtc(iso: string): string {
  const moment = new Date(iso);
  const date = `${moment.getUTCFullYear()}-${twoDigits(moment.getUTCMonth() + 1)}-${twoDigits(moment.getUTCDate())}`;
  return `${date} ${twoDigits(moment.getUTCHours())}:${twoDigits(moment.getUTCMinutes())} UTC`;
}

/** The outcome of reading a budget amount the operator typed. */
export type UsdInput = { ok: true; usd: number } | { ok: false; problem: string };

/**
 * Reads a budget amount the operator typed.
 *
 * @param text - What was typed.
 * @returns The amount, or why it is not a valid budget.
 */
export function parseUsdInput(text: string): UsdInput {
  const trimmed = text.trim().replace(/^\$/, '');
  const usd = trimmed === '' ? Number.NaN : Number(trimmed);
  if (!Number.isFinite(usd) || usd <= 0) {
    return { ok: false, problem: 'Enter a positive amount in US dollars.' };
  }
  return { ok: true, usd };
}

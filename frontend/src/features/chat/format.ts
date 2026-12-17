/**
 * Formatting for the chat screen: cost, token counts, durations, relative
 * times and thread titles.
 */

import type { TurnUsage } from '../../api/chat';

const TITLE_LIMIT = 60;

/**
 * Formats a cost in US dollars, with more precision for small amounts.
 *
 * @param usd - The cost.
 * @returns Text such as `$0.0123` or `$1.25`.
 */
export function formatCost(usd: number): string {
  return usd < 1 ? `$${usd.toFixed(4)}` : `$${usd.toFixed(2)}`;
}

/**
 * Formats a token count compactly.
 *
 * @param count - The count.
 * @returns Text such as `950`, `1.2k` or `3.4M`.
 */
export function formatTokens(count: number): string {
  if (count < 1000) {
    return String(count);
  }
  if (count < 1_000_000) {
    const thousands = count / 1000;
    return `${thousands < 10 ? thousands.toFixed(1) : Math.round(thousands).toString()}k`;
  }
  return `${(count / 1_000_000).toFixed(1)}M`;
}

/**
 * Formats a duration.
 *
 * @param ms - The duration in milliseconds.
 * @returns Text such as `850ms`, `4.2s` or `2m 05s`.
 */
export function formatDuration(ms: number): string {
  if (ms < 1000) {
    return `${Math.round(ms)}ms`;
  }
  const seconds = ms / 1000;
  if (seconds < 60) {
    return `${seconds.toFixed(1)}s`;
  }
  const minutes = Math.floor(seconds / 60);
  const rest = Math.round(seconds % 60);
  return `${minutes}m ${String(rest).padStart(2, '0')}s`;
}

/**
 * Builds the parts of a turn's usage footer.
 *
 * @param usage - The token counts, if any.
 * @param costUsd - The cost, if any.
 * @param elapsedMs - How long the turn took, if known.
 * @returns The parts, in display order.
 */
export function usageParts(
  usage: TurnUsage | null,
  costUsd: number | null,
  elapsedMs: number | null,
): string[] {
  const parts: string[] = [];
  if (costUsd !== null) {
    parts.push(formatCost(costUsd));
  }
  if (usage?.input_tokens != null) {
    parts.push(`${formatTokens(usage.input_tokens)} in`);
  }
  if (usage?.output_tokens != null) {
    parts.push(`${formatTokens(usage.output_tokens)} out`);
  }
  const cached = (usage?.cache_read_input_tokens ?? 0) + (usage?.cache_creation_input_tokens ?? 0);
  if (cached > 0) {
    parts.push(`${formatTokens(cached)} cached`);
  }
  if (elapsedMs !== null) {
    parts.push(formatDuration(elapsedMs));
  }
  return parts;
}

/**
 * Formats how long ago a time was.
 *
 * @param iso - The time, as ISO 8601.
 * @param now - The current time, in milliseconds.
 * @returns Text such as `just now`, `5m`, `3h`, `2d`, or a short date.
 */
export function formatRelative(iso: string, now: number): string {
  const then = Date.parse(iso);
  if (Number.isNaN(then)) {
    return '';
  }
  const seconds = Math.max(0, Math.round((now - then) / 1000));
  if (seconds < 45) {
    return 'just now';
  }
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) {
    return `${minutes}m`;
  }
  const hours = Math.round(minutes / 60);
  if (hours < 24) {
    return `${hours}h`;
  }
  const days = Math.round(hours / 24);
  if (days < 7) {
    return `${days}d`;
  }
  return new Date(then).toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
}

/**
 * Derives a thread title from the first message.
 *
 * @param text - What the person wrote.
 * @returns The first line, cut to 60 characters with an ellipsis.
 */
export function titleFrom(text: string): string {
  const line = text.trim().split('\n')[0]?.trim() ?? '';
  if (line === '') {
    return 'New thread';
  }
  return line.length > TITLE_LIMIT ? `${line.slice(0, TITLE_LIMIT - 1).trimEnd()}…` : line;
}

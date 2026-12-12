/**
 * The spend header: today's global spend against the daily cap.
 */

import type { ReactElement } from 'react';

import type { SpendSummary } from '../../api/agents';
import { formatRelative, formatUsd } from './format';

/** Props for {@link SpendSummaryView}. */
export interface SpendSummaryViewProps {
  /** Today's spend. */
  spend: SpendSummary;
  /** The reference time for relative times. */
  now: string;
}

/**
 * Renders today's spend, what is reserved by running turns, and the cap.
 *
 * @param props - Today's spend and the reference time.
 * @returns The header.
 */
export function SpendSummaryView({ spend, now }: SpendSummaryViewProps): ReactElement {
  const cap = spend.cap.daily_budget_usd;
  return (
    <section aria-labelledby="spend-heading" className="agents-spend">
      <h3 id="spend-heading">Spend today ({spend.day})</h3>
      <dl>
        <dt>Spent</dt>
        <dd>{formatUsd(spend.spent_usd)}</dd>
        <dt>Reserved</dt>
        <dd>{formatUsd(spend.reserved_usd)}</dd>
        <dt>Daily cap</dt>
        <dd>{cap === null ? 'No cap set' : formatUsd(cap)}</dd>
        <dt>Remaining</dt>
        <dd>{spend.remaining_usd === null ? '—' : formatUsd(spend.remaining_usd)}</dd>
        <dt>Resets</dt>
        <dd>
          <time dateTime={spend.resets_at}>{formatRelative(spend.resets_at, now)}</time>
        </dd>
      </dl>
    </section>
  );
}

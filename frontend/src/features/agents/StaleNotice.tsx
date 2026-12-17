/**
 * The notice shown when a refresh failed and the page still shows older data.
 */

import type { ReactElement } from 'react';

import { RelativeTime } from '../../ui';

/** Props for {@link StaleNotice}. */
export interface StaleNoticeProps {
  /** What failed to refresh, such as `the agents`. */
  what: string;
  /** When the shown data loaded, in epoch milliseconds, or null. */
  at: number | null;
}

/**
 * Says the data on screen could not be refreshed and how old it is.
 *
 * @param props - What failed to refresh and when it last loaded.
 * @returns The notice.
 */
export function StaleNotice({ what, at }: StaleNoticeProps): ReactElement {
  return (
    <p role="status" className="border-b border-line bg-warning/10 px-6 py-1.5 text-xs text-text">
      Could not refresh {what}.
      {at !== null && (
        <>
          {' '}
          Showing what loaded <RelativeTime value={new Date(at).toISOString()} />.
        </>
      )}
    </p>
  );
}

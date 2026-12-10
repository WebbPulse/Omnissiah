/**
 * What the shell shows in place of a page that threw.
 */

import type { ErrorFallbackProps } from '@webbpulse/app-shell';
import type { ReactElement } from 'react';

/**
 * Renders the error state, or a loading line while a stale-chunk reload runs.
 *
 * @param props - The error and how to recover from it.
 * @returns The fallback.
 */
export function ErrorFallback({ retry, reloading }: ErrorFallbackProps): ReactElement {
  if (reloading) {
    return <p role="status">Loading the latest version…</p>;
  }
  return (
    <div role="alert">
      <p>Something went wrong loading this page.</p>
      <button type="button" onClick={retry}>
        Try again
      </button>
    </div>
  );
}

/**
 * What the shell shows in place of a page that threw.
 */

import type { ErrorFallbackProps } from './vendor/webbpulse-app-shell/src';
import type { ReactElement } from 'react';

import { Button, Spinner } from './vendor/webbpulse-ui/src';

/**
 * Renders the error state, or a loading line while a stale-chunk reload runs.
 *
 * @param props - The error and how to recover from it.
 * @returns The fallback.
 */
export function ErrorFallback({ retry, reloading }: ErrorFallbackProps): ReactElement {
  if (reloading) {
    return <Spinner label="Loading the latest version…" showLabel />;
  }
  return (
    <div role="alert">
      <p>Something went wrong loading this page.</p>
      <Button onClick={retry}>Try again</Button>
    </div>
  );
}

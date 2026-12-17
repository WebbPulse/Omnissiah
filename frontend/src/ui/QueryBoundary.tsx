/**
 * The loading, offline and error states every governance view shares, drawn
 * around a polled query until its first value arrives.
 */

import type { ReactElement, ReactNode } from 'react';
import { FiWifiOff } from 'react-icons/fi';

import { describeError, type ApiQueryResult } from '../data/apiQuery';
import { useInset, type Inset } from './inset';
import { PageSkeleton } from './layout';
import { Button, EmptyState, LoadError } from '../vendor/webbpulse-ui/src';
import { useOnline } from '../vendor/webbpulse-api-client/src/react';

const EMPTY_MARGIN: Readonly<Record<Inset, string>> = {
  page: 'mx-6 my-8',
  panel: '',
  none: 'my-2',
};

const ERROR_MARGIN: Readonly<Record<Inset, string>> = {
  page: 'mx-6 my-4',
  panel: 'm-4',
  none: '',
};

/** Props for {@link QueryBoundary}. */
export interface QueryBoundaryProps<T> {
  /** The polled query. */
  query: ApiQueryResult<T>;
  /** What the query reads, such as `scopes`, for the state copy. */
  noun: string;
  /** How many placeholder rows the skeleton draws. */
  rows?: number;
  /** Renders the loaded value. */
  children: (data: T) => ReactNode;
}

/**
 * Renders the query's value, or its loading, offline or error state before
 * the first value lands. Once a value has loaded it stays on screen through
 * later failures; the shell's banner reports a lost connection.
 *
 * @param props - The query, its noun, the skeleton size and the renderer.
 * @returns The value or its state.
 */
export function QueryBoundary<T>({
  query,
  noun,
  rows = 6,
  children,
}: QueryBoundaryProps<T>): ReactElement {
  const online = useOnline();
  const inset = useInset();
  if (query.data !== null) {
    return <>{children(query.data)}</>;
  }
  if (!online) {
    return (
      <EmptyState
        className={EMPTY_MARGIN[inset]}
        icon={<FiWifiOff aria-hidden className="size-5" />}
        title="You are offline"
        message={`The ${noun} load once the local server answers again.`}
        action={
          <Button
            variant="outline"
            size="sm"
            onClick={() => {
              void query.refetch();
            }}
          >
            Try again
          </Button>
        }
      />
    );
  }
  if (query.error !== null) {
    return (
      <LoadError
        className={ERROR_MARGIN[inset]}
        message={`Could not load the ${noun}: ${describeError(query.error)}`}
        retrying={query.isFetching}
        onRetry={() => {
          void query.refetch();
        }}
      />
    );
  }
  return <PageSkeleton rows={rows} label={`Loading the ${noun}`} />;
}

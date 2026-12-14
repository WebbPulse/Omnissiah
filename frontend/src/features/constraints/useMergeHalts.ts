/**
 * The merge halts' state: the polled halts, and a clear that refetches them
 * once the server accepts it.
 */

import { useCallback, useState } from 'react';

import type { MergeHaltsView } from '../../api/mergeHalts';
import { describeError, type ApiQueryResult } from '../../data/apiQuery';
import { useApis } from '../../data/apis';
import { useMergeHaltsQuery } from '../../data/queries';
import { queryKeys } from '../../data/queryKeys';
import { useMutationWithRefetch } from '../../vendor/webbpulse-api-client/src/react';

/** The merge halts' state and the clear it offers. */
export interface MergeHaltsState {
  /** The polled halts. */
  query: ApiQueryResult<MergeHaltsView>;
  /** The repository whose clear is in flight, or null. */
  clearing: string | null;
  /** Clears a repository's halt; resolves to the server's refusal, or null once it lands. */
  clear: (repository: string) => Promise<string | null>;
}

/**
 * Runs a write the mutation wraps.
 *
 * @param send - The write.
 * @returns The write's promise.
 */
function run(send: () => Promise<unknown>): Promise<unknown> {
  return send();
}

/**
 * Reads the merge halts and clears one, refetching once the clear lands.
 *
 * @returns The state and the clear.
 */
export function useMergeHalts(): MergeHaltsState {
  const { mergeHalts: api } = useApis();
  const query = useMergeHaltsQuery();
  const { mutate } = useMutationWithRefetch(run, [queryKeys.mergeHalts]);
  const [clearing, setClearing] = useState<string | null>(null);
  const refetch = query.refetch;

  const clear = useCallback(
    async (repository: string): Promise<string | null> => {
      setClearing(repository);
      try {
        await mutate(() => api.clearMergeHalt(repository));
        await refetch();
        return null;
      } catch (error: unknown) {
        return describeError(error);
      } finally {
        setClearing(null);
      }
    },
    [api, mutate, refetch],
  );

  return { query, clearing, clear };
}

/**
 * The Constraints screen's state: the polled constraints, and writes that
 * refetch them once the server accepts the change.
 */

import { useCallback, useState } from 'react';

import type { ConstraintsView, NewConstraint } from '../../api/constraints';
import { describeError, type ApiQueryResult } from '../../data/apiQuery';
import { useApis } from '../../data/apis';
import { useConstraintsQuery } from '../../data/queries';
import { queryKeys } from '../../data/queryKeys';
import { useMutationWithRefetch } from '../../vendor/webbpulse-api-client/src/react';

/** The Constraints screen's state and the writes it offers. */
export interface ConstraintsState {
  /** The polled constraints. */
  query: ApiQueryResult<ConstraintsView>;
  /** Whether a write is in flight. */
  busy: boolean;
  /** Records a constraint; resolves to the server's refusal, or null once it lands. */
  add: (constraint: NewConstraint) => Promise<string | null>;
  /** Lifts a constraint; resolves to the server's refusal, or null once it lands. */
  lift: (constraintId: string) => Promise<string | null>;
}

/**
 * Runs a write the mutation wraps.
 *
 * @param send - The write.
 * @returns The write's promise.
 */
function run(send: () => Promise<void>): Promise<void> {
  return send();
}

/**
 * Reads the constraints and applies writes, refetching once each lands.
 *
 * @returns The state and the writes.
 */
export function useConstraints(): ConstraintsState {
  const { constraints: api } = useApis();
  const query = useConstraintsQuery();
  const { mutate } = useMutationWithRefetch(run, [queryKeys.constraints]);
  const [busy, setBusy] = useState(false);
  const refetch = query.refetch;

  const write = useCallback(
    async (send: () => Promise<void>): Promise<string | null> => {
      setBusy(true);
      try {
        await mutate(send);
        await refetch();
        return null;
      } catch (error: unknown) {
        return describeError(error);
      } finally {
        setBusy(false);
      }
    },
    [mutate, refetch],
  );

  const add = useCallback(
    (constraint: NewConstraint) => write(() => api.addConstraint(constraint)),
    [api, write],
  );

  const lift = useCallback(
    (constraintId: string) => write(() => api.liftConstraint(constraintId)),
    [api, write],
  );

  return { query, busy, add, lift };
}

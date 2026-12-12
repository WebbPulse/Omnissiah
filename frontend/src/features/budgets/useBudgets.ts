/**
 * The Budgets screen's state: the polled budgets and spend, and writes that
 * refetch them once the server accepts the change.
 */

import { useCallback, useState } from 'react';

import type { SpendSummary } from '../../api/agents';
import type { BudgetsView } from '../../api/budgets';
import { describeError, type ApiQueryResult } from '../../data/apiQuery';
import { useApis } from '../../data/apis';
import { useBudgetsQuery, useSpendQuery } from '../../data/queries';
import { queryKeys } from '../../data/queryKeys';
import { useMutationWithRefetch } from '../../vendor/webbpulse-api-client/src/react';

/** The editor target that stands for the global ceiling rather than a scope. */
export const GLOBAL_TARGET = 'global';

/** The Budgets screen's state and the writes it offers. */
export interface BudgetsState {
  /** The polled budgets. */
  query: ApiQueryResult<BudgetsView>;
  /** The polled spend per agent. */
  spend: ApiQueryResult<SpendSummary>;
  /** The scopes, or {@link GLOBAL_TARGET}, with a write in flight. */
  pending: ReadonlySet<string>;
  /** Sets a scope's budget, or removes it with null; resolves to the refusal or null. */
  setScopeBudget: (scopeId: string, usd: number | null) => Promise<string | null>;
  /** Sets the global ceiling, or removes it with null; resolves to the refusal or null. */
  setGlobalCap: (usd: number | null) => Promise<string | null>;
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
 * Reads the budgets and spend, and applies writes. A write leaves the shown
 * figures alone until it lands, then refetches them, so spend and warnings
 * stay the server's.
 *
 * @returns The state and the writes.
 */
export function useBudgets(): BudgetsState {
  const { budgets: api } = useApis();
  const query = useBudgetsQuery();
  const spend = useSpendQuery();
  const { mutate } = useMutationWithRefetch(run, [
    queryKeys.budgets,
    queryKeys.spend,
    queryKeys.agents,
  ]);
  const [pending, setPending] = useState<ReadonlySet<string>>(new Set());
  const refetch = query.refetch;

  const write = useCallback(
    async (key: string, send: () => Promise<void>): Promise<string | null> => {
      setPending((current) => new Set(current).add(key));
      try {
        await mutate(send);
        await refetch();
        return null;
      } catch (error: unknown) {
        return describeError(error);
      } finally {
        setPending((current) => {
          const next = new Set(current);
          next.delete(key);
          return next;
        });
      }
    },
    [mutate, refetch],
  );

  const setScopeBudget = useCallback(
    (scopeId: string, usd: number | null) => write(scopeId, () => api.setScopeBudget(scopeId, usd)),
    [api, write],
  );

  const setGlobalCap = useCallback(
    (usd: number | null) => write(GLOBAL_TARGET, () => api.setGlobalCap(usd)),
    [api, write],
  );

  return { query, spend, pending, setScopeBudget, setGlobalCap };
}

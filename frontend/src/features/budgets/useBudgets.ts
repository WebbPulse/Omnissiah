/**
 * The Budgets screen's state: today's budgets, and writes that reload the
 * budgets from the server once they land, or record the server's refusal.
 */

import { useCallback, useEffect, useState } from 'react';

import type { BudgetsApi, BudgetsView } from '../../api/budgets';

/** The key the ceiling's write state is kept under, apart from every scope ID. */
export const CEILING_KEY = Symbol('ceiling');

/** What a write's state is kept under: a scope ID or {@link CEILING_KEY}. */
export type WriteKey = string | typeof CEILING_KEY;

/** The Budgets screen's state and the writes it offers. */
export interface BudgetsState {
  /** The budgets, or null until they first load. */
  budgets: BudgetsView | null;
  /** Why the budgets failed to load, or null. */
  loadError: string | null;
  /** The last refused write, per scope or for the ceiling. */
  errors: ReadonlyMap<WriteKey, string>;
  /** The scopes, or the ceiling, with a write in flight. */
  pending: ReadonlySet<WriteKey>;
  /** Sets a scope's budget, or turns it off with null; resolves true once it lands. */
  setScopeBudget: (scopeId: string, usd: number | null) => Promise<boolean>;
  /** Sets the global ceiling, or removes it with null; resolves true once it lands. */
  setGlobalCap: (usd: number | null) => Promise<boolean>;
}

/**
 * Describes an error for the operator.
 *
 * @param error - What was thrown.
 * @returns One line on what went wrong.
 */
function describe(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/**
 * Loads the budgets and applies writes. A write leaves the shown budgets alone
 * until it lands, then reloads them, so spend and warnings stay the server's.
 *
 * @param api - The client to call.
 * @returns The state and the writes.
 */
export function useBudgets(api: BudgetsApi): BudgetsState {
  const [budgets, setBudgets] = useState<BudgetsView | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [errors, setErrors] = useState<ReadonlyMap<WriteKey, string>>(new Map());
  const [pending, setPending] = useState<ReadonlySet<WriteKey>>(new Set());

  const reload = useCallback(async (): Promise<void> => {
    try {
      setBudgets(await api.getBudgets());
      setLoadError(null);
    } catch (error: unknown) {
      setLoadError(describe(error));
    }
  }, [api]);

  useEffect(() => {
    void reload();
  }, [reload]);

  const write = useCallback(
    async (key: WriteKey, send: () => Promise<void>): Promise<boolean> => {
      setPending((current) => new Set(current).add(key));
      setErrors((current) => {
        const next = new Map(current);
        next.delete(key);
        return next;
      });
      try {
        await send();
        await reload();
        return true;
      } catch (error: unknown) {
        setErrors((current) => new Map(current).set(key, describe(error)));
        return false;
      } finally {
        setPending((current) => {
          const next = new Set(current);
          next.delete(key);
          return next;
        });
      }
    },
    [reload],
  );

  const setScopeBudget = useCallback(
    (scopeId: string, usd: number | null) => write(scopeId, () => api.setScopeBudget(scopeId, usd)),
    [api, write],
  );

  const setGlobalCap = useCallback(
    (usd: number | null) => write(CEILING_KEY, () => api.setGlobalCap(usd)),
    [api, write],
  );

  return { budgets, loadError, errors, pending, setScopeBudget, setGlobalCap };
}

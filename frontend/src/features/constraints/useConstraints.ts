/**
 * The Constraints screen's state: the recorded constraints, and writes that
 * reload them from the server once they land, or record the server's refusal.
 */

import { useCallback, useEffect, useState } from 'react';

import type { ConstraintsApi, ConstraintsView, NewConstraint } from '../../api/constraints';

/** The Constraints screen's state and the writes it offers. */
export interface ConstraintsState {
  /** The constraints, or null until they first load. */
  constraints: ConstraintsView | null;
  /** Why the constraints failed to load, or null. */
  loadError: string | null;
  /** Why the last write was refused, or null. */
  writeError: string | null;
  /** Whether a write is in flight. */
  busy: boolean;
  /** Records a constraint; resolves true once it lands. */
  add: (constraint: NewConstraint) => Promise<boolean>;
  /** Lifts a constraint; resolves true once it lands. */
  lift: (constraintId: string) => Promise<boolean>;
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
 * Loads the constraints and applies writes, reloading once each write lands.
 *
 * @param api - The client to call.
 * @returns The state and the writes.
 */
export function useConstraints(api: ConstraintsApi): ConstraintsState {
  const [constraints, setConstraints] = useState<ConstraintsView | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [writeError, setWriteError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const reload = useCallback(async (): Promise<void> => {
    try {
      setConstraints(await api.getConstraints());
      setLoadError(null);
    } catch (error: unknown) {
      setLoadError(describe(error));
    }
  }, [api]);

  useEffect(() => {
    void reload();
  }, [reload]);

  const write = useCallback(
    async (send: () => Promise<void>): Promise<boolean> => {
      setBusy(true);
      setWriteError(null);
      try {
        await send();
        await reload();
        return true;
      } catch (error: unknown) {
        setWriteError(describe(error));
        return false;
      } finally {
        setBusy(false);
      }
    },
    [reload],
  );

  const add = useCallback(
    (constraint: NewConstraint) => write(() => api.addConstraint(constraint)),
    [api, write],
  );

  const lift = useCallback(
    (constraintId: string) => write(() => api.liftConstraint(constraintId)),
    [api, write],
  );

  return { constraints, loadError, writeError, busy, add, lift };
}

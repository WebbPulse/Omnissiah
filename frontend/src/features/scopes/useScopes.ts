/**
 * The scopes state the list and detail pages share: the polled listing, with
 * optimistic edits that roll back to the stored row when the server refuses
 * them.
 */

import { useCallback, useMemo, useState } from 'react';

import type { AutonomyLevel } from '../../api/contract';
import type { ScopeListing, ScopeRow } from '../../api/scopes';
import { describeError, type ApiQueryResult } from '../../data/apiQuery';
import { useApis } from '../../data/apis';
import { useScopesQuery } from '../../data/queries';
import { queryKeys } from '../../data/queryKeys';
import { useToast } from '../../vendor/webbpulse-ui/src';
import { useMutationWithRefetch } from '../../vendor/webbpulse-api-client/src/react';

/** An optimistic change to the rows, applied until the write settles. */
type RowChange = (row: ScopeRow, target: ScopeRow) => ScopeRow;

/** The scopes state and the edits it offers. */
export interface ScopesState {
  /** The polled listing, as stored on the server. */
  query: ApiQueryResult<ScopeListing>;
  /** The listing with every in-flight edit applied, or null until it first loads. */
  listing: ScopeListing | null;
  /** The scopes with a write in flight. */
  pending: ReadonlySet<string>;
  /** Opts a scope in or out; resolves true once the server accepts it. */
  setEnabled: (scopeId: string, enabled: boolean) => Promise<boolean>;
  /** Sets an autonomy override, or clears it when given null. */
  setAutonomy: (scopeId: string, autonomy: AutonomyLevel | null) => Promise<boolean>;
  /** Pauses or resumes the SME a scope attaches to. */
  setPaused: (scopeId: string, paused: boolean) => Promise<boolean>;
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
 * Reads the scopes and applies edits optimistically. An edit changes the rows
 * at once and refetches the scopes, the agents and the budgets once the server
 * accepts it; a refused edit puts the stored rows back and raises a toast with
 * the server's explanation.
 *
 * @returns The state and the edits.
 */
export function useScopes(): ScopesState {
  const { scopes: api } = useApis();
  const toast = useToast();
  const query = useScopesQuery();
  const { mutate } = useMutationWithRefetch(run, [
    queryKeys.scopes,
    queryKeys.agents,
    queryKeys.budgets,
  ]);
  const [changes, setChanges] = useState<ReadonlyMap<string, RowChange>>(new Map());
  const stored = query.data;
  const refetch = query.refetch;

  const listing = useMemo((): ScopeListing | null => {
    if (stored === null || changes.size === 0) {
      return stored;
    }
    let rows = stored.scopes;
    for (const [scopeId, change] of changes) {
      const target = stored.scopes.find((row) => row.scope_id === scopeId);
      if (target !== undefined) {
        rows = rows.map((row) => change(row, target));
      }
    }
    return { ...stored, scopes: rows };
  }, [stored, changes]);

  const pending = useMemo((): ReadonlySet<string> => new Set(changes.keys()), [changes]);

  const edit = useCallback(
    async (scopeId: string, change: RowChange, send: () => Promise<void>): Promise<boolean> => {
      setChanges((current) => new Map(current).set(scopeId, change));
      try {
        await mutate(send);
        await refetch();
        return true;
      } catch (error: unknown) {
        toast.error(`Could not change ${scopeId}`, { description: describeError(error) });
        return false;
      } finally {
        setChanges((current) => {
          const next = new Map(current);
          next.delete(scopeId);
          return next;
        });
      }
    },
    [mutate, refetch, toast],
  );

  const setEnabled = useCallback(
    (scopeId: string, enabled: boolean) =>
      edit(
        scopeId,
        (row) => (row.scope_id === scopeId ? { ...row, enabled } : row),
        () => api.setEnabled(scopeId, enabled),
      ),
    [api, edit],
  );

  const setAutonomy = useCallback(
    (scopeId: string, autonomy: AutonomyLevel | null) =>
      edit(
        scopeId,
        (row) => {
          if (row.scope_id !== scopeId) {
            return row;
          }
          return autonomy === null
            ? { ...row, autonomy: row.manifest_autonomy, source: 'manifest' }
            : { ...row, autonomy, source: 'override' };
        },
        () => (autonomy === null ? api.clearAutonomy(scopeId) : api.setAutonomy(scopeId, autonomy)),
      ),
    [api, edit],
  );

  const setPaused = useCallback(
    (scopeId: string, paused: boolean) =>
      edit(
        scopeId,
        (row, target) =>
          row.agent_id !== null && row.agent_id === target.agent_id ? { ...row, paused } : row,
        () => api.setPaused(scopeId, paused),
      ),
    [api, edit],
  );

  return { query, listing, pending, setEnabled, setAutonomy, setPaused };
}

/**
 * Explains why a scope cannot be paused or resumed, if it cannot.
 *
 * @param scope - The scope.
 * @returns The reason, or null when the control is usable.
 */
export function pauseBlocker(scope: ScopeRow): string | null {
  if (scope.agent_id === null) {
    return 'No SME yet; omnissiah up creates it.';
  }
  if (scope.sme_status === 'retired') {
    return 'Its SME is retired.';
  }
  return null;
}

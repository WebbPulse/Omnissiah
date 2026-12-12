/**
 * The Scopes screen's state: the listing, and optimistic edits that roll back
 * to the stored row when the server refuses them.
 */

import { useCallback, useEffect, useRef, useState } from 'react';

import type { AutonomyLevel } from '../../api/contract';
import type { ScopeListing, ScopeRow, ScopesApi } from '../../api/scopes';

/** The Scopes screen's state and the edits it offers. */
export interface ScopesState {
  /** The listing, or null until it first loads. */
  listing: ScopeListing | null;
  /** Why the listing failed to load, or null. */
  loadError: string | null;
  /** The last refused write per scope, keyed by scope ID. */
  rowErrors: ReadonlyMap<string, string>;
  /** The scopes with a write in flight. */
  pending: ReadonlySet<string>;
  /** Opts a scope in or out. */
  setEnabled: (scopeId: string, enabled: boolean) => Promise<void>;
  /** Sets an autonomy override, or clears it when given null. */
  setAutonomy: (scopeId: string, autonomy: AutonomyLevel | null) => Promise<void>;
  /** Pauses or resumes the SME a scope attaches to. */
  setPaused: (scopeId: string, paused: boolean) => Promise<void>;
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
 * Loads the scopes and applies edits optimistically. A write changes the rows
 * at once, then reloads the listing from the server; a refused write puts the
 * rows back as they were stored and records the server's explanation.
 *
 * @param api - The client to call.
 * @returns The state and the edits.
 */
export function useScopes(api: ScopesApi): ScopesState {
  const [listing, setListing] = useState<ScopeListing | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [rowErrors, setRowErrors] = useState<ReadonlyMap<string, string>>(new Map());
  const [pending, setPending] = useState<ReadonlySet<string>>(new Set());
  const stored = useRef<ScopeListing | null>(null);

  const reload = useCallback(async (): Promise<void> => {
    try {
      const fresh = await api.listScopes();
      stored.current = fresh;
      setListing(fresh);
      setLoadError(null);
    } catch (error: unknown) {
      setLoadError(describe(error));
    }
  }, [api]);

  useEffect(() => {
    void reload();
  }, [reload]);

  const edit = useCallback(
    async (
      scopeId: string,
      change: (row: ScopeRow, target: ScopeRow) => ScopeRow,
      write: () => Promise<void>,
    ): Promise<void> => {
      const before = stored.current;
      if (before === null) {
        return;
      }
      const target = before.scopes.find((row) => row.scope_id === scopeId);
      if (target === undefined) {
        return;
      }
      setListing({ ...before, scopes: before.scopes.map((row) => change(row, target)) });
      setPending((current) => new Set(current).add(scopeId));
      setRowErrors((current) => {
        const next = new Map(current);
        next.delete(scopeId);
        return next;
      });
      try {
        await write();
        await reload();
      } catch (error: unknown) {
        setListing(stored.current);
        setRowErrors((current) => new Map(current).set(scopeId, describe(error)));
      } finally {
        setPending((current) => {
          const next = new Set(current);
          next.delete(scopeId);
          return next;
        });
      }
    },
    [reload],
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

  return { listing, loadError, rowErrors, pending, setEnabled, setAutonomy, setPaused };
}

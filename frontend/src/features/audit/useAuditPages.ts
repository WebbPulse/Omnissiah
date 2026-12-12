/**
 * Pages through the recorded actions for one set of server-side filters, keeping
 * what loaded when a refresh fails.
 */

import { useCallback, useEffect, useState } from 'react';

import type { AuditEntry, AuditFilters } from '../../api/audit';
import { describeError } from '../../data/apiQuery';
import { useApis } from '../../data/apis';
import { useToast } from '../../vendor/webbpulse-ui/src';

/** How many actions one page asks for. */
export const PAGE_SIZE = 100;

/** The loaded pages and what can be done with them. */
export interface AuditPages {
  /** The loaded actions, newest first. */
  entries: readonly AuditEntry[];
  /** True while the first page for these filters is loading. */
  isLoading: boolean;
  /** True while the first page is reloading over what already loaded. */
  isRefreshing: boolean;
  /** True while an older page is loading. */
  isLoadingOlder: boolean;
  /** Why the last load failed, or null. */
  error: unknown;
  /** When the shown actions loaded, in epoch milliseconds, or null before any did. */
  loadedAt: number | null;
  /** True when older actions remain. */
  hasOlder: boolean;
  /** Loads the next older page. */
  loadOlder: () => void;
  /** Reloads the first page. */
  reload: () => void;
}

interface PagesState {
  key: string;
  filtersKey: string;
  entries: AuditEntry[];
  nextBefore: number | null;
  error: unknown;
  loadedAt: number | null;
}

const INITIAL: PagesState = {
  key: '',
  filtersKey: '',
  entries: [],
  nextBefore: null,
  error: null,
  loadedAt: null,
};

/**
 * Loads the newest page of actions for the filters and pages older on request.
 *
 * @param filters - The server-side filters; empty strings keep every action.
 * @param before - Only actions older than this sequence number, or null for the newest.
 * @returns The pages.
 */
export function useAuditPages(filters: AuditFilters, before: number | null): AuditPages {
  const { audit } = useApis();
  const toast = useToast();
  const [state, setState] = useState<PagesState>(INITIAL);
  const [reloads, setReloads] = useState(0);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const { agent, issue, turn } = filters;
  const filtersKey = JSON.stringify([agent, issue, turn, before]);
  const key = `${filtersKey}#${String(reloads)}`;

  useEffect(() => {
    let cancelled = false;
    audit.listAudit({ agent, issue, turn, before, limit: PAGE_SIZE }).then(
      (page) => {
        if (!cancelled) {
          setState({
            key,
            filtersKey,
            entries: page.entries,
            nextBefore: page.next_before,
            error: null,
            loadedAt: Date.now(),
          });
        }
      },
      (error: unknown) => {
        if (!cancelled) {
          setState((previous) =>
            previous.filtersKey === filtersKey
              ? { ...previous, key, error }
              : { ...INITIAL, key, filtersKey, error },
          );
        }
      },
    );
    return () => {
      cancelled = true;
    };
  }, [audit, agent, issue, turn, before, key, filtersKey]);

  const sameFilters = state.filtersKey === filtersKey;
  const pending = state.key !== key;
  const { nextBefore } = state;

  const loadOlder = useCallback(() => {
    if (nextBefore === null || loadingOlder) {
      return;
    }
    setLoadingOlder(true);
    audit
      .listAudit({ agent, issue, turn, before: nextBefore, limit: PAGE_SIZE })
      .then(
        (page) => {
          setState((previous) =>
            previous.key === key
              ? {
                  ...previous,
                  entries: [...previous.entries, ...page.entries],
                  nextBefore: page.next_before,
                }
              : previous,
          );
        },
        (error: unknown) => {
          toast.error(describeError(error, 'Could not load older entries.'));
        },
      )
      .finally(() => {
        setLoadingOlder(false);
      });
  }, [audit, agent, issue, turn, nextBefore, loadingOlder, key, toast]);

  const reload = useCallback(() => {
    setReloads((count) => count + 1);
  }, []);

  return {
    entries: sameFilters ? state.entries : [],
    isLoading: pending && (!sameFilters || state.loadedAt === null),
    isRefreshing: pending && sameFilters && state.loadedAt !== null,
    isLoadingOlder: loadingOlder,
    error: sameFilters && !pending ? state.error : null,
    loadedAt: sameFilters ? state.loadedAt : null,
    hasOlder: sameFilters && state.nextBefore !== null,
    loadOlder,
    reload,
  };
}

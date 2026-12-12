/**
 * Reads the SME tree, again on an interval and whenever the window regains focus.
 */

import { useCallback, useEffect, useRef, useState } from 'react';

import type { ChatApi, SmeNode } from '../../api/chat';

/** How often the tree is re-read, in milliseconds. */
export const TREE_POLL_MS = 15_000;

/** The tree as last read. */
export interface TreeData {
  /** The root and its descendants, or null before the first read. */
  tree: SmeNode | null;
  /** Why the last read failed, or null. */
  error: string | null;
  /** Re-reads the tree now. */
  refresh: () => void;
}

/**
 * Keeps the SME tree current while mounted.
 *
 * @param api - The chat client.
 * @param intervalMs - The polling interval.
 * @returns The tree and a way to refresh it.
 */
export function useTree(api: ChatApi, intervalMs: number = TREE_POLL_MS): TreeData {
  const [tree, setTree] = useState<SmeNode | null>(null);
  const [error, setError] = useState<string | null>(null);
  const mounted = useRef(true);

  const refresh = useCallback((): void => {
    api
      .getTree()
      .then((next) => {
        if (mounted.current) {
          setTree(next);
          setError(null);
        }
      })
      .catch((failure: unknown) => {
        if (mounted.current) {
          setError(failure instanceof Error ? failure.message : 'The SME tree could not be read.');
        }
      });
  }, [api]);

  useEffect(() => {
    mounted.current = true;
    refresh();
    const timer = setInterval(refresh, intervalMs);
    window.addEventListener('focus', refresh);
    return () => {
      mounted.current = false;
      clearInterval(timer);
      window.removeEventListener('focus', refresh);
    };
  }, [refresh, intervalMs]);

  return { tree, error, refresh };
}

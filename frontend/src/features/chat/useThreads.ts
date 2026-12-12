/**
 * The thread list: read once on mount, then on demand after a turn or a rename.
 */

import { useCallback, useEffect, useRef, useState } from 'react';

import type { ChatApi, ChatThread } from '../../api/chat';

/** The thread list as last read. */
export interface ThreadsData {
  /** The threads, newest first, or null before the first read. */
  threads: readonly ChatThread[] | null;
  /** Why the last read failed, or null. */
  error: string | null;
  /** Re-reads the list now. */
  refresh: () => void;
  /** Puts a thread the client already holds at the top, or replaces it in place. */
  upsert: (thread: ChatThread) => void;
}

/**
 * Keeps the thread list while mounted.
 *
 * @param api - The chat client.
 * @returns The list and ways to change it.
 */
export function useThreads(api: ChatApi): ThreadsData {
  const [threads, setThreads] = useState<readonly ChatThread[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const mounted = useRef(true);

  const refresh = useCallback((): void => {
    api
      .listThreads()
      .then((next) => {
        if (mounted.current) {
          setThreads(next);
          setError(null);
        }
      })
      .catch((failure: unknown) => {
        if (mounted.current) {
          setError(failure instanceof Error ? failure.message : 'The threads could not be read.');
        }
      });
  }, [api]);

  const upsert = useCallback((thread: ChatThread): void => {
    setThreads((current) => {
      const list = current ?? [];
      return list.some((item) => item.id === thread.id)
        ? list.map((item) => (item.id === thread.id ? thread : item))
        : [thread, ...list];
    });
  }, []);

  useEffect(() => {
    mounted.current = true;
    refresh();
    return () => {
      mounted.current = false;
    };
  }, [refresh]);

  return { threads, error, refresh, upsert };
}

/**
 * Which conversations have a turn running, as the open chat last saw them. The
 * chat publishes here and the sidebar reads it, so a conversation keeps its
 * running mark after the person switches to another one.
 */

import { useSyncExternalStore } from 'react';

const NONE: ReadonlySet<string> = new Set();

let running: ReadonlySet<string> = NONE;
const listeners = new Set<() => void>();

/**
 * Replaces the set of conversations with a running turn.
 *
 * @param threadIds - The conversations with a running turn.
 */
export function publishRunningThreads(threadIds: ReadonlySet<string>): void {
  const next = threadIds.size === 0 ? NONE : threadIds;
  if (next === running) {
    return;
  }
  running = next;
  for (const listener of [...listeners]) {
    listener();
  }
}

/**
 * Listens for changes to the running set.
 *
 * @param listener - Called after each change.
 * @returns A function that stops listening.
 */
function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

/**
 * Reads the running set.
 *
 * @returns The conversations with a running turn.
 */
function snapshot(): ReadonlySet<string> {
  return running;
}

/**
 * The conversations with a running turn, re-rendering when the set changes.
 *
 * @returns The conversation ids.
 */
export function useRunningThreads(): ReadonlySet<string> {
  return useSyncExternalStore(subscribe, snapshot, snapshot);
}

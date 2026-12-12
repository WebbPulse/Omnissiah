/**
 * Session state for the local UI. `omnissiah ui` issues a session cookie with
 * the link it prints; once that session ends every API call answers 401. The
 * fetch every API client uses goes through {@link sessionFetch}, which flips
 * this store, and the shell then renders the session-expired screen in place.
 */

import { useSyncExternalStore } from 'react';

/** The fetch signature every API module accepts. */
export type FetchLike = (input: string, init: RequestInit) => Promise<Response>;

const listeners = new Set<() => void>();
let expired = false;

/**
 * Whether an API call has answered 401 since the page loaded.
 *
 * @returns True once the session has ended.
 */
export function isSessionExpired(): boolean {
  return expired;
}

/**
 * Marks the session as ended and tells every subscriber.
 */
export function markSessionExpired(): void {
  if (expired) {
    return;
  }
  expired = true;
  for (const listener of [...listeners]) {
    listener();
  }
}

/**
 * Clears the ended state. Tests call it between cases.
 */
export function resetSession(): void {
  expired = false;
  for (const listener of [...listeners]) {
    listener();
  }
}

/**
 * Subscribes to the session state.
 *
 * @param listener - Called when the state changes.
 * @returns The unsubscribe function.
 */
export function subscribeToSession(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

/**
 * Wraps a fetch so a 401 answer marks the session as ended. The response is
 * still returned, so the caller's own error handling runs as before.
 *
 * @param send - The fetch to wrap; the global fetch, looked up at call time, by default.
 * @returns The wrapped fetch.
 */
export function withSessionCheck(send?: FetchLike): FetchLike {
  return async (input, init) => {
    const response = await (send ?? globalThis.fetch)(input, init);
    if (response.status === 401) {
      markSessionExpired();
    }
    return response;
  };
}

/** The global fetch with the 401 check, which the default API clients use. */
export const sessionFetch: FetchLike = withSessionCheck();

/**
 * Reads the session state and re-renders when it ends.
 *
 * @returns True once the session has ended.
 */
export function useSessionExpired(): boolean {
  return useSyncExternalStore(subscribeToSession, isSessionExpired, isSessionExpired);
}

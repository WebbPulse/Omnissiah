/**
 * One open thread as a screen sees it: its history and live events from the
 * shared streams, and sending and stopping turns. Switching threads lets go of
 * the old stream, which stays open while a turn in it is still running.
 */

import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';

import { ChatApiError, type ChatApi } from '../../api/chat';
import { ChatStreams, useChatStreams, type SessionStatus } from './streams';
import {
  acceptPending,
  addPending,
  addQueuedPending,
  dropPending,
  failCancel,
  finishCancel,
  requestStop,
  sendsQueue,
  startCancel,
  type Transcript,
} from './transcript';

export { READY_TIMEOUT_MS, type SessionStatus } from './streams';

/** A problem to show above the composer. */
export interface Notice {
  title: string;
  detail: string | null;
  status: number | null;
}

/** Callbacks a session reports to. */
export interface SessionOptions {
  /** Called when a turn completes or fails. */
  onTurnEnded?: () => void;
  /** Called with the text of a message the server refused, and the HTTP status. */
  onRefused?: (text: string, status: number | null) => void;
}

/** The open thread, as the screen sees it. */
export interface ThreadSession {
  transcript: Transcript;
  loading: boolean;
  loadError: string | null;
  notice: Notice | null;
  status: SessionStatus;
  /** Sends a message, once the stream is ready; while a turn runs, it is queued. */
  submit: (text: string) => void;
  /** Asks the running turn to stop. */
  stop: () => void;
  /** Cancels a queued message before it is sent. */
  cancelQueued: (queuedId: string) => void;
  /** Clears the notice. */
  dismissNotice: () => void;
}

/**
 * Builds a notice from a failure.
 *
 * @param failure - What was thrown.
 * @param fallback - The title when the failure says nothing useful.
 * @returns The notice.
 */
export function noticeFrom(failure: unknown, fallback: string): Notice {
  if (failure instanceof ChatApiError) {
    return failure.problem === null
      ? { title: failure.message, detail: null, status: failure.status ?? null }
      : {
          title: failure.problem.title,
          detail: failure.problem.detail,
          status: failure.problem.status ?? failure.status ?? null,
        };
  }
  const title = failure instanceof Error ? failure.message : fallback;
  return { title, detail: null, status: null };
}

/**
 * Opens a thread and keeps its transcript current.
 *
 * @param api - The chat client.
 * @param threadId - The thread to open, or null for none.
 * @param options - Callbacks for turn ends and refusals.
 * @returns The session.
 */
export function useThreadSession(
  api: ChatApi,
  threadId: string | null,
  options: SessionOptions = {},
): ThreadSession {
  const shared = useChatStreams();
  const store = useMemo(
    () => (shared !== null && shared.api === api ? shared : new ChatStreams(api)),
    [shared, api],
  );
  const [notice, setNotice] = useState<Notice | null>(null);
  const optionsRef = useRef(options);
  const threadRef = useRef(threadId);

  useEffect(() => {
    optionsRef.current = options;
  });

  useEffect(() => {
    if (store === shared) {
      return undefined;
    }
    return () => {
      store.dispose();
    };
  }, [store, shared]);

  useEffect(() => {
    threadRef.current = threadId;
    setNotice(null);
    if (threadId === null) {
      return undefined;
    }
    return store.acquire(threadId);
  }, [store, threadId]);

  useEffect(
    () =>
      store.onTurnEnded((ended) => {
        if (ended === threadRef.current) {
          optionsRef.current.onTurnEnded?.();
        }
      }),
    [store],
  );

  const state = useSyncExternalStore(
    store.subscribe,
    () => store.state(threadId),
    () => store.state(threadId),
  );

  const dispatch = useCallback(
    (target: string, pendingId: string, text: string): void => {
      api
        .sendMessage(target, text)
        .then((accepted) => {
          store.update(target, (current: Transcript) =>
            acceptPending(current, pendingId, accepted, Date.now()),
          );
        })
        .catch((failure: unknown) => {
          store.update(target, (current: Transcript) => dropPending(current, pendingId));
          if (threadRef.current !== target) {
            return;
          }
          setNotice(noticeFrom(failure, 'The message could not be sent.'));
          const httpStatus = failure instanceof ChatApiError ? (failure.status ?? null) : null;
          optionsRef.current.onRefused?.(text, httpStatus);
        });
    },
    [api, store],
  );

  const submit = useCallback(
    (text: string): void => {
      if (threadId === null) {
        return;
      }
      const pendingId = store.nextPendingId();
      const createdAt = new Date().toISOString();
      setNotice(null);
      store.update(threadId, (current) =>
        sendsQueue(current)
          ? addQueuedPending(current, pendingId, text, createdAt)
          : addPending(current, pendingId, text, createdAt),
      );
      store.whenReady(threadId, () => {
        dispatch(threadId, pendingId, text);
      });
    },
    [store, threadId, dispatch],
  );

  const stop = useCallback((): void => {
    if (threadId === null) {
      return;
    }
    store.update(threadId, requestStop);
    api.stopTurn(threadId).catch((failure: unknown) => {
      if (threadRef.current === threadId) {
        setNotice(noticeFrom(failure, 'The turn could not be stopped.'));
      }
    });
  }, [api, store, threadId]);

  const cancelQueued = useCallback(
    (queuedId: string): void => {
      if (threadId === null) {
        return;
      }
      store.update(threadId, (current) => startCancel(current, queuedId));
      api
        .cancelQueued(threadId, queuedId)
        .then(() => {
          store.update(threadId, (current) => finishCancel(current, queuedId));
        })
        .catch((failure: unknown) => {
          const conflict = failure instanceof ChatApiError && failure.status === 409;
          const reason = conflict
            ? 'Too late to cancel: it is already being sent.'
            : noticeFrom(failure, 'The message could not be cancelled.').title;
          store.update(threadId, (current) => failCancel(current, queuedId, reason, conflict));
        });
    },
    [api, store, threadId],
  );

  const dismissNotice = useCallback((): void => {
    setNotice(null);
  }, []);

  return {
    transcript: state.transcript,
    loading: state.loading,
    loadError: state.loadError,
    notice,
    status: state.status,
    submit,
    stop,
    cancelQueued,
    dismissNotice,
  };
}

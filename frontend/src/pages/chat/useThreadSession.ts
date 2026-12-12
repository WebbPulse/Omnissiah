/**
 * One open thread: its history, its live event stream, and sending and
 * stopping turns. Switching threads closes the old stream and opens the new one.
 */

import { useCallback, useEffect, useRef, useState } from 'react';

import { ChatApiError, type ChatApi, type ChatEvent, type StreamStatus } from '../../api/chat';
import {
  EMPTY_TRANSCRIPT,
  addPending,
  applyEvent,
  bindPending,
  dropPending,
  fromHistory,
  requestStop,
  type Transcript,
} from './transcript';

/** How long a first message waits for the stream to open before it is sent anyway. */
export const READY_TIMEOUT_MS = 1500;

/** A problem to show above the composer. */
export interface Notice {
  title: string;
  detail: string | null;
  status: number | null;
}

/** Where the open thread's stream stands; `idle` when no thread is open. */
export type SessionStatus = StreamStatus | 'idle';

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
  /** Sends a message, once the stream is ready. */
  submit: (text: string) => void;
  /** Asks the running turn to stop. */
  stop: () => void;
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
  const [transcript, setTranscript] = useState<Transcript>(EMPTY_TRANSCRIPT);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [status, setStatus] = useState<SessionStatus>('idle');
  const optionsRef = useRef(options);
  const threadRef = useRef(threadId);
  const queue = useRef<{ pendingId: string; text: string }[]>([]);
  const ready = useRef(false);
  const counter = useRef(0);

  useEffect(() => {
    optionsRef.current = options;
  });

  const dispatch = useCallback(
    (pendingId: string, text: string): void => {
      const target = threadRef.current;
      if (target === null) {
        return;
      }
      api
        .sendMessage(target, text)
        .then((accepted) => {
          if (threadRef.current === target) {
            setTranscript((current) =>
              bindPending(current, pendingId, accepted.turn_id, Date.now()),
            );
          }
        })
        .catch((failure: unknown) => {
          if (threadRef.current !== target) {
            return;
          }
          setTranscript((current) => dropPending(current, pendingId));
          setNotice(noticeFrom(failure, 'The message could not be sent.'));
          const httpStatus = failure instanceof ChatApiError ? (failure.status ?? null) : null;
          optionsRef.current.onRefused?.(text, httpStatus);
        });
    },
    [api],
  );

  const flush = useCallback((): void => {
    ready.current = true;
    const waiting = queue.current;
    queue.current = [];
    for (const item of waiting) {
      dispatch(item.pendingId, item.text);
    }
  }, [dispatch]);

  useEffect(() => {
    threadRef.current = threadId;
    queue.current = [];
    ready.current = false;
    setTranscript(EMPTY_TRANSCRIPT);
    setNotice(null);
    setLoadError(null);
    if (threadId === null) {
      setStatus('idle');
      setLoading(false);
      return undefined;
    }
    let active = true;
    let loaded = false;
    const buffered: ChatEvent[] = [];
    setLoading(true);

    const subscription = api.subscribe(threadId, {
      onEvent: (event) => {
        if (!active) {
          return;
        }
        if (!loaded) {
          buffered.push(event);
          return;
        }
        setTranscript((current) => applyEvent(current, event, Date.now()));
        if (event.type === 'turn.completed' || event.type === 'turn.failed') {
          optionsRef.current.onTurnEnded?.();
        }
      },
      onStatus: (next) => {
        if (!active) {
          return;
        }
        setStatus(next);
        if (next === 'open') {
          flush();
        }
      },
    });
    const timer = setTimeout(() => {
      if (active) {
        flush();
      }
    }, READY_TIMEOUT_MS);

    const settle = (history: Transcript): void => {
      loaded = true;
      const known = new Set(history.turns.map((turn) => turn.turn_id));
      const replay = buffered.splice(0).filter((event) => !known.has(event.turn_id));
      const now = Date.now();
      setTranscript((current) =>
        replay.reduce<Transcript>((next, event) => applyEvent(next, event, now), {
          turns: [...history.turns, ...current.turns.filter((turn) => !known.has(turn.turn_id))],
        }),
      );
      setLoading(false);
    };

    api
      .listMessages(threadId)
      .then((messages) => {
        if (active) {
          settle(fromHistory(messages));
        }
      })
      .catch((failure: unknown) => {
        if (active) {
          setLoadError(
            failure instanceof Error ? failure.message : 'The conversation could not be read.',
          );
          settle(EMPTY_TRANSCRIPT);
        }
      });

    return () => {
      active = false;
      clearTimeout(timer);
      subscription.close();
    };
  }, [api, threadId, flush]);

  const submit = useCallback(
    (text: string): void => {
      counter.current += 1;
      const pendingId = `pending:${counter.current}`;
      setNotice(null);
      setTranscript((current) => addPending(current, pendingId, text, new Date().toISOString()));
      if (ready.current) {
        dispatch(pendingId, text);
      } else {
        queue.current.push({ pendingId, text });
      }
    },
    [dispatch],
  );

  const stop = useCallback((): void => {
    const target = threadRef.current;
    if (target === null) {
      return;
    }
    setTranscript(requestStop);
    api.stopTurn(target).catch((failure: unknown) => {
      if (threadRef.current === target) {
        setNotice(noticeFrom(failure, 'The turn could not be stopped.'));
      }
    });
  }, [api]);

  const dismissNotice = useCallback((): void => {
    setNotice(null);
  }, []);

  return { transcript, loading, loadError, notice, status, submit, stop, dismissNotice };
}

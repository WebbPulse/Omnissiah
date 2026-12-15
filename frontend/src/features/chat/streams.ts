/**
 * The chat's open event streams, one per conversation, kept outside any one
 * screen. A conversation's stream stays open while a view holds it or while
 * a turn in it is still running or a message still waits in its queue, so
 * switching away from a running turn does not lose its progress and switching
 * back shows it without a reload.
 */

import { createContext, useContext } from 'react';

import type { ChatApi, ChatEvent, StreamStatus } from '../../api/chat';
import { publishRunningThreads } from '../../data/chatActivity';
import {
  EMPTY_TRANSCRIPT,
  activeTurn,
  applyEvent,
  fromHistory,
  type Transcript,
} from './transcript';

/** How long a first message waits for the stream to open before it is sent anyway. */
export const READY_TIMEOUT_MS = 1500;

/** Where a conversation's stream stands; `idle` when no conversation is open. */
export type SessionStatus = StreamStatus | 'idle';

/** One conversation as its stream last left it. */
export interface ThreadState {
  transcript: Transcript;
  loading: boolean;
  loadError: string | null;
  status: SessionStatus;
}

interface Entry {
  state: ThreadState;
  holders: number;
  ready: boolean;
  loaded: boolean;
  waiting: (() => void)[];
  buffered: ChatEvent[];
  close: () => void;
}

const IDLE: ThreadState = {
  transcript: EMPTY_TRANSCRIPT,
  loading: false,
  loadError: null,
  status: 'idle',
};

const OPENING: ThreadState = {
  transcript: EMPTY_TRANSCRIPT,
  loading: true,
  loadError: null,
  status: 'idle',
};

/**
 * Reports whether an event ends a turn.
 *
 * @param event - The event.
 * @returns Whether it is a completion or a failure.
 */
function endsTurn(event: ChatEvent): boolean {
  return event.type === 'turn.completed' || event.type === 'turn.failed';
}

/**
 * Reports whether an event buffered before the history loaded must be
 * replayed over it. A delivery is replayed even for a turn the history holds,
 * so the message it delivered leaves the queue instead of showing twice.
 *
 * @param event - The buffered event.
 * @param known - The ids of the turns the history holds.
 * @returns Whether to apply the event on top of the history.
 */
function needsReplay(event: ChatEvent, known: ReadonlySet<string>): boolean {
  return event.turn_id === null || event.type === 'message.delivered' || !known.has(event.turn_id);
}

/** The open streams for one chat client. */
export class ChatStreams {
  readonly api: ChatApi;
  private readonly entries = new Map<string, Entry>();
  private readonly listeners = new Set<() => void>();
  private readonly turnListeners = new Set<(threadId: string) => void>();
  private running: ReadonlySet<string> = new Set();
  private pending = 0;

  /**
   * Starts with no streams open.
   *
   * @param api - The chat client the streams come from.
   */
  constructor(api: ChatApi) {
    this.api = api;
  }

  /**
   * Listens for any change to any conversation.
   *
   * @param listener - Called after each change.
   * @returns A function that stops listening.
   */
  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  };

  /**
   * Listens for turns that complete or fail, in any open conversation.
   *
   * @param listener - Called with the conversation's id.
   * @returns A function that stops listening.
   */
  onTurnEnded(listener: (threadId: string) => void): () => void {
    this.turnListeners.add(listener);
    return () => {
      this.turnListeners.delete(listener);
    };
  }

  /**
   * Reads a conversation's state. The same object comes back until it changes.
   *
   * @param threadId - The conversation, or null for none.
   * @returns Its state.
   */
  state(threadId: string | null): ThreadState {
    if (threadId === null) {
      return IDLE;
    }
    return this.entries.get(threadId)?.state ?? OPENING;
  }

  /**
   * Holds a conversation's stream open, opening it when it is not.
   *
   * @param threadId - The conversation.
   * @returns A function that lets go of it.
   */
  acquire(threadId: string): () => void {
    let entry = this.entries.get(threadId);
    if (entry === undefined) {
      entry = this.open(threadId);
    } else {
      entry.holders += 1;
    }
    const held = entry;
    let released = false;
    return () => {
      if (released || this.entries.get(threadId) !== held) {
        return;
      }
      released = true;
      held.holders -= 1;
      queueMicrotask(() => {
        this.sweep();
      });
    };
  }

  /**
   * Runs a callback once a conversation's stream is ready to carry a reply.
   *
   * @param threadId - The conversation.
   * @param run - What to run.
   */
  whenReady(threadId: string, run: () => void): void {
    const entry = this.entries.get(threadId);
    if (entry === undefined || entry.ready) {
      run();
      return;
    }
    entry.waiting.push(run);
  }

  /**
   * Changes a conversation's transcript, when its stream is open.
   *
   * @param threadId - The conversation.
   * @param change - Builds the new transcript from the current one.
   */
  update(threadId: string, change: (current: Transcript) => Transcript): void {
    const entry = this.entries.get(threadId);
    if (entry === undefined) {
      return;
    }
    this.setState(entry, { transcript: change(entry.state.transcript) });
  }

  /**
   * Makes an id for a message not yet accepted.
   *
   * @returns The id.
   */
  nextPendingId(): string {
    this.pending += 1;
    return `pending:${String(this.pending)}`;
  }

  /** Closes every stream. The streams reopen as views hold them again. */
  dispose(): void {
    const entries = [...this.entries.values()];
    this.entries.clear();
    for (const entry of entries) {
      entry.close();
    }
    this.publish();
  }

  /**
   * Opens a stream for a thread and tracks its state.
   * @param threadId The thread to stream.
   * @returns The tracked entry.
   */
  private open(threadId: string): Entry {
    let active = true;
    const entry: Entry = {
      state: OPENING,
      holders: 1,
      ready: false,
      loaded: false,
      waiting: [],
      buffered: [],
      close: () => undefined,
    };
    this.entries.set(threadId, entry);

    const flush = (): void => {
      if (!active || entry.ready) {
        return;
      }
      entry.ready = true;
      for (const run of entry.waiting.splice(0)) {
        run();
      }
    };

    const subscription = this.api.subscribe(threadId, {
      onEvent: (event) => {
        if (!active) {
          return;
        }
        if (!entry.loaded) {
          entry.buffered.push(event);
          return;
        }
        this.setState(entry, {
          transcript: applyEvent(entry.state.transcript, event, Date.now()),
        });
        if (endsTurn(event)) {
          for (const listener of [...this.turnListeners]) {
            listener(threadId);
          }
          this.sweep();
        } else if (event.type === 'message.cancelled') {
          this.sweep();
        }
      },
      onStatus: (next) => {
        if (!active) {
          return;
        }
        this.setState(entry, { status: next });
        if (next === 'open') {
          flush();
        }
      },
    });
    const timer = setTimeout(flush, READY_TIMEOUT_MS);
    entry.close = () => {
      active = false;
      clearTimeout(timer);
      subscription.close();
    };

    const settle = (history: Transcript, loadError: string | null): void => {
      if (!active) {
        return;
      }
      entry.loaded = true;
      const known = new Set(history.turns.map((turn) => turn.turn_id));
      const replay = entry.buffered.splice(0).filter((event) => needsReplay(event, known));
      const now = Date.now();
      const current = entry.state.transcript;
      const waiting = new Set(history.queued.map((item) => item.id));
      const transcript = replay.reduce<Transcript>((next, event) => applyEvent(next, event, now), {
        turns: [...history.turns, ...current.turns.filter((turn) => !known.has(turn.turn_id))],
        queued: [...history.queued, ...current.queued.filter((item) => !waiting.has(item.id))],
      });
      this.setState(entry, { transcript, loading: false, loadError });
    };

    this.api
      .listMessages(threadId)
      .then((list) => {
        settle(fromHistory(list.messages, list.queued), null);
      })
      .catch((failure: unknown) => {
        settle(
          EMPTY_TRANSCRIPT,
          failure instanceof Error ? failure.message : 'The conversation could not be read.',
        );
      });
    return entry;
  }

  /**
   * Merges a change into a thread's state and publishes it.
   * @param entry The thread's tracked entry.
   * @param change The fields to update.
   */
  private setState(entry: Entry, change: Partial<ThreadState>): void {
    entry.state = { ...entry.state, ...change };
    this.publish();
  }

  /** Closes streams no view, running turn or queued message still needs. */
  private sweep(): void {
    let closed = false;
    for (const [threadId, entry] of this.entries) {
      const { transcript } = entry.state;
      if (
        entry.holders <= 0 &&
        activeTurn(transcript) === undefined &&
        transcript.queued.length === 0
      ) {
        this.entries.delete(threadId);
        entry.close();
        closed = true;
      }
    }
    if (closed) {
      this.publish();
    }
  }

  /** Notifies subscribers of the current running set. */
  private publish(): void {
    const running = new Set<string>();
    for (const [threadId, entry] of this.entries) {
      if (activeTurn(entry.state.transcript) !== undefined) {
        running.add(threadId);
      }
    }
    if (
      running.size !== this.running.size ||
      [...running].some((threadId) => !this.running.has(threadId))
    ) {
      this.running = running;
      publishRunningThreads(running);
    }
    for (const listener of [...this.listeners]) {
      listener();
    }
  }
}

/** The chat's shared streams, when a chat layout provides them. */
export const ChatStreamsContext = createContext<ChatStreams | null>(null);

/**
 * Reads the shared streams.
 *
 * @returns The streams, or null outside a chat layout.
 */
export function useChatStreams(): ChatStreams | null {
  return useContext(ChatStreamsContext);
}

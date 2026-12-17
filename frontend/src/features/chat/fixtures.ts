/**
 * An in-memory chat client for tests: canned threads, history and tree, with
 * the live stream driven by hand through {@link FakeChatApi.emit}.
 */

import type {
  ChatApi,
  ChatEvent,
  ChatMessage,
  ChatThread,
  MessageList,
  QueuedMessage,
  SmeNode,
  StreamListener,
  StreamStatus,
  StreamSubscription,
  TurnAccepted,
} from '../../api/chat';

/**
 * Builds a thread as the fake returns it.
 *
 * @param id - The thread id.
 * @param title - Its title.
 * @param overrides - Fields to replace.
 * @returns The thread.
 */
export function thread(id: string, title: string, overrides: Partial<ChatThread> = {}): ChatThread {
  return {
    id,
    title,
    created_at: '2026-12-01T10:00:00Z',
    updated_at: '2026-12-01T10:05:00Z',
    last_message_preview: null,
    ...overrides,
  };
}

/**
 * Builds a tree node as the fake returns it.
 *
 * @param id - The SME id.
 * @param name - Its name.
 * @param kind - Its kind.
 * @param children - Its children.
 * @param overrides - Fields to replace.
 * @returns The node.
 */
export function node(
  id: string,
  name: string,
  kind: SmeNode['kind'],
  children: readonly SmeNode[] = [],
  overrides: Partial<SmeNode> = {},
): SmeNode {
  return {
    id,
    name,
    kind,
    state: 'active',
    state_reason: null,
    agent_id: null,
    children,
    ...overrides,
  };
}

/** The tree most tests start from. */
export const TREE: SmeNode = node('root', 'hub', 'root', [
  node('team-pay', 'Payments', 'team', [node('proj-checkout', 'Checkout API', 'project')]),
  node('team-web', 'Web', 'team', [], { state: 'paused', state_reason: 'Budget reached' }),
]);

/** A call the fake recorded. */
export interface FakeCall {
  method: keyof ChatApi;
  args: readonly unknown[];
}

/** A test double for {@link ChatApi} that records calls and lets a test drive the stream. */
export class FakeChatApi implements ChatApi {
  calls: FakeCall[] = [];
  tree: SmeNode = TREE;
  threads: ChatThread[] = [];
  history = new Map<string, ChatMessage[]>();
  /** The messages each thread's history lists as still queued. */
  queued = new Map<string, QueuedMessage[]>();
  listeners = new Map<string, StreamListener>();
  subscribeOptions: { threadId: string; lastEventId: string | null }[] = [];
  sendFailure: Error | null = null;
  createFailure: Error | null = null;
  /** When true, a sent message is queued instead of starting a turn. */
  queueSends = false;
  nextTurn = 1;
  nextQueued = 1;
  nextThread = 1;
  stopFailure: Error | null = null;
  cancelFailure: Error | null = null;

  getTree = (): Promise<SmeNode> => {
    this.calls.push({ method: 'getTree', args: [] });
    return Promise.resolve(this.tree);
  };

  listThreads = (): Promise<readonly ChatThread[]> => {
    this.calls.push({ method: 'listThreads', args: [] });
    return Promise.resolve([...this.threads]);
  };

  createThread = (title?: string): Promise<ChatThread> => {
    this.calls.push({ method: 'createThread', args: [title] });
    if (this.createFailure !== null) {
      return Promise.reject(this.createFailure);
    }
    const created = thread(`t-new-${this.nextThread}`, title ?? 'New thread');
    this.nextThread += 1;
    this.threads = [created, ...this.threads];
    return Promise.resolve(created);
  };

  renameThread = (threadId: string, title: string): Promise<ChatThread> => {
    this.calls.push({ method: 'renameThread', args: [threadId, title] });
    const found = this.threads.find((item) => item.id === threadId) ?? thread(threadId, title);
    const renamed = { ...found, title };
    this.threads = this.threads.map((item) => (item.id === threadId ? renamed : item));
    return Promise.resolve(renamed);
  };

  listMessages = (threadId: string): Promise<MessageList> => {
    this.calls.push({ method: 'listMessages', args: [threadId] });
    return Promise.resolve({
      messages: this.history.get(threadId) ?? [],
      queued: this.queued.get(threadId) ?? [],
    });
  };

  sendMessage = (threadId: string, text: string): Promise<TurnAccepted> => {
    this.calls.push({ method: 'sendMessage', args: [threadId, text] });
    if (this.sendFailure !== null) {
      return Promise.reject(this.sendFailure);
    }
    if (this.queueSends) {
      const queuedId = `q-${this.nextQueued}`;
      this.nextQueued += 1;
      return Promise.resolve({ state: 'queued', turn_id: null, queued_id: queuedId });
    }
    const turnId = `turn-${this.nextTurn}`;
    this.nextTurn += 1;
    return Promise.resolve({ state: 'delivered', turn_id: turnId, queued_id: null });
  };

  cancelQueued = (threadId: string, queuedId: string): Promise<QueuedMessage> => {
    this.calls.push({ method: 'cancelQueued', args: [threadId, queuedId] });
    if (this.cancelFailure !== null) {
      return Promise.reject(this.cancelFailure);
    }
    return Promise.resolve({
      id: queuedId,
      text: '',
      queued_at: '2026-12-01T10:00:00Z',
      state: 'cancelled',
      turn_id: null,
    });
  };

  stopTurn = (threadId: string): Promise<void> => {
    this.calls.push({ method: 'stopTurn', args: [threadId] });
    return this.stopFailure === null ? Promise.resolve() : Promise.reject(this.stopFailure);
  };

  subscribe = (
    threadId: string,
    listener: StreamListener,
    options?: { lastEventId?: string | null },
  ): StreamSubscription => {
    this.calls.push({ method: 'subscribe', args: [threadId] });
    this.subscribeOptions.push({ threadId, lastEventId: options?.lastEventId ?? null });
    this.listeners.set(threadId, listener);
    return {
      close: () => {
        if (this.listeners.get(threadId) === listener) {
          this.listeners.delete(threadId);
        }
      },
      lastEventId: () => null,
    };
  };

  /**
   * Delivers an event on a thread's open stream.
   *
   * @param threadId - The thread.
   * @param event - The event.
   * @throws Error when the thread has no open stream.
   */
  emit(threadId: string, event: ChatEvent): void {
    const listener = this.listeners.get(threadId);
    if (listener === undefined) {
      throw new Error(`no stream is open for ${threadId}`);
    }
    listener.onEvent(event);
  }

  /**
   * Reports a stream status on a thread's open stream.
   *
   * @param threadId - The thread.
   * @param status - The status.
   */
  status(threadId: string, status: StreamStatus): void {
    this.listeners.get(threadId)?.onStatus(status);
  }

  /**
   * The calls made to one method.
   *
   * @param method - The method.
   * @returns Each call's arguments, in order.
   */
  callsTo(method: keyof ChatApi): readonly (readonly unknown[])[] {
    return this.calls.filter((call) => call.method === method).map((call) => call.args);
  }
}

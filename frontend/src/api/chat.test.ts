import { describe, expect, it } from 'vitest';

import {
  ChatApiError,
  createChatApi,
  parseChatEvent,
  parseTree,
  type ChatEvent,
  type EventSourceLike,
  type FetchLike,
  type StreamStatus,
} from './chat';

interface Call {
  input: string;
  init: RequestInit;
}

function fakeFetch(
  body: unknown,
  status = 200,
  contentType = 'application/json',
): { fetch: FetchLike; calls: Call[] } {
  const calls: Call[] = [];
  const fetch: FetchLike = (input, init) => {
    calls.push({ input, init });
    const payload = status === 204 ? null : JSON.stringify(body);
    return Promise.resolve(
      new Response(payload, { status, headers: { 'Content-Type': contentType } }),
    );
  };
  return { fetch, calls };
}

class FakeSource implements EventSourceLike {
  readyState = 0;
  closed = false;
  private readonly handlers = new Map<string, ((event: MessageEvent) => void)[]>();

  constructor(readonly url: string) {}

  addEventListener(type: string, listener: (event: MessageEvent) => void): void {
    this.handlers.set(type, [...(this.handlers.get(type) ?? []), listener]);
  }

  close(): void {
    this.closed = true;
    this.readyState = 2;
  }

  fire(type: string, data = '', lastEventId = ''): void {
    const event = new MessageEvent(type, { data, lastEventId });
    for (const handler of this.handlers.get(type) ?? []) {
      handler(event);
    }
  }
}

function streamHarness() {
  const sources: FakeSource[] = [];
  const scheduled: { run: () => void; delay: number }[] = [];
  const api = createChatApi({
    baseUrl: '/api',
    fetch: fakeFetch(null).fetch,
    eventSource: (url) => {
      const source = new FakeSource(url);
      sources.push(source);
      return source;
    },
    schedule: (run, delay) => {
      scheduled.push({ run, delay });
      return () => undefined;
    },
  });
  const events: ChatEvent[] = [];
  const statuses: StreamStatus[] = [];
  return { api, sources, scheduled, events, statuses };
}

const TREE_BODY = {
  id: 'root',
  name: 'hub',
  kind: 'root',
  state: 'active',
  children: [{ id: 'team-pay', name: 'Payments', kind: 'team', state: 'paused' }],
};

describe('createChatApi requests', () => {
  it('reads the tree, bare or wrapped', async () => {
    const { fetch, calls } = fakeFetch({ root: TREE_BODY });
    const api = createChatApi({ baseUrl: '/api/', fetch });
    const tree = await api.getTree();
    expect(calls[0]?.input).toBe('/api/chat/tree');
    expect(calls[0]?.init.credentials).toBe('same-origin');
    expect(tree.children[0]).toMatchObject({ name: 'Payments', state: 'paused', children: [] });
    expect(parseTree(TREE_BODY).name).toBe('hub');
  });

  it('lists threads from a bare array or a wrapper', async () => {
    const item = {
      id: 't1',
      title: 'Refunds',
      created_at: '2026-12-01T10:00:00Z',
      updated_at: '2026-12-01T10:00:00Z',
    };
    const bare = createChatApi({ baseUrl: '/api', fetch: fakeFetch([item]).fetch });
    const wrapped = createChatApi({ baseUrl: '/api', fetch: fakeFetch({ threads: [item] }).fetch });
    await expect(bare.listThreads()).resolves.toEqual([{ ...item, last_message_preview: null }]);
    await expect(wrapped.listThreads()).resolves.toHaveLength(1);
  });

  it('posts a message as JSON and returns the turn id', async () => {
    const { fetch, calls } = fakeFetch({ turn_id: 'turn-7' }, 202);
    const api = createChatApi({ baseUrl: '/api', fetch });
    await expect(api.sendMessage('t 1', 'Hello')).resolves.toEqual({ turn_id: 'turn-7' });
    expect(calls[0]?.input).toBe('/api/chat/threads/t%201/messages');
    expect(calls[0]?.init.method).toBe('POST');
    expect(calls[0]?.init.body).toBe(JSON.stringify({ text: 'Hello' }));
  });

  it('renames with PATCH and stops with an empty POST', async () => {
    const renamed = {
      id: 't1',
      title: 'New name',
      created_at: '2026-12-01T10:00:00Z',
      updated_at: '2026-12-01T10:00:00Z',
    };
    const rename = fakeFetch(renamed);
    await createChatApi({ baseUrl: '/api', fetch: rename.fetch }).renameThread('t1', 'New name');
    expect(rename.calls[0]?.init.method).toBe('PATCH');
    const stop = fakeFetch(null, 204);
    await createChatApi({ baseUrl: '/api', fetch: stop.fetch }).stopTurn('t1');
    expect(stop.calls[0]?.input).toBe('/api/chat/threads/t1/stop');
  });

  it('raises the problem detail of a refusal', async () => {
    const problem = {
      type: 'about:blank',
      title: 'Paused',
      status: 423,
      detail: 'Omnissiah is paused.',
    };
    const api = createChatApi({
      baseUrl: '/api',
      fetch: fakeFetch(problem, 423, 'application/problem+json').fetch,
    });
    const error: unknown = await api.sendMessage('t1', 'Hi').catch((caught: unknown) => caught);
    expect(error).toBeInstanceOf(ChatApiError);
    expect(error).toMatchObject({ message: 'Omnissiah is paused.', status: 423, problem });
  });

  it('explains when the server cannot be reached', async () => {
    const api = createChatApi({ baseUrl: '/api', fetch: () => Promise.reject(new Error('down')) });
    await expect(api.listThreads()).rejects.toThrow(/Could not reach Omnissiah/);
  });

  it('rejects a body outside the contract', async () => {
    const api = createChatApi({ baseUrl: '/api', fetch: fakeFetch({ nope: true }).fetch });
    await expect(api.listThreads()).rejects.toBeInstanceOf(ChatApiError);
  });
});

describe('parseChatEvent', () => {
  it('parses a delegation start with its parent', () => {
    const event = parseChatEvent(
      'delegation.started',
      JSON.stringify({
        turn_id: 'turn-1',
        delegation_id: 'del-2',
        parent_delegation_id: 'del-1',
        sme: { id: 'p', name: 'Checkout API', kind: 'project' },
        task: 'Patch it',
      }),
    );
    expect(event).toMatchObject({ parent_delegation_id: 'del-1', sme: { kind: 'project' } });
  });

  it('defaults the optional fields of tool events', () => {
    expect(parseChatEvent('tool.result', JSON.stringify({ turn_id: 't', call_id: 'c' }))).toEqual({
      type: 'tool.result',
      turn_id: 't',
      delegation_id: null,
      call_id: 'c',
      result_summary: '',
      is_error: false,
    });
  });

  it('rejects unknown names and bad data', () => {
    expect(() => parseChatEvent('ping', '{"turn_id":"t"}')).toThrow(ChatApiError);
    expect(() => parseChatEvent('turn.started', 'not json')).toThrow(ChatApiError);
  });
});

describe('subscribe', () => {
  it('delivers events and resumes after the last id when the stream closes', () => {
    const { api, sources, scheduled, events, statuses } = streamHarness();
    const subscription = api.subscribe('t1', {
      onEvent: (event) => events.push(event),
      onStatus: (status) => statuses.push(status),
    });
    const first = sources[0];
    expect(first?.url).toBe('/api/chat/threads/t1/events');
    first?.fire('open');
    first?.fire('turn.started', JSON.stringify({ turn_id: 'turn-1' }), '41');
    first?.fire('message.delta', '{bad', '42');
    expect(events).toEqual([{ type: 'turn.started', turn_id: 'turn-1' }]);
    expect(subscription.lastEventId()).toBe('42');

    if (first !== undefined) {
      first.readyState = 2;
    }
    first?.fire('error');
    expect(statuses).toEqual(['connecting', 'open', 'reconnecting']);
    expect(scheduled[0]?.delay).toBe(500);
    scheduled[0]?.run();
    expect(sources[1]?.url).toBe('/api/chat/threads/t1/events?last_event_id=42');

    subscription.close();
    expect(sources[1]?.closed).toBe(true);
  });

  it('lets the browser retry while the stream is still connecting', () => {
    const { api, sources, scheduled, statuses } = streamHarness();
    api.subscribe('t1', { onEvent: () => undefined, onStatus: (s) => statuses.push(s) });
    sources[0]?.fire('error');
    expect(statuses).toEqual(['connecting', 'reconnecting']);
    expect(scheduled).toHaveLength(0);
  });

  it('resumes after the last id itself once events have arrived', () => {
    const { api, sources, scheduled, statuses } = streamHarness();
    api.subscribe('t1', { onEvent: () => undefined, onStatus: (s) => statuses.push(s) });
    const first = sources[0];
    first?.fire('open');
    first?.fire('turn.completed', JSON.stringify({ turn_id: 'turn-1' }), '8');
    first?.fire('error');
    expect(first?.closed).toBe(true);
    expect(statuses).toEqual(['connecting', 'open', 'reconnecting']);
    scheduled[0]?.run();
    expect(sources[1]?.url).toBe('/api/chat/threads/t1/events?last_event_id=8');
  });

  it('starts from a given last event id', () => {
    const { api, sources } = streamHarness();
    api.subscribe(
      't1',
      { onEvent: () => undefined, onStatus: () => undefined },
      { lastEventId: '9' },
    );
    expect(sources[0]?.url).toBe('/api/chat/threads/t1/events?last_event_id=9');
  });
});

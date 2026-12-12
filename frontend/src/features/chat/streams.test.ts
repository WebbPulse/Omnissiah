import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ChatStreams, READY_TIMEOUT_MS } from './streams';
import { FakeChatApi } from './fixtures';

let api: FakeChatApi;
let streams: ChatStreams;

beforeEach(() => {
  api = new FakeChatApi();
  streams = new ChatStreams(api);
});

afterEach(() => {
  streams.dispose();
  vi.useRealTimers();
});

async function settled(): Promise<void> {
  await Promise.resolve();
  await Promise.resolve();
}

describe('ChatStreams', () => {
  it('loads the history once and shares the stream between holders', async () => {
    const first = streams.acquire('t1');
    const second = streams.acquire('t1');
    await settled();

    expect(api.callsTo('listMessages')).toEqual([['t1']]);
    expect(api.callsTo('subscribe')).toEqual([['t1']]);
    expect(streams.state('t1').loading).toBe(false);

    first();
    await settled();
    expect(api.listeners.has('t1')).toBe(true);
    second();
    await settled();
    expect(api.listeners.has('t1')).toBe(false);
  });

  it('keeps a running turn streaming after the view lets go, then closes', async () => {
    const release = streams.acquire('t1');
    await settled();
    api.emit('t1', { type: 'turn.started', turn_id: 'turn-1' });
    const ended = vi.fn();
    streams.onTurnEnded(ended);

    release();
    await settled();
    expect(api.listeners.has('t1')).toBe(true);
    expect(streams.state('t1').transcript.turns).toHaveLength(1);

    api.emit('t1', {
      type: 'turn.completed',
      turn_id: 'turn-1',
      usage: null,
      cost_usd: null,
    });
    expect(ended).toHaveBeenCalledWith('t1');
    expect(api.listeners.has('t1')).toBe(false);
  });

  it('reuses a running conversation when it is opened again', async () => {
    const release = streams.acquire('t1');
    await settled();
    api.emit('t1', { type: 'turn.started', turn_id: 'turn-1' });
    release();
    await settled();

    streams.acquire('t1');
    await settled();
    expect(api.callsTo('listMessages')).toHaveLength(1);
    expect(streams.state('t1').transcript.turns).toHaveLength(1);
  });

  it('holds a message until the stream opens, or until the wait runs out', async () => {
    vi.useFakeTimers();
    streams.acquire('t1');
    streams.acquire('t2');
    await settled();
    const first = vi.fn();
    const second = vi.fn();
    streams.whenReady('t1', first);
    streams.whenReady('t2', second);

    api.status('t1', 'open');
    expect(first).toHaveBeenCalledTimes(1);
    expect(second).not.toHaveBeenCalled();

    vi.advanceTimersByTime(READY_TIMEOUT_MS);
    expect(second).toHaveBeenCalledTimes(1);
  });

  it('returns the same state object until something changes', async () => {
    streams.acquire('t1');
    await settled();
    const before = streams.state('t1');
    expect(streams.state('t1')).toBe(before);
    api.status('t1', 'open');
    expect(streams.state('t1')).not.toBe(before);
    expect(streams.state('t1').status).toBe('open');
    expect(streams.state(null).status).toBe('idle');
  });
});

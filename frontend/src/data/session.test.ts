import { afterEach, describe, expect, it, vi } from 'vitest';

import { isSessionExpired, resetSession, subscribeToSession, withSessionCheck } from './session';

afterEach(() => {
  resetSession();
});

describe('withSessionCheck', () => {
  it('marks the session ended on a 401 and still returns the response', async () => {
    const listener = vi.fn();
    const unsubscribe = subscribeToSession(listener);
    const send = withSessionCheck(() => Promise.resolve(new Response(null, { status: 401 })));
    const response = await send('/api/agents', {});
    expect(response.status).toBe(401);
    expect(isSessionExpired()).toBe(true);
    expect(listener).toHaveBeenCalledTimes(1);
    unsubscribe();
  });

  it('leaves the session alone on other answers', async () => {
    const send = withSessionCheck(() => Promise.resolve(new Response('{}', { status: 500 })));
    await send('/api/agents', {});
    expect(isSessionExpired()).toBe(false);
  });

  it('clears the ended state on reset', async () => {
    const send = withSessionCheck(() => Promise.resolve(new Response(null, { status: 401 })));
    await send('/api/agents', {});
    resetSession();
    expect(isSessionExpired()).toBe(false);
  });
});

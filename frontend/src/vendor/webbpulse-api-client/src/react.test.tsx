import { act, renderHook } from '@testing-library/react';
import {
  afterEach,
  beforeEach,
  describe,
  expect,
  it,
  vi,
  type Mock,
} from 'vitest';

import { createApiClient } from './client.js';
import {
  clearPolledQueryCache,
  DEFAULT_CACHE_TIME_MS,
  DEFAULT_MAX_BACKOFF_MS,
  invalidateQueries,
  PolledQueryNotModifiedError,
  PolledQueryTimeoutError,
  polledResponse,
  prefetchPolledQuery,
  subscribeToActivity,
  serializeQueryKey,
  useMutationWithRefetch,
  usePolledQuery,
  type PolledQueryContext,
  type PolledQueryOptions,
  type PolledResponse,
} from './react.js';

/** A fetcher resolving to successive values, one per call. */
function sequence<T>(values: T[]): Mock {
  let index = 0;
  return vi.fn(() => {
    const value = values[Math.min(index, values.length - 1)];
    index += 1;
    return Promise.resolve(value);
  });
}

/** Renders the hook with the timers already faked. */
function render<T>(
  fetcher: (context: { signal: AbortSignal }) => Promise<T>,
  options: PolledQueryOptions = {}
) {
  return renderHook(() => usePolledQuery(fetcher, options));
}

/** Renders the hook with options derived per render from a changeable prop. */
function renderWithProps<T, P>(
  fetcher: (context: { signal: AbortSignal }) => Promise<T>,
  toOptions: (props: P) => PolledQueryOptions,
  initialProps: P
) {
  return renderHook((props: P) => usePolledQuery(fetcher, toOptions(props)), {
    initialProps,
  });
}

/** Advances fake timers and flushes the microtasks each tick releases. */
async function advance(ms: number): Promise<void> {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

/**
 * Flushes the pending microtasks without moving the clock. `waitFor` polls on
 * real timers, which a faked clock never reaches, so the suite settles promise
 * chains explicitly instead.
 */
async function settle(): Promise<void> {
  await act(async () => {
    for (let i = 0; i < 20; i += 1) {
      await Promise.resolve();
    }
  });
}

/** Sets `document.visibilityState` and fires the matching event. */
function setVisibility(state: 'visible' | 'hidden'): void {
  Object.defineProperty(document, 'visibilityState', {
    configurable: true,
    get: () => state,
  });
  document.dispatchEvent(new Event('visibilitychange'));
}

describe('usePolledQuery', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    setVisibility('visible');
    clearPolledQueryCache();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('fetches on mount and exposes the value', async () => {
    const fetcher = sequence(['first']);
    const { result } = render(fetcher, { intervalMs: 1000 });

    await settle();
    expect(result.current.isLoading).toBe(false);
    expect(result.current.data).toBe('first');
    expect(result.current.lastUpdatedAt).not.toBeNull();
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it('refetches on each interval tick', async () => {
    const fetcher = sequence(['a', 'b', 'c']);
    const { result } = render(fetcher, { intervalMs: 1000 });

    await settle();
    expect(result.current.data).toBe('a');

    await advance(1000);
    await settle();
    expect(result.current.data).toBe('b');

    await advance(1000);
    await settle();
    expect(result.current.data).toBe('c');
    expect(fetcher).toHaveBeenCalledTimes(3);
  });

  it('does not tick while disabled', async () => {
    const fetcher = sequence(['a']);
    render(fetcher, { intervalMs: 1000, enabled: false });

    await advance(5000);
    expect(fetcher).not.toHaveBeenCalled();
  });

  it('refetches when the window regains focus', async () => {
    const fetcher = sequence(['a', 'b']);
    const { result } = render(fetcher, { intervalMs: 60_000 });

    await settle();
    expect(result.current.data).toBe('a');

    await act(async () => {
      window.dispatchEvent(new Event('focus'));
      await Promise.resolve();
    });

    await settle();
    expect(result.current.data).toBe('b');
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  it('does not refetch on focus when the option is off', async () => {
    const fetcher = sequence(['a']);
    const { result } = render(fetcher, {
      intervalMs: 60_000,
      refetchOnFocus: false,
    });

    await settle();
    expect(result.current.data).toBe('a');

    await act(async () => {
      window.dispatchEvent(new Event('focus'));
      await Promise.resolve();
    });
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it('pauses while hidden and refetches on the way back to visible', async () => {
    const fetcher = sequence(['a', 'b']);
    const { result } = render(fetcher, { intervalMs: 1000 });

    await settle();
    expect(result.current.data).toBe('a');

    await act(async () => {
      setVisibility('hidden');
      await Promise.resolve();
    });
    await advance(5000);
    expect(fetcher).toHaveBeenCalledTimes(1);

    await act(async () => {
      setVisibility('visible');
      await Promise.resolve();
    });
    await settle();
    expect(result.current.data).toBe('b');
  });

  it('backs off after a failure and resets on the next success', async () => {
    const fetcher = vi
      .fn()
      .mockRejectedValueOnce(new Error('down'))
      .mockRejectedValueOnce(new Error('down'))
      .mockResolvedValue('recovered');
    vi.spyOn(Math, 'random').mockReturnValue(1);

    const { result } = render(fetcher, {
      intervalMs: 1000,
      maxBackoffMs: 60_000,
    });

    await settle();
    expect(result.current.error).toBeInstanceOf(Error);
    expect(fetcher).toHaveBeenCalledTimes(1);

    await advance(999);
    expect(fetcher).toHaveBeenCalledTimes(1);

    await advance(1001);
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(2);

    await advance(4000);
    await settle();
    expect(result.current.data).toBe('recovered');
    expect(result.current.error).toBeNull();
  });

  it('caps the backoff at maxBackoffMs', async () => {
    const fetcher = vi.fn().mockRejectedValue(new Error('down'));
    vi.spyOn(Math, 'random').mockReturnValue(1);

    render(fetcher, { intervalMs: 1000, maxBackoffMs: 2000 });

    await settle();
    expect(fetcher).toHaveBeenCalledTimes(1);

    for (let i = 2; i <= 5; i += 1) {
      await advance(2000);
      await settle();
      expect(fetcher).toHaveBeenCalledTimes(i);
    }
  });

  it('keeps the last data when a poll fails', async () => {
    const fetcher = vi
      .fn()
      .mockResolvedValueOnce('good')
      .mockRejectedValue(new Error('down'));

    const { result } = render(fetcher, { intervalMs: 1000 });

    await settle();
    expect(result.current.data).toBe('good');

    await advance(1000);
    await settle();
    expect(result.current.error).toBeInstanceOf(Error);
    expect(result.current.data).toBe('good');
  });

  it('de-duplicates a refetch against an in-flight fetch', async () => {
    let release: (value: string) => void = () => undefined;
    const fetcher = vi.fn(
      () =>
        new Promise<string>((resolve) => {
          release = resolve;
        })
    );

    const { result } = render(fetcher, { intervalMs: 60_000 });

    await settle();
    expect(fetcher).toHaveBeenCalledTimes(1);

    await act(async () => {
      void result.current.refetch();
      void result.current.refetch();
      window.dispatchEvent(new Event('focus'));
      await Promise.resolve();
    });

    expect(fetcher).toHaveBeenCalledTimes(1);

    await act(async () => {
      release('once');
      await Promise.resolve();
    });

    await settle();
    expect(result.current.data).toBe('once');
  });

  it('aborts the in-flight request on unmount', async () => {
    let captured: AbortSignal | undefined;
    const fetcher = vi.fn(
      ({ signal }: { signal: AbortSignal }) =>
        new Promise<string>(() => {
          captured = signal;
        })
    );

    const { unmount } = render(fetcher, { intervalMs: 1000 });

    await settle();
    expect(captured).toBeDefined();
    expect(captured?.aborted).toBe(false);

    unmount();
    expect(captured?.aborted).toBe(true);
  });

  it('reports isStale once staleTimeMs has passed', async () => {
    const fetcher = sequence(['a']);
    const { result } = render(fetcher, {
      intervalMs: 60_000,
      staleTimeMs: 1000,
    });

    await settle();
    expect(result.current.data).toBe('a');
    expect(result.current.isStale).toBe(false);

    await advance(1500);
    await settle();
    expect(result.current.isStale).toBe(true);
  });

  it('waits for the auth token before the first fetch', async () => {
    const order: string[] = [];
    let releaseToken: (value: string | null) => void = () => undefined;
    const waitForToken = vi.fn(() => {
      order.push('wait');
      return new Promise<string | null>((resolve) => {
        releaseToken = resolve;
      });
    });
    const fetcher = vi.fn(() => {
      order.push('fetch');
      return Promise.resolve('data');
    });

    const { result } = render(fetcher, {
      intervalMs: 60_000,
      auth: { waitForToken },
    });

    await settle();
    expect(waitForToken).toHaveBeenCalledTimes(1);
    expect(fetcher).not.toHaveBeenCalled();

    await act(async () => {
      releaseToken('token');
      await Promise.resolve();
    });

    await settle();
    expect(result.current.data).toBe('data');
    expect(order).toEqual(['wait', 'fetch']);
  });

  it('refetches when its query key is invalidated', async () => {
    const fetcher = sequence(['a', 'b']);
    const { result } = render(fetcher, {
      intervalMs: 60_000,
      queryKey: 'widgets',
    });

    await settle();
    expect(result.current.data).toBe('a');

    await act(async () => {
      invalidateQueries('widgets');
      await Promise.resolve();
    });

    await settle();
    expect(result.current.data).toBe('b');
  });

  it('refetches once immediately when the query key changes', async () => {
    const fetcher = sequence(['page-one', 'page-two']);
    const { result, rerender } = renderWithProps<string, number>(
      fetcher,
      (page: number) => ({ intervalMs: 60_000, queryKey: ['jobs', page] }),
      1
    );

    await settle();
    expect(result.current.data).toBe('page-one');
    expect(fetcher).toHaveBeenCalledTimes(1);

    rerender(2);
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(result.current.data).toBe('page-two');
  });

  it('resets data and isLoading while the new key is being read', async () => {
    let release: (value: string) => void = () => undefined;
    const fetcher = vi
      .fn()
      .mockResolvedValueOnce('page-one')
      .mockImplementationOnce(
        () =>
          new Promise<string>((resolve) => {
            release = resolve;
          })
      );

    const { result, rerender } = renderWithProps<string, number>(
      fetcher,
      (page: number) => ({ intervalMs: 60_000, queryKey: ['jobs', page] }),
      1
    );

    await settle();
    expect(result.current.data).toBe('page-one');
    expect(result.current.isLoading).toBe(false);

    rerender(2);
    await settle();
    expect(result.current.data).toBeNull();
    expect(result.current.isLoading).toBe(true);
    expect(result.current.lastUpdatedAt).toBeNull();

    await act(async () => {
      release('page-two');
      await Promise.resolve();
    });
    await settle();
    expect(result.current.data).toBe('page-two');
    expect(result.current.isLoading).toBe(false);
  });

  it('does not restart when an inline array key keeps its segments', async () => {
    const fetcher = sequence(['a', 'b']);
    const { result, rerender } = renderWithProps(
      fetcher,
      () => ({ intervalMs: 60_000, queryKey: ['jobs', 1] }),
      'first'
    );

    await settle();
    expect(fetcher).toHaveBeenCalledTimes(1);

    rerender('second');
    rerender('third');
    await settle();

    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(result.current.data).toBe('a');
  });

  it('drops an in-flight result belonging to the previous key', async () => {
    let releaseOld: (value: string) => void = () => undefined;
    const fetcher = vi
      .fn()
      .mockImplementationOnce(
        () =>
          new Promise<string>((resolve) => {
            releaseOld = resolve;
          })
      )
      .mockResolvedValue('new-key-data');

    const { result, rerender } = renderWithProps<string, number>(
      fetcher,
      (page: number) => ({ intervalMs: 60_000, queryKey: ['jobs', page] }),
      1
    );

    await settle();
    expect(fetcher).toHaveBeenCalledTimes(1);

    rerender(2);
    await settle();
    expect(result.current.data).toBe('new-key-data');

    await act(async () => {
      releaseOld('old-key-data');
      await Promise.resolve();
    });
    await settle();

    expect(result.current.data).toBe('new-key-data');
  });

  it('resets the timer so the new key polls from its own fetch', async () => {
    const fetcher = sequence(['a', 'b', 'c']);
    const { rerender } = renderWithProps<string, number>(
      fetcher,
      (page: number) => ({ intervalMs: 1000, queryKey: ['jobs', page] }),
      1
    );

    await settle();
    expect(fetcher).toHaveBeenCalledTimes(1);

    await advance(600);
    rerender(2);
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(2);

    await advance(600);
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(2);

    await advance(500);
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(3);
  });

  it('moves the refetch subscription to the new key', async () => {
    const fetcher = sequence(['a', 'b', 'c']);
    const { rerender } = renderWithProps<string, number>(
      fetcher,
      (page: number) => ({ intervalMs: 60_000, queryKey: ['jobs', page] }),
      1
    );

    await settle();
    expect(fetcher).toHaveBeenCalledTimes(1);

    rerender(2);
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(2);

    await act(async () => {
      invalidateQueries(['jobs', 1]);
      await Promise.resolve();
    });
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(2);

    await act(async () => {
      invalidateQueries(['jobs', 2]);
      await Promise.resolve();
    });
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(3);
  });

  it('serialises an array key by value rather than by identity', () => {
    expect(serializeQueryKey(['jobs', 1])).toBe(serializeQueryKey(['jobs', 1]));
    expect(serializeQueryKey(['jobs', 1])).not.toBe(
      serializeQueryKey(['jobs', 2])
    );
    expect(serializeQueryKey('jobs')).toBe('jobs');
  });

  it('unsubscribes its query key on unmount', async () => {
    const fetcher = sequence(['a']);
    const { result, unmount } = render(fetcher, {
      intervalMs: 60_000,
      queryKey: 'gadgets',
    });

    await settle();
    expect(result.current.data).toBe('a');
    unmount();

    await act(async () => {
      invalidateQueries('gadgets');
      await Promise.resolve();
    });
    expect(fetcher).toHaveBeenCalledTimes(1);
  });
});

describe('usePolledQuery stall recovery', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    setVisibility('visible');
    clearPolledQueryCache();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  /** A promise that never settles, standing in for a hung await. */
  function never<T>(): Promise<T> {
    return new Promise<T>(() => undefined);
  }

  it('times out a hung waitForToken and polls again', async () => {
    const waitForToken = vi.fn(() => never<string | null>());
    const fetcher = sequence(['data']);
    vi.spyOn(Math, 'random').mockReturnValue(1);

    const { result } = render(fetcher, {
      intervalMs: 1000,
      attemptTimeoutMs: 5000,
      auth: { waitForToken },
    });

    await settle();
    expect(result.current.isFetching).toBe(true);

    await advance(4999);
    expect(result.current.error).toBeNull();
    expect(fetcher).not.toHaveBeenCalled();

    await advance(1);
    await settle();
    expect(result.current.error).toBeInstanceOf(PolledQueryTimeoutError);
    expect(result.current.isFetching).toBe(false);

    await advance(2000);
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(result.current.data).toBe('data');
    expect(result.current.error).toBeNull();
  });

  it('times out a hung token refresh inside a fetcher that ignores its signal', async () => {
    const refresh = vi.fn(() => never<string>());
    const fetcher = vi
      .fn<(context: { signal: AbortSignal }) => Promise<string>>()
      .mockImplementationOnce(async () => {
        await refresh();
        return 'unreachable';
      })
      .mockResolvedValue('fresh');
    vi.spyOn(Math, 'random').mockReturnValue(1);

    const { result } = render(fetcher, {
      intervalMs: 1000,
      attemptTimeoutMs: 5000,
    });

    await settle();
    const firstSignal = fetcher.mock.calls[0]?.[0].signal;
    expect(firstSignal?.aborted).toBe(false);

    await advance(5000);
    await settle();
    expect(firstSignal?.aborted).toBe(true);
    expect(firstSignal?.reason).toBeInstanceOf(PolledQueryTimeoutError);
    expect(result.current.error).toBeInstanceOf(PolledQueryTimeoutError);

    await advance(2000);
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(result.current.data).toBe('fresh');
  });

  it('times out a hung body read and releases the attempt', async () => {
    const hungBody = (): Response =>
      new Response(new ReadableStream({ start: () => undefined }), {
        headers: { 'content-type': 'application/json' },
      });
    const fetcher = vi
      .fn<(context: { signal: AbortSignal }) => Promise<unknown>>()
      .mockImplementationOnce(() => hungBody().json())
      .mockResolvedValue({ status: 'applied' });
    vi.spyOn(Math, 'random').mockReturnValue(1);

    const { result } = render(fetcher, {
      intervalMs: 1000,
      attemptTimeoutMs: 5000,
    });

    await settle();
    await act(async () => {
      void result.current.refetch();
      await Promise.resolve();
    });
    expect(fetcher).toHaveBeenCalledTimes(1);

    await advance(5000);
    await settle();
    expect(result.current.error).toBeInstanceOf(PolledQueryTimeoutError);

    await advance(2000);
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(result.current.data).toEqual({ status: 'applied' });
  });

  it('never hands out an in-flight attempt past its deadline', async () => {
    const fetcher = vi
      .fn<(context: { signal: AbortSignal }) => Promise<string>>()
      .mockImplementationOnce(() => never<string>())
      .mockResolvedValue('second');

    const { result } = render(fetcher, {
      intervalMs: 60_000,
      attemptTimeoutMs: 5000,
    });

    await settle();
    expect(fetcher).toHaveBeenCalledTimes(1);

    vi.setSystemTime(Date.now() + 6000);
    await act(async () => {
      await result.current.refetch();
    });

    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(fetcher.mock.calls[0]?.[0].signal.aborted).toBe(true);
    expect(result.current.data).toBe('second');
  });

  it('caps the backoff at 15 seconds by default', async () => {
    expect(DEFAULT_MAX_BACKOFF_MS).toBe(15_000);
    const fetcher = vi.fn().mockRejectedValue(new Error('down'));
    vi.spyOn(Math, 'random').mockReturnValue(1);

    render(fetcher, { intervalMs: 1000 });

    await settle();
    const delays = [2000, 4000, 8000, 15_000, 15_000, 15_000];
    for (const [index, delay] of delays.entries()) {
      await advance(delay - 1);
      expect(fetcher).toHaveBeenCalledTimes(index + 1);
      await advance(1);
      await settle();
      expect(fetcher).toHaveBeenCalledTimes(index + 2);
    }
  });

  it('never backs off below the interval', async () => {
    const fetcher = vi.fn().mockRejectedValue(new Error('down'));
    vi.spyOn(Math, 'random').mockReturnValue(0);

    render(fetcher, { intervalMs: 10_000, maxBackoffMs: 2000 });

    await settle();
    await advance(9999);
    expect(fetcher).toHaveBeenCalledTimes(1);
    await advance(1);
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  it('resets the backoff after a success', async () => {
    const fetcher = vi
      .fn()
      .mockRejectedValueOnce(new Error('down'))
      .mockRejectedValueOnce(new Error('down'))
      .mockRejectedValueOnce(new Error('down'))
      .mockResolvedValueOnce('up')
      .mockRejectedValue(new Error('down'));
    vi.spyOn(Math, 'random').mockReturnValue(1);

    render(fetcher, { intervalMs: 1000 });

    await settle();
    await advance(2000 + 4000 + 8000);
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(4);

    await advance(1000);
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(5);
    await advance(2000);
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(6);
  });

  it('restarts a stalled poll when no attempt has progressed', async () => {
    const fetcher = vi
      .fn<(context: { signal: AbortSignal }) => Promise<string>>()
      .mockImplementationOnce(() => never<string>())
      .mockResolvedValue('recovered');

    const { result } = render(fetcher, {
      intervalMs: 1000,
      attemptTimeoutMs: 0,
      stallTimeoutMs: 10_000,
    });

    await settle();
    await advance(10_000);
    expect(fetcher).toHaveBeenCalledTimes(1);

    await advance(2500);
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(fetcher.mock.calls[0]?.[0].signal.aborted).toBe(true);
    expect(result.current.data).toBe('recovered');
  });

  it('holds the watchdog while hidden and restarts on the way back to visible', async () => {
    const fetcher = vi
      .fn<(context: { signal: AbortSignal }) => Promise<string>>()
      .mockImplementationOnce(() => never<string>())
      .mockResolvedValue('resumed');

    const { result } = render(fetcher, {
      intervalMs: 1000,
      attemptTimeoutMs: 0,
      stallTimeoutMs: 10_000,
    });

    await settle();
    await act(async () => {
      setVisibility('hidden');
      await Promise.resolve();
    });
    await advance(60_000);
    expect(fetcher).toHaveBeenCalledTimes(1);

    await act(async () => {
      setVisibility('visible');
      await Promise.resolve();
    });
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(fetcher.mock.calls[0]?.[0].signal.aborted).toBe(true);
    expect(result.current.data).toBe('resumed');
  });

  it('starts a new attempt on resume when the old deadline passed while hidden', async () => {
    const fetcher = vi
      .fn<(context: { signal: AbortSignal }) => Promise<string>>()
      .mockImplementationOnce(() => never<string>())
      .mockResolvedValue('resumed');

    const { result } = render(fetcher, {
      intervalMs: 1000,
      attemptTimeoutMs: 5000,
    });

    await settle();
    await act(async () => {
      setVisibility('hidden');
      await Promise.resolve();
    });
    vi.setSystemTime(Date.now() + 6000);

    await act(async () => {
      setVisibility('visible');
      await Promise.resolve();
    });
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(result.current.data).toBe('resumed');
  });

  it('clears its timers and listeners on unmount', async () => {
    const fetcher = vi
      .fn<(context: { signal: AbortSignal }) => Promise<string>>()
      .mockImplementation(() => never<string>());

    const { unmount } = render(fetcher, {
      intervalMs: 1000,
      attemptTimeoutMs: 5000,
      stallTimeoutMs: 10_000,
    });

    await settle();
    expect(vi.getTimerCount()).toBeGreaterThan(0);

    unmount();
    expect(fetcher.mock.calls[0]?.[0].signal.aborted).toBe(true);
    expect(vi.getTimerCount()).toBe(0);

    await act(async () => {
      setVisibility('hidden');
      setVisibility('visible');
      window.dispatchEvent(new Event('focus'));
      await Promise.resolve();
    });
    await advance(60_000);
    expect(fetcher).toHaveBeenCalledTimes(1);
  });
});

describe('usePolledQuery idle backoff', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    setVisibility('visible');
    clearPolledQueryCache();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  /** Advances to an absolute offset from the start of the test. */
  function clock(): (at: number) => Promise<void> {
    const start = Date.now();
    return async (at: number) => {
      await advance(start + at - Date.now());
      await settle();
    };
  }

  it('stretches the interval exponentially once idle, up to the cap', async () => {
    const fetcher = sequence(['a']);
    const to = clock();
    render(fetcher, {
      intervalMs: 1000,
      idleAfterMs: 5000,
      maxIdleIntervalMs: 8000,
    });
    await settle();

    await to(5000);
    expect(fetcher).toHaveBeenCalledTimes(6);
    await to(6999);
    expect(fetcher).toHaveBeenCalledTimes(6);
    await to(7000);
    expect(fetcher).toHaveBeenCalledTimes(7);
    await to(10_999);
    expect(fetcher).toHaveBeenCalledTimes(7);
    await to(11_000);
    expect(fetcher).toHaveBeenCalledTimes(8);
    await to(19_000);
    expect(fetcher).toHaveBeenCalledTimes(9);
    await to(27_000);
    expect(fetcher).toHaveBeenCalledTimes(10);
  });

  it('honours a custom multiplier', async () => {
    const fetcher = sequence(['a']);
    const to = clock();
    render(fetcher, {
      intervalMs: 1000,
      idleAfterMs: 1000,
      idleBackoffMultiplier: 3,
      maxIdleIntervalMs: 100_000,
    });
    await settle();

    await to(1000);
    expect(fetcher).toHaveBeenCalledTimes(2);
    await to(4000);
    expect(fetcher).toHaveBeenCalledTimes(3);
    await to(12_999);
    expect(fetcher).toHaveBeenCalledTimes(3);
    await to(13_000);
    expect(fetcher).toHaveBeenCalledTimes(4);
  });

  it('refetches once on activity and returns to the interval', async () => {
    const fetcher = sequence(['a']);
    const to = clock();
    render(fetcher, {
      intervalMs: 1000,
      idleAfterMs: 5000,
      maxIdleIntervalMs: 8000,
    });
    await settle();
    await to(11_000);
    expect(fetcher).toHaveBeenCalledTimes(8);

    await to(12_000);
    await act(async () => {
      window.dispatchEvent(new Event('pointermove'));
      window.dispatchEvent(new Event('keydown'));
      await Promise.resolve();
    });
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(9);

    await to(12_999);
    expect(fetcher).toHaveBeenCalledTimes(9);
    await to(13_000);
    expect(fetcher).toHaveBeenCalledTimes(10);
    await to(14_000);
    expect(fetcher).toHaveBeenCalledTimes(11);
  });

  it('does not refetch on activity before the query is idle', async () => {
    const fetcher = sequence(['a']);
    render(fetcher, { intervalMs: 1000, idleAfterMs: 5000 });
    await settle();

    await advance(500);
    await act(async () => {
      window.dispatchEvent(new Event('pointerdown'));
      await Promise.resolve();
    });
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it('activity keeps the query at its interval', async () => {
    const fetcher = sequence(['a']);
    render(fetcher, { intervalMs: 1000, idleAfterMs: 3000 });
    await settle();

    for (let second = 1; second <= 10; second += 1) {
      await advance(1000);
      await settle();
      window.dispatchEvent(new Event('wheel'));
    }
    expect(fetcher).toHaveBeenCalledTimes(11);
  });

  it('cuts an idle hour at the defaults from 120 polls to 18', async () => {
    const fetcher = sequence(['a']);
    render(fetcher);
    await settle();

    await advance(3_600_000);
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(18);
  });

  it('polls at the plain interval when idleAfterMs is 0', async () => {
    const fetcher = sequence(['a']);
    render(fetcher, { intervalMs: 60_000, idleAfterMs: 0 });
    await settle();

    await advance(600_000);
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(11);
  });

  it('never stretches below the interval when the cap is lower', async () => {
    const fetcher = sequence(['a']);
    const to = clock();
    render(fetcher, {
      intervalMs: 1000,
      idleAfterMs: 1000,
      maxIdleIntervalMs: 10,
    });
    await settle();

    await to(10_000);
    expect(fetcher).toHaveBeenCalledTimes(11);
  });

  it('does not let the watchdog cut an idle stretched wait short', async () => {
    const fetcher = sequence(['a']);
    const to = clock();
    render(fetcher, {
      intervalMs: 1000,
      idleAfterMs: 2000,
      maxIdleIntervalMs: 120_000,
    });
    await settle();

    await to(247_999);
    expect(fetcher).toHaveBeenCalledTimes(9);
    await to(248_000);
    expect(fetcher).toHaveBeenCalledTimes(10);
    expect(
      fetcher.mock.calls.every(
        ([context]) => !(context as PolledQueryContext).signal.aborted
      )
    ).toBe(true);
  });

  it('shares one set of page listeners across subscribers', () => {
    const add = vi.spyOn(window, 'addEventListener');
    const remove = vi.spyOn(window, 'removeEventListener');
    const first = subscribeToActivity(() => undefined);
    const second = subscribeToActivity(() => undefined);
    const attached = add.mock.calls.filter(([name]) => name === 'pointermove');
    expect(attached).toHaveLength(1);

    first();
    first();
    expect(
      remove.mock.calls.filter(([name]) => name === 'pointermove')
    ).toHaveLength(0);
    second();
    expect(
      remove.mock.calls.filter(([name]) => name === 'pointermove')
    ).toHaveLength(1);
  });
});

/** A fetcher whose calls each wait until the test releases them. */
function gated<T>(): {
  fetcher: Mock;
  release: (value: T) => void;
} {
  const pending: ((value: T) => void)[] = [];
  const fetcher = vi.fn(
    () =>
      new Promise<T>((resolve) => {
        pending.push(resolve);
      })
  );
  return {
    fetcher,
    release: (value: T) => {
      pending.shift()?.(value);
    },
  };
}

/** Renders the hook and records `isLoading` and `data` on every render. */
function renderRecorded<T, P>(
  fetcher: (context: { signal: AbortSignal }) => Promise<T>,
  toOptions: (props: P) => PolledQueryOptions,
  initialProps: P
) {
  const renders: { isLoading: boolean; data: unknown }[] = [];
  const hook = renderHook(
    (props: P) => {
      const result = usePolledQuery(fetcher, toOptions(props));
      renders.push({ isLoading: result.isLoading, data: result.data });
      return result;
    },
    { initialProps }
  );
  return { ...hook, renders };
}

/** Whether any render reported loading while it held data. */
function loadingWithData(
  renders: readonly { isLoading: boolean; data: unknown }[]
): boolean {
  return renders.some((entry) => entry.isLoading && entry.data !== null);
}

describe('usePolledQuery loading state', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    setVisibility('visible');
    clearPolledQueryCache();
  });

  afterEach(() => {
    setVisibility('visible');
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('reads loading only until the first data lands, not across polls', async () => {
    const { fetcher, release } = gated<string>();
    const { result, renders } = renderRecorded<string, undefined>(
      fetcher,
      () => ({ intervalMs: 1000, idleAfterMs: 0 }),
      undefined
    );

    expect(result.current.isLoading).toBe(true);
    await settle();
    expect(result.current.isLoading).toBe(true);

    await act(async () => {
      release('a');
      await Promise.resolve();
    });
    await settle();
    expect(result.current.data).toBe('a');
    expect(result.current.isLoading).toBe(false);

    for (const value of ['b', 'c']) {
      await advance(1000);
      await settle();
      expect(result.current.isFetching).toBe(true);
      expect(result.current.isLoading).toBe(false);
      await act(async () => {
        release(value);
        await Promise.resolve();
      });
      await settle();
      expect(result.current.data).toBe(value);
    }
    expect(fetcher).toHaveBeenCalledTimes(3);
    expect(loadingWithData(renders)).toBe(false);
  });

  it('stays settled while a hidden tab polls and on the way back', async () => {
    const fetcher = sequence(['a', 'b', 'c', 'd']);
    const { result, renders } = renderRecorded<string, undefined>(
      fetcher,
      () => ({ intervalMs: 1000, hiddenIntervalMs: 5000, idleAfterMs: 0 }),
      undefined
    );
    await settle();
    expect(result.current.isLoading).toBe(false);

    setVisibility('hidden');
    await advance(5000);
    await settle();
    await advance(5000);
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(3);
    expect(result.current.isLoading).toBe(false);

    await act(async () => {
      setVisibility('visible');
      await Promise.resolve();
    });
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(4);
    expect(result.current.data).toBe('d');
    expect(result.current.isLoading).toBe(false);
    expect(loadingWithData(renders)).toBe(false);
  });

  it('loads when mounted in a hidden tab that pauses polling', async () => {
    setVisibility('hidden');
    const { fetcher, release } = gated<string>();
    const { result } = render(fetcher, { intervalMs: 1000 });

    expect(result.current.isLoading).toBe(true);
    await act(async () => {
      release('a');
      await Promise.resolve();
    });
    await settle();
    expect(result.current.data).toBe('a');
    expect(result.current.isLoading).toBe(false);
  });

  it('reads loading once a query enabled late is waiting on its first data', async () => {
    const { fetcher, release } = gated<string>();
    const { result, rerender, renders } = renderRecorded<string, boolean>(
      fetcher,
      (enabled: boolean) => ({ intervalMs: 1000, enabled }),
      false
    );
    await settle();
    expect(result.current.isLoading).toBe(false);
    expect(fetcher).not.toHaveBeenCalled();

    rerender(true);
    expect(result.current.isLoading).toBe(true);
    await settle();
    expect(result.current.data).toBeNull();
    expect(result.current.isLoading).toBe(true);

    await act(async () => {
      release('a');
      await Promise.resolve();
    });
    await settle();
    expect(result.current.data).toBe('a');
    expect(result.current.isLoading).toBe(false);
    expect(loadingWithData(renders)).toBe(false);
  });

  it('does not stay loading when disabled before the first data lands', async () => {
    const { fetcher, release } = gated<string>();
    const { result, rerender } = renderRecorded<string, boolean>(
      fetcher,
      (enabled: boolean) => ({ intervalMs: 1000, enabled }),
      true
    );
    await settle();
    expect(result.current.isLoading).toBe(true);

    rerender(false);
    await settle();
    expect(result.current.isLoading).toBe(false);
    expect(result.current.isFetching).toBe(false);

    rerender(true);
    await settle();
    expect(result.current.isLoading).toBe(true);
    release('stale');
    await act(async () => {
      release('a');
      await Promise.resolve();
    });
    await settle();
    expect(result.current.data).toBe('a');
    expect(result.current.isLoading).toBe(false);
  });

  it('keeps the data and stays settled across a disable and re-enable', async () => {
    const fetcher = sequence(['a', 'b']);
    const { result, rerender, renders } = renderRecorded<string, boolean>(
      fetcher,
      (enabled: boolean) => ({ intervalMs: 1000, enabled }),
      true
    );
    await settle();
    expect(result.current.data).toBe('a');

    rerender(false);
    await settle();
    rerender(true);
    await settle();
    expect(result.current.data).toBe('b');
    expect(result.current.isLoading).toBe(false);
    expect(loadingWithData(renders)).toBe(false);
  });

  it('stops loading when the first fetch fails', async () => {
    const fetcher = vi.fn().mockRejectedValue(new Error('down'));
    const { result } = render(fetcher, { intervalMs: 1000 });
    await settle();
    expect(result.current.data).toBeNull();
    expect(result.current.error).toBeInstanceOf(Error);
    expect(result.current.isLoading).toBe(false);
  });
});

describe('usePolledQuery hidden interval', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    setVisibility('visible');
    clearPolledQueryCache();
  });

  afterEach(() => {
    setVisibility('visible');
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('polls at hiddenIntervalMs while hidden and refetches on return', async () => {
    const fetcher = sequence(['a']);
    render(fetcher, {
      intervalMs: 1000,
      hiddenIntervalMs: 10_000,
      idleAfterMs: 0,
    });
    await settle();

    setVisibility('hidden');
    await advance(9999);
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(1);
    await advance(1);
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(2);
    await advance(10_000);
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(3);

    await act(async () => {
      setVisibility('visible');
      await Promise.resolve();
    });
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(4);
    await advance(1000);
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(5);
  });

  it('pauses while hidden by default', async () => {
    const fetcher = sequence(['a']);
    render(fetcher, { intervalMs: 1000 });
    await settle();

    setVisibility('hidden');
    await advance(3_600_000);
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(1);
  });
});

describe('usePolledQuery conditional polling', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    setVisibility('visible');
    clearPolledQueryCache();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  type Rows = { rows: number[] };

  /** A response as the API sends it, with an optional ETag. */
  function response(
    status: number,
    data: Rows | undefined,
    etag?: string
  ): PolledResponse<Rows> {
    const headers = new Headers({ 'cache-control': 'private, no-cache' });
    if (etag !== undefined) {
      headers.set('etag', etag);
    }
    return polledResponse({ status, data: data as Rows, headers });
  }

  /** A fetcher replaying responses and recording what each call was sent. */
  function replay(results: (PolledResponse<Rows> | Rows)[]) {
    let index = 0;
    return vi.fn((_context: PolledQueryContext) => {
      const result = results[Math.min(index, results.length - 1)]!;
      index += 1;
      return Promise.resolve(result);
    });
  }

  it('sends the held ETag and keeps the data on a 304', async () => {
    const first = { rows: [1] };
    const fetcher = replay([
      response(200, first, 'W/"v1"'),
      response(304, undefined, 'W/"v1"'),
    ]);
    const { result } = renderHook(() =>
      usePolledQuery(fetcher, { intervalMs: 1000, idleAfterMs: 0 })
    );
    await settle();
    expect(result.current.data).toBe(first);
    expect(fetcher.mock.calls[0]![0].etag).toBeUndefined();
    expect(fetcher.mock.calls[0]![0].headers).toEqual({});
    const updatedAt = result.current.lastUpdatedAt;

    await advance(1000);
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(fetcher.mock.calls[1]![0].etag).toBe('W/"v1"');
    expect(fetcher.mock.calls[1]![0].headers).toEqual({
      'if-none-match': 'W/"v1"',
    });
    expect(result.current.data).toBe(first);
    expect(result.current.error).toBeNull();
    expect(result.current.lastUpdatedAt).toBeGreaterThan(updatedAt!);

    await advance(1000);
    await settle();
    expect(fetcher.mock.calls[2]![0].etag).toBe('W/"v1"');
  });

  it('writes no data state on a 304', async () => {
    const first = { rows: [1] };
    const fetcher = replay([
      response(200, first, 'W/"v1"'),
      response(304, undefined, 'W/"v1"'),
    ]);
    const seen: unknown[] = [];
    renderHook(() => {
      const query = usePolledQuery(fetcher, {
        intervalMs: 1000,
        idleAfterMs: 0,
      });
      if (seen[seen.length - 1] !== query.data) {
        seen.push(query.data);
      }
      return query;
    });
    await settle();
    await advance(5000);
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(6);
    expect(seen).toEqual([null, first]);
    expect(seen[1]).toBe(first);
  });

  it('replaces the ETag on a 200 and drops it when none is sent', async () => {
    const fetcher = replay([
      response(200, { rows: [1] }, 'W/"v1"'),
      response(200, { rows: [2] }, 'W/"v2"'),
      response(200, { rows: [3] }),
      response(200, { rows: [4] }, 'W/"v4"'),
    ]);
    const { result } = renderHook(() =>
      usePolledQuery(fetcher, { intervalMs: 1000, idleAfterMs: 0 })
    );
    await settle();
    await advance(1000);
    await settle();
    expect(result.current.data).toEqual({ rows: [2] });
    await advance(1000);
    await settle();
    await advance(1000);
    await settle();
    expect(fetcher.mock.calls.map(([context]) => context.etag)).toEqual([
      undefined,
      'W/"v1"',
      'W/"v2"',
      undefined,
    ]);
  });

  it('drops the ETag when the fetcher returns a plain value', async () => {
    const fetcher = replay([
      response(200, { rows: [1] }, 'W/"v1"'),
      { rows: [2] },
    ]);
    const { result } = renderHook(() =>
      usePolledQuery(fetcher, { intervalMs: 1000, idleAfterMs: 0 })
    );
    await settle();
    await advance(1000);
    await settle();
    expect(result.current.data).toEqual({ rows: [2] });
    await advance(1000);
    await settle();
    expect(fetcher.mock.calls[2]![0].etag).toBeUndefined();
  });

  it('forgets the ETag when the query key changes', async () => {
    const fetcher = replay([response(200, { rows: [1] }, 'W/"v1"')]);
    const { rerender } = renderHook(
      ({ page }: { page: number }) =>
        usePolledQuery(fetcher, {
          intervalMs: 1000,
          idleAfterMs: 0,
          queryKey: ['rows', page],
        }),
      { initialProps: { page: 1 } }
    );
    await settle();
    await advance(1000);
    await settle();
    expect(fetcher.mock.calls[1]![0].etag).toBe('W/"v1"');

    rerender({ page: 2 });
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(3);
    expect(fetcher.mock.calls[2]![0].etag).toBeUndefined();
  });

  it('treats a 304 with no data held as a failure and reads in full next', async () => {
    const fetcher = replay([
      response(304, undefined, 'W/"v1"'),
      response(200, { rows: [1] }, 'W/"v1"'),
    ]);
    const { result } = renderHook(() =>
      usePolledQuery(fetcher, { intervalMs: 1000, idleAfterMs: 0 })
    );
    await settle();
    expect(result.current.error).toBeInstanceOf(PolledQueryNotModifiedError);
    expect(result.current.data).toBeNull();

    await advance(DEFAULT_MAX_BACKOFF_MS);
    await settle();
    expect(fetcher.mock.calls[1]![0].etag).toBeUndefined();
    expect(result.current.data).toEqual({ rows: [1] });
    expect(result.current.error).toBeNull();
  });

  it('clears an earlier error on a 304', async () => {
    const first = { rows: [1] };
    let call = 0;
    const fetcher = vi.fn((_context: PolledQueryContext) => {
      call += 1;
      if (call === 1) {
        return Promise.resolve(response(200, first, 'W/"v1"'));
      }
      if (call === 2) {
        return Promise.reject(new Error('flaky'));
      }
      return Promise.resolve(response(304, undefined, 'W/"v1"'));
    });
    const { result } = renderHook(() =>
      usePolledQuery(fetcher, { intervalMs: 1000, idleAfterMs: 0 })
    );
    await settle();
    await advance(1000);
    await settle();
    expect(result.current.error).toBeInstanceOf(Error);

    await advance(DEFAULT_MAX_BACKOFF_MS);
    await settle();
    expect(fetcher.mock.calls[2]![0].etag).toBe('W/"v1"');
    expect(result.current.error).toBeNull();
    expect(result.current.data).toBe(first);
  });

  it('round trips through the client against the server contract', async () => {
    const bodies = [
      new Response(JSON.stringify({ rows: [1] }), {
        status: 200,
        headers: {
          'content-type': 'application/json',
          etag: 'W/"abc"',
          'cache-control': 'private, no-cache',
        },
      }),
      new Response(null, {
        status: 304,
        headers: { etag: 'W/"abc"', 'cache-control': 'private, no-cache' },
      }),
    ];
    const fetchImpl = vi.fn(
      (_url: string | URL | Request, _init?: RequestInit) =>
        Promise.resolve(bodies.shift()!)
    );
    const client = createApiClient({
      baseUrl: 'https://api.example.com',
      fetch: fetchImpl,
      retries: 0,
    });
    const { result } = renderHook(() =>
      usePolledQuery(
        ({ signal, headers }) =>
          client.get('/rows', { signal, headers }).then(polledResponse),
        { intervalMs: 1000, idleAfterMs: 0 }
      )
    );
    await settle();
    const first: unknown = result.current.data;
    expect(first).toEqual({ rows: [1] });

    await advance(1000);
    await settle();
    expect(fetchImpl).toHaveBeenCalledTimes(2);
    const sent = fetchImpl.mock.calls[1]![1]!;
    expect((sent.headers as Headers).get('if-none-match')).toBe('W/"abc"');
    expect(result.current.data).toBe(first);
    expect(result.current.error).toBeNull();
  });
});

describe('usePolledQuery shared cache', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    setVisibility('visible');
    clearPolledQueryCache();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  type Rows = { rows: number[] };

  /** A response as the API sends it, with an optional ETag. */
  function response(
    status: number,
    data: Rows | undefined,
    etag?: string
  ): PolledResponse<Rows> {
    const headers = new Headers();
    if (etag !== undefined) {
      headers.set('etag', etag);
    }
    return polledResponse({ status, data: data as Rows, headers });
  }

  it('paints a second mount on the key from the cache without a read', async () => {
    const fetcher = sequence(['a', 'b']);
    const first = render(fetcher, { intervalMs: 60_000, queryKey: 'shared' });
    await settle();
    expect(first.result.current.data).toBe('a');

    const second = render(fetcher, { intervalMs: 60_000, queryKey: 'shared' });
    expect(second.result.current.data).toBe('a');
    expect(second.result.current.isLoading).toBe(false);
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it('shows cached data on remount and revalidates once it is stale', async () => {
    const fetcher = sequence(['a', 'b']);
    const options = {
      intervalMs: 60_000,
      staleTimeMs: 1000,
      queryKey: 'stale',
    };
    const first = render(fetcher, options);
    await settle();
    first.unmount();

    await advance(2000);
    const second = render(fetcher, options);
    expect(second.result.current.data).toBe('a');
    expect(second.result.current.isLoading).toBe(false);
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(second.result.current.data).toBe('b');
  });

  it('shares one read and one poll across mounts on a key', async () => {
    const { fetcher, release } = gated<string>();
    const options = { intervalMs: 1000, idleAfterMs: 0, queryKey: 'together' };
    const first = render(fetcher, options);
    const second = render(fetcher, options);
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(1);

    await act(async () => {
      release('x');
      await Promise.resolve();
    });
    await settle();
    expect(first.result.current.data).toBe('x');
    expect(second.result.current.data).toBe('x');

    await advance(1000);
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(2);
    await act(async () => {
      release('y');
      await Promise.resolve();
    });
    await settle();
    expect(first.result.current.data).toBe('y');
    expect(second.result.current.data).toBe('y');
  });

  it('revalidates a remount with the cached ETag and keeps the data on a 304', async () => {
    const rows = { rows: [1] };
    const fetcher = vi
      .fn((_context: PolledQueryContext) =>
        Promise.resolve(response(304, undefined, 'W/"v1"'))
      )
      .mockResolvedValueOnce(response(200, rows, 'W/"v1"'));
    const options = {
      intervalMs: 60_000,
      staleTimeMs: 1000,
      queryKey: ['rows', 1],
    };
    const first = renderHook(() => usePolledQuery(fetcher, options));
    await settle();
    expect(first.result.current.data).toBe(rows);
    first.unmount();

    await advance(2000);
    const second = renderHook(() => usePolledQuery(fetcher, options));
    expect(second.result.current.data).toBe(rows);
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(fetcher.mock.calls[1]![0].headers).toEqual({
      'if-none-match': 'W/"v1"',
    });
    expect(second.result.current.data).toBe(rows);
    expect(second.result.current.error).toBeNull();
  });

  it('reads a fresh entry again once its key is invalidated', async () => {
    const fetcher = sequence(['a', 'b']);
    const options = { intervalMs: 60_000, queryKey: 'marked' };
    const first = render(fetcher, options);
    await settle();
    first.unmount();

    invalidateQueries('marked');
    const second = render(fetcher, options);
    expect(second.result.current.data).toBe('a');
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(second.result.current.data).toBe('b');
  });

  it('starts empty again after clearPolledQueryCache', async () => {
    const fetcher = sequence(['a', 'b']);
    const options = { intervalMs: 60_000, queryKey: 'cleared' };
    const first = render(fetcher, options);
    await settle();
    first.unmount();

    clearPolledQueryCache();
    const second = render(fetcher, options);
    expect(second.result.current.data).toBeNull();
    expect(second.result.current.isLoading).toBe(true);
    await settle();
    expect(second.result.current.data).toBe('b');
  });

  it('prefetches into the cache and skips a fresh entry', async () => {
    const fetcher = sequence(['warm', 'later']);
    await act(async () => {
      await prefetchPolledQuery(['issue', 7], fetcher);
    });
    expect(fetcher).toHaveBeenCalledTimes(1);
    await act(async () => {
      await prefetchPolledQuery(['issue', 7], fetcher);
    });
    expect(fetcher).toHaveBeenCalledTimes(1);

    const { result } = render(fetcher, {
      intervalMs: 60_000,
      queryKey: ['issue', 7],
    });
    expect(result.current.data).toBe('warm');
    expect(result.current.isLoading).toBe(false);
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it('never rejects a failed prefetch', async () => {
    const fetcher = vi.fn().mockRejectedValue(new Error('down'));
    await act(async () => {
      await expect(
        prefetchPolledQuery('broken', fetcher)
      ).resolves.toBeUndefined();
    });
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it('evicts an entry nothing has held for cacheTimeMs', async () => {
    expect(DEFAULT_CACHE_TIME_MS).toBe(300_000);
    const fetcher = sequence(['a', 'b']);
    const options = {
      intervalMs: 600_000,
      cacheTimeMs: 1000,
      queryKey: 'evicted',
    };
    const first = render(fetcher, options);
    await settle();
    first.unmount();

    await advance(500);
    const kept = render(fetcher, options);
    expect(kept.result.current.data).toBe('a');
    kept.unmount();

    await advance(1000);
    const second = render(fetcher, options);
    expect(second.result.current.data).toBeNull();
    expect(second.result.current.isLoading).toBe(true);
    await settle();
    expect(second.result.current.data).toBe('b');
  });

  it('paints a cached key on a key change and resets an uncached one', async () => {
    const fetcher = sequence(['page-one', 'page-two']);
    const { result, rerender } = renderWithProps<string, number>(
      fetcher,
      (page: number) => ({ intervalMs: 60_000, queryKey: ['pages', page] }),
      1
    );
    await settle();

    rerender(2);
    expect(result.current.data).toBeNull();
    await settle();
    expect(result.current.data).toBe('page-two');

    rerender(1);
    await settle();
    expect(result.current.data).toBe('page-one');
    expect(result.current.isLoading).toBe(false);
    expect(fetcher).toHaveBeenCalledTimes(2);
  });
});

describe('usePolledQuery invalidation during a read', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    setVisibility('visible');
    clearPolledQueryCache();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  /** A fetcher whose calls each wait until released by their call index. */
  function indexed<T>(): {
    fetcher: Mock;
    release: (call: number, value: T) => void;
  } {
    const pending: ((value: T) => void)[] = [];
    const fetcher = vi.fn(
      () =>
        new Promise<T>((resolve) => {
          pending.push(resolve);
        })
    );
    return {
      fetcher,
      release: (call: number, value: T) => {
        pending[call]?.(value);
      },
    };
  }

  it('reads once more after an invalidation during a read and the follow-up wins', async () => {
    const { fetcher, release } = gated<string>();
    const { result } = render(fetcher, {
      intervalMs: 60_000,
      queryKey: 'racing',
    });
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(1);

    await act(async () => {
      invalidateQueries('racing');
      await Promise.resolve();
    });
    expect(fetcher).toHaveBeenCalledTimes(1);

    await act(async () => {
      release('before the write');
      await Promise.resolve();
    });
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(2);

    await act(async () => {
      release('after the write');
      await Promise.resolve();
    });
    await settle();
    expect(result.current.data).toBe('after the write');
    expect(result.current.isFetching).toBe(false);
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  it('queues one follow-up for several invalidations during one read', async () => {
    const { fetcher, release } = gated<string>();
    const { result } = render(fetcher, {
      intervalMs: 60_000,
      queryKey: 'burst',
    });
    await settle();

    await act(async () => {
      invalidateQueries('burst');
      invalidateQueries('burst');
      invalidateQueries('burst');
      await Promise.resolve();
    });

    await act(async () => {
      release('stale');
      await Promise.resolve();
    });
    await settle();
    await act(async () => {
      release('fresh');
      await Promise.resolve();
    });
    await settle();

    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(result.current.data).toBe('fresh');
  });

  it('shares one follow-up read across mounts on the key', async () => {
    const { fetcher, release } = gated<string>();
    const options = { intervalMs: 60_000, queryKey: 'crowd' };
    const first = render(fetcher, options);
    const second = render(fetcher, options);
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(1);

    await act(async () => {
      invalidateQueries('crowd');
      await Promise.resolve();
    });
    await act(async () => {
      release('stale');
      await Promise.resolve();
    });
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(2);

    await act(async () => {
      release('fresh');
      await Promise.resolve();
    });
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(first.result.current.data).toBe('fresh');
    expect(second.result.current.data).toBe('fresh');
  });

  it('does not queue a follow-up for an invalidation while idle', async () => {
    const fetcher = sequence(['a', 'b', 'c']);
    const { result } = render(fetcher, {
      intervalMs: 60_000,
      queryKey: 'idle',
    });
    await settle();

    await act(async () => {
      invalidateQueries('idle');
      await Promise.resolve();
    });
    await settle();

    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(result.current.data).toBe('b');
  });

  it('never lets a read that settles late overwrite a newer one', async () => {
    const { fetcher, release } = indexed<string>();
    const options = {
      intervalMs: 60_000,
      attemptTimeoutMs: 1000,
      queryKey: 'late',
    };
    const { result } = render(fetcher, options);
    await settle();
    const prefetched = prefetchPolledQuery('late', fetcher, {
      attemptTimeoutMs: 0,
    });
    expect(fetcher).toHaveBeenCalledTimes(1);

    await advance(1000);
    expect(result.current.error).toBeInstanceOf(PolledQueryTimeoutError);

    await act(async () => {
      void result.current.refetch();
      await Promise.resolve();
    });
    await settle();
    expect(fetcher).toHaveBeenCalledTimes(2);

    await act(async () => {
      release(1, 'new');
      await Promise.resolve();
    });
    await settle();
    expect(result.current.data).toBe('new');

    await act(async () => {
      release(0, 'old');
      await prefetched;
    });
    await settle();
    expect(result.current.data).toBe('new');

    const later = render(fetcher, options);
    expect(later.result.current.data).toBe('new');
  });
});

describe('useMutationWithRefetch', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    setVisibility('visible');
    clearPolledQueryCache();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('invalidates the keys after the write lands', async () => {
    const fetcher = sequence(['a', 'b']);
    const query = renderHook(() =>
      usePolledQuery(fetcher, { intervalMs: 60_000, queryKey: 'items' })
    );

    await settle();
    expect(query.result.current.data).toBe('a');

    const write = vi.fn(() => Promise.resolve('written'));
    const mutation = renderHook(() => useMutationWithRefetch(write, 'items'));

    await act(async () => {
      await mutation.result.current.mutate();
    });

    await settle();
    expect(query.result.current.data).toBe('b');
    expect(write).toHaveBeenCalledTimes(1);
  });

  it('invalidates an array key the query is reading', async () => {
    const fetcher = sequence(['a', 'b']);
    const query = renderHook(() =>
      usePolledQuery(fetcher, { intervalMs: 60_000, queryKey: ['items', 3] })
    );

    await settle();
    expect(query.result.current.data).toBe('a');

    const write = vi.fn(() => Promise.resolve('written'));
    const mutation = renderHook(() =>
      useMutationWithRefetch(write, ['items', 3])
    );

    await act(async () => {
      await mutation.result.current.mutate();
    });

    await settle();
    expect(query.result.current.data).toBe('b');
  });

  it('reads its keys when the write runs, not when it renders', async () => {
    const fetcher = sequence(['a', 'b']);
    const query = renderHook(() =>
      usePolledQuery(fetcher, { intervalMs: 60_000, queryKey: ['items', 9] })
    );

    await settle();
    expect(query.result.current.data).toBe('a');

    const write = vi.fn(() => Promise.resolve('written'));
    const mutation = renderHook<
      ReturnType<typeof useMutationWithRefetch<[], string>>,
      number
    >((page) => useMutationWithRefetch(write, ['items', page]), {
      initialProps: 1,
    });

    mutation.rerender(9);

    await act(async () => {
      await mutation.result.current.mutate();
    });

    await settle();
    expect(query.result.current.data).toBe('b');
  });

  it('invalidates several keys given a list holding an array key', async () => {
    const first = sequence(['a1', 'a2']);
    const second = sequence(['b1', 'b2']);
    const one = renderHook(() =>
      usePolledQuery(first, { intervalMs: 60_000, queryKey: ['rows', 1] })
    );
    const two = renderHook(() =>
      usePolledQuery(second, { intervalMs: 60_000, queryKey: 'counts' })
    );

    await settle();
    expect(one.result.current.data).toBe('a1');
    expect(two.result.current.data).toBe('b1');

    const write = vi.fn(() => Promise.resolve('written'));
    const mutation = renderHook(() =>
      useMutationWithRefetch(write, [['rows', 1], 'counts'])
    );

    await act(async () => {
      await mutation.result.current.mutate();
    });

    await settle();
    expect(one.result.current.data).toBe('a2');
    expect(two.result.current.data).toBe('b2');
  });

  it('does not invalidate when the write rejects', async () => {
    const fetcher = sequence(['a']);
    const query = renderHook(() =>
      usePolledQuery(fetcher, { intervalMs: 60_000, queryKey: 'rows' })
    );

    await settle();
    expect(query.result.current.data).toBe('a');

    const write = vi.fn(() => Promise.reject(new Error('refused')));
    const mutation = renderHook(() => useMutationWithRefetch(write, 'rows'));

    await act(async () => {
      await expect(mutation.result.current.mutate()).rejects.toThrow('refused');
    });

    expect(mutation.result.current.error).toBeInstanceOf(Error);
    expect(fetcher).toHaveBeenCalledTimes(1);
  });
  it('reset clears the error and returns to idle', async () => {
    const write = vi.fn(() => Promise.reject(new Error('refused')));
    const mutation = renderHook(() => useMutationWithRefetch(write, 'rows'));

    await act(async () => {
      await expect(mutation.result.current.mutate()).rejects.toThrow('refused');
    });
    expect(mutation.result.current.error).toBeInstanceOf(Error);

    act(() => {
      mutation.result.current.reset();
    });

    expect(mutation.result.current.error).toBeNull();
    expect(mutation.result.current.isMutating).toBe(false);
  });

  it('reset detaches a write already in flight from the state', async () => {
    let reject: (reason: unknown) => void = () => undefined;
    const write = vi.fn(
      () =>
        new Promise<string>((_resolve, rejectWrite) => {
          reject = rejectWrite;
        })
    );
    const mutation = renderHook(() => useMutationWithRefetch(write, 'rows'));

    let pending: Promise<string> = Promise.resolve('');
    act(() => {
      pending = mutation.result.current.mutate();
      pending.catch(() => undefined);
    });
    expect(mutation.result.current.isMutating).toBe(true);

    act(() => {
      mutation.result.current.reset();
    });
    expect(mutation.result.current.isMutating).toBe(false);

    await act(async () => {
      reject(new Error('late'));
      await expect(pending).rejects.toThrow('late');
    });

    expect(mutation.result.current.error).toBeNull();
    expect(mutation.result.current.isMutating).toBe(false);
  });

  it('keeps reset referentially stable across renders', () => {
    const write = vi.fn(() => Promise.resolve('ok'));
    const mutation = renderHook(() => useMutationWithRefetch(write, 'rows'));
    const first = mutation.result.current.reset;
    mutation.rerender();
    expect(mutation.result.current.reset).toBe(first);
  });
});

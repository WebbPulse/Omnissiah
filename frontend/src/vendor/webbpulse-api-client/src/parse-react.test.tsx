import { act, renderHook } from '@testing-library/react';
import {
  afterEach,
  beforeEach,
  describe,
  expect,
  expectTypeOf,
  it,
  vi,
} from 'vitest';
import { ApiResponseValidationError } from './errors.js';
import { clearPolledQueryCache, usePolledQuery } from './react.js';

interface Job {
  id: string;
}

/**
 * Parses a job, throwing when the value is not one.
 *
 * @param value - The untyped value.
 * @returns The job.
 * @throws Error when the value is not a job.
 */
function parseJob(value: unknown): Job {
  if (
    typeof value === 'object' &&
    value !== null &&
    'id' in value &&
    typeof value.id === 'string'
  ) {
    return { id: value.id };
  }
  throw new Error('not a job');
}

/**
 * Flushes pending microtasks without moving the faked clock.
 *
 * @returns A promise that settles once the microtasks have run.
 */
async function settle(): Promise<void> {
  await act(async () => {
    for (let i = 0; i < 20; i += 1) {
      await Promise.resolve();
    }
  });
}

describe('usePolledQuery parsers', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    clearPolledQueryCache();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('types and parses the fetched value', async () => {
    const { result } = renderHook(() =>
      usePolledQuery(() => Promise.resolve({ id: 'j1', extra: true }), {
        parse: parseJob,
        intervalMs: 1000,
      })
    );
    await settle();

    expectTypeOf(result.current.data).toEqualTypeOf<Job | null>();
    expect(result.current.data).toEqual({ id: 'j1' });
    expect(result.current.error).toBeNull();
  });

  it('reports a value the parser rejects as a validation error', async () => {
    const { result } = renderHook(() =>
      usePolledQuery(() => Promise.resolve({ id: 7 }), {
        parse: parseJob,
        intervalMs: 1000,
      })
    );
    await settle();

    expect(result.current.data).toBeNull();
    expect(result.current.error).toBeInstanceOf(ApiResponseValidationError);
    expect(result.current.isLoading).toBe(false);
  });

  it('keeps the parsed identity across polls of the same raw value', async () => {
    const raw = { id: 'j2' };
    const { result } = renderHook(() =>
      usePolledQuery(() => Promise.resolve(raw), {
        parse: parseJob,
        intervalMs: 1000,
        idleAfterMs: 0,
      })
    );
    await settle();
    const first = result.current.data;

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });
    await settle();

    expect(result.current.data).toBe(first);
  });

  it('parses a cached value read by another query on the key', async () => {
    const first = renderHook(() =>
      usePolledQuery(() => Promise.resolve({ id: 'shared' }), {
        queryKey: ['jobs'],
        intervalMs: 60_000,
      })
    );
    await settle();
    expect(first.result.current.data).toEqual({ id: 'shared' });

    const second = renderHook(() =>
      usePolledQuery(() => Promise.resolve({ id: 'unused' }), {
        queryKey: ['jobs'],
        intervalMs: 60_000,
        parse: parseJob,
      })
    );

    expect(second.result.current.data).toEqual({ id: 'shared' });
  });

  it('leaves data unknown without a parser', async () => {
    const { result } = renderHook(() =>
      usePolledQuery(() => Promise.resolve(42), { intervalMs: 1000 })
    );
    await settle();

    expectTypeOf(result.current.data).toEqualTypeOf<unknown>();
    expect(result.current.data).toBe(42);
  });
});

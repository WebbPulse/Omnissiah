import { afterEach, describe, expect, it, vi, type Mock } from 'vitest';

import { createApiClient, type ApiClientOptions } from './client.js';
import { ApiError, ApiTimeoutError } from './errors.js';
import { clearSharedReads } from './fetch-policies.js';

const BASE = 'https://api.example.test';

afterEach(() => {
  clearSharedReads();
  vi.useRealTimers();
});

/**
 * Builds a JSON response.
 *
 * @param body - The body to encode.
 * @param status - The status code.
 * @returns The response.
 */
function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

/** A transport whose answers are released by the test, one per call. */
interface Gate {
  fetch: Mock<typeof globalThis.fetch>;
  release(index: number, response: Response): void;
}

/**
 * A fetch stub that holds every call until the test releases it.
 *
 * @returns The stub and its release handle.
 */
function gatedFetch(): Gate {
  const pending: ((response: Response) => void)[] = [];
  const fetchMock = vi.fn<typeof globalThis.fetch>(
    (_input, init) =>
      new Promise<Response>((resolve, reject) => {
        pending.push(resolve);
        init?.signal?.addEventListener('abort', () => {
          reject(new DOMException('Aborted', 'AbortError'));
        });
      })
  );
  return {
    fetch: fetchMock,
    release(index, response) {
      const resolve = pending[index];
      if (resolve === undefined) {
        throw new Error(`No call ${String(index)} to release.`);
      }
      resolve(response);
    },
  };
}

/**
 * A fetch stub answering every call at once with a fresh JSON body.
 *
 * @param body - Builds the body from the call count.
 * @returns The stub.
 */
function countingFetch(
  body: (call: number) => unknown = (call) => ({ call })
): Mock<typeof globalThis.fetch> {
  let calls = 0;
  return vi.fn<typeof globalThis.fetch>(() => {
    calls += 1;
    return Promise.resolve(jsonResponse(body(calls)));
  });
}

/**
 * Builds a client sharing reads, over the given transport.
 *
 * @param fetchMock - The transport.
 * @param extra - Options merged over the defaults.
 * @returns The client.
 */
function sharingClient(
  fetchMock: typeof globalThis.fetch,
  extra: Partial<ApiClientOptions> = {}
): ReturnType<typeof createApiClient> {
  return createApiClient({
    baseUrl: BASE,
    fetch: fetchMock,
    retries: 0,
    shareReads: { freshMs: 2000 },
    ...extra,
  });
}

describe('shareReads', () => {
  it('sends one request for identical reads in flight together', async () => {
    const gate = gatedFetch();
    const client = sharingClient(gate.fetch);

    const first = client.get('/items');
    const second = client.get('/items');
    await Promise.resolve();
    gate.release(0, jsonResponse({ items: [1] }));

    const [a, b] = await Promise.all([first, second]);
    expect(a.data).toEqual({ items: [1] });
    expect(b.data).toEqual({ items: [1] });
    expect(gate.fetch).toHaveBeenCalledTimes(1);
  });

  it('reuses a successful answer inside the fresh window', async () => {
    const fetchMock = countingFetch();
    const client = sharingClient(fetchMock);

    const first = await client.get('/items');
    const second = await client.get('/items');

    expect(first.data).toEqual({ call: 1 });
    expect(second.data).toEqual({ call: 1 });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('asks the API again once the fresh window closes', async () => {
    vi.useFakeTimers();
    const fetchMock = countingFetch();
    const client = sharingClient(fetchMock, { timeoutMs: 0 });

    await client.get('/items');
    vi.advanceTimersByTime(2001);
    const second = await client.get('/items');

    expect(second.data).toEqual({ call: 2 });
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('shares only in flight reads when freshMs is 0', async () => {
    const fetchMock = countingFetch();
    const client = sharingClient(fetchMock, { shareReads: { freshMs: 0 } });

    await client.get('/items');
    const second = await client.get('/items');

    expect(second.data).toEqual({ call: 2 });
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('empties the reuse window on a write', async () => {
    const fetchMock = countingFetch();
    const client = sharingClient(fetchMock);

    await client.get('/items');
    await client.post('/items', { name: 'new' });
    const after = await client.get('/items');

    expect(after.data).toEqual({ call: 3 });
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it('empties the reuse window on a write from another client', async () => {
    const fetchMock = countingFetch();
    const reader = sharingClient(fetchMock);
    const writer = createApiClient({
      baseUrl: BASE,
      fetch: fetchMock,
      retries: 0,
    });

    await reader.get('/items');
    await writer.delete('/items/1');
    const after = await reader.get('/items');

    expect(after.data).toEqual({ call: 3 });
  });

  it('forgets every shared read on clearSharedReads', async () => {
    const fetchMock = countingFetch();
    const client = sharingClient(fetchMock);

    await client.get('/items');
    clearSharedReads();
    const after = await client.get('/items');

    expect(after.data).toEqual({ call: 2 });
  });

  it('does not share reads across different bearer tokens', async () => {
    const fetchMock = countingFetch();
    let token = 'alice';
    const client = sharingClient(fetchMock, { getAuthToken: () => token });

    await client.get('/me');
    token = 'bob';
    const second = await client.get('/me');

    expect(second.data).toEqual({ call: 2 });
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('does not share reads of different URLs', async () => {
    const fetchMock = countingFetch();
    const client = sharingClient(fetchMock);

    await client.get('/items', { query: { page: 1 } });
    const second = await client.get('/items', { query: { page: 2 } });

    expect(second.data).toEqual({ call: 2 });
  });

  it('does not reuse a failed answer', async () => {
    let calls = 0;
    const fetchMock = vi.fn<typeof globalThis.fetch>(() => {
      calls += 1;
      return Promise.resolve(
        calls === 1 ? jsonResponse({ message: 'nope' }, 404) : jsonResponse({})
      );
    });
    const client = sharingClient(fetchMock);

    await expect(client.get('/items')).rejects.toBeInstanceOf(ApiError);
    await expect(client.get('/items')).resolves.toMatchObject({ status: 200 });
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('keeps the shared request alive when one of two callers aborts', async () => {
    const gate = gatedFetch();
    const client = sharingClient(gate.fetch, { timeoutMs: 0 });
    const controller = new AbortController();

    const leaving = client.get('/items', { signal: controller.signal });
    const staying = client.get('/items');
    await Promise.resolve();
    controller.abort();
    await expect(leaving).rejects.toBeInstanceOf(ApiTimeoutError);
    await new Promise((resolve) => setTimeout(resolve, 5));
    gate.release(0, jsonResponse({ ok: true }));

    await expect(staying).resolves.toMatchObject({ data: { ok: true } });
    expect(gate.fetch).toHaveBeenCalledTimes(1);
    const init = gate.fetch.mock.calls[0]?.[1];
    expect(init?.signal?.aborted).toBe(false);
  });

  it('aborts the shared request once its last caller leaves', async () => {
    const gate = gatedFetch();
    const client = sharingClient(gate.fetch, { timeoutMs: 0 });
    const controller = new AbortController();

    const only = client.get('/items', { signal: controller.signal });
    await Promise.resolve();
    controller.abort();
    await expect(only).rejects.toBeInstanceOf(ApiTimeoutError);
    await new Promise((resolve) => setTimeout(resolve, 5));

    const init = gate.fetch.mock.calls[0]?.[1];
    expect(init?.signal?.aborted).toBe(true);
  });

  it('shares nothing when the option is unset', async () => {
    const fetchMock = countingFetch();
    const client = createApiClient({
      baseUrl: BASE,
      fetch: fetchMock,
      retries: 0,
    });

    await Promise.all([client.get('/items'), client.get('/items')]);
    await client.get('/items');

    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it('shares nothing when the option is false', async () => {
    const fetchMock = countingFetch();
    const client = sharingClient(fetchMock, { shareReads: false });

    await client.get('/items');
    await client.get('/items');

    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { createApiClient, type ApiClientOptions } from './client.js';
import { ApiError } from './errors.js';
import {
  clearSharedReads,
  rateLimitWaitMs,
  type RateLimitOptions,
} from './fetch-policies.js';

const BASE = 'https://api.example.test';

/**
 * Asserts that a value is an instance of a class and returns it narrowed.
 *
 * @param value - The value under test, typically a caught rejection.
 * @param ctor - The class it must be an instance of.
 * @returns The value, typed as an instance of `ctor`.
 * @throws Error when the value is not an instance of `ctor`.
 */
function instanceOf<E>(value: unknown, ctor: new (...args: never[]) => E): E {
  if (!(value instanceof ctor)) {
    throw new Error(`Expected an instance of ${ctor.name}.`);
  }
  return value;
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date('2026-12-09T12:00:00Z'));
});

afterEach(() => {
  clearSharedReads();
  vi.useRealTimers();
});

/**
 * Builds a JSON response.
 *
 * @param body - The body to encode.
 * @param status - The status code.
 * @param headers - Extra response headers.
 * @returns The response.
 */
function jsonResponse(
  body: unknown,
  status = 200,
  headers: Record<string, string> = {}
): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json', ...headers },
  });
}

/**
 * A 429 carrying the given headers.
 *
 * @param headers - The rate limit headers.
 * @param body - The body, an envelope without a code by default.
 * @returns The response.
 */
function tooMany(
  headers: Record<string, string> = {},
  body: unknown = { success: false, status: 429, message: 'Slow down.' }
): Response {
  return jsonResponse(body, 429, headers);
}

/**
 * A fetch stub answering each call with the next response in the list, the
 * last one repeating.
 *
 * @param responses - Builds each answer.
 * @returns The stub.
 */
function sequence(
  responses: (() => Response)[]
): ReturnType<typeof vi.fn<typeof globalThis.fetch>> {
  let index = 0;
  return vi.fn<typeof globalThis.fetch>(() => {
    const build = responses[Math.min(index, responses.length - 1)];
    index += 1;
    if (build === undefined) {
      throw new Error('No response configured.');
    }
    return Promise.resolve(build());
  });
}

const POLICY: RateLimitOptions = { maxWaitMs: 60_000, retries: 4 };

/**
 * Builds a client with a rate limit policy over the given transport.
 *
 * @param fetchMock - The transport.
 * @param rateLimit - Fields merged over {@link POLICY}.
 * @param extra - Client options merged over the defaults.
 * @returns The client.
 */
function limitedClient(
  fetchMock: typeof globalThis.fetch,
  rateLimit: Partial<RateLimitOptions> = {},
  extra: Partial<ApiClientOptions> = {}
): ReturnType<typeof createApiClient> {
  return createApiClient({
    baseUrl: BASE,
    fetch: fetchMock,
    retries: 0,
    timeoutMs: 0,
    rateLimit: { ...POLICY, ...rateLimit },
    ...extra,
  });
}

describe('rateLimitWaitMs', () => {
  const now = Date.parse('2026-12-09T12:00:00Z');

  it('reads Retry-After as delta seconds', () => {
    expect(rateLimitWaitMs(new Headers({ 'retry-after': '3' }), now)).toBe(
      3000
    );
  });

  it('reads Retry-After as an HTTP date', () => {
    const headers = new Headers({
      'retry-after': 'Wed, 09 Dec 2026 12:00:05 GMT',
    });
    expect(rateLimitWaitMs(headers, now)).toBe(5000);
  });

  it('reads RateLimit-Reset', () => {
    expect(rateLimitWaitMs(new Headers({ 'ratelimit-reset': '7' }), now)).toBe(
      7000
    );
  });

  it('reads X-RateLimit-Reset as epoch seconds', () => {
    const epoch = String(now / 1000 + 11);
    expect(
      rateLimitWaitMs(new Headers({ 'x-ratelimit-reset': epoch }), now)
    ).toBe(11_000);
  });

  it('reads the t= parameter of the structured RateLimit field', () => {
    const headers = new Headers({ ratelimit: '"default";r=0;t=13' });
    expect(rateLimitWaitMs(headers, now)).toBe(13_000);
  });

  it('prefers Retry-After over the reset fields', () => {
    const headers = new Headers({
      'retry-after': '2',
      'ratelimit-reset': '9',
      'x-ratelimit-reset': '9',
      ratelimit: '"default";r=0;t=9',
    });
    expect(rateLimitWaitMs(headers, now)).toBe(2000);
  });

  it('floors a reset already past at zero', () => {
    const headers = new Headers({
      'retry-after': 'Wed, 09 Dec 2026 11:59:00 GMT',
    });
    expect(rateLimitWaitMs(headers, now)).toBe(0);
  });

  it('returns null when no reset is named', () => {
    expect(rateLimitWaitMs(new Headers({ ratelimit: 'r=0' }), now)).toBeNull();
    expect(
      rateLimitWaitMs(new Headers({ 'retry-after': 'soon' }), now)
    ).toBeNull();
  });
});

describe('rateLimit', () => {
  it.each([
    ['Retry-After', { 'retry-after': '3' }],
    ['RateLimit-Reset', { 'ratelimit-reset': '3' }],
    ['X-RateLimit-Reset', { 'x-ratelimit-reset': '3' }],
    ['RateLimit t=', { ratelimit: '"default";r=0;t=3' }],
  ])('waits out the reset a 429 names in %s', async (_name, headers) => {
    const fetchMock = sequence([
      () => tooMany(headers),
      () => jsonResponse({ ok: true }),
    ]);
    const result = limitedClient(fetchMock).get('/items');

    await vi.advanceTimersByTimeAsync(2999);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);

    await expect(result).resolves.toMatchObject({ data: { ok: true } });
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('falls back to a jittered backoff when no reset is named', async () => {
    const fetchMock = sequence([() => tooMany(), () => jsonResponse({})]);
    const result = limitedClient(fetchMock, { baseWaitMs: 1000 }).get('/x');

    await vi.advanceTimersByTimeAsync(499);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(501);

    await expect(result).resolves.toMatchObject({ status: 200 });
  });

  it('throws at once when the named reset exceeds maxWaitMs', async () => {
    const fetchMock = sequence([() => tooMany({ 'retry-after': '3600' })]);

    const error = await limitedClient(fetchMock)
      .get('/x')
      .catch((thrown: unknown) => thrown);

    expect(error).toBeInstanceOf(ApiError);
    expect(instanceOf(error, ApiError).status).toBe(429);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('gives up after its retry budget', async () => {
    const fetchMock = sequence([() => tooMany({ 'retry-after': '1' })]);
    const result = limitedClient(fetchMock, { retries: 2 })
      .get('/x')
      .catch((thrown: unknown) => thrown);

    await vi.advanceTimersByTimeAsync(5000);

    expect(await result).toBeInstanceOf(ApiError);
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it('spends its own budget, not the transport retries', async () => {
    const fetchMock = sequence([
      () => tooMany({ 'retry-after': '0' }),
      () => jsonResponse({ ok: true }),
    ]);
    const result = limitedClient(fetchMock, {}, { retries: 0 }).get('/x');

    await vi.advanceTimersByTimeAsync(0);

    await expect(result).resolves.toMatchObject({ data: { ok: true } });
  });

  it('passes a TOO_MANY_ATTEMPTS lockout straight through', async () => {
    const fetchMock = sequence([
      () =>
        tooMany(
          { 'retry-after': '1' },
          {
            success: false,
            status: 429,
            message: 'Too many failed attempts.',
            request_id: 'r-1',
            error_code: 'TOO_MANY_ATTEMPTS',
          }
        ),
    ]);

    const error = await limitedClient(fetchMock)
      .post('/api/auth/mfa/verify', { code: '000000' }, {})
      .catch((thrown: unknown) => thrown);

    expect(instanceOf(error, ApiError).status).toBe(429);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('passes through the codes it is given', async () => {
    const fetchMock = sequence([
      () => tooMany({ 'retry-after': '1' }, { error_code: 'QUOTA_LOCKED' }),
    ]);

    const error = await limitedClient(fetchMock, {
      passThroughCodes: ['QUOTA_LOCKED'],
    })
      .get('/x')
      .catch((thrown: unknown) => thrown);

    expect(instanceOf(error, ApiError).status).toBe(429);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('does not replay a write by default', async () => {
    const fetchMock = sequence([
      () => tooMany({ 'retry-after': '1' }),
      () => jsonResponse({}),
    ]);

    const error = await limitedClient(fetchMock)
      .post('/items', { name: 'a' })
      .catch((thrown: unknown) => thrown);

    expect(instanceOf(error, ApiError).status).toBe(429);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('replays a write when replayUnsafe is set', async () => {
    const fetchMock = sequence([
      () => tooMany({ 'retry-after': '1' }),
      () => jsonResponse({ id: 1 }, 201),
    ]);
    const result = limitedClient(fetchMock, { replayUnsafe: true }).post(
      '/items',
      { name: 'a' }
    );

    await vi.advanceTimersByTimeAsync(1000);

    await expect(result).resolves.toMatchObject({ status: 201 });
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('holds the client’s other requests while pauseAll is set', async () => {
    let calls = 0;
    const fetchMock = vi.fn<typeof globalThis.fetch>((input) => {
      calls += 1;
      const url = typeof input === 'string' ? input : '';
      return Promise.resolve(
        url.endsWith('/limited') && calls === 1
          ? tooMany({ 'retry-after': '5' })
          : jsonResponse({})
      );
    });
    const client = limitedClient(fetchMock, { pauseAll: true });
    const domain = client.createDomainClient('/other');

    const limited = client.get('/limited');
    await vi.advanceTimersByTimeAsync(0);
    const held = domain.get('/held');
    await vi.advanceTimersByTimeAsync(4999);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1);

    await expect(limited).resolves.toMatchObject({ status: 200 });
    await expect(held).resolves.toMatchObject({ status: 200 });
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it('lets other requests through without pauseAll', async () => {
    let calls = 0;
    const fetchMock = vi.fn<typeof globalThis.fetch>(() => {
      calls += 1;
      return Promise.resolve(
        calls === 1 ? tooMany({ 'retry-after': '5' }) : jsonResponse({})
      );
    });
    const client = limitedClient(fetchMock);

    const limited = client.get('/limited');
    await vi.advanceTimersByTimeAsync(0);
    await expect(client.get('/free')).resolves.toMatchObject({ status: 200 });
    expect(fetchMock).toHaveBeenCalledTimes(2);

    await vi.advanceTimersByTimeAsync(5000);
    await expect(limited).resolves.toMatchObject({ status: 200 });
  });

  it('lifts a pause on clearSharedReads', async () => {
    let calls = 0;
    const fetchMock = vi.fn<typeof globalThis.fetch>(() => {
      calls += 1;
      return Promise.resolve(
        calls === 1 ? tooMany({ 'retry-after': '30' }) : jsonResponse({})
      );
    });
    const client = limitedClient(fetchMock, { pauseAll: true });

    const limited = client.get('/limited');
    await vi.advanceTimersByTimeAsync(0);
    clearSharedReads();

    await expect(client.get('/free')).resolves.toMatchObject({ status: 200 });
    expect(fetchMock).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(30_000);
    await expect(limited).resolves.toMatchObject({ status: 200 });
  });

  it('keeps the legacy 429 handling when unset', async () => {
    const fetchMock = sequence([
      () => tooMany({ 'retry-after': '30' }),
      () => jsonResponse({}),
    ]);
    const client = createApiClient({
      baseUrl: BASE,
      fetch: fetchMock,
      retries: 2,
      timeoutMs: 0,
    });

    const error = await client.get('/x').catch((thrown: unknown) => thrown);

    expect(instanceOf(error, ApiError).status).toBe(429);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});

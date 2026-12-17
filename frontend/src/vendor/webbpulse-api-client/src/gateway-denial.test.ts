import { describe, expect, it, vi } from 'vitest';

import {
  createApiClient,
  type ApiClientOptions,
  type AuthTokenProvider,
} from './client.js';
import {
  ApiError,
  GatewayDenialError,
  isGatewayDenial,
  isGatewayDenialBody,
} from './errors.js';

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

/**
 * The bare denial an API Gateway authorizer answers with.
 *
 * @param contentType - The content type the gateway sent.
 * @returns The response.
 */
function gatewayDenial(contentType = 'application/json'): Response {
  return new Response('{"message":"Forbidden"}', {
    status: 403,
    headers: { 'content-type': contentType },
  });
}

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

/**
 * An auth provider holding `stale` whose refresh hands out `refreshed`.
 *
 * @param refreshed - The token a refresh resolves to.
 * @returns The provider, and its refresh spy.
 */
function stubAuth(refreshed: string | null): {
  provider: AuthTokenProvider;
  refresh: ReturnType<typeof vi.fn<() => Promise<string | null>>>;
} {
  let token: string | null = 'stale';
  const refresh = vi.fn(() => {
    token = refreshed;
    return Promise.resolve(refreshed);
  });
  return { provider: { getAccessToken: () => token, refresh }, refresh };
}

/**
 * A fetch stub answering each call with the next response, the last repeating.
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

/**
 * Builds a client that maps gateway denials, over the given transport.
 *
 * @param fetchMock - The transport.
 * @param extra - Options merged over the defaults.
 * @returns The client.
 */
function mappingClient(
  fetchMock: typeof globalThis.fetch,
  extra: Partial<ApiClientOptions> = {}
): ReturnType<typeof createApiClient> {
  return createApiClient({
    baseUrl: BASE,
    fetch: fetchMock,
    retries: 0,
    treatGatewayDenialAsUnauthorized: true,
    ...extra,
  });
}

/**
 * The bearer header a recorded call carried.
 *
 * @param fetchMock - The transport.
 * @param call - The call index.
 * @returns The authorization header, or null.
 */
function bearerOf(
  fetchMock: ReturnType<typeof vi.fn<typeof globalThis.fetch>>,
  call: number
): string | null {
  const headers = fetchMock.mock.calls[call]?.[1]?.headers;
  return headers instanceof Headers ? headers.get('authorization') : null;
}

describe('treatGatewayDenialAsUnauthorized', () => {
  it('refreshes and replays once on a bare authorizer 403', async () => {
    const auth = stubAuth('fresh');
    const fetchMock = sequence([
      () => gatewayDenial(),
      () => jsonResponse({ ok: true }),
    ]);

    const result = await mappingClient(fetchMock, { auth: auth.provider }).get(
      '/items'
    );

    expect(result.data).toEqual({ ok: true });
    expect(auth.refresh).toHaveBeenCalledTimes(1);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(bearerOf(fetchMock, 0)).toBe('Bearer stale');
    expect(bearerOf(fetchMock, 1)).toBe('Bearer fresh');
  });

  it('matches a denial sent without a JSON content type', async () => {
    const auth = stubAuth('fresh');
    const fetchMock = sequence([
      () => gatewayDenial('text/plain'),
      () => jsonResponse({}),
    ]);

    await mappingClient(fetchMock, { auth: auth.provider }).get('/items');

    expect(auth.refresh).toHaveBeenCalledTimes(1);
  });

  it('throws a GatewayDenialError when the replay is still denied', async () => {
    const auth = stubAuth('fresh');
    const onUnauthorized = vi.fn();
    const fetchMock = sequence([() => gatewayDenial()]);

    const error = await mappingClient(fetchMock, {
      auth: auth.provider,
      onUnauthorized,
    })
      .get('/items')
      .catch((thrown: unknown) => thrown);

    expect(error).toBeInstanceOf(GatewayDenialError);
    expect(isGatewayDenial(error)).toBe(true);
    expect(instanceOf(error, GatewayDenialError).status).toBe(401);
    expect(instanceOf(error, GatewayDenialError).gatewayStatus).toBe(403);
    expect(instanceOf(error, GatewayDenialError).isUnauthorized).toBe(true);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(auth.refresh).toHaveBeenCalledTimes(1);
    expect(onUnauthorized).toHaveBeenCalledTimes(1);
    expect(onUnauthorized).toHaveBeenCalledWith(error);
  });

  it('does not call onUnauthorized when the replay after a denial succeeds', async () => {
    const auth = stubAuth('fresh');
    const onUnauthorized = vi.fn();
    const fetchMock = sequence([
      () => gatewayDenial(),
      () => jsonResponse({ ok: true }),
    ]);

    const result = await mappingClient(fetchMock, {
      auth: auth.provider,
      onUnauthorized,
    }).get('/items');

    expect(result.data).toEqual({ ok: true });
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(onUnauthorized).toHaveBeenCalledTimes(0);
  });

  it('calls onUnauthorized once with the denial when the refresh fails', async () => {
    const auth = stubAuth(null);
    const onUnauthorized = vi.fn();
    const fetchMock = sequence([() => gatewayDenial()]);

    const error = await mappingClient(fetchMock, {
      auth: auth.provider,
      onUnauthorized,
    })
      .get('/items')
      .catch((thrown: unknown) => thrown);

    expect(error).toBeInstanceOf(GatewayDenialError);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(onUnauthorized).toHaveBeenCalledTimes(1);
    expect(onUnauthorized).toHaveBeenCalledWith(error);
  });

  it('maps a denial for a getAuthToken bearer too', async () => {
    const fetchMock = sequence([() => gatewayDenial()]);

    const error = await mappingClient(fetchMock, { getAuthToken: () => 't' })
      .get('/items')
      .catch((thrown: unknown) => thrown);

    expect(isGatewayDenial(error)).toBe(true);
  });

  it('passes an application 403 through untouched', async () => {
    const auth = stubAuth('fresh');
    const fetchMock = sequence([
      () =>
        jsonResponse(
          {
            success: false,
            status: 403,
            message: 'Forbidden',
            request_id: 'r-1',
          },
          403
        ),
    ]);

    const error = await mappingClient(fetchMock, { auth: auth.provider })
      .get('/items')
      .catch((thrown: unknown) => thrown);

    expect(instanceOf(error, ApiError).status).toBe(403);
    expect(isGatewayDenial(error)).toBe(false);
    expect(auth.refresh).not.toHaveBeenCalled();
  });

  it('passes a denial through when no bearer was sent', async () => {
    const fetchMock = sequence([() => gatewayDenial()]);

    const error = await mappingClient(fetchMock)
      .get('/items')
      .catch((thrown: unknown) => thrown);

    expect(instanceOf(error, ApiError).status).toBe(403);
    expect(isGatewayDenial(error)).toBe(false);
  });

  it('leaves a denial as a 403 when the option is unset', async () => {
    const auth = stubAuth('fresh');
    const fetchMock = sequence([() => gatewayDenial()]);

    const error = await createApiClient({
      baseUrl: BASE,
      fetch: fetchMock,
      retries: 0,
      auth: auth.provider,
    })
      .get('/items')
      .catch((thrown: unknown) => thrown);

    expect(instanceOf(error, ApiError).status).toBe(403);
    expect(auth.refresh).not.toHaveBeenCalled();
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});

describe('isGatewayDenialBody', () => {
  it.each([
    [{ message: 'Forbidden' }],
    [{ message: 'Unauthorized' }],
    [{ message: 'User is not authorized to access this resource' }],
    ['{"message":"Forbidden"}'],
  ])('accepts the gateway denial %j', (body) => {
    expect(isGatewayDenialBody(body)).toBe(true);
  });

  it.each([
    [{ message: 'Forbidden', request_id: 'r-1' }],
    [{ message: 'Something else' }],
    [{ detail: 'Forbidden' }],
    [['Forbidden']],
    ['Forbidden'],
    [null],
    [undefined],
  ])('rejects %j', (body) => {
    expect(isGatewayDenialBody(body)).toBe(false);
  });
});

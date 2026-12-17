import {
  afterEach,
  beforeEach,
  describe,
  expect,
  expectTypeOf,
  it,
} from 'vitest';
import { createApiClient, type ApiClient } from './client.js';
import { createEnvelopeClient } from './envelope.js';
import {
  ApiResponseValidationError,
  isResponseValidationError,
} from './errors.js';
import { configureReachability, reportNetworkSuccess } from './online.js';
import { nullableParser, parseResponse } from './parse.js';

interface User {
  id: number;
  name: string;
}

const SECRET = 'body-secret-value';

beforeEach(() => {
  configureReachability({ probe: false });
});

afterEach(() => {
  reportNetworkSuccess();
  configureReachability();
});

/**
 * Parses a user, throwing a message that quotes the value it rejected, so the
 * tests prove the client's error does not repeat it.
 *
 * @param value - The untyped body.
 * @returns The user.
 * @throws Error naming the rejected value.
 */
function parseUser(value: unknown): User {
  if (
    typeof value === 'object' &&
    value !== null &&
    'id' in value &&
    typeof value.id === 'number' &&
    'name' in value &&
    typeof value.name === 'string'
  ) {
    return { id: value.id, name: value.name };
  }
  throw new Error(`Not a user: ${JSON.stringify(value)}`);
}

/**
 * A client whose fetch answers every call with the given JSON body.
 *
 * @param body - The JSON body to answer with.
 * @param status - The status to answer with.
 * @returns The client.
 */
function clientAnswering(body: unknown, status = 200): ApiClient {
  return createApiClient({
    baseUrl: 'https://api.example.com',
    retries: 0,
    fetch: () =>
      Promise.resolve(
        new Response(JSON.stringify(body), {
          status,
          headers: {
            'content-type': 'application/json',
            'x-request-id': 'req-1',
          },
        })
      ),
  });
}

describe('request parsers', () => {
  it('types and returns the parsed body for a valid response', async () => {
    const response = await clientAnswering({ id: 1, name: 'Ada' }).get(
      '/users/1',
      { parse: parseUser }
    );

    expectTypeOf(response.data).toEqualTypeOf<User>();
    expect(response.data).toEqual({ id: 1, name: 'Ada' });
  });

  it('accepts a schema object exposing parse', async () => {
    const schema = { parse: parseUser };
    const response = await clientAnswering({ id: 2, name: 'Grace' }).post(
      '/users',
      { name: 'Grace' },
      { parse: schema }
    );

    expectTypeOf(response.data).toEqualTypeOf<User>();
    expect(response.data.name).toBe('Grace');
  });

  it('rejects a malformed body with a validation error that omits the body', async () => {
    const pending = clientAnswering({ id: 'one', secret: SECRET }).get(
      '/users/1',
      { parse: parseUser }
    );

    const error: unknown = await pending.catch((thrown: unknown) => thrown);
    expect(error).toBeInstanceOf(ApiResponseValidationError);
    expect(isResponseValidationError(error)).toBe(true);
    if (!(error instanceof ApiResponseValidationError)) {
      throw new Error('expected a validation error');
    }
    expect(error.message).not.toContain(SECRET);
    expect(error.url).toBe('https://api.example.com/users/1');
    expect(error.method).toBe('GET');
    expect(error.status).toBe(200);
    expect(error.requestId).toBe('req-1');
    expect(error.cause).toBeInstanceOf(Error);
  });

  it('returns unknown data when no parser is given', async () => {
    const response = await clientAnswering({ id: 3 }).get('/users/3');

    expectTypeOf(response.data).toEqualTypeOf<unknown>();
    expect(response.data).toEqual({ id: 3 });
  });

  it('does not run the parser on an error response', async () => {
    let calls = 0;
    const pending = clientAnswering({ message: 'nope' }, 404).get('/x', {
      parse: (value) => {
        calls += 1;
        return value;
      },
    });

    await expect(pending).rejects.toMatchObject({ status: 404 });
    expect(calls).toBe(0);
  });

  it('reports a parse failure through the envelope client', async () => {
    const api = createEnvelopeClient(clientAnswering({ secret: SECRET }));

    const result = await api.get('/users/1', { parse: parseUser });

    expectTypeOf(result.data).toEqualTypeOf<User | null>();
    expect(result.data).toBeNull();
    expect(result.cause).toBeInstanceOf(ApiResponseValidationError);
    expect(result.error).not.toContain(SECRET);
  });

  it('parses through the envelope client on success', async () => {
    const api = createEnvelopeClient(clientAnswering({ id: 4, name: 'Lin' }));

    const result = await api.get('/users/4', { parse: parseUser });

    expect(result.data).toEqual({ id: 4, name: 'Lin' });
  });
});

describe('parseResponse', () => {
  it('wraps a parser failure in a validation error without a URL', () => {
    expect(() => parseResponse(parseUser, { secret: SECRET })).toThrow(
      'The response did not match the expected shape.'
    );
  });

  it('passes an absent value through a nullable parser as null', () => {
    const parse = nullableParser(parseUser);

    expect(parse(undefined)).toBeNull();
    expect(parse(null)).toBeNull();
    expect(parse({ id: 5, name: 'Bo' })).toEqual({ id: 5, name: 'Bo' });
    expect(() => parse({ id: 'x' })).toThrow(ApiResponseValidationError);
  });
});

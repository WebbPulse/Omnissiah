import { describe, expect, it } from 'vitest';

import {
  AuditApiError,
  createAuditApi,
  parseAuditLatest,
  parseAuditPage,
  searchOf,
  type FetchLike,
} from './audit';
import { entry } from '../features/audit/fixtures';

interface Call {
  input: string;
  init: RequestInit;
}

/**
 * A fake fetch that answers every request with one JSON body and status.
 *
 * @param body - The JSON body to answer with.
 * @param status - The HTTP status to answer with.
 * @returns The fake and the calls it received.
 */
function fakeFetch(body: unknown, status = 200): { fetch: FetchLike; calls: Call[] } {
  const calls: Call[] = [];
  const fetch: FetchLike = (input, init) => {
    calls.push({ input, init });
    return Promise.resolve(
      new Response(JSON.stringify(body), {
        status,
        headers: { 'Content-Type': 'application/json' },
      }),
    );
  };
  return { fetch, calls };
}

const NO_QUERY = { agent: '', issue: '', turn: '', before: null, limit: 100 };

describe('createAuditApi', () => {
  it('reads a page with its filters and same-origin credentials', async () => {
    const body = { entries: [entry()], next_before: null };
    const { fetch, calls } = fakeFetch(body);

    const page = await createAuditApi({ baseUrl: '/api/', fetch }).listAudit({
      ...NO_QUERY,
      agent: 'project-OMNI',
      turn: 'aaaaaaaaaaaa',
      before: 42,
    });

    expect(page).toEqual(body);
    expect(calls[0]?.input).toBe(
      '/api/audit?agent=project-OMNI&turn=aaaaaaaaaaaa&before=42&limit=100',
    );
    expect(calls[0]?.init.credentials).toBe('same-origin');
    expect(calls[0]?.init.method).toBe('GET');
  });

  it('reads each agent’s latest action', async () => {
    const { fetch, calls } = fakeFetch({ entries: [entry()] });

    await expect(createAuditApi({ baseUrl: '/api', fetch }).latestAudit()).resolves.toEqual({
      entries: [entry()],
    });
    expect(calls[0]?.input).toBe('/api/audit/latest');
  });

  it('raises the API’s detail on a failure status', async () => {
    const { fetch } = fakeFetch({ detail: 'limit: must be at most 500' }, 422);

    const failure = createAuditApi({ baseUrl: '/api', fetch }).listAudit(NO_QUERY);

    await expect(failure).rejects.toThrow('limit: must be at most 500');
    await expect(failure).rejects.toBeInstanceOf(AuditApiError);
  });
});

describe('searchOf', () => {
  it('leaves out empty filters and trims the rest', () => {
    expect(searchOf({ ...NO_QUERY, issue: ' OMNI-1 ', limit: 5 })).toBe('?issue=OMNI-1&limit=5');
  });
});

describe('parseAuditPage', () => {
  it('accepts a page with a cursor and an entry without an issue', () => {
    const body = { entries: [entry({ issue: null, cause: [] })], next_before: 7 };

    expect(parseAuditPage(body)).toEqual(body);
  });

  it('refuses an unknown outcome', () => {
    expect(() =>
      parseAuditPage({ entries: [{ ...entry(), outcome: 'ok' }], next_before: null }),
    ).toThrow('entries[0].outcome: expected one of done, denied, failed, shadowed');
  });

  it('refuses a fractional cursor', () => {
    expect(() => parseAuditPage({ entries: [], next_before: 1.5 })).toThrow(
      'next_before: expected an integer',
    );
  });
});

describe('parseAuditLatest', () => {
  it('refuses a body that is not an object', () => {
    expect(() => parseAuditLatest([])).toThrow('latest: expected an object');
  });
});

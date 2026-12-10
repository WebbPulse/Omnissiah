import { describe, expect, it } from 'vitest';

import { ApiError, createApiClient, type FetchLike } from './client';
import { ApiContractError } from './contract';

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

describe('createApiClient', () => {
  it('reads health from the API root with same-origin credentials', async () => {
    const { fetch, calls } = fakeFetch({ status: 'ok' });
    const api = createApiClient({ baseUrl: '/api/', fetch });

    await expect(api.getHealth()).resolves.toEqual({ status: 'ok' });
    expect(calls).toHaveLength(1);
    expect(calls[0]?.input).toBe('/api/health');
    expect(calls[0]?.init.credentials).toBe('same-origin');
  });

  it('lists scopes in server order', async () => {
    const scopes = [
      {
        scope_id: 'platform',
        tracker: 'project PLAT',
        enabled: true,
        manifest_autonomy: 'propose',
        autonomy: 'propose',
        source: 'manifest',
        agent_id: 'project-PLAT',
        sme_status: 'dormant',
        paused: false,
      },
      {
        scope_id: 'billing',
        tracker: 'initiative BILL',
        enabled: true,
        manifest_autonomy: 'observe',
        autonomy: 'shadow',
        source: 'override',
        agent_id: null,
        sme_status: null,
        paused: false,
      },
    ];
    const { fetch } = fakeFetch({ scopes });

    await expect(createApiClient({ baseUrl: '/api', fetch }).listScopes()).resolves.toEqual(scopes);
  });

  it('raises ApiError with the status on a non-success answer', async () => {
    const { fetch } = fakeFetch({ detail: 'unauthorized' }, 401);

    await expect(createApiClient({ baseUrl: '/api', fetch }).getHealth()).rejects.toMatchObject({
      name: 'ApiError',
      status: 401,
    });
    await expect(createApiClient({ baseUrl: '/api', fetch }).getHealth()).rejects.toBeInstanceOf(
      ApiError,
    );
  });

  it('rejects a body that breaks the contract', async () => {
    const { fetch } = fakeFetch({
      scopes: [
        {
          scope_id: 'x',
          tracker: 'project X',
          enabled: true,
          manifest_autonomy: 'observe',
          autonomy: 'yolo',
          source: 'manifest',
          agent_id: null,
          sme_status: null,
          paused: false,
        },
      ],
    });

    await expect(createApiClient({ baseUrl: '/api', fetch }).listScopes()).rejects.toBeInstanceOf(
      ApiContractError,
    );
  });

  it('rejects a health body that is not ok', async () => {
    const { fetch } = fakeFetch({ status: 'degraded' });

    await expect(createApiClient({ baseUrl: '/api', fetch }).getHealth()).rejects.toBeInstanceOf(
      ApiContractError,
    );
  });
});

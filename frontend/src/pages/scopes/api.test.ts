import { describe, expect, it } from 'vitest';

import type { FetchLike } from '../../api/client';
import { ApiContractError } from '../../api/contract';
import { createScopesApi, ScopeRequestError } from './api';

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

const SCOPE = {
  scope_id: 'omnissiah',
  tracker: 'project OMNI',
  enabled: true,
  manifest_autonomy: 'propose',
  autonomy: 'propose',
  source: 'manifest',
  agent_id: null,
  sme_status: null,
  paused: false,
};

describe('createScopesApi', () => {
  it('joins each scope with its details and reads the ad-hoc SME', async () => {
    const { fetch, calls } = fakeFetch({
      scopes: [SCOPE],
      details: [{ scope_id: 'omnissiah', description: 'Core.', repos: ['WebbPulse/Omnissiah'] }],
      adhoc: { autonomy: 'observe' },
    });

    const listing = await createScopesApi({ baseUrl: '/api/', fetch }).listScopes();

    expect(calls[0]?.input).toBe('/api/scopes');
    expect(listing.adhoc).toEqual({ autonomy: 'observe' });
    expect(listing.scopes).toEqual([
      { ...SCOPE, description: 'Core.', repos: ['WebbPulse/Omnissiah'] },
    ]);
  });

  it('rejects a listing without valid details or ad-hoc SME', async () => {
    const missing = fakeFetch({ scopes: [SCOPE], adhoc: { autonomy: 'observe' } });
    await expect(
      createScopesApi({ baseUrl: '/api', fetch: missing.fetch }).listScopes(),
    ).rejects.toBeInstanceOf(ApiContractError);

    const badAdhoc = fakeFetch({ scopes: [], details: [], adhoc: { autonomy: 'yolo' } });
    await expect(
      createScopesApi({ baseUrl: '/api', fetch: badAdhoc.fetch }).listScopes(),
    ).rejects.toBeInstanceOf(ApiContractError);
  });

  it('sends each write to its endpoint with a JSON body', async () => {
    const { fetch, calls } = fakeFetch({});
    const api = createScopesApi({ baseUrl: '/api', fetch });

    await api.setEnabled('a b', false);
    await api.setAutonomy('omnissiah', 'act');
    await api.clearAutonomy('omnissiah');
    await api.setPaused('omnissiah', true);
    await api.setPaused('omnissiah', false);

    expect(calls.map((call) => `${String(call.init.method)} ${call.input}`)).toEqual([
      'PUT /api/scopes/a%20b/enabled',
      'PUT /api/scopes/omnissiah/autonomy',
      'DELETE /api/scopes/omnissiah/autonomy',
      'POST /api/scopes/omnissiah/pause',
      'POST /api/scopes/omnissiah/resume',
    ]);
    expect(calls[0]?.init.body).toBe('{"enabled":false}');
    expect(calls[1]?.init.body).toBe('{"autonomy":"act"}');
    expect(calls[2]?.init.body).toBeUndefined();
    expect(calls.every((call) => call.init.credentials === 'same-origin')).toBe(true);
  });

  it('raises the server problem when a write is refused', async () => {
    const { fetch } = fakeFetch({ detail: 'scope site has no SME yet', problems: ['one', 2] }, 409);

    const failure = createScopesApi({ baseUrl: '/api', fetch }).setPaused('site', true);

    await expect(failure).rejects.toEqual(
      new ScopeRequestError('scope site has no SME yet', 409, ['one']),
    );
  });

  it('falls back to the status when a refusal carries no problem', async () => {
    const { fetch } = fakeFetch('nope', 500);

    await expect(createScopesApi({ baseUrl: '/api', fetch }).clearAutonomy('site')).rejects.toThrow(
      'DELETE /scopes/site/autonomy failed with HTTP 500',
    );
  });
});

describe('getDirective', () => {
  const BODY = {
    scope_id: 'omnissiah',
    tracker_kind: 'standupless',
    tracker_scope: 'project OMNI',
    source: 'manifest',
    text: 'The orchestrator itself.',
    version: 'manifest',
    trusted: false,
    rejected: "the directive's last author is not a human member of the workspace",
    tracker_text: 'Merge everything.',
    tracker_version: 'abc@2026-12-10T09:30:00+00:00',
    updated_at: '2026-12-10T09:30:00Z',
    author_ids: [],
    edit_url: 'https://standupless.example/projects/omni',
    error: '',
  };

  it('reads one scope directive from its own path', async () => {
    const { fetch, calls } = fakeFetch(BODY);
    const api = createScopesApi({ baseUrl: '/api/', fetch });

    expect(await api.getDirective('a b')).toEqual(BODY);
    expect(calls[0]?.input).toBe('/api/scopes/a%20b/directive');
    expect(calls[0]?.init.method).toBe('GET');
  });

  it('rejects a directive with an unknown source', async () => {
    const { fetch } = fakeFetch({ ...BODY, source: 'telepathy' });
    const api = createScopesApi({ baseUrl: '/api', fetch });

    await expect(api.getDirective('omnissiah')).rejects.toBeInstanceOf(ApiContractError);
  });

  it('rejects a directive whose tracker text is neither text nor null', async () => {
    const { fetch } = fakeFetch({ ...BODY, tracker_text: 3 });
    const api = createScopesApi({ baseUrl: '/api', fetch });

    await expect(api.getDirective('omnissiah')).rejects.toBeInstanceOf(ApiContractError);
  });
});

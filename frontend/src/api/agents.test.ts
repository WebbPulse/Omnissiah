import { describe, expect, it } from 'vitest';

import {
  AgentsApiError,
  createAgentsApi,
  parseAgentList,
  parseSpend,
  type FetchLike,
} from './agents';
import { AS_OF, agent, spend } from '../features/agents/fixtures';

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

describe('createAgentsApi', () => {
  it('reads the agent list with same-origin credentials', async () => {
    const body = { as_of: AS_OF, kill_switch: null, agents: [agent()] };
    const { fetch, calls } = fakeFetch(body);

    await expect(createAgentsApi({ baseUrl: '/api/', fetch }).listAgents()).resolves.toEqual(body);
    expect(calls[0]?.input).toBe('/api/agents');
    expect(calls[0]?.init.credentials).toBe('same-origin');
    expect(calls[0]?.init.method).toBe('GET');
  });

  it('reads today’s spend', async () => {
    const { fetch, calls } = fakeFetch(spend());

    await expect(createAgentsApi({ baseUrl: '/api', fetch }).getSpend()).resolves.toEqual(spend());
    expect(calls[0]?.input).toBe('/api/spend');
  });

  it('posts a wake with its note to the encoded agent path', async () => {
    const queued = { agent_id: 'adhoc summons', event_id: 'e', subject: 'hi', occurred_at: AS_OF };
    const { fetch, calls } = fakeFetch(queued);

    await expect(
      createAgentsApi({ baseUrl: '/api', fetch }).wake('adhoc summons', 'hi'),
    ).resolves.toEqual(queued);
    expect(calls[0]?.input).toBe('/api/agents/adhoc%20summons/wake');
    expect(calls[0]?.init.method).toBe('POST');
    expect(calls[0]?.init.body).toBe('{"note":"hi"}');
  });

  it.each(['pause', 'resume'] as const)('posts a %s', async (action) => {
    const { fetch, calls } = fakeFetch({ paused: action === 'pause', changed: ['project-OMNI'] });
    const api = createAgentsApi({ baseUrl: '/api', fetch });

    await expect(api[action]('project-OMNI')).resolves.toEqual({
      paused: action === 'pause',
      changed: ['project-OMNI'],
    });
    expect(calls[0]?.input).toBe(`/api/agents/project-OMNI/${action}`);
    expect(calls[0]?.init.method).toBe('POST');
  });

  it('raises the problem detail of a failure with its status', async () => {
    const { fetch } = fakeFetch({ detail: 'project-OMNI is retired' }, 409);

    const failure = createAgentsApi({ baseUrl: '/api', fetch }).pause('project-OMNI');

    await expect(failure).rejects.toBeInstanceOf(AgentsApiError);
    await expect(failure).rejects.toMatchObject({
      message: 'project-OMNI is retired',
      status: 409,
    });
  });

  it('names the request when a failure carries no detail', async () => {
    const { fetch } = fakeFetch('nope', 502);

    await expect(createAgentsApi({ baseUrl: '/api', fetch }).listAgents()).rejects.toMatchObject({
      message: 'GET /agents failed with HTTP 502',
    });
  });
});

describe('parseAgentList', () => {
  it('accepts an engaged kill switch', () => {
    const body = {
      as_of: AS_OF,
      kill_switch: { engaged_at: AS_OF, reason: 'runaway' },
      agents: [],
    };

    expect(parseAgentList(body)).toEqual(body);
  });

  it.each(['project', 'initiative', 'team', 'workspace', 'adhoc'] as const)(
    'accepts a %s agent',
    (kind) => {
      const body = { as_of: AS_OF, kill_switch: null, agents: [{ ...agent(), kind }] };

      expect(parseAgentList(body).agents[0]?.kind).toBe(kind);
    },
  );

  it.each([
    ['an unknown status', { ...agent(), status: 'sleeping' }, 'agents[0].status'],
    ['a missing name', { ...agent(), name: undefined }, 'agents[0].name'],
    ['a string spend', { ...agent(), spent_today_usd: '1' }, 'agents[0].spent_today_usd'],
  ])('rejects %s', (_label, entry, where) => {
    expect(() => parseAgentList({ as_of: AS_OF, kill_switch: null, agents: [entry] })).toThrow(
      where,
    );
  });
});

describe('parseSpend', () => {
  it('accepts a summary without a cap', () => {
    const body = spend({ cap: { daily_budget_usd: null, source: 'unset' }, remaining_usd: null });

    expect(parseSpend(body)).toEqual(body);
  });

  it('rejects an unknown cap source', () => {
    expect(() => parseSpend({ ...spend(), cap: { daily_budget_usd: 1, source: 'magic' } })).toThrow(
      'spend.cap.source',
    );
  });
});

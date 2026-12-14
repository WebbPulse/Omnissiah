import { describe, expect, it } from 'vitest';

import {
  AgentsApiError,
  createAgentsApi,
  parseAgentList,
  parseSpend,
  type FetchLike,
} from './agents';
import { AS_OF, agent, spend, subagent, swarmOf } from '../features/agents/fixtures';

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
    const agents = [agent()];
    const body = { as_of: AS_OF, kill_switch: null, agents, swarm: swarmOf(agents) };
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
      swarm: swarmOf([]),
    };

    expect(parseAgentList(body)).toEqual(body);
  });

  it.each(['project', 'initiative', 'team', 'workspace', 'adhoc'] as const)(
    'accepts a %s agent',
    (kind) => {
      const agents = [{ ...agent(), kind }];
      const body = { as_of: AS_OF, kill_switch: null, agents, swarm: swarmOf(agents) };

      expect(parseAgentList(body).agents[0]?.kind).toBe(kind);
    },
  );

  it('accepts subagents with their chats and counts the swarm', () => {
    const agents = [
      agent({
        subagents: [
          subagent(),
          subagent({
            name: 'docs',
            status: 'done',
            state: 'finished',
            pull_request: 12,
            pull_request_url: 'https://github.com/WebbPulse/Omnissiah/pull/12',
            finished_at: '2026-12-10T11:59:00Z',
            delegations: ['d-1'],
            chats: [{ thread_id: 't-1', turn_id: 'turn-1', delegation_id: 'd-1' }],
          }),
        ],
      }),
    ];
    const body = { as_of: AS_OF, kill_switch: null, agents, swarm: swarmOf(agents) };

    const parsed = parseAgentList(body);

    expect(parsed).toEqual(body);
    expect(parsed.swarm).toEqual({
      smes: 1,
      subagents: 2,
      queued: 0,
      running: 1,
      finished: 1,
      failed: 0,
      total: 3,
    });
  });

  it('reads an agent without subagents as having none', () => {
    const { subagents: _omitted, ...bare } = agent();
    const body = { as_of: AS_OF, kill_switch: null, agents: [bare], swarm: swarmOf([]) };

    expect(parseAgentList(body).agents[0]?.subagents).toEqual([]);
  });

  it('reads an agent without scope labels as having none', () => {
    const { scopes: _omitted, ...bare } = agent();
    const body = { as_of: AS_OF, kill_switch: null, agents: [bare], swarm: swarmOf([]) };

    expect(parseAgentList(body).agents[0]?.scopes).toEqual([]);
  });

  it('rejects a scope label without a scope id', () => {
    const body = {
      as_of: AS_OF,
      kill_switch: null,
      agents: [
        { ...agent(), scopes: [{ name: 'Cloud infra', key: 'OMNI', manifest_scope_id: null }] },
      ],
      swarm: swarmOf([]),
    };

    expect(() => parseAgentList(body)).toThrow(AgentsApiError);
  });

  it('reads a chat link without a delegation as a direct ask', () => {
    const agents = [agent({ subagents: [subagent()] })];
    const raw = {
      as_of: AS_OF,
      kill_switch: null,
      agents: [
        {
          ...agent(),
          subagents: [{ ...subagent(), chats: [{ thread_id: 't-1', turn_id: 'turn-1' }] }],
        },
      ],
      swarm: swarmOf(agents),
    };

    expect(parseAgentList(raw).agents[0]?.subagents[0]?.chats).toEqual([
      { thread_id: 't-1', turn_id: 'turn-1', delegation_id: null },
    ]);
  });

  it.each([
    ['an unknown status', { ...agent(), status: 'sleeping' }, 'agents[0].status'],
    ['a missing name', { ...agent(), name: undefined }, 'agents[0].name'],
    ['a string spend', { ...agent(), spent_today_usd: '1' }, 'agents[0].spent_today_usd'],
    [
      'an unknown subagent status',
      { ...agent(), subagents: [{ ...subagent(), status: 'napping' }] },
      'agents[0].subagents[0].status',
    ],
    [
      'a string subagent spend',
      { ...agent(), subagents: [{ ...subagent(), spent_usd: '0.42' }] },
      'agents[0].subagents[0].spent_usd',
    ],
    [
      'an unknown subagent state',
      { ...agent(), subagents: [{ ...subagent(), state: 'lost' }] },
      'agents[0].subagents[0].state',
    ],
  ])('rejects %s', (_label, entry, where) => {
    expect(() =>
      parseAgentList({ as_of: AS_OF, kill_switch: null, agents: [entry], swarm: swarmOf([]) }),
    ).toThrow(where);
  });

  it('rejects a missing swarm', () => {
    expect(() => parseAgentList({ as_of: AS_OF, kill_switch: null, agents: [] })).toThrow(
      'swarm: expected an object',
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

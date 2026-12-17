/**
 * Test fixtures for the agents screen: sample bodies and a fake API.
 */

import type { AuditEntry } from '../../api/audit';
import type {
  Agent,
  AgentAction,
  AgentList,
  AgentsApi,
  SpendSummary,
  Subagent,
  Swarm,
} from '../../api/agents';
import { AgentsApiError } from '../../api/agents';

/** The server time every fixture is relative to. */
export const AS_OF = '2026-12-10T12:00:00Z';

/**
 * Builds an agent with sensible defaults.
 *
 * @param overrides - Fields to change.
 * @returns The agent.
 */
export function agent(overrides: Partial<Agent> = {}): Agent {
  return {
    agent_id: 'project-OMNI',
    name: 'Omnissiah',
    kind: 'project',
    scope_ids: ['omnissiah'],
    scopes: [
      { scope_id: 'omnissiah', name: 'Omnissiah', key: null, manifest_scope_id: 'omnissiah' },
    ],
    status: 'dormant',
    paused_by: null,
    autonomy: 'propose',
    overridden: false,
    last_wake: '2026-12-10T11:57:00Z',
    pending_events: 2,
    not_before: null,
    lease_holder: null,
    lease_expires_at: null,
    last_capped: null,
    spent_today_usd: 1.5,
    subagents: [],
    ...overrides,
  };
}

/**
 * Builds a subagent with sensible defaults.
 *
 * @param overrides - Fields to change.
 * @returns The subagent.
 */
export function subagent(overrides: Partial<Subagent> = {}): Subagent {
  return {
    name: 'fix-login',
    repo: 'WebbPulse/Omnissiah',
    status: 'running',
    state: 'running',
    branch: 'omni-7-fix-login',
    issue: 'OMNI-7',
    pull_request: null,
    pull_request_url: null,
    error: null,
    started_at: '2026-12-10T11:50:00Z',
    updated_at: '2026-12-10T11:55:00Z',
    finished_at: null,
    spent_usd: 0.42,
    delegations: [],
    chats: [],
    ...overrides,
  };
}

/**
 * Counts the swarm the agents make up, as the API does.
 *
 * @param agents - The SMEs, with their subagents.
 * @returns The counts.
 */
export function swarmOf(agents: readonly Agent[]): Swarm {
  const spawned = agents.flatMap((entry) => entry.subagents);
  const smes = agents.filter((entry) => entry.status !== 'retired').length;
  const count = (state: Subagent['state']): number =>
    spawned.filter((entry) => entry.state === state).length;
  return {
    smes,
    subagents: spawned.length,
    queued: count('queued'),
    running: count('running'),
    finished: count('finished'),
    failed: count('failed'),
    total: smes + spawned.length,
  };
}

/**
 * Builds a spend summary with sensible defaults.
 *
 * @param overrides - Fields to change.
 * @returns The summary.
 */
export function spend(overrides: Partial<SpendSummary> = {}): SpendSummary {
  return {
    day: '2026-12-10',
    resets_at: '2026-12-11T00:00:00Z',
    spent_usd: 2,
    reserved_usd: 0.75,
    cap: { daily_budget_usd: 10, source: 'file' },
    remaining_usd: 7.25,
    agents: [{ agent_id: 'project-OMNI', spent_usd: 1.5, reserved_usd: 0 }],
    ...overrides,
  };
}

/** A fake API whose state the test can inspect and change. */
export interface FakeApi extends AgentsApi {
  /** The agents the next read returns. */
  list: AgentList;
  /** The actions received, in order. */
  actions: { agentId: string; action: AgentAction }[];
  /** When set, every read fails with this message. */
  failReads: string | null;
  /** When set, every action fails with this message. */
  failActions: string | null;
  /** How many times the agent list was read. */
  reads: number;
  /** Each agent's latest action the next read returns. */
  latest: AuditEntry[];
}

/**
 * Builds a fake API that pauses, resumes and wakes its in-memory agents.
 *
 * @param agents - The agents to start with.
 * @returns The fake.
 */
export function fakeApi(agents: Agent[] = [agent()]): FakeApi {
  const fake: FakeApi = {
    list: { as_of: AS_OF, kill_switch: null, agents, swarm: swarmOf(agents) },
    actions: [],
    failReads: null,
    failActions: null,
    reads: 0,
    latest: [],
    listAgents: () => {
      fake.reads += 1;
      if (fake.failReads !== null) {
        return Promise.reject(new AgentsApiError(fake.failReads, 500));
      }
      return Promise.resolve(fake.list);
    },
    getSpend: () =>
      fake.failReads === null
        ? Promise.resolve(spend())
        : Promise.reject(new AgentsApiError(fake.failReads, 500)),
    wake: (agentId) => {
      fake.actions.push({ agentId, action: 'wake' });
      if (fake.failActions !== null) {
        return Promise.reject(new AgentsApiError(fake.failActions, 409));
      }
      fake.list = {
        ...fake.list,
        agents: fake.list.agents.map((entry) =>
          entry.agent_id === agentId
            ? { ...entry, pending_events: entry.pending_events + 1 }
            : entry,
        ),
      };
      return Promise.resolve({
        agent_id: agentId,
        event_id: 'e-1',
        subject: '',
        occurred_at: AS_OF,
      });
    },
    pause: (agentId) => setPaused(agentId, 'pause', true),
    resume: (agentId) => setPaused(agentId, 'resume', false),
    latestActions: () => Promise.resolve({ entries: fake.latest }),
  };

  /**
   * Applies a pause or resume to the fake's agents.
   *
   * @param agentId - The SME.
   * @param action - The action, for the record.
   * @param paused - Whether to pause.
   * @returns The change.
   */
  function setPaused(
    agentId: string,
    action: AgentAction,
    paused: boolean,
  ): ReturnType<AgentsApi['pause']> {
    fake.actions.push({ agentId, action });
    if (fake.failActions !== null) {
      return Promise.reject(new AgentsApiError(fake.failActions, 409));
    }
    fake.list = {
      ...fake.list,
      agents: fake.list.agents.map((entry) =>
        entry.agent_id === agentId
          ? {
              ...entry,
              status: paused ? 'paused' : 'dormant',
              paused_by: paused ? 'operator' : null,
            }
          : entry,
      ),
    };
    return Promise.resolve({ paused, changed: [agentId] });
  }

  return fake;
}

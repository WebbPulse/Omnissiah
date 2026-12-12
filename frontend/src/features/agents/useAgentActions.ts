/**
 * Pause, resume and wake for agents, shown at once over the shared agents query and
 * rolled back with an error toast when the server refuses.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import type { Agent, AgentList } from '../../api/agents';
import { describeError, type ApiQueryResult } from '../../data/apiQuery';
import { useApis } from '../../data/apis';
import { queryKeys } from '../../data/queryKeys';
import { invalidateQueries } from '../../vendor/webbpulse-api-client/src/refetch-registry';
import { useToast } from '../../vendor/webbpulse-ui/src';

/** What the agent screens can do to an agent. */
export interface AgentActions {
  /** The agents, with any change still in flight already applied. */
  agents: readonly Agent[];
  /** The IDs of agents with a change in flight. */
  busy: ReadonlySet<string>;
  /** Pauses an agent. */
  pause: (agent: Agent) => Promise<boolean>;
  /** Resumes a paused agent. */
  resume: (agent: Agent) => Promise<boolean>;
  /** Queues a wake for an agent, with an optional note for its turn. */
  wake: (agent: Agent, note: string) => Promise<boolean>;
}

type Overrides = Readonly<Record<string, Partial<Agent>>>;

/**
 * Drops one agent's entry from a record.
 *
 * @param record - The record.
 * @param agentId - The agent to drop.
 * @returns A copy without it.
 */
function without<T>(record: Readonly<Record<string, T>>, agentId: string): Record<string, T> {
  return Object.fromEntries(Object.entries(record).filter(([key]) => key !== agentId));
}

/**
 * Says whether an agent can be paused.
 *
 * @param agent - The agent.
 * @returns True unless it is paused or retired.
 */
export function canPause(agent: Agent): boolean {
  return agent.status !== 'paused' && agent.status !== 'retired';
}

/**
 * Says whether an agent can be woken.
 *
 * @param agent - The agent.
 * @returns True unless it is retired.
 */
export function canWake(agent: Agent): boolean {
  return agent.status !== 'retired';
}

/**
 * Runs agent actions against the agents API, applying each change before the server
 * answers and refreshing the agents, tree, spend and latest actions after it does.
 *
 * @param query - The shared agents query the screen reads.
 * @returns The agents with pending changes applied, and the actions.
 */
export function useAgentActions(query: ApiQueryResult<AgentList>): AgentActions {
  const { agents: api } = useApis();
  const toast = useToast();
  const [overrides, setOverrides] = useState<Overrides>({});
  const [busy, setBusy] = useState<ReadonlySet<string>>(() => new Set());
  const refetch = useRef(query.refetch);

  useEffect(() => {
    refetch.current = query.refetch;
  });

  const agents = useMemo(
    () => (query.data?.agents ?? []).map((agent) => ({ ...agent, ...overrides[agent.agent_id] })),
    [query.data, overrides],
  );

  const run = useCallback(
    async (
      agent: Agent,
      optimistic: Partial<Agent>,
      write: () => Promise<unknown>,
      done: string,
    ): Promise<boolean> => {
      const id = agent.agent_id;
      setBusy((current) => new Set(current).add(id));
      setOverrides((current) => ({ ...current, [id]: optimistic }));
      try {
        await write();
        await refetch.current();
        toast.show(done);
        return true;
      } catch (error) {
        toast.error(describeError(error, `Could not update ${agent.name}.`));
        return false;
      } finally {
        setOverrides((current) => without(current, id));
        setBusy((current) => new Set([...current].filter((entry) => entry !== id)));
        invalidateQueries([queryKeys.tree, queryKeys.spend, queryKeys.latestAudit]);
      }
    },
    [toast],
  );

  const pause = useCallback(
    (agent: Agent) =>
      run(
        agent,
        { status: 'paused', paused_by: 'operator' },
        () => api.pause(agent.agent_id),
        `Paused ${agent.name}.`,
      ),
    [api, run],
  );

  const resume = useCallback(
    (agent: Agent) =>
      run(
        agent,
        { status: 'dormant', paused_by: null },
        () => api.resume(agent.agent_id),
        `Resumed ${agent.name}.`,
      ),
    [api, run],
  );

  const wake = useCallback(
    (agent: Agent, note: string) =>
      run(
        agent,
        { pending_events: agent.pending_events + 1 },
        () => api.wake(agent.agent_id, note.trim()),
        `Queued a wake for ${agent.name}.`,
      ),
    [api, run],
  );

  return { agents, busy, pause, resume, wake };
}

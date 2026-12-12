/**
 * Polls the agent list and today's spend on a fixed interval.
 */

import { useCallback, useEffect, useRef, useState } from 'react';

import type { AuditEntry } from '../../api/audit';
import type { AgentList, AgentsApi, SpendSummary } from '../../api/agents';

/** How often the screen re-reads the API, in milliseconds. */
export const POLL_INTERVAL_MS = 5000;

/** What the screen knows from its last reads. */
export interface AgentsData {
  /** The last agent list read, or null before the first one arrives. */
  agents: AgentList | null;
  /** The last spend read, or null before the first one arrives. */
  spend: SpendSummary | null;
  /** Each agent's most recent recorded action, by agent ID; empty when unread. */
  latest: ReadonlyMap<string, AuditEntry>;
  /** Why the last read failed, or null when it succeeded. */
  error: string | null;
  /** Re-reads both endpoints now. */
  refresh: () => Promise<void>;
}

/**
 * Reads the agent list and spend, then again every interval until unmounted.
 *
 * @param api - The agents API client.
 * @param intervalMs - The polling interval.
 * @returns The latest data and a way to refresh it.
 */
export function useAgentsData(api: AgentsApi, intervalMs: number = POLL_INTERVAL_MS): AgentsData {
  const [agents, setAgents] = useState<AgentList | null>(null);
  const [spend, setSpend] = useState<SpendSummary | null>(null);
  const [latest, setLatest] = useState<ReadonlyMap<string, AuditEntry>>(new Map());
  const [error, setError] = useState<string | null>(null);
  const mounted = useRef(true);

  const refresh = useCallback(async (): Promise<void> => {
    try {
      const [nextAgents, nextSpend, nextLatest] = await Promise.all([
        api.listAgents(),
        api.getSpend(),
        api.latestActions().catch(() => null),
      ]);
      if (mounted.current) {
        setAgents(nextAgents);
        setSpend(nextSpend);
        if (nextLatest !== null) {
          setLatest(new Map(nextLatest.entries.map((entry) => [entry.agent_id, entry])));
        }
        setError(null);
      }
    } catch (failure: unknown) {
      if (mounted.current) {
        setError(failure instanceof Error ? failure.message : 'The agents could not be read.');
      }
    }
  }, [api]);

  useEffect(() => {
    mounted.current = true;
    void refresh();
    const timer = setInterval(() => {
      void refresh();
    }, intervalMs);
    return () => {
      mounted.current = false;
      clearInterval(timer);
    };
  }, [refresh, intervalMs]);

  return { agents, spend, latest, error, refresh };
}

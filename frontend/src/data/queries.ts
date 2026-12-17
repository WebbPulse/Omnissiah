/**
 * The shared polled queries. Each reads one endpoint under a fixed cache key,
 * so the sidebar, the palette and a page reading the same data share one poll.
 */

import type { AgentList, SpendSummary } from '../api/agents';
import type { AuditLatest } from '../api/audit';
import type { BudgetsView } from '../api/budgets';
import type { ChatThread, SmeNode } from '../api/chat';
import type { ConstraintsView } from '../api/constraints';
import type { Health } from '../api/contract';
import type { MergeHaltsView } from '../api/mergeHalts';
import type { ScopeListing } from '../api/scopes';
import { useApiQuery, type ApiQueryResult } from './apiQuery';
import { useApis } from './apis';
import { queryKeys } from './queryKeys';

/** Poll intervals in milliseconds, by query. */
export const POLL_MS = {
  agents: 5_000,
  tree: 15_000,
  scopes: 30_000,
  budgets: 30_000,
  spend: 10_000,
  constraints: 30_000,
  mergeHalts: 30_000,
  threads: 15_000,
  health: 15_000,
  latestAudit: 10_000,
} as const;

/** Options every shared query takes. */
export interface SharedQueryOptions {
  /** Whether the query runs; true by default. */
  enabled?: boolean;
}

/**
 * Every agent, with the kill switch state.
 *
 * @param options - Whether the query runs.
 * @returns The polled result.
 */
export function useAgentsQuery(options: SharedQueryOptions = {}): ApiQueryResult<AgentList> {
  const { agents } = useApis();
  return useApiQuery(() => agents.listAgents(), {
    key: queryKeys.agents,
    intervalMs: POLL_MS.agents,
    ...options,
  });
}

/**
 * The SME tree under the root agent.
 *
 * @param options - Whether the query runs.
 * @returns The polled result.
 */
export function useTreeQuery(options: SharedQueryOptions = {}): ApiQueryResult<SmeNode> {
  const { chat } = useApis();
  return useApiQuery(() => chat.getTree(), {
    key: queryKeys.tree,
    intervalMs: POLL_MS.tree,
    ...options,
  });
}

/**
 * Every scope and the ad hoc agents.
 *
 * @param options - Whether the query runs.
 * @returns The polled result.
 */
export function useScopesQuery(options: SharedQueryOptions = {}): ApiQueryResult<ScopeListing> {
  const { scopes } = useApis();
  return useApiQuery(() => scopes.listScopes(), {
    key: queryKeys.scopes,
    intervalMs: POLL_MS.scopes,
    ...options,
  });
}

/**
 * The global ceiling and every scope's budget.
 *
 * @param options - Whether the query runs.
 * @returns The polled result.
 */
export function useBudgetsQuery(options: SharedQueryOptions = {}): ApiQueryResult<BudgetsView> {
  const { budgets } = useApis();
  return useApiQuery(() => budgets.getBudgets(), {
    key: queryKeys.budgets,
    intervalMs: POLL_MS.budgets,
    ...options,
  });
}

/**
 * Today's spend against the global cap, per agent.
 *
 * @param options - Whether the query runs.
 * @returns The polled result.
 */
export function useSpendQuery(options: SharedQueryOptions = {}): ApiQueryResult<SpendSummary> {
  const { agents } = useApis();
  return useApiQuery(() => agents.getSpend(), {
    key: queryKeys.spend,
    intervalMs: POLL_MS.spend,
    ...options,
  });
}

/**
 * The recorded constraints and whether the person may change them.
 *
 * @param options - Whether the query runs.
 * @returns The polled result.
 */
export function useConstraintsQuery(
  options: SharedQueryOptions = {},
): ApiQueryResult<ConstraintsView> {
  const { constraints } = useApis();
  return useApiQuery(() => constraints.getConstraints(), {
    key: queryKeys.constraints,
    intervalMs: POLL_MS.constraints,
    ...options,
  });
}

/**
 * Every repository where merging stopped.
 *
 * @param options - Whether the query runs.
 * @returns The polled result.
 */
export function useMergeHaltsQuery(
  options: SharedQueryOptions = {},
): ApiQueryResult<MergeHaltsView> {
  const { mergeHalts } = useApis();
  return useApiQuery(() => mergeHalts.listMergeHalts(), {
    key: queryKeys.mergeHalts,
    intervalMs: POLL_MS.mergeHalts,
    ...options,
  });
}

/**
 * The chat threads, newest first.
 *
 * @param options - Whether the query runs.
 * @returns The polled result.
 */
export function useThreadsQuery(
  options: SharedQueryOptions = {},
): ApiQueryResult<readonly ChatThread[]> {
  const { chat } = useApis();
  return useApiQuery(() => chat.listThreads(), {
    key: queryKeys.threads,
    intervalMs: POLL_MS.threads,
    ...options,
  });
}

/**
 * Whether the local server answers.
 *
 * @param options - Whether the query runs.
 * @returns The polled result.
 */
export function useHealthQuery(options: SharedQueryOptions = {}): ApiQueryResult<Health> {
  const { client } = useApis();
  return useApiQuery(() => client.getHealth(), {
    key: queryKeys.health,
    intervalMs: POLL_MS.health,
    ...options,
  });
}

/**
 * Each agent's most recent recorded action.
 *
 * @param options - Whether the query runs.
 * @returns The polled result.
 */
export function useLatestAuditQuery(options: SharedQueryOptions = {}): ApiQueryResult<AuditLatest> {
  const { audit } = useApis();
  return useApiQuery(() => audit.latestAudit(), {
    key: queryKeys.latestAudit,
    intervalMs: POLL_MS.latestAudit,
    ...options,
  });
}

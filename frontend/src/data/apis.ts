/**
 * The API clients the app talks through, built once per API root and shared
 * through context. Features read them with {@link useApis} instead of
 * building their own, so tests can swap in fakes through `ApiProvider` and
 * every request passes the 401 check.
 */

import { createContext, useContext } from 'react';

import { createAgentsApi, type AgentsApi } from '../api/agents';
import { createAuditApi, type AuditApi } from '../api/audit';
import { createBudgetsApi, type BudgetsApi } from '../api/budgets';
import { createChatApi, type ChatApi } from '../api/chat';
import { createApiClient, type OmnissiahApi } from '../api/client';
import { createConstraintsApi, type ConstraintsApi } from '../api/constraints';
import { createMergeHaltsApi, type MergeHaltsApi } from '../api/mergeHalts';
import { createScopesApi, type ScopesApi } from '../api/scopes';
import { loadOmnissiahConfig, type OmnissiahConfig } from '../config';
import { sessionFetch, type FetchLike } from './session';

/** Every API client, one per area. */
export interface Apis {
  /** Health and the scope summary. */
  client: OmnissiahApi;
  /** Agents, spend, wake, pause and resume. */
  agents: AgentsApi;
  /** The audit log. */
  audit: AuditApi;
  /** Budgets and the global ceiling. */
  budgets: BudgetsApi;
  /** Chat threads, messages, the SME tree and the event stream. */
  chat: ChatApi;
  /** Cross-area constraints. */
  constraints: ConstraintsApi;
  /** Repositories where merging stopped. */
  mergeHalts: MergeHaltsApi;
  /** Scopes and their directives. */
  scopes: ScopesApi;
}

/**
 * Builds every API client over one API root.
 *
 * @param baseUrl - The API root, such as `/api`.
 * @param fetch - The fetch to call; the session-checked global fetch by default.
 * @returns The clients.
 */
export function createApis(baseUrl: string, fetch: FetchLike = sessionFetch): Apis {
  const options = { baseUrl, fetch };
  return {
    client: createApiClient(options),
    agents: createAgentsApi(options),
    audit: createAuditApi(options),
    budgets: createBudgetsApi(options),
    chat: createChatApi(options),
    constraints: createConstraintsApi(options),
    mergeHalts: createMergeHaltsApi(options),
    scopes: createScopesApi(options),
  };
}

let defaultConfig: OmnissiahConfig | null = null;
let defaultApis: Apis | null = null;

/**
 * The configuration read from the build's environment, read once.
 *
 * @returns The configuration.
 * @throws {@link ConfigError} When the environment is malformed.
 */
export function defaultAppConfig(): OmnissiahConfig {
  defaultConfig ??= loadOmnissiahConfig(import.meta.env);
  return defaultConfig;
}

/**
 * The clients over the configured API root, built once.
 *
 * @returns The clients.
 */
function fallbackApis(): Apis {
  defaultApis ??= createApis(defaultAppConfig().apiBaseUrl);
  return defaultApis;
}

/** Holds the clients `ApiProvider` supplies; null outside one. */
export const ApisContext = createContext<Apis | null>(null);

/** Holds the configuration `ApiProvider` supplies; null outside one. */
export const AppConfigContext = createContext<OmnissiahConfig | null>(null);

/**
 * The API clients from the nearest `ApiProvider`, or clients over the
 * configured API root when there is none.
 *
 * @returns The clients.
 */
export function useApis(): Apis {
  return useContext(ApisContext) ?? fallbackApis();
}

/**
 * The configuration from the nearest `ApiProvider`, or the build's own.
 *
 * @returns The configuration.
 */
export function useAppConfig(): OmnissiahConfig {
  return useContext(AppConfigContext) ?? defaultAppConfig();
}

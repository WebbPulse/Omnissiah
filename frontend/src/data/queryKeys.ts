/**
 * The cache keys of the shared queries. A mutation invalidates by these keys
 * (`invalidateQueries` from the vendored api-client, or the keys passed to
 * `useMutationWithRefetch`) so every view reading the same data refreshes.
 */

/** One key per shared query. */
export const queryKeys = {
  agents: ['omnissiah', 'agents'],
  tree: ['omnissiah', 'tree'],
  scopes: ['omnissiah', 'scopes'],
  budgets: ['omnissiah', 'budgets'],
  spend: ['omnissiah', 'spend'],
  constraints: ['omnissiah', 'constraints'],
  mergeHalts: ['omnissiah', 'merge-halts'],
  threads: ['omnissiah', 'threads'],
  health: ['omnissiah', 'health'],
  latestAudit: ['omnissiah', 'audit', 'latest'],
} as const;

/** The name of one shared query. */
export type QueryName = keyof typeof queryKeys;

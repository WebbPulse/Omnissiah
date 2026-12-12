/**
 * Lays the SME tree and the agent list out as the rows of the agents tree view, and
 * filters agents by the page's query.
 */

import type { Agent } from '../../api/agents';
import type { SmeKind, SmeNode, SmeState } from '../../api/chat';
import { treeKind } from './format';

/** One row of the agents tree. */
export interface TreeRow {
  /** Unique across the rows: the node's ID, or the agent's for an agent outside the tree. */
  key: string;
  /** The row's level, from 1 at the top. */
  level: number;
  /** The name shown. */
  name: string;
  /** The kind, for its icon. */
  kind: SmeKind;
  /** The agent serving the row, or null for a node no listed agent serves. */
  agent: Agent | null;
  /** The node's state in the tree, or null for an agent outside the tree. */
  state: SmeState | null;
  /** Why the node is paused or killed, when the tree says. */
  stateReason: string | null;
  /** The parent row's key, or null at the top. */
  parent: string | null;
  /** Whether rows sit below this one. */
  hasChildren: boolean;
}

/** The agents page's filters. */
export interface AgentFilters {
  /** Only agents with this status, or null for any. */
  status: string | null;
  /** Only agents of this kind, or null for any. */
  kind: string | null;
  /** Text the name or ID must contain, or empty for any. */
  q: string;
}

/**
 * Whether any filter is set.
 *
 * @param filters - The filters.
 * @returns True when one narrows the list.
 */
export function isFiltering(filters: AgentFilters): boolean {
  return filters.status !== null || filters.kind !== null || filters.q.trim() !== '';
}

/**
 * Whether an agent passes the filters.
 *
 * @param agent - The agent.
 * @param filters - The filters.
 * @returns True when it should be listed.
 */
export function matchesFilters(agent: Agent, filters: AgentFilters): boolean {
  if (filters.status !== null && agent.status !== filters.status) {
    return false;
  }
  if (filters.kind !== null && agent.kind !== filters.kind) {
    return false;
  }
  const q = filters.q.trim().toLowerCase();
  return (
    q === '' ||
    agent.name.toLowerCase().includes(q) ||
    agent.agent_id.toLowerCase().includes(q) ||
    agent.scope_ids.some((scope) => scope.toLowerCase().includes(q))
  );
}

/**
 * Finds the agent serving a tree node: the one the node names, else the one whose scopes
 * include the node, else the workspace agent for the root.
 *
 * @param node - The node.
 * @param byId - Agents by agent ID.
 * @param byScope - Agents by scope ID.
 * @param workspace - The workspace agent, if listed.
 * @returns The agent, or null.
 */
function agentFor(
  node: SmeNode,
  byId: ReadonlyMap<string, Agent>,
  byScope: ReadonlyMap<string, Agent>,
  workspace: Agent | undefined,
): Agent | null {
  const named = node.agent_id === null ? undefined : byId.get(node.agent_id);
  return named ?? byScope.get(node.id) ?? (node.kind === 'root' ? (workspace ?? null) : null);
}

/**
 * Lays out the agents as tree rows. Nodes come in tree order with their serving agent;
 * agents the tree does not place follow at the top level. While filtering, a node stays
 * when its agent passes or when any node below it does.
 *
 * @param tree - The SME tree, or null to list the agents flat.
 * @param agents - Every agent.
 * @param filters - The page's filters.
 * @returns The rows, parents before their children.
 */
export function buildTreeRows(
  tree: SmeNode | null,
  agents: readonly Agent[],
  filters: AgentFilters,
): TreeRow[] {
  const filtering = isFiltering(filters);
  const byId = new Map(agents.map((agent) => [agent.agent_id, agent] as const));
  const byScope = new Map<string, Agent>();
  for (const agent of agents) {
    for (const scope of agent.scope_ids) {
      byScope.set(scope, agent);
    }
  }
  const workspace = agents.find((agent) => agent.kind === 'workspace');
  const placed = new Set<string>();
  const rows: TreeRow[] = [];

  const visit = (node: SmeNode, level: number, parent: string | null): boolean => {
    const agent = agentFor(node, byId, byScope, workspace);
    if (agent !== null) {
      placed.add(agent.agent_id);
    }
    const row: TreeRow = {
      key: node.id,
      level,
      name: agent?.name ?? node.name,
      kind: node.kind,
      agent,
      state: node.state,
      stateReason: node.state_reason,
      parent,
      hasChildren: false,
    };
    const index = rows.length;
    rows.push(row);
    let kept = false;
    for (const child of node.children) {
      kept = visit(child, level + 1, node.id) || kept;
    }
    const self = !filtering || (agent !== null && matchesFilters(agent, filters));
    if (!self && !kept) {
      rows.length = index;
      return false;
    }
    row.hasChildren = rows.length > index + 1;
    return true;
  };

  if (tree !== null) {
    visit(tree, 1, null);
  }
  for (const agent of agents) {
    if (placed.has(agent.agent_id) || !matchesFilters(agent, filters)) {
      continue;
    }
    rows.push({
      key: agent.agent_id,
      level: 1,
      name: agent.name,
      kind: treeKind(agent.kind),
      agent,
      state: null,
      stateReason: null,
      parent: null,
      hasChildren: false,
    });
  }
  return rows;
}

/**
 * Hides the rows below collapsed rows.
 *
 * @param rows - Every row, parents before their children.
 * @param collapsed - The keys of collapsed rows.
 * @returns The rows still shown.
 */
export function visibleRows(rows: readonly TreeRow[], collapsed: ReadonlySet<string>): TreeRow[] {
  const shown: TreeRow[] = [];
  let hideBelow: number | null = null;
  for (const row of rows) {
    if (hideBelow !== null && row.level > hideBelow) {
      continue;
    }
    hideBelow = collapsed.has(row.key) ? row.level : null;
    shown.push(row);
  }
  return shown;
}

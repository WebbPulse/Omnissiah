/**
 * Lays the SME tree, the agent list and each SME's subagents out as the rows of the
 * agents tree and table views, and filters agents and subagents by the page's query.
 */

import type { Agent, Subagent } from '../../api/agents';
import type { SmeKind, SmeNode, SmeState } from '../../api/chat';
import { treeKind } from './format';

/** The kind filter value that selects subagents. */
export const SUBAGENT_KIND = 'subagent';

/** What every row of the agents tree has. */
interface TreeRowBase {
  /** Unique across the rows. */
  key: string;
  /** The row's level, from 1 at the top. */
  level: number;
  /** The name shown, which is also the row's accessible name. */
  name: string;
  /** The parent row's key, or null at the top. */
  parent: string | null;
  /** Whether rows sit below this one. */
  hasChildren: boolean;
  /** Whether the row starts expanded, before the user toggles it. */
  defaultOpen: boolean;
}

/** A row for a node of the SME tree, or for an agent the tree does not place. */
export interface SmeTreeRow extends TreeRowBase {
  /** Marks an SME row. */
  type: 'sme';
  /** The kind, for its icon. */
  kind: SmeKind;
  /** The agent serving the row, or null for a node no listed agent serves. */
  agent: Agent | null;
  /** The node's state in the tree, or null for an agent outside the tree. */
  state: SmeState | null;
  /** Why the node is paused or killed, when the tree says. */
  stateReason: string | null;
}

/** A row for one subagent, below the SME that spawned it. */
export interface SubagentTreeRow extends TreeRowBase {
  /** Marks a subagent row. */
  type: 'subagent';
  /** The subagent. */
  subagent: Subagent;
  /** The SME that spawned it. */
  agent: Agent;
}

/** A row gathering an SME's finished and failed subagents, collapsed until opened. */
export interface FinishedTreeRow extends TreeRowBase {
  /** Marks the finished subagents' row. */
  type: 'finished';
  /** The SME that spawned them. */
  agent: Agent;
  /** How many finished. */
  finished: number;
  /** How many failed. */
  failed: number;
}

/** One row of the agents tree. */
export type TreeRow = SmeTreeRow | SubagentTreeRow | FinishedTreeRow;

/** One row of the agents table: an SME, or a subagent with the SME that spawned it. */
export type ListRow =
  | { type: 'sme'; key: string; agent: Agent }
  | { type: 'subagent'; key: string; agent: Agent; subagent: Subagent };

/** The agents page's filters. */
export interface AgentFilters {
  /** Only agents with this status, or subagents in this state, or null for any. */
  status: string | null;
  /** Only agents of this kind, or subagents for {@link SUBAGENT_KIND}, or null for any. */
  kind: string | null;
  /** Text the name, ID, scope, issue or branch must contain, or empty for any. */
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
 * Whether a subagent passes the filters: its state, the subagent kind, and its name,
 * issue or branch.
 *
 * @param subagent - The subagent.
 * @param filters - The filters.
 * @returns True when it should be listed.
 */
export function subagentMatches(subagent: Subagent, filters: AgentFilters): boolean {
  if (filters.status !== null && subagent.state !== filters.status) {
    return false;
  }
  if (filters.kind !== null && filters.kind !== SUBAGENT_KIND) {
    return false;
  }
  const q = filters.q.trim().toLowerCase();
  return (
    q === '' ||
    [subagent.name, subagent.issue, subagent.branch].some(
      (value) => value !== null && value.toLowerCase().includes(q),
    )
  );
}

/**
 * Whether a subagent has stopped working, finished or failed.
 *
 * @param subagent - The subagent.
 * @returns True once it is done.
 */
function isDone(subagent: Subagent): boolean {
  return subagent.state === 'finished' || subagent.state === 'failed';
}

/**
 * The key a subagent's rows go by, unique across the swarm.
 *
 * @param agent - The SME that spawned it.
 * @param subagent - The subagent.
 * @returns The key.
 */
export function subagentKey(agent: Agent, subagent: Subagent): string {
  return `${agent.agent_id}/subagent/${subagent.repo}/${subagent.name}`;
}

/**
 * Names the row gathering an SME's finished and failed subagents.
 *
 * @param finished - How many finished.
 * @param failed - How many failed.
 * @returns The name, such as `2 finished` or `2 finished, 1 failed`.
 */
function finishedLabel(finished: number, failed: number): string {
  if (failed === 0) {
    return `${finished} finished`;
  }
  return finished === 0 ? `${failed} failed` : `${finished} finished, ${failed} failed`;
}

/**
 * Lays out an SME's subagents below its row: the queued and running ones each on a row,
 * then one row gathering the finished and failed ones, which holds them collapsed.
 *
 * @param agent - The SME.
 * @param parent - The SME row's key.
 * @param level - The level the rows sit at.
 * @param filters - The page's filters.
 * @returns The rows, parents before their children.
 */
function subagentRows(
  agent: Agent,
  parent: string,
  level: number,
  filters: AgentFilters,
): TreeRow[] {
  const filtering = isFiltering(filters);
  const listed = agent.subagents.filter(
    (subagent) => !filtering || subagentMatches(subagent, filters),
  );
  const row = (subagent: Subagent, at: number, under: string): SubagentTreeRow => ({
    type: 'subagent',
    key: subagentKey(agent, subagent),
    level: at,
    name: subagent.name,
    parent: under,
    hasChildren: false,
    defaultOpen: false,
    subagent,
    agent,
  });
  const rows: TreeRow[] = listed
    .filter((subagent) => !isDone(subagent))
    .map((subagent) => row(subagent, level, parent));
  const done = listed.filter(isDone);
  if (done.length > 0) {
    const key = `${agent.agent_id}/finished`;
    const failed = done.filter((subagent) => subagent.state === 'failed').length;
    const finished = done.length - failed;
    rows.push({
      type: 'finished',
      key,
      level,
      name: finishedLabel(finished, failed),
      parent,
      hasChildren: true,
      defaultOpen: filtering,
      agent,
      finished,
      failed,
    });
    rows.push(...done.map((subagent) => row(subagent, level + 1, key)));
  }
  return rows;
}

/**
 * Whether any of an SME's subagents is queued or running.
 *
 * @param agent - The SME.
 * @returns True while one is at work.
 */
function hasActiveSubagents(agent: Agent): boolean {
  return agent.subagents.some((subagent) => !isDone(subagent));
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
 * Lays out the agents as tree rows. Nodes come in tree order with their serving agent,
 * each followed by that agent's subagents, then by its child nodes; agents the tree does
 * not place follow at the top level. While filtering, a row stays when it passes or when
 * any row below it does, and every row starts expanded. Otherwise an SME row starts
 * expanded when it has child nodes or a queued or running subagent.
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
    const first = agent !== null && !placed.has(agent.agent_id);
    if (agent !== null) {
      placed.add(agent.agent_id);
    }
    const row: SmeTreeRow = {
      type: 'sme',
      key: node.id,
      level,
      name: agent?.name ?? node.name,
      parent,
      hasChildren: false,
      defaultOpen: true,
      kind: node.kind,
      agent,
      state: node.state,
      stateReason: node.state_reason,
    };
    const index = rows.length;
    rows.push(row);
    if (agent !== null && first) {
      rows.push(...subagentRows(agent, node.id, level + 1, filters));
    }
    const subagentsKept = rows.length > index + 1;
    let nodesKept = false;
    for (const child of node.children) {
      nodesKept = visit(child, level + 1, node.id) || nodesKept;
    }
    const self = !filtering || (agent !== null && matchesFilters(agent, filters));
    if (!self && !subagentsKept && !nodesKept) {
      rows.length = index;
      return false;
    }
    row.hasChildren = rows.length > index + 1;
    row.defaultOpen =
      filtering || nodesKept || (first && agent !== null && hasActiveSubagents(agent));
    return true;
  };

  if (tree !== null) {
    visit(tree, 1, null);
  }
  for (const agent of agents) {
    if (placed.has(agent.agent_id)) {
      continue;
    }
    const below = subagentRows(agent, agent.agent_id, 2, filters);
    if (!matchesFilters(agent, filters) && below.length === 0) {
      continue;
    }
    rows.push({
      type: 'sme',
      key: agent.agent_id,
      level: 1,
      name: agent.name,
      parent: null,
      hasChildren: below.length > 0,
      defaultOpen: filtering || hasActiveSubagents(agent),
      kind: treeKind(agent.kind),
      agent,
      state: null,
      stateReason: null,
    });
    rows.push(...below);
  }
  return rows;
}

/**
 * Lists the agents and their subagents as table rows, each SME and each subagent that
 * passes the filters on its own row.
 *
 * @param agents - Every agent.
 * @param filters - The page's filters.
 * @returns The rows, each SME followed by its subagents.
 */
export function listRows(agents: readonly Agent[], filters: AgentFilters): ListRow[] {
  const rows: ListRow[] = [];
  for (const agent of agents) {
    if (matchesFilters(agent, filters)) {
      rows.push({ type: 'sme', key: agent.agent_id, agent });
    }
    for (const subagent of agent.subagents) {
      if (subagentMatches(subagent, filters)) {
        rows.push({ type: 'subagent', key: subagentKey(agent, subagent), agent, subagent });
      }
    }
  }
  return rows;
}

/**
 * The keys of the rows that start collapsed, before the user toggles any.
 *
 * @param rows - Every row.
 * @param toggled - Whether each row the user toggled is open, by key.
 * @returns The keys of the collapsed rows.
 */
export function collapsedKeys(
  rows: readonly TreeRow[],
  toggled: ReadonlyMap<string, boolean>,
): Set<string> {
  return new Set(
    rows
      .filter((row) => row.hasChildren && !(toggled.get(row.key) ?? row.defaultOpen))
      .map((row) => row.key),
  );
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

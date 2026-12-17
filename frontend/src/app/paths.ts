/**
 * Every URL the UI links to, built in one place. Features never write a path
 * string themselves: they call a builder here, so a route can move without a
 * hunt through the code. Ids are percent-encoded and empty query values are
 * left out, so every built URL is canonical.
 */

/** The audit outcomes the activity view filters on. */
export type ActivityOutcome = 'done' | 'denied' | 'failed' | 'shadowed';

/** Tabs on an agent's detail page. */
export type AgentTab = 'overview' | 'activity';

/** Views of the agents page. */
export type AgentsView = 'tree' | 'table';

/** Which constraints the constraints page lists. */
export type ConstraintsState = 'active' | 'lifted' | 'all';

/** Filters on the activity view, each one optional. */
export interface ActivityQuery {
  /** Only this agent's actions. */
  agent?: string;
  /** Only actions on this issue. */
  issue?: string;
  /** Only actions in this turn. */
  turn?: string;
  /** Only actions with this outcome. */
  outcome?: ActivityOutcome;
  /** Only actions older than this sequence number. */
  before?: number;
  /** The entry whose drawer is open. */
  entry?: number;
}

/** Filters on the agents page, each one optional. */
export interface AgentsQuery {
  /** Tree or table; the tree is the default and is left out of the URL. */
  view?: AgentsView;
  /** Only agents with this status. */
  status?: string;
  /** Only agents of this kind. */
  kind?: string;
  /** A free-text search. */
  q?: string;
}

/** Filters on the scopes page, each one optional. */
export interface ScopesQuery {
  /** Only scopes on this tracker. */
  tracker?: string;
  /** A free-text search. */
  q?: string;
}

/** Options for a chat link. */
export interface ChatOptions {
  /** A turn to scroll to and highlight. */
  turn?: string;
  /** Opens the delegation inspector. */
  inspect?: boolean;
}

type QueryValue = string | number | boolean | null | undefined;

/**
 * Joins a path and a query string, dropping empty and false values.
 *
 * @param path - The path, already encoded.
 * @param query - The query values, in the order they should appear.
 * @returns The path with its query string, if any.
 */
export function withQuery(path: string, query: Readonly<Record<string, QueryValue>>): string {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value === undefined || value === null || value === false || value === '') {
      continue;
    }
    params.set(key, value === true ? '1' : String(value));
  }
  const search = params.toString();
  return search === '' ? path : `${path}?${search}`;
}

/**
 * Percent-encodes one path segment.
 *
 * @param id - The raw id.
 * @returns The encoded segment.
 */
function segment(id: string): string {
  return encodeURIComponent(id);
}

/**
 * The element ID a subagent's row carries on its SME's page, which links to it point at.
 *
 * @param repo - The subagent's repository, as `owner/name`.
 * @param name - The subagent's name.
 * @returns The ID, percent-encoded so it can sit in a URL fragment as it is.
 */
export function subagentAnchor(repo: string, name: string): string {
  return `subagent-${encodeURIComponent(`${repo}/${name}`)}`;
}

/** The path builders, one per route. */
export const paths = {
  /**
   * A conversation, or the new-conversation view without an id.
   *
   * @param threadId - The thread to open, or undefined or null for a new one.
   * @param options - A turn to highlight and whether the inspector is open.
   * @returns The path.
   */
  chat(threadId?: string | null, options: ChatOptions = {}): string {
    const base =
      threadId === undefined || threadId === null ? '/chat' : `/chat/${segment(threadId)}`;
    return withQuery(base, { turn: options.turn, inspect: options.inspect });
  },
  /**
   * The control room.
   *
   * @returns The path.
   */
  overview(): string {
    return '/overview';
  },
  /**
   * The agents page.
   *
   * @param query - Its filters.
   * @returns The path.
   */
  agents(query: AgentsQuery = {}): string {
    return withQuery('/agents', {
      view: query.view === 'tree' ? undefined : query.view,
      status: query.status,
      kind: query.kind,
      q: query.q,
    });
  },
  /**
   * One agent's detail page.
   *
   * @param agentId - The agent.
   * @param tab - The tab; the overview is the default and is left out.
   * @returns The path.
   */
  agent(agentId: string, tab?: AgentTab): string {
    return withQuery(`/agents/${segment(agentId)}`, {
      tab: tab === 'overview' ? undefined : tab,
    });
  },
  /**
   * A subagent's row on the detail page of the SME that spawned it.
   *
   * @param agentId - The SME.
   * @param repo - The subagent's repository, as `owner/name`.
   * @param name - The subagent's name.
   * @returns The path, with the row's anchor as its fragment.
   */
  subagent(agentId: string, repo: string, name: string): string {
    return `/agents/${segment(agentId)}#${subagentAnchor(repo, name)}`;
  },
  /**
   * The activity log.
   *
   * @param query - Its filters.
   * @returns The path.
   */
  activity(query: ActivityQuery = {}): string {
    return withQuery('/activity', {
      agent: query.agent?.trim(),
      issue: query.issue?.trim(),
      turn: query.turn?.trim(),
      outcome: query.outcome,
      before: query.before,
      entry: query.entry,
    });
  },
  /**
   * The scopes page.
   *
   * @param query - Its filters.
   * @returns The path.
   */
  scopes(query: ScopesQuery = {}): string {
    return withQuery('/scopes', { tracker: query.tracker, q: query.q });
  },
  /**
   * One scope's detail page.
   *
   * @param scopeId - The scope.
   * @returns The path.
   */
  scope(scopeId: string): string {
    return `/scopes/${segment(scopeId)}`;
  },
  /**
   * The budgets page.
   *
   * @param edit - A scope id or `global` to open its editor.
   * @returns The path.
   */
  budgets(edit?: string): string {
    return withQuery('/budgets', { edit });
  },
  /**
   * The constraints page.
   *
   * @param state - Which constraints to list; active is the default and is left out.
   * @returns The path.
   */
  constraints(state?: ConstraintsState): string {
    return withQuery('/constraints', { state: state === 'active' ? undefined : state });
  },
  /**
   * The new-constraint form.
   *
   * @returns The path.
   */
  newConstraint(): string {
    return '/constraints/new';
  },
  /**
   * The settings page.
   *
   * @returns The path.
   */
  settings(): string {
    return '/settings';
  },
} as const;

/**
 * Links between the audit and agents screens, and the audit filters a URL carries.
 */

import type { AuditFilters } from '../../api/audit';

/** Filters that keep every action. */
export const NO_FILTERS: AuditFilters = { agent: '', issue: '', turn: '' };

/**
 * Reads the audit filters from a location's query string.
 *
 * @param search - The query string, with or without its leading `?`.
 * @returns The filters; a missing one is empty.
 */
export function filtersFromSearch(search: string): AuditFilters {
  const params = new URLSearchParams(search);
  return {
    agent: params.get('agent') ?? '',
    issue: params.get('issue') ?? '',
    turn: params.get('turn') ?? '',
  };
}

/**
 * Builds the audit screen's path for some filters, leaving out empty ones.
 *
 * @param filters - The filters to carry.
 * @returns The path, such as `/audit?agent=project-OMNI`.
 */
export function auditHref(filters: Partial<AuditFilters>): string {
  const params = new URLSearchParams();
  for (const key of ['agent', 'issue', 'turn'] as const) {
    const value = filters[key]?.trim() ?? '';
    if (value !== '') {
      params.set(key, value);
    }
  }
  const search = params.toString();
  return search === '' ? '/audit' : `/audit?${search}`;
}

/**
 * The element id of an agent's row on the agents screen.
 *
 * @param agentId - The SME.
 * @returns The id.
 */
export function agentRowId(agentId: string): string {
  return `agent-${agentId}`;
}

/**
 * Builds the link to an agent's row on the agents screen.
 *
 * @param agentId - The SME.
 * @returns The path with the row's fragment.
 */
export function agentHref(agentId: string): string {
  return `/agents#${encodeURIComponent(agentRowId(agentId))}`;
}

/**
 * Reads which agent a location's fragment points at, if any.
 *
 * @param hash - The fragment, such as `#agent-project-OMNI`.
 * @returns The agent ID, or null when the fragment names no agent row.
 */
export function agentFromHash(hash: string): string | null {
  const id = decodeURIComponent(hash.replace(/^#/, ''));
  return id.startsWith('agent-') && id.length > 'agent-'.length ? id.slice('agent-'.length) : null;
}

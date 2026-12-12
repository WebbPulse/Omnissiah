/**
 * The audit page: every agent's recorded actions, grouped by turn and filterable.
 */

import { useMemo, type ReactElement } from 'react';

import { loadOmnissiahConfig } from '../../config';
import { createAuditApi } from '../../api/audit';
import { AuditScreen } from './AuditScreen';
import { filtersFromSearch } from './links';
import './audit.css';

/**
 * Replaces the current history entry's path, so a reload keeps the filters.
 *
 * @param path - The audit path with its query string.
 */
function replacePath(path: string): void {
  window.history.replaceState(window.history.state, '', path);
}

/**
 * Renders the audit screen against the configured API, with the filters the URL carries.
 *
 * @returns The page.
 */
export default function AuditPage(): ReactElement {
  const api = useMemo(
    () => createAuditApi({ baseUrl: loadOmnissiahConfig(import.meta.env).apiBaseUrl }),
    [],
  );
  const initialFilters = useMemo(() => filtersFromSearch(window.location.search), []);
  return <AuditScreen api={api} initialFilters={initialFilters} onFiltersChange={replacePath} />;
}

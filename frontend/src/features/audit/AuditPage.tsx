/**
 * The activity page: every agent's recorded actions, grouped by turn and
 * filterable, with the filters kept in the query string.
 */

import { useCallback, useState, type ReactElement } from 'react';
import { useLocation, useSearchParams } from 'react-router-dom';

import { useApis } from '../../data/apis';
import { AuditScreen } from './AuditScreen';
import { filtersFromSearch } from './links';
import './audit.css';

/**
 * Renders the audit screen with the filters the URL carries.
 *
 * @returns The page.
 */
export default function AuditPage(): ReactElement {
  const { audit } = useApis();
  const location = useLocation();
  const [, setSearchParams] = useSearchParams();
  const [initialFilters] = useState(() => filtersFromSearch(location.search));
  const onFiltersChange = useCallback(
    (path: string) => {
      const start = path.indexOf('?');
      setSearchParams(new URLSearchParams(start < 0 ? '' : path.slice(start + 1)), {
        replace: true,
      });
    },
    [setSearchParams],
  );
  return (
    <AuditScreen api={audit} initialFilters={initialFilters} onFiltersChange={onFiltersChange} />
  );
}

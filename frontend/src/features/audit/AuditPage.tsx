/**
 * The activity page: every agent's recorded actions, newest first, with the filters
 * and the open entry kept in the query string.
 */

import type { ReactElement } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';

import { paths, type ActivityQuery } from '../../app/paths';
import { useBreadcrumbs } from '../../shell/shellSlots';
import { PageHeader } from '../../ui';
import { AuditLog } from './AuditLog';
import { parseActivityQuery } from './format';

const CRUMBS = [{ label: 'Activity' }];

/**
 * Renders the activity log with the filters the URL carries.
 *
 * @returns The page.
 */
export default function AuditPage(): ReactElement {
  const navigate = useNavigate();
  const [params] = useSearchParams();
  useBreadcrumbs(CRUMBS);
  const query = parseActivityQuery(params);
  const onQueryChange = (next: ActivityQuery): void => {
    void navigate(paths.activity(next));
  };
  return (
    <div className="flex h-full min-h-0 flex-col">
      <PageHeader title="Activity" description="Every action your agents recorded, newest first." />
      <AuditLog query={query} onQueryChange={onQueryChange} />
    </div>
  );
}

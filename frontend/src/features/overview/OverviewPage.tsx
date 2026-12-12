/**
 * The overview page: a summary of the fleet, today's spend and what needs the
 * person's attention, with links into each section.
 */

import type { ReactElement } from 'react';
import { Link } from 'react-router-dom';

import { paths } from '../../app/paths';
import { useAgentsQuery, useSpendQuery } from '../../data/queries';
import { Money, PageHeader, PageSkeleton, Panel, ProgressBar } from '../../ui';

/**
 * Renders the overview.
 *
 * @returns The page.
 */
export default function OverviewPage(): ReactElement {
  const agents = useAgentsQuery();
  const spend = useSpendQuery();
  const list = agents.data?.agents ?? [];
  const cap = spend.data?.cap.daily_budget_usd ?? null;
  return (
    <div className="mx-auto flex max-w-(--measure) flex-col gap-6 p-6">
      <PageHeader title="Overview" description="What your agents are doing today." />
      {agents.isLoading ? (
        <PageSkeleton rows={4} label="Loading the overview" />
      ) : (
        <div className="grid gap-4 md:grid-cols-2">
          <Panel title="Agents">
            <p className="text-2xl text-text">{list.length}</p>
            <Link to={paths.agents()} className="text-sm text-accent hover:underline">
              View every agent
            </Link>
          </Panel>
          <Panel title="Spend today">
            <p className="text-2xl text-text">
              <Money amount={spend.data?.spent_usd ?? 0} />
            </p>
            {cap === null ? (
              <p className="text-sm text-text-muted">No daily cap set.</p>
            ) : (
              <ProgressBar
                value={spend.data?.spent_usd ?? 0}
                max={cap}
                label="Spend against the daily cap"
              />
            )}
            <Link to={paths.budgets()} className="text-sm text-accent hover:underline">
              Manage budgets
            </Link>
          </Panel>
        </div>
      )}
    </div>
  );
}

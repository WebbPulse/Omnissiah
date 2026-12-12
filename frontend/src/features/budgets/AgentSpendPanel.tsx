/**
 * Today's spend per agent: what each SME has settled and what its running
 * turns still hold against the ceiling.
 */

import type { ReactElement } from 'react';
import { FiActivity } from 'react-icons/fi';
import { Link } from 'react-router-dom';

import type { AgentSpend, SpendSummary } from '../../api/agents';
import { paths } from '../../app/paths';
import type { ApiQueryResult } from '../../data/apiQuery';
import { Money, Panel } from '../../ui';
import { EmptyState, Table, type TableColumn } from '../../vendor/webbpulse-ui/src';
import { QueryBoundary } from '../scopes/QueryBoundary';

/** The spend table's columns. */
const SPEND_COLUMNS: readonly TableColumn<AgentSpend>[] = [
  {
    key: 'agent',
    header: 'Agent',
    sortable: true,
    sortValue: (row) => row.agent_id,
    cell: (row) => (
      <Link to={paths.agent(row.agent_id)} className="font-mono text-sm text-text hover:underline">
        {row.agent_id}
      </Link>
    ),
  },
  {
    key: 'spent',
    header: 'Spent',
    align: 'end',
    sortable: true,
    sortValue: (row) => row.spent_usd,
    cell: (row) => <Money amount={row.spent_usd} />,
  },
  {
    key: 'reserved',
    header: 'Held by running turns',
    align: 'end',
    sortable: true,
    sortValue: (row) => row.reserved_usd,
    cell: (row) => <Money amount={row.reserved_usd} />,
  },
];

/**
 * Totals what an agent spent and still holds today.
 *
 * @param row - The agent's spend.
 * @returns The total in US dollars.
 */
function total(row: AgentSpend): number {
  return row.spent_usd + row.reserved_usd;
}

/**
 * Orders the agents by what they spent and hold today, most first.
 *
 * @param spend - Today's spend.
 * @returns The agents, ordered.
 */
function bySpend(spend: SpendSummary): readonly AgentSpend[] {
  return [...spend.agents].sort((a, b) => total(b) - total(a));
}

/** Props for {@link AgentSpendPanel}. */
export interface AgentSpendPanelProps {
  /** The polled spend. */
  query: ApiQueryResult<SpendSummary>;
}

/**
 * Renders the per-agent spend.
 *
 * @param props - The polled spend.
 * @returns The panel.
 */
export function AgentSpendPanel({ query }: AgentSpendPanelProps): ReactElement {
  return (
    <Panel title="Spend by agent">
      <QueryBoundary query={query} noun="spend" rows={3}>
        {(spend) => (
          <Table
            label="Spend by agent"
            columns={SPEND_COLUMNS}
            rows={bySpend(spend)}
            rowKey={(row) => row.agent_id}
            emptyState={
              <EmptyState
                icon={<FiActivity aria-hidden className="size-5" />}
                title="No spend today"
                message="No agent has run a turn since the budget day began."
              />
            }
          />
        )}
      </QueryBoundary>
    </Panel>
  );
}

/**
 * The per-scope budgets table: each scope's daily budget, today's spend
 * against it, and the controls to edit or remove it.
 */

import type { ReactElement } from 'react';
import { FiDollarSign } from 'react-icons/fi';
import { Link } from 'react-router-dom';

import type { ScopeBudget } from '../../api/budgets';
import { paths } from '../../app/paths';
import { Money, Panel, ProgressBar } from '../../ui';
import { Badge, Button, EmptyState, Table, type TableColumn } from '../../vendor/webbpulse-ui/src';

/** Props for {@link ScopeBudgetsTable}. */
export interface ScopeBudgetsTableProps {
  /** Every manifest scope's budget, in manifest order. */
  scopes: readonly ScopeBudget[];
  /** The scopes with a write in flight. */
  pending: ReadonlySet<string>;
  /** Asks to remove a scope's budget. */
  onRemove: (scopeId: string) => void;
}

/**
 * Describes where a scope stands against its budget today.
 *
 * @param scope - The scope's budget.
 * @returns One line for the state column.
 */
function stateOf(scope: ScopeBudget): string {
  if (scope.daily_budget_usd === null) {
    return 'No budget of its own; only the global ceiling applies.';
  }
  if (!scope.enabled) {
    return 'Opted out; its budget is not enforced.';
  }
  if (scope.at_cap) {
    return 'At its budget: paused until the reset.';
  }
  return 'Under budget.';
}

/**
 * Builds the table's columns.
 *
 * @param props - The pending scopes and the remove handler.
 * @returns The columns.
 */
function budgetColumns({
  pending,
  onRemove,
}: Omit<ScopeBudgetsTableProps, 'scopes'>): readonly TableColumn<ScopeBudget>[] {
  return [
    {
      key: 'scope',
      header: 'Scope',
      sortable: true,
      sortValue: (scope) => scope.scope_id,
      cell: (scope) => (
        <div className="flex items-center gap-2">
          <Link
            to={paths.scope(scope.scope_id)}
            className="font-mono text-sm text-text hover:underline"
          >
            {scope.scope_id}
          </Link>
          {scope.enabled ? null : <Badge variant="neutral">Opted out</Badge>}
        </div>
      ),
    },
    {
      key: 'budget',
      header: 'Daily budget',
      align: 'end',
      sortable: true,
      sortValue: (scope) => scope.daily_budget_usd ?? -1,
      cell: (scope) =>
        scope.daily_budget_usd === null ? (
          <span className="text-text-faint">No budget</span>
        ) : (
          <Money amount={scope.daily_budget_usd} />
        ),
    },
    {
      key: 'spent',
      header: 'Spent',
      align: 'end',
      sortable: true,
      sortValue: (scope) => scope.spent_usd,
      cell: (scope) => <Money amount={scope.spent_usd} />,
    },
    {
      key: 'committed',
      header: 'Committed',
      align: 'end',
      sortable: true,
      sortValue: (scope) => scope.committed_usd,
      cell: (scope) => <Money amount={scope.committed_usd} />,
    },
    {
      key: 'remaining',
      header: 'Remaining',
      width: '12rem',
      cell: (scope) =>
        scope.daily_budget_usd === null || scope.remaining_usd === null ? (
          <span className="text-text-faint">None</span>
        ) : (
          <div className="flex flex-col gap-1">
            <Money amount={scope.remaining_usd} />
            <ProgressBar
              value={Math.min(scope.committed_usd, scope.daily_budget_usd)}
              max={scope.daily_budget_usd}
              label={`Committed against ${scope.scope_id}'s budget`}
            />
          </div>
        ),
    },
    {
      key: 'state',
      header: 'State',
      cell: (scope) => (
        <span className={scope.at_cap && scope.enabled ? 'text-danger' : 'text-text-muted'}>
          {stateOf(scope)}
        </span>
      ),
    },
    {
      key: 'actions',
      header: <span className="sr-only">Actions</span>,
      align: 'end',
      cell: (scope) => (
        <div className="flex justify-end gap-1">
          <Button asChild variant="ghost" size="sm">
            <Link
              to={paths.budgets(scope.scope_id)}
              aria-label={`Edit budget for ${scope.scope_id}`}
            >
              Edit
            </Link>
          </Button>
          {scope.daily_budget_usd === null ? null : (
            <Button
              variant="ghost"
              size="sm"
              disabled={pending.has(scope.scope_id)}
              aria-label={`Remove budget for ${scope.scope_id}`}
              onClick={() => {
                onRemove(scope.scope_id);
              }}
            >
              Remove
            </Button>
          )}
        </div>
      ),
    },
  ];
}

/**
 * Renders the per-scope budgets table.
 *
 * @param props - The table's props.
 * @returns The table in its panel.
 */
export function ScopeBudgetsTable({
  scopes,
  pending,
  onRemove,
}: ScopeBudgetsTableProps): ReactElement {
  return (
    <Panel title="Scope budgets">
      <Table
        label="Scope daily budgets"
        columns={budgetColumns({ pending, onRemove })}
        rows={scopes}
        rowKey={(scope) => scope.scope_id}
        emptyState={
          <EmptyState
            icon={<FiDollarSign aria-hidden className="size-5" />}
            title="No scopes"
            message="Add a scope to the manifest file and its budget shows here."
          />
        }
      />
    </Panel>
  );
}

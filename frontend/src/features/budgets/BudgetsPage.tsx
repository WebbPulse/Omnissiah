/**
 * The budgets page: the global daily ceiling and each scope's daily budget,
 * with today's spend against each and per agent, editable through the same
 * local config service the CLI uses.
 */

import { useCallback, useState, type ReactElement } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';

import { paths } from '../../app/paths';
import { PageHeader } from '../../ui';
import { QueryBoundary } from '../scopes/QueryBoundary';
import { AgentSpendPanel } from './AgentSpendPanel';
import { BudgetEditorDialog, RemoveBudgetDialog } from './BudgetDialogs';
import { CeilingPanel } from './CeilingPanel';
import { ScopeBudgetsTable } from './ScopeBudgetsTable';
import { useBudgetCommands } from './useBudgetCommands';
import { GLOBAL_TARGET, useBudgets } from './useBudgets';

/**
 * Renders the budgets page. `?edit=<scope_id|global>` opens the editor.
 *
 * @returns The page.
 */
export default function BudgetsPage(): ReactElement {
  const state = useBudgets();
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const target = params.get('edit');
  const [removing, setRemoving] = useState<string | null>(null);

  const edit = useCallback(
    (next: string) => {
      void navigate(paths.budgets(next));
    },
    [navigate],
  );

  const closeEditor = useCallback(() => {
    void navigate(paths.budgets(), { replace: true });
  }, [navigate]);

  useBudgetCommands(state.query.data, edit, setRemoving);

  return (
    <div className="mx-auto flex max-w-(--measure) flex-col gap-6 p-6">
      <PageHeader
        title="Budgets"
        description="Set the global daily ceiling and each scope's daily budget. Changes write the same config omnissiah budgets reads; the next omnissiah up enforces them."
      />
      <QueryBoundary query={state.query} noun="budgets">
        {(budgets) => (
          <>
            <CeilingPanel
              budgets={budgets}
              busy={state.pending.has(GLOBAL_TARGET)}
              onRemove={() => {
                setRemoving(GLOBAL_TARGET);
              }}
            />
            <ScopeBudgetsTable
              scopes={budgets.scopes}
              pending={state.pending}
              onRemove={setRemoving}
            />
            <BudgetEditorDialog
              budgets={budgets}
              target={target}
              state={state}
              onClose={closeEditor}
            />
          </>
        )}
      </QueryBoundary>
      <AgentSpendPanel query={state.spend} />
      <RemoveBudgetDialog
        target={removing}
        state={state}
        onClose={() => {
          setRemoving(null);
        }}
      />
    </div>
  );
}

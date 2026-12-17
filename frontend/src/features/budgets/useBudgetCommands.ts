/**
 * The palette commands that change budgets: editing or removing the global
 * ceiling and each scope's budget.
 */

import { useMemo } from 'react';
import { FiDollarSign, FiTrash2 } from 'react-icons/fi';

import type { BudgetsView } from '../../api/budgets';
import { useRegisterCommands, type PaletteCommand } from '../../shell/commands';
import { GLOBAL_TARGET } from './useBudgets';

/**
 * Registers the budget commands while the caller is mounted.
 *
 * @param budgets - Today's budgets, or null until they load.
 * @param edit - Opens the editor for a scope or {@link GLOBAL_TARGET}.
 * @param remove - Asks to remove a scope's budget or the ceiling.
 */
export function useBudgetCommands(
  budgets: BudgetsView | null,
  edit: (target: string) => void,
  remove: (target: string) => void,
): void {
  const commands = useMemo((): readonly PaletteCommand[] => {
    if (budgets === null) {
      return [];
    }
    const cap = budgets.ceiling.daily_budget_usd;
    const list: PaletteCommand[] = [
      {
        id: 'budget-edit-global',
        label: cap === null ? 'Set the global ceiling' : 'Edit the global ceiling',
        section: 'Actions',
        keywords: ['budget', 'cap', 'spend'],
        icon: FiDollarSign,
        run: () => {
          edit(GLOBAL_TARGET);
        },
      },
    ];
    if (cap !== null && budgets.ceiling.source === 'file') {
      list.push({
        id: 'budget-remove-global',
        label: 'Remove the global ceiling',
        section: 'Actions',
        keywords: ['budget', 'cap'],
        icon: FiTrash2,
        run: () => {
          remove(GLOBAL_TARGET);
        },
      });
    }
    for (const scope of budgets.scopes) {
      const id = scope.scope_id;
      list.push({
        id: `budget-edit-${id}`,
        label: `Edit budget for ${id}`,
        section: 'Actions',
        keywords: ['budget', 'scope', 'spend'],
        icon: FiDollarSign,
        run: () => {
          edit(id);
        },
      });
      if (scope.daily_budget_usd !== null) {
        list.push({
          id: `budget-remove-${id}`,
          label: `Remove budget for ${id}`,
          section: 'Actions',
          keywords: ['budget', 'scope'],
          icon: FiTrash2,
          run: () => {
            remove(id);
          },
        });
      }
    }
    return list;
  }, [budgets, edit, remove]);
  useRegisterCommands(commands);
}

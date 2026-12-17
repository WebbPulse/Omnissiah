/**
 * The Budgets screen's dialogs: the amount editor for the ceiling or a
 * scope, and the confirmation before a budget or the ceiling is removed.
 */

import { useState, type ReactElement } from 'react';

import type { BudgetsView } from '../../api/budgets';
import { ConfirmDialog, Dialog } from '../../vendor/webbpulse-ui/src';
import { AmountEditor } from './AmountEditor';
import { GLOBAL_TARGET, type BudgetsState } from './useBudgets';

/** Props for {@link BudgetEditorDialog}. */
export interface BudgetEditorDialogProps {
  /** Today's budgets. */
  budgets: BudgetsView;
  /** The scope being edited, {@link GLOBAL_TARGET} for the ceiling, or null when closed. */
  target: string | null;
  /** The budgets state, for the writes. */
  state: BudgetsState;
  /** Closes the dialog. */
  onClose: () => void;
}

/**
 * Renders the editor for the ceiling or one scope's budget. A target that
 * names no scope leaves the dialog closed.
 *
 * @param props - The budgets, the target, the state and the close handler.
 * @returns The dialog.
 */
export function BudgetEditorDialog({
  budgets,
  target,
  state,
  onClose,
}: BudgetEditorDialogProps): ReactElement {
  const global = target === GLOBAL_TARGET;
  const scope = budgets.scopes.find((row) => row.scope_id === target);
  const open = global || scope !== undefined;
  const cap = budgets.ceiling.daily_budget_usd;

  /**
   * Saves the amount to the ceiling or the scope.
   *
   * @param usd - The amount.
   * @returns The server's refusal, or null once it lands.
   */
  function save(usd: number): Promise<string | null> {
    if (scope === undefined) {
      return state.setGlobalCap(usd);
    }
    return state.setScopeBudget(scope.scope_id, usd);
  }

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (!next) {
          onClose();
        }
      }}
      size="sm"
      title={global ? 'Global daily ceiling' : `Daily budget for ${scope?.scope_id ?? ''}`}
      description={
        global
          ? 'The most every agent together may commit in one budget day.'
          : 'The most this scope may commit in one budget day, inside the global ceiling.'
      }
    >
      {open ? (
        <AmountEditor
          label={
            global
              ? 'Global daily ceiling in US dollars'
              : `Daily budget for ${scope?.scope_id ?? ''} in US dollars`
          }
          initial={global ? cap : (scope?.daily_budget_usd ?? null)}
          busy={state.pending.has(scope?.scope_id ?? GLOBAL_TARGET)}
          onSave={save}
          onClose={onClose}
        />
      ) : null}
    </Dialog>
  );
}

/**
 * Says what removing a budget does.
 *
 * @param target - The scope, or {@link GLOBAL_TARGET} for the ceiling.
 * @returns One or two sentences.
 */
function removalNote(target: string): string {
  if (target === GLOBAL_TARGET) {
    return 'Without a ceiling, only scope budgets limit what agents spend each day. Scopes without a budget of their own are not limited at all.';
  }
  return `${target} falls back to the global ceiling alone.`;
}

/** Props for {@link RemoveBudgetDialog}. */
export interface RemoveBudgetDialogProps {
  /** The scope whose budget is being removed, {@link GLOBAL_TARGET} for the ceiling, or null. */
  target: string | null;
  /** The budgets state, for the writes. */
  state: BudgetsState;
  /** Closes the dialog. */
  onClose: () => void;
}

/**
 * Asks before removing the ceiling or a scope's budget, and keeps the dialog
 * open with the server's refusal when the removal is refused.
 *
 * @param props - The target, the state and the close handler.
 * @returns The dialog.
 */
export function RemoveBudgetDialog({
  target,
  state,
  onClose,
}: RemoveBudgetDialogProps): ReactElement {
  const [error, setError] = useState<string | null>(null);
  const global = target === GLOBAL_TARGET;
  return (
    <ConfirmDialog
      open={target !== null}
      onOpenChange={(next) => {
        if (!next) {
          setError(null);
          onClose();
        }
      }}
      title={global ? 'Remove the global ceiling?' : `Remove the budget for ${target ?? ''}?`}
      variant="destructive"
      confirmLabel={global ? 'Remove ceiling' : 'Remove budget'}
      cancelLabel="Keep it"
      error={error}
      onConfirm={async () => {
        if (target === null) {
          return;
        }
        const refusal = global
          ? await state.setGlobalCap(null)
          : await state.setScopeBudget(target, null);
        if (refusal !== null) {
          setError(refusal);
          throw new Error(refusal);
        }
      }}
    >
      {target === null ? null : removalNote(target)}
    </ConfirmDialog>
  );
}

/**
 * The constraints page's dialogs: recording a new constraint, and confirming
 * a lift before it reaches the merge gate.
 */

import { useState, type ReactElement } from 'react';

import { ConfirmDialog, Dialog } from '../../vendor/webbpulse-ui/src';
import { ConstraintForm } from './ConstraintForm';
import type { ConstraintsState } from './useConstraints';

/** Props for {@link NewConstraintDialog}. */
export interface NewConstraintDialogProps {
  /** Whether the dialog is open. */
  open: boolean;
  /** The constraints state whose write the form calls. */
  state: ConstraintsState;
  /** Closes the dialog. */
  onClose: () => void;
}

/**
 * Renders the dialog that records a constraint.
 *
 * @param props - Whether it is open, the state and the close handler.
 * @returns The dialog.
 */
export function NewConstraintDialog({
  open,
  state,
  onClose,
}: NewConstraintDialogProps): ReactElement {
  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (!next) {
          onClose();
        }
      }}
      title="New constraint"
      description="The merge gate refuses any merge an active constraint forbids."
      size="md"
    >
      <ConstraintForm busy={state.busy} onAdd={state.add} onClose={onClose} />
    </Dialog>
  );
}

/** Props for {@link LiftConstraintDialog}. */
export interface LiftConstraintDialogProps {
  /** The constraint to lift, or null when the dialog is closed. */
  target: string | null;
  /** The constraints state whose write the dialog calls. */
  state: ConstraintsState;
  /** Closes the dialog. */
  onClose: () => void;
}

/**
 * Asks before lifting a constraint, and keeps the dialog open with the
 * server's refusal when the lift is refused.
 *
 * @param props - The target, the state and the close handler.
 * @returns The dialog.
 */
export function LiftConstraintDialog({
  target,
  state,
  onClose,
}: LiftConstraintDialogProps): ReactElement {
  const [error, setError] = useState<string | null>(null);
  return (
    <ConfirmDialog
      open={target !== null}
      onOpenChange={(next) => {
        if (!next) {
          setError(null);
          onClose();
        }
      }}
      title={`Lift ${target ?? ''}?`}
      variant="destructive"
      confirmLabel="Lift constraint"
      cancelLabel="Keep it"
      error={error}
      onConfirm={async () => {
        if (target === null) {
          return;
        }
        const refusal = await state.lift(target);
        if (refusal !== null) {
          setError(refusal);
          throw new Error(refusal);
        }
      }}
    >
      The merge gate stops enforcing it at once. The record stays on the lifted tab.
    </ConfirmDialog>
  );
}

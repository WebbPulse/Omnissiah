import * as React from 'react';

import { Button } from './button';
import { Dialog } from './dialog';

/** How a ConfirmDialog's confirm button looks: `default` is primary, `destructive` is red. */
export type ConfirmDialogVariant = 'default' | 'destructive';

/** A phrase the user has to type out before the confirm button enables. */
export interface TypedConfirmation {
  /** The text to type, such as the name of what is being deleted. */
  expected: string;
  /** The label on the input, naming what to type. */
  label: React.ReactNode;
  /** Ignore case when matching, as for an email address. Defaults to false. */
  ignoreCase?: boolean;
}

/** Props for ConfirmDialog: the question, its two answers and what confirming does. */
export interface ConfirmDialogProps {
  /** Whether the dialog is open. Pass it with `onOpenChange` to control the dialog. */
  open?: boolean;
  /** Whether an uncontrolled dialog starts open. Defaults to false. */
  defaultOpen?: boolean;
  /** Called with the next open state, including false after a confirm settles. */
  onOpenChange?: (open: boolean) => void;
  /** The element that opens the dialog, such as a Delete Button. */
  trigger?: React.ReactElement;
  /** The question, such as `Delete this issue?`. */
  title: React.ReactNode;
  /** What confirming does, shown under the title. */
  children?: React.ReactNode;
  /** The confirm button's look. Defaults to `default`. */
  variant?: ConfirmDialogVariant;
  /** The confirm button's text. Defaults to `Confirm`. */
  confirmLabel?: React.ReactNode;
  /** The cancel button's text. Defaults to `Cancel`. */
  cancelLabel?: React.ReactNode;
  /** A phrase to type before the confirm button enables. */
  confirmation?: TypedConfirmation;
  /**
   * Runs on confirm. The dialog closes once it returns, or once its promise
   * resolves; while the promise is pending both buttons are disabled. A rejection
   * keeps the dialog open, so the caller can show its own error.
   */
  onConfirm: () => void | Promise<void>;
  /** Runs when the user cancels, by the Cancel button, Escape or an outside click. */
  onCancel?: () => void;
  /**
   * Holds the dialog busy from outside, for a caller that tracks the action
   * itself, such as a mutation's pending state: the confirm button shows its
   * spinner, both buttons are disabled and the dialog cannot be dismissed.
   */
  loading?: boolean;
  /** The confirm button's text while busy, such as `Deleting…`. Defaults to `confirmLabel`. */
  loadingLabel?: React.ReactNode;
  /** An error to show above the buttons, announced as an alert, such as why the last confirm failed. */
  error?: React.ReactNode;
  /** A test id for the dialog panel. */
  'data-testid'?: string | undefined;
}

/**
 * Whether the typed text matches the expected phrase, ignoring surrounding space.
 *
 * @param typed - What the user typed.
 * @param confirmation - The phrase to match, and whether case counts.
 * @returns True when the two match.
 */
function matches(typed: string, confirmation: TypedConfirmation): boolean {
  const actual = typed.trim();
  const expected = confirmation.expected.trim();
  return confirmation.ignoreCase === true
    ? actual.toLowerCase() === expected.toLowerCase()
    : actual === expected;
}

/**
 * A yes-or-no question in a Dialog: a title, a body saying what happens, Cancel
 * and a confirm button that is red for the `destructive` variant. With
 * `confirmation` the confirm button stays disabled until the phrase is typed.
 * It is busy while `onConfirm`'s promise is pending or while `loading` is set,
 * and shows `error` as an alert.
 *
 * @param props - The question, the labels, the variant, the busy and error state and the confirm handler.
 * @returns The dialog, with its trigger if one was given.
 */
export function ConfirmDialog({
  open,
  defaultOpen = false,
  onOpenChange,
  trigger,
  title,
  children,
  variant = 'default',
  confirmLabel = 'Confirm',
  cancelLabel = 'Cancel',
  confirmation,
  onConfirm,
  onCancel,
  loading = false,
  loadingLabel,
  error,
  'data-testid': testId,
}: ConfirmDialogProps): React.JSX.Element {
  const [uncontrolledOpen, setUncontrolledOpen] = React.useState(defaultOpen);
  const [typed, setTyped] = React.useState('');
  const [confirming, setConfirming] = React.useState(false);
  const pending = confirming || loading;
  const hasError = error !== undefined && error !== null && error !== false;
  const inputId = React.useId();
  const isOpen = open ?? uncontrolledOpen;
  const [wasOpen, setWasOpen] = React.useState(isOpen);
  if (wasOpen !== isOpen) {
    setWasOpen(isOpen);
    setTyped('');
  }
  const ready =
    !pending && (confirmation === undefined || matches(typed, confirmation));

  const setOpen = (next: boolean): void => {
    setUncontrolledOpen(next);
    onOpenChange?.(next);
  };

  const requestOpenChange = (next: boolean): void => {
    if (pending) {
      return;
    }
    if (!next) {
      onCancel?.();
    }
    setOpen(next);
  };

  const confirm = async (): Promise<void> => {
    if (!ready) {
      return;
    }
    const result = onConfirm();
    if (result === undefined) {
      setOpen(false);
      return;
    }
    setConfirming(true);
    const resolved = await result.then(
      () => true,
      () => false
    );
    setConfirming(false);
    if (resolved) {
      setOpen(false);
    }
  };

  return (
    <Dialog
      open={isOpen}
      onOpenChange={requestOpenChange}
      trigger={trigger}
      title={title}
      size="sm"
      hideClose
      data-testid={testId}
      footer={
        <>
          <Button
            variant="outline"
            disabled={pending}
            onClick={() => {
              requestOpenChange(false);
            }}
          >
            {cancelLabel}
          </Button>
          <Button
            type="submit"
            form={inputId}
            variant={variant === 'destructive' ? 'destructive' : 'primary'}
            disabled={!ready}
            loading={pending}
          >
            {pending && loadingLabel !== undefined
              ? loadingLabel
              : confirmLabel}
          </Button>
        </>
      }
    >
      <form
        id={inputId}
        className="wp-confirm-dialog"
        onSubmit={(event) => {
          event.preventDefault();
          void confirm();
        }}
      >
        {children !== undefined && children !== null && (
          <div className="wp-confirm-dialog-body">{children}</div>
        )}
        {confirmation !== undefined && (
          <div className="wp-field">
            <label className="wp-label" htmlFor={`${inputId}-typed`}>
              {confirmation.label}
            </label>
            <input
              id={`${inputId}-typed`}
              className="wp-input"
              value={typed}
              autoComplete="off"
              spellCheck={false}
              disabled={pending}
              onChange={(event) => {
                setTyped(event.target.value);
              }}
            />
          </div>
        )}
        {hasError && (
          <div className="wp-confirm-dialog-error" role="alert">
            {error}
          </div>
        )}
      </form>
    </Dialog>
  );
}

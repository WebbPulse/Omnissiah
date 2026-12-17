import * as React from 'react';

import { cn } from './cn';

/** The attributes Field hands its control so the label, hint and error reach it. */
export interface FieldControlProps {
  /** The control's id, which the label points at. */
  id: string;
  /** The ids of the hint and error, when shown. */
  'aria-describedby': string | undefined;
  /** True while an error is shown. */
  'aria-invalid': boolean;
  /** True when the field is required. */
  'aria-required': boolean | undefined;
}

/** Props for Field: the label, hint and error around a control. */
export interface FieldProps {
  /** The label text. */
  label: React.ReactNode;
  /** A sentence under the control. */
  hint?: React.ReactNode;
  /**
   * The error under the control, shown in place of nothing when set and
   * announced to assistive technology as an alert when it appears.
   */
  error?: React.ReactNode;
  /** Marks the control required and the label with an asterisk. */
  required?: boolean;
  /** Use this id for the control instead of a generated one. */
  id?: string;
  /** Extra classes for the wrapper, appended after its own. */
  className?: string;
  /** Renders the control, spreading the given attributes onto it. */
  children: (control: FieldControlProps) => React.ReactNode;
}

/**
 * A label, a control, a hint and an error, wired together: the label points at
 * the control, and the control is described by the hint and the error and marked
 * invalid while the error shows. The error is announced as an alert when it
 * appears. Works with Input, Select, Switch, Checkbox and native controls alike.
 *
 * @param props - The label, hint, error and a function that renders the control.
 * @returns The labelled control.
 */
export function Field({
  label,
  hint,
  error,
  required = false,
  id,
  className,
  children,
}: FieldProps): React.JSX.Element {
  const generated = React.useId();
  const controlId = id ?? generated;
  const hintId = `${controlId}-hint`;
  const errorId = `${controlId}-error`;
  const hasHint = hint !== undefined && hint !== null;
  const hasError = error !== undefined && error !== null && error !== false;
  const describedBy = [hasHint && hintId, hasError && errorId]
    .filter((value) => value !== false)
    .join(' ');
  return (
    <div className={cn('wp-field', className)}>
      <label className="wp-label" htmlFor={controlId}>
        {label}
        {required && (
          <span aria-hidden="true" className="wp-label-required">
            *
          </span>
        )}
      </label>
      {children({
        id: controlId,
        'aria-describedby': describedBy === '' ? undefined : describedBy,
        'aria-invalid': hasError,
        'aria-required': required || undefined,
      })}
      {hasHint && (
        <p id={hintId} className="wp-field-hint">
          {hint}
        </p>
      )}
      {hasError && (
        <p id={errorId} role="alert" className="wp-field-error">
          {error}
        </p>
      )}
    </div>
  );
}

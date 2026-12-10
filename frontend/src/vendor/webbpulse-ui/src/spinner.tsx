import type * as React from 'react';
import { cva, type VariantProps } from 'class-variance-authority';

import { cn } from './cn';

/**
 * The class names for a spinner's ring, by size. Tailwind consumers can apply
 * them to their own markup; `styles.css` styles each one.
 */
export const spinnerVariants = cva('wp-spinner', {
  variants: {
    size: {
      sm: 'wp-spinner--sm',
      md: 'wp-spinner--md',
      lg: 'wp-spinner--lg',
    },
  },
  defaultVariants: {
    size: 'md',
  },
});

/** The sizes a Spinner comes in. */
export type SpinnerSize = NonNullable<
  VariantProps<typeof spinnerVariants>['size']
>;

/** Props for Spinner: span attributes plus a size and an accessible label. */
export interface SpinnerProps extends Omit<
  React.HTMLAttributes<HTMLSpanElement>,
  'children' | 'role' | 'aria-label'
> {
  /** The ring's size. Defaults to `md`. */
  size?: SpinnerSize | undefined;
  /** The status's accessible name and its text. Defaults to `Loading`. */
  label?: string;
  /** Show the label next to the ring instead of hiding it visually. */
  showLabel?: boolean;
  /** A ref to the status element. */
  ref?: React.Ref<HTMLSpanElement>;
}

/**
 * A loading indicator announced as a polite live status with its label.
 *
 * @param props - The spinner's size, label and span attributes.
 * @returns The status element with its ring and label.
 */
export function Spinner({
  size,
  label = 'Loading',
  showLabel = false,
  className,
  ref,
  ...props
}: SpinnerProps): React.JSX.Element {
  return (
    <span
      ref={ref}
      role="status"
      aria-live="polite"
      aria-label={label}
      className={cn('wp-spinner-status', className)}
      {...props}
    >
      <span aria-hidden="true" className={spinnerVariants({ size })} />
      <span className={showLabel ? 'wp-spinner-label' : 'wp-sr-only'}>
        {label}
      </span>
    </span>
  );
}

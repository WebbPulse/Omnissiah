import type * as React from 'react';

import { cn } from './cn';

/** Props for Skeleton: span attributes, sized through a class or style. */
export interface SkeletonProps extends Omit<
  React.HTMLAttributes<HTMLSpanElement>,
  'children'
> {
  /** A ref to the bar element. */
  ref?: React.Ref<HTMLSpanElement>;
}

/**
 * One pulsing placeholder bar. Decorative on its own, so it is hidden from
 * assistive technology; the container it sits in carries the spoken label.
 *
 * @param props - The bar's class, style and span attributes.
 * @returns The bar.
 */
export function Skeleton({
  className,
  ref,
  ...props
}: SkeletonProps): React.JSX.Element {
  return (
    <span
      ref={ref}
      aria-hidden="true"
      className={cn('wp-skeleton', className)}
      {...props}
    />
  );
}

/** Props for SkeletonRows: how many rows, what to call the wait, and div attributes. */
export interface SkeletonRowsProps extends Omit<
  React.HTMLAttributes<HTMLDivElement>,
  'children' | 'role' | 'aria-label'
> {
  /** How many placeholder rows to draw. Defaults to 3. */
  count?: number;
  /** What a screen reader says while the rows stand in. Defaults to `Loading`. */
  label?: string;
  /** A ref to the status element. */
  ref?: React.Ref<HTMLDivElement>;
}

/**
 * A run of placeholder rows, each a title bar and a trailing meta bar, so a
 * list settles into its final layout instead of jumping when the rows land.
 * The run is a busy status named by `label`.
 *
 * @param props - The row count, label and div attributes.
 * @returns The status element with its rows.
 */
export function SkeletonRows({
  count = 3,
  label = 'Loading',
  className,
  ref,
  ...props
}: SkeletonRowsProps): React.JSX.Element {
  return (
    <div
      ref={ref}
      role="status"
      aria-busy="true"
      aria-label={label}
      className={cn('wp-skeleton-rows', className)}
      {...props}
    >
      {Array.from({ length: Math.max(0, count) }, (_, index) => (
        <div key={index} className="wp-skeleton-row">
          <Skeleton className="wp-skeleton-title" />
          <Skeleton className="wp-skeleton-meta" />
        </div>
      ))}
    </div>
  );
}

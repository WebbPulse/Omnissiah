import type * as React from 'react';

import { cn } from './cn';

/** Props for EmptyState: the message, an optional title, icon and action, and div attributes. */
export interface EmptyStateProps extends Omit<
  React.HTMLAttributes<HTMLDivElement>,
  'children' | 'title'
> {
  /** The sentence saying why there is nothing here. */
  message: React.ReactNode;
  /** A short heading above the message. */
  title?: string;
  /** A decorative icon above the text, hidden from assistive technology. */
  icon?: React.ReactNode;
  /** The control that fills the space, such as a button creating the first item. */
  action?: React.ReactNode;
  /** A ref to the container. */
  ref?: React.Ref<HTMLDivElement>;
}

/**
 * The quiet, centred state a list or page shows when it has nothing in it,
 * with room for the action that fills it.
 *
 * @param props - The message, title, icon, action and div attributes.
 * @returns The empty state.
 */
export function EmptyState({
  message,
  title,
  icon,
  action,
  className,
  ref,
  ...props
}: EmptyStateProps): React.JSX.Element {
  return (
    <div ref={ref} className={cn('wp-empty-state', className)} {...props}>
      {icon !== undefined && (
        <span aria-hidden="true" className="wp-empty-state-icon">
          {icon}
        </span>
      )}
      {title !== undefined && <p className="wp-empty-state-title">{title}</p>}
      <p className="wp-empty-state-message">{message}</p>
      {action !== undefined && (
        <div className="wp-empty-state-action">{action}</div>
      )}
    </div>
  );
}

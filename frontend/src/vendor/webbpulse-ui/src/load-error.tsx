import type * as React from 'react';

import { Button } from './button';
import { cn } from './cn';

/** Props for LoadError: what failed, how to try again, and div attributes. */
export interface LoadErrorProps extends Omit<
  React.HTMLAttributes<HTMLDivElement>,
  'children' | 'role'
> {
  /** The sentence saying what failed. */
  message: React.ReactNode;
  /** Runs the failed read again. Without it no retry button is drawn. */
  onRetry?: () => void;
  /** The retry button's label. Defaults to `Retry`. */
  retryLabel?: string;
  /** Show the retry as busy and disabled while the read runs again. */
  retrying?: boolean;
  /** A ref to the alert element. */
  ref?: React.Ref<HTMLDivElement>;
}

/**
 * The state a page shows when a read failed: the reason, announced as an
 * alert, and a button that runs the same read again rather than reloading the
 * app.
 *
 * @param props - The message, retry callback, labels and div attributes.
 * @returns The alert with its retry button.
 */
export function LoadError({
  message,
  onRetry,
  retryLabel = 'Retry',
  retrying = false,
  className,
  ref,
  ...props
}: LoadErrorProps): React.JSX.Element {
  return (
    <div
      ref={ref}
      role="alert"
      className={cn('wp-load-error', className)}
      {...props}
    >
      <span className="wp-load-error-message">{message}</span>
      {onRetry !== undefined && (
        <Button
          variant="outline"
          size="sm"
          loading={retrying}
          onClick={onRetry}
        >
          {retryLabel}
        </Button>
      )}
    </div>
  );
}

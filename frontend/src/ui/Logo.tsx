/**
 * The product mark and wordmark.
 */

import type { ReactElement } from 'react';

import { cn } from '../vendor/webbpulse-ui/src';

/** Props for {@link Logo}. */
export interface LogoProps {
  /** The edge length in pixels. */
  size?: number;
  /** Extra classes. */
  className?: string;
}

/**
 * Renders the product mark, decorative.
 *
 * @param props - The size and classes.
 * @returns The mark.
 */
export function Logo({ size = 20, className }: LogoProps): ReactElement {
  return (
    <img
      src="/favicon.svg"
      alt=""
      width={size}
      height={size}
      className={cn('shrink-0', className)}
    />
  );
}

/** Props for {@link Wordmark}. */
export interface WordmarkProps {
  /** The product name. */
  name: string;
  /** Whether to show only the mark. */
  compact?: boolean;
  /** Extra classes. */
  className?: string;
}

/**
 * Renders the mark beside the product name.
 *
 * @param props - The name, compact flag and classes.
 * @returns The wordmark.
 */
export function Wordmark({ name, compact = false, className }: WordmarkProps): ReactElement {
  return (
    <span className={cn('inline-flex items-center gap-2 font-semibold text-text', className)}>
      <Logo />
      {compact ? <span className="sr-only">{name}</span> : <span className="truncate">{name}</span>}
    </span>
  );
}

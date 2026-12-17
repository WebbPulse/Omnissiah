/**
 * Keyboard key caps: a single key, and a formatted shortcut spec.
 */

import type { ReactElement, ReactNode } from 'react';

import { formatKeys, isMacPlatform } from '../shell/shortcuts/registry';
import { cn } from '../vendor/webbpulse-ui/src';

/** Props for {@link Kbd}. */
export interface KbdProps {
  /** The key's label. */
  children: ReactNode;
  /** Extra classes. */
  className?: string;
}

/**
 * Renders one key cap.
 *
 * @param props - The label and classes.
 * @returns The key cap.
 */
export function Kbd({ children, className }: KbdProps): ReactElement {
  return (
    <kbd
      className={cn(
        'inline-flex h-[18px] min-w-[18px] items-center justify-center rounded-xs border border-line',
        'bg-raised px-1 font-mono text-2xs text-text-muted',
        className,
      )}
    >
      {children}
    </kbd>
  );
}

/** Props for {@link Shortcut}. */
export interface ShortcutProps {
  /** The key spec, such as `mod+k` or `g c`. */
  keys: string;
  /** Extra classes on the wrapper. */
  className?: string;
}

/**
 * Renders a shortcut spec as key caps, with platform modifier names.
 *
 * @param props - The key spec and classes.
 * @returns The key caps.
 */
export function Shortcut({ keys, className }: ShortcutProps): ReactElement {
  const labels = formatKeys(keys, isMacPlatform());
  return (
    <span className={cn('inline-flex items-center gap-1', className)}>
      {labels.map((label, index) => (
        <Kbd key={`${String(index)}-${label}`}>{label}</Kbd>
      ))}
    </span>
  );
}

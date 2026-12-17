/**
 * A row of filters above a list, and the removable chip each active filter shows as.
 */

import type { ReactElement, ReactNode } from 'react';
import { FiX } from 'react-icons/fi';

import { cn } from '../vendor/webbpulse-ui/src';
import { useInset, type Inset } from './inset';

const BAR_PADDING: Readonly<Record<Inset, string>> = {
  page: 'px-6',
  panel: 'px-4',
  none: 'px-0',
};

/** Props for {@link FilterBar}. */
export interface FilterBarProps {
  /** The accessible name of the filter group. */
  label: string;
  /** Filter controls and chips. */
  children: ReactNode;
  /** Controls at the right end, such as a view switch. */
  end?: ReactNode;
  /** Extra classes. */
  className?: string;
}

/**
 * Renders a filter row, inset to match the page or panel it sits on.
 *
 * @param props - The label, controls, end controls and classes.
 * @returns The row.
 */
export function FilterBar({ label, children, end, className }: FilterBarProps): ReactElement {
  const inset = useInset();
  return (
    <div
      role="group"
      aria-label={label}
      className={cn(
        'flex min-h-10 flex-wrap items-center gap-2 border-b border-line py-1.5',
        BAR_PADDING[inset],
        className,
      )}
    >
      <div className="flex min-w-0 flex-1 flex-wrap items-center gap-2">{children}</div>
      {end !== undefined && <div className="flex shrink-0 items-center gap-2">{end}</div>}
    </div>
  );
}

/** Props for {@link FilterChip}. */
export interface FilterChipProps {
  /** What is filtered, such as `Outcome`. */
  name: string;
  /** The value, such as `Denied`. */
  value: string;
  /** Removes the filter. */
  onRemove: () => void;
}

/**
 * Renders one active filter with a button that removes it.
 *
 * @param props - The filter's name, value and remover.
 * @returns The chip.
 */
export function FilterChip({ name, value, onRemove }: FilterChipProps): ReactElement {
  return (
    <span className="inline-flex h-6 items-center rounded-md border border-line bg-raised text-xs">
      <span className="px-2 text-text-muted">{name}</span>
      <span className="border-l border-line px-2 text-text">{value}</span>
      <button
        type="button"
        onClick={onRemove}
        aria-label={`Remove ${name} ${value}`}
        className="flex h-full items-center border-l border-line px-1.5 text-text-muted hover:bg-hover hover:text-text"
      >
        <FiX aria-hidden className="size-3" />
      </button>
    </span>
  );
}

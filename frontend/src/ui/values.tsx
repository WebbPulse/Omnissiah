/**
 * Inline value display: monospace text, issue keys, money, relative times and a
 * progress bar.
 */

import { useEffect, useState, type ReactElement, type ReactNode } from 'react';

import { Badge, cn } from '../vendor/webbpulse-ui/src';
import { formatRelative, formatTimestamp, formatUsd } from './format';

/** Props for {@link Mono}. */
export interface MonoProps {
  /** The text. */
  children: ReactNode;
  /** Extra classes. */
  className?: string;
}

/**
 * Renders identifiers and numbers in the monospace face.
 *
 * @param props - The text and classes.
 * @returns The text.
 */
export function Mono({ children, className }: MonoProps): ReactElement {
  return <span className={cn('font-mono text-xs tabular-nums', className)}>{children}</span>;
}

/** Props for {@link IssueChip}. */
export interface IssueChipProps {
  /** The tracker issue key, such as `OMNI-7`. */
  issueKey: string;
  /** Extra classes. */
  className?: string;
}

/**
 * Renders a tracker issue key as a chip.
 *
 * @param props - The key and classes.
 * @returns The chip.
 */
export function IssueChip({ issueKey, className }: IssueChipProps): ReactElement {
  return (
    <Badge variant="outline" className={cn('font-mono whitespace-nowrap', className)}>
      {issueKey}
    </Badge>
  );
}

/** Props for {@link Money}. */
export interface MoneyProps {
  /** The amount in US dollars. */
  amount: number;
  /** Extra classes. */
  className?: string;
}

/**
 * Renders a US dollar amount with tabular figures.
 *
 * @param props - The amount and classes.
 * @returns The amount.
 */
export function Money({ amount, className }: MoneyProps): ReactElement {
  return <span className={cn('tabular-nums', className)}>{formatUsd(amount)}</span>;
}

/**
 * Re-renders the caller once a minute so relative times stay current.
 *
 * @returns The current time in milliseconds.
 */
function useMinuteClock(): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = window.setInterval(() => {
      setNow(Date.now());
    }, 60_000);
    return () => {
      window.clearInterval(timer);
    };
  }, []);
  return now;
}

/** Props for {@link RelativeTime}. */
export interface RelativeTimeProps {
  /** An ISO 8601 timestamp. */
  value: string;
  /** Extra classes. */
  className?: string;
}

/**
 * Renders a timestamp relative to now, with the absolute time as its title.
 *
 * @param props - The timestamp and classes.
 * @returns The time element.
 */
export function RelativeTime({ value, className }: RelativeTimeProps): ReactElement {
  const now = useMinuteClock();
  return (
    <time dateTime={value} title={formatTimestamp(value)} className={cn('tabular-nums', className)}>
      {formatRelative(value, now)}
    </time>
  );
}

/** Props for {@link ProgressBar}. */
export interface ProgressBarProps {
  /** The amount used. */
  value: number;
  /** The amount available; zero or less shows an empty bar. */
  max: number;
  /** The accessible name. */
  label: string;
  /** Extra classes. */
  className?: string;
}

/**
 * Renders usage against a limit, turning amber past 80 percent and red at the limit.
 *
 * @param props - The value, limit, label and classes.
 * @returns The bar.
 */
export function ProgressBar({ value, max, label, className }: ProgressBarProps): ReactElement {
  const ratio = max > 0 ? Math.min(Math.max(value / max, 0), 1) : 0;
  const tone = ratio >= 1 ? 'bg-danger' : ratio >= 0.8 ? 'bg-warning' : 'bg-accent';
  return (
    <div
      role="progressbar"
      aria-label={label}
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={Math.round(ratio * 100)}
      className={cn('h-1.5 w-full overflow-hidden rounded-full bg-line', className)}
    >
      <div
        className={cn('h-full rounded-full', tone)}
        style={{ width: `${String(ratio * 100)}%` }}
      />
    </div>
  );
}

import type * as React from 'react';
import { useSyncExternalStore } from 'react';

import { Button, type ButtonProps } from './button';
import { cn } from './cn';

/** A theme a person can choose. */
export type ThemeToggleMode = 'system' | 'light' | 'dark';

/** What the page is painted in once `system` is resolved. */
export type ThemeToggleResolved = 'light' | 'dark';

/** The chosen theme and what it resolves to right now. */
export interface ThemeToggleSnapshot {
  /** The stored choice. */
  preference: ThemeToggleMode;
  /** The theme the page is painted in. */
  resolved: ThemeToggleResolved;
}

/**
 * The part of a theme store ThemeToggle reads and drives. The `ThemeStore`
 * from `@webbpulse/app-shell` satisfies it as is.
 */
export interface ThemeToggleStore {
  /** Registers a listener for any change and returns its remover. */
  subscribe: (listener: () => void) => () => void;
  /** The current snapshot, the same object until something changes. */
  getSnapshot: () => ThemeToggleSnapshot;
  /** The snapshot a server and a hydrating render draw with. */
  getServerSnapshot: () => ThemeToggleSnapshot;
  /** Moves to the next theme in the store's cycle. */
  toggle: () => void;
}

/** Props for ThemeToggle: the store, a label override and button attributes. */
export interface ThemeToggleProps extends Omit<
  ButtonProps,
  'children' | 'onClick' | 'asChild' | 'loading' | 'aria-label'
> {
  /** The application's theme store. */
  store: ThemeToggleStore;
  /**
   * Names the button for the snapshot it shows. Defaults to `Light theme`,
   * `Dark theme` or `System theme (dark)`.
   */
  getLabel?: (snapshot: ThemeToggleSnapshot) => string;
}

/** The default name for each chosen theme. */
const MODE_NAMES: Readonly<Record<ThemeToggleMode, string>> = {
  light: 'Light theme',
  dark: 'Dark theme',
  system: 'System theme',
};

/**
 * Names a snapshot the default way.
 *
 * @param snapshot - The chosen and resolved theme.
 * @returns The button's accessible name.
 */
function defaultLabel(snapshot: ThemeToggleSnapshot): string {
  const name = MODE_NAMES[snapshot.preference];
  return snapshot.preference === 'system'
    ? `${name} (${snapshot.resolved})`
    : name;
}

/**
 * The glyph standing for a chosen theme: a sun, a moon or a monitor.
 *
 * @param props - The chosen theme.
 * @param props.mode - Which glyph to draw.
 * @returns The decorative glyph.
 */
function ThemeGlyph({ mode }: { mode: ThemeToggleMode }): React.JSX.Element {
  if (mode === 'light') {
    return (
      <svg viewBox="0 0 16 16" aria-hidden="true" fill="none">
        <circle cx="8" cy="8" r="3" stroke="currentColor" strokeWidth="1.4" />
        <path
          d="M8 1v1.75M8 13.25V15M15 8h-1.75M2.75 8H1m10.95-4.95-1.24 1.24M5.29 10.71l-1.24 1.24m0-7.9 1.24 1.24m5.42 5.42 1.24 1.24"
          stroke="currentColor"
          strokeWidth="1.4"
          strokeLinecap="round"
        />
      </svg>
    );
  }
  if (mode === 'dark') {
    return (
      <svg viewBox="0 0 16 16" aria-hidden="true" fill="none">
        <path
          d="M13.5 9.6A5.8 5.8 0 0 1 6.4 2.5a5.75 5.75 0 1 0 7.1 7.1Z"
          stroke="currentColor"
          strokeWidth="1.4"
          strokeLinejoin="round"
        />
      </svg>
    );
  }
  return (
    <svg viewBox="0 0 16 16" aria-hidden="true" fill="none">
      <rect
        x="1.75"
        y="2.5"
        width="12.5"
        height="8.5"
        rx="1.25"
        stroke="currentColor"
        strokeWidth="1.4"
      />
      <path
        d="M5.5 14h5M8 11v3"
        stroke="currentColor"
        strokeWidth="1.4"
        strokeLinecap="round"
      />
    </svg>
  );
}

/**
 * An icon button showing the chosen theme; pressing it moves the store to its
 * next theme. It reads the store through `useSyncExternalStore`, so a change
 * made anywhere else shows at once and a prerender draws the server snapshot.
 *
 * @param props - The store, an optional label function and button attributes.
 * @returns The toggle button.
 */
export function ThemeToggle({
  store,
  getLabel = defaultLabel,
  variant = 'ghost',
  size = 'icon',
  className,
  ...props
}: ThemeToggleProps): React.JSX.Element {
  const snapshot = useSyncExternalStore(
    store.subscribe,
    store.getSnapshot,
    store.getServerSnapshot
  );
  const label = getLabel(snapshot);
  return (
    <Button
      variant={variant}
      size={size}
      aria-label={label}
      title={label}
      data-theme-preference={snapshot.preference}
      className={cn('wp-theme-toggle', className)}
      onClick={store.toggle}
      {...props}
    >
      <ThemeGlyph mode={snapshot.preference} />
    </Button>
  );
}

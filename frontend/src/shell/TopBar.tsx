/**
 * The top bar: the breadcrumb trail on the left, and the page's actions, the
 * command palette button and the shortcut reference button on the right.
 */

import type { ReactElement } from 'react';
import { FiChevronRight, FiCommand, FiSearch } from 'react-icons/fi';
import { Link } from 'react-router-dom';

import { Shortcut } from '../ui';
import type { Crumb } from './shellSlots';

/** Props for {@link TopBar}. */
export interface TopBarProps {
  /** The trail, the section first. */
  crumbs: readonly Crumb[];
  /** Receives the element page actions portal into. */
  actionsRef: (element: HTMLDivElement | null) => void;
  /** Opens the command palette. */
  onOpenPalette: () => void;
  /** Opens the shortcut reference. */
  onOpenHelp: () => void;
}

/**
 * Renders the top bar.
 *
 * @param props - The crumbs, actions target and button handlers.
 * @returns The bar.
 */
export function TopBar({
  crumbs,
  actionsRef,
  onOpenPalette,
  onOpenHelp,
}: TopBarProps): ReactElement {
  return (
    <div className="flex h-(--layout-topbar) shrink-0 items-center gap-3 border-b border-line px-4">
      <ol aria-label="Breadcrumb" className="flex min-w-0 items-center gap-1.5 text-sm">
        {crumbs.map((crumb, index) => {
          const last = index === crumbs.length - 1;
          return (
            <li
              key={`${String(index)}-${crumb.label}`}
              className="flex min-w-0 items-center gap-1.5"
            >
              {index > 0 && (
                <FiChevronRight aria-hidden className="size-3.5 shrink-0 text-text-faint" />
              )}
              {crumb.to !== undefined && !last ? (
                <Link
                  to={crumb.to}
                  title={crumb.label}
                  className="truncate text-text-muted hover:text-text"
                >
                  {crumb.label}
                </Link>
              ) : (
                <span
                  aria-current={last ? 'page' : undefined}
                  title={crumb.label}
                  className={last ? 'truncate font-medium text-text' : 'truncate text-text-muted'}
                >
                  {crumb.label}
                </span>
              )}
            </li>
          );
        })}
      </ol>
      <div ref={actionsRef} className="ml-auto flex items-center gap-2" />
      <button
        type="button"
        onClick={onOpenPalette}
        className="flex h-7 items-center gap-2 rounded-md border border-line bg-surface px-2 text-xs text-text-muted hover:bg-hover hover:text-text"
      >
        <FiSearch aria-hidden className="size-3.5" />
        <span>Search or run a command</span>
        <Shortcut keys="mod+k" />
      </button>
      <button
        type="button"
        onClick={onOpenHelp}
        aria-label="Keyboard shortcuts"
        title="Keyboard shortcuts"
        className="flex size-7 items-center justify-center rounded-md text-text-muted hover:bg-hover hover:text-text"
      >
        <FiCommand aria-hidden className="size-4" />
      </button>
    </div>
  );
}

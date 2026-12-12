/**
 * Shell slots: places in the shell's chrome a page fills while it is mounted.
 * A page sets its breadcrumb trail with {@link useBreadcrumbs}, and puts
 * controls in the top bar and content in the right-hand inspector with the
 * `PageActions` and `Inspector` components.
 */

import { createContext, useContext, useEffect } from 'react';

/** One step of the breadcrumb trail. */
export interface Crumb {
  /** The text. */
  label: string;
  /** Where it links; the last crumb usually has none. */
  to?: string;
}

/** What the shell shares with its pages. */
export interface ShellSlotsValue {
  /** The top bar element page actions portal into. */
  actionsTarget: HTMLElement | null;
  /** The inspector element inspector content portals into. */
  inspectorTarget: HTMLElement | null;
  /** Marks an inspector as mounted and returns its remover; the column shows while any is. */
  claimInspector: () => () => void;
  /** Replaces the page's breadcrumb trail, or clears it with null. */
  setBreadcrumbs: (crumbs: readonly Crumb[] | null) => void;
}

const inert: ShellSlotsValue = {
  actionsTarget: null,
  inspectorTarget: null,
  claimInspector: () => () => undefined,
  setBreadcrumbs: () => undefined,
};

/** The slots context; null outside the shell. */
export const ShellSlotsContext = createContext<ShellSlotsValue | null>(null);

/**
 * Reads the shell slots, falling back to inert ones outside the shell.
 *
 * @returns The slots.
 */
export function useShellSlots(): ShellSlotsValue {
  return useContext(ShellSlotsContext) ?? inert;
}

/**
 * Sets the breadcrumb trail after the section's own crumb while the caller is
 * mounted. Pass a memoized array.
 *
 * @param crumbs - The crumbs after the section crumb.
 */
export function useBreadcrumbs(crumbs: readonly Crumb[]): void {
  const { setBreadcrumbs } = useShellSlots();
  useEffect(() => {
    setBreadcrumbs(crumbs);
    return () => {
      setBreadcrumbs(null);
    };
  }, [setBreadcrumbs, crumbs]);
}

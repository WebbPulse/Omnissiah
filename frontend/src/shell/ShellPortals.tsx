/**
 * The components a page uses to fill the shell's top bar actions and its
 * right-hand inspector column.
 */

import { useEffect, type ReactElement, type ReactNode } from 'react';
import { createPortal } from 'react-dom';

import { useShellSlots } from './shellSlots';

/** Props for {@link PageActions}. */
export interface PageActionsProps {
  /** Controls to show at the right of the top bar. */
  children: ReactNode;
}

/**
 * Renders its children in the shell's top bar while mounted.
 *
 * @param props - The controls.
 * @returns A portal into the top bar, or nothing outside the shell.
 */
export function PageActions({ children }: PageActionsProps): ReactElement | null {
  const { actionsTarget } = useShellSlots();
  return actionsTarget === null ? null : createPortal(children, actionsTarget);
}

/** Props for {@link Inspector}. */
export interface InspectorProps {
  /** The inspector's content. */
  children: ReactNode;
}

/**
 * Opens the shell's inspector column and renders its children there while mounted.
 *
 * @param props - The content.
 * @returns A portal into the inspector, or nothing outside the shell.
 */
export function Inspector({ children }: InspectorProps): ReactElement | null {
  const { inspectorTarget, claimInspector } = useShellSlots();
  useEffect(() => claimInspector(), [claimInspector]);
  return inspectorTarget === null ? null : createPortal(children, inspectorTarget);
}

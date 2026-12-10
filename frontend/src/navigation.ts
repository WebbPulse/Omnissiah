/**
 * The navigation table: every section of the UI and the modes it exists in.
 */

import type { UiMode } from './config';

/** The sections of the UI. */
export type SectionId = 'home' | 'scopes' | 'budgets' | 'agents';

/** One entry in the primary navigation. */
export interface NavItem {
  /** Stable identifier for the section. */
  id: SectionId;
  /** Text shown in the navigation. */
  label: string;
  /** Path the section lives at. */
  path: string;
  /** Modes whose build includes the section. */
  modes: readonly UiMode[];
  /** Whether the section has a screen yet, or only holds its slot. */
  available: boolean;
}

const BOTH_MODES: readonly UiMode[] = ['local', 'hosted'];

/** Every section, in navigation order. */
export const NAV_ITEMS: readonly NavItem[] = [
  { id: 'home', label: 'Home', path: '/', modes: BOTH_MODES, available: true },
  { id: 'scopes', label: 'Scopes', path: '/scopes', modes: BOTH_MODES, available: false },
  { id: 'budgets', label: 'Budgets', path: '/budgets', modes: BOTH_MODES, available: false },
  { id: 'agents', label: 'Agents', path: '/agents', modes: BOTH_MODES, available: false },
];

/**
 * The sections a build for the given mode shows, in navigation order.
 *
 * @param mode - The mode the UI was built for.
 * @returns The navigation entries for that mode.
 */
export function navigationFor(mode: UiMode): readonly NavItem[] {
  return NAV_ITEMS.filter((item) => item.modes.includes(mode));
}

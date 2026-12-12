/**
 * The navigation table: every section of the UI and the modes it exists in.
 */

import type { UiMode } from './config';

/** The sections of the UI. */
export type SectionId = 'chat' | 'scopes' | 'budgets' | 'agents' | 'audit' | 'constraints';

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
  /** Whether the page fills the viewport instead of scrolling inside padded margins. */
  fill?: boolean;
}

const BOTH_MODES: readonly UiMode[] = ['local', 'hosted'];

/** Every section, in navigation order. */
export const NAV_ITEMS: readonly NavItem[] = [
  { id: 'chat', label: 'Chat', path: '/', modes: BOTH_MODES, fill: true },
  { id: 'scopes', label: 'Scopes', path: '/scopes', modes: BOTH_MODES },
  { id: 'budgets', label: 'Budgets', path: '/budgets', modes: BOTH_MODES },
  { id: 'agents', label: 'Agents', path: '/agents', modes: BOTH_MODES },
  { id: 'audit', label: 'Audit', path: '/audit', modes: BOTH_MODES },
  { id: 'constraints', label: 'Constraints', path: '/constraints', modes: BOTH_MODES },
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

/**
 * The section a path belongs to, among the given sections; the first section when none matches.
 *
 * @param items - The sections to choose from, in navigation order; must not be empty.
 * @param pathname - The path of the current location.
 * @returns The matching section, or the first one.
 * @throws Error when `items` is empty.
 */
export function sectionAt(items: readonly NavItem[], pathname: string): NavItem {
  const [first] = items;
  if (first === undefined) {
    throw new Error('There are no sections to choose from.');
  }
  const normalized = pathname.length > 1 ? pathname.replace(/\/+$/, '') : pathname;
  return items.find((item) => item.path === normalized) ?? first;
}

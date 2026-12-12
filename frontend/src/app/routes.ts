/**
 * The navigation table: every top-level section, its label, icon, `g`
 * shortcut and the build modes it exists in. The sidebar, the command palette
 * and the go-to shortcuts all read it, and the router mounts only the
 * sections the build's mode includes.
 */

import type { IconType } from 'react-icons';
import {
  FiActivity,
  FiCpu,
  FiDollarSign,
  FiGrid,
  FiLayers,
  FiMessageSquare,
  FiSettings,
  FiShield,
} from 'react-icons/fi';

import type { UiMode } from '../config';
import { paths } from './paths';

/** The top-level sections. */
export type SectionId =
  | 'chat'
  | 'overview'
  | 'agents'
  | 'activity'
  | 'scopes'
  | 'budgets'
  | 'constraints'
  | 'settings';

/** Where a section sits in the sidebar. */
export type NavGroup = 'main' | 'governance' | 'footer';

/** One section in the navigation. */
export interface NavItem {
  /** Stable identifier. */
  id: SectionId;
  /** Text shown in the sidebar and the palette. */
  label: string;
  /** The section's root path, which is also its route path. */
  path: string;
  /** The sidebar group. */
  group: NavGroup;
  /** The icon. */
  icon: IconType;
  /** The key pressed after `g` to go here, or null. */
  goKey: string | null;
  /** Modes whose build includes the section. */
  modes: readonly UiMode[];
}

const BOTH_MODES: readonly UiMode[] = ['local', 'hosted'];

/** Every section, in sidebar order. */
export const NAV_ITEMS: readonly NavItem[] = [
  {
    id: 'chat',
    label: 'Chat',
    path: paths.chat(),
    group: 'main',
    icon: FiMessageSquare,
    goKey: 'c',
    modes: BOTH_MODES,
  },
  {
    id: 'overview',
    label: 'Overview',
    path: paths.overview(),
    group: 'main',
    icon: FiGrid,
    goKey: 'o',
    modes: BOTH_MODES,
  },
  {
    id: 'agents',
    label: 'Agents',
    path: paths.agents(),
    group: 'main',
    icon: FiCpu,
    goKey: 'a',
    modes: BOTH_MODES,
  },
  {
    id: 'activity',
    label: 'Activity',
    path: paths.activity(),
    group: 'main',
    icon: FiActivity,
    goKey: 'l',
    modes: BOTH_MODES,
  },
  {
    id: 'scopes',
    label: 'Scopes',
    path: paths.scopes(),
    group: 'governance',
    icon: FiLayers,
    goKey: 's',
    modes: BOTH_MODES,
  },
  {
    id: 'budgets',
    label: 'Budgets',
    path: paths.budgets(),
    group: 'governance',
    icon: FiDollarSign,
    goKey: 'b',
    modes: BOTH_MODES,
  },
  {
    id: 'constraints',
    label: 'Constraints',
    path: paths.constraints(),
    group: 'governance',
    icon: FiShield,
    goKey: 'x',
    modes: BOTH_MODES,
  },
  {
    id: 'settings',
    label: 'Settings',
    path: paths.settings(),
    group: 'footer',
    icon: FiSettings,
    goKey: null,
    modes: BOTH_MODES,
  },
];

/** Sidebar group headings; the main and footer groups have none. */
export const NAV_GROUP_LABELS: Readonly<Record<NavGroup, string | null>> = {
  main: null,
  governance: 'Governance',
  footer: null,
};

/**
 * The sections a build for the given mode shows, in sidebar order.
 *
 * @param mode - The mode the UI was built for.
 * @returns The sections.
 */
export function navigationFor(mode: UiMode): readonly NavItem[] {
  return NAV_ITEMS.filter((item) => item.modes.includes(mode));
}

/**
 * The section a path belongs to: the one whose path is the path or a prefix
 * of it at a segment boundary.
 *
 * @param items - The sections to choose from.
 * @param pathname - The current path.
 * @returns The section, or null when none matches.
 */
export function sectionAt(items: readonly NavItem[], pathname: string): NavItem | null {
  return (
    items.find((item) => pathname === item.path || pathname.startsWith(`${item.path}/`)) ?? null
  );
}

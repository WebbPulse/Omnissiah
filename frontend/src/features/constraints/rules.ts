/**
 * Plain-language descriptions of recorded constraints, and the tab filter the
 * constraints page applies to them.
 */

import type { ConstraintView } from '../../api/constraints';
import type { ConstraintsState } from '../../app/paths';
import { formatUtc } from '../budgets/format';

/** The tabs the constraints page offers, in order. */
export const CONSTRAINT_TABS: readonly { value: ConstraintsState; label: string }[] = [
  { value: 'active', label: 'Active' },
  { value: 'lifted', label: 'Lifted or expired' },
  { value: 'all', label: 'All' },
];

/** The kinds a constraint can have, as the page labels them. */
export const KIND_LABELS: Record<ConstraintView['kind'], string> = {
  release_freeze: 'Release freeze',
  same_release: 'Same release',
  unreadable: 'Unreadable',
};

/**
 * Reads the tab a `?state=` value names.
 *
 * @param value - The query value, or null when absent.
 * @returns The tab, active for anything unknown.
 */
export function tabOf(value: string | null): ConstraintsState {
  return value === 'lifted' || value === 'all' ? value : 'active';
}

/**
 * Says whether a constraint belongs on a tab.
 *
 * @param constraint - The constraint.
 * @param tab - The tab.
 * @returns True when the tab lists it.
 */
export function onTab(constraint: ConstraintView, tab: ConstraintsState): boolean {
  if (tab === 'all') {
    return true;
  }
  return tab === 'active' ? constraint.active : !constraint.active;
}

/**
 * Says what a constraint constrains.
 *
 * @param constraint - The constraint.
 * @returns One line on its rule.
 */
export function describeRule(constraint: ConstraintView): string {
  if (constraint.kind === 'release_freeze') {
    const repo = constraint.repo ?? '';
    const branch = constraint.branch ?? null;
    const target = branch === null ? `every branch of ${repo}` : `${repo} ${branch}`;
    const until = constraint.until ?? null;
    return until === null
      ? `Freeze on ${target} until lifted`
      : `Freeze on ${target} until ${formatUtc(until)}`;
  }
  if (constraint.kind === 'same_release') {
    return `Ship together: ${constraint.members.join(', ')}`;
  }
  return `Unreadable: ${constraint.detail ?? 'the stored rule no longer parses'}`;
}

/**
 * Describes whether a constraint still holds and, if not, why.
 *
 * @param constraint - The constraint.
 * @returns One line for the state column.
 */
export function stateLabel(constraint: ConstraintView): string {
  if (constraint.active) {
    return 'Active';
  }
  const by = constraint.lifted_by ?? null;
  if (by !== null) {
    return `Lifted by ${by}`;
  }
  return (constraint.lifted_at ?? null) === null ? 'Expired' : 'Lifted';
}

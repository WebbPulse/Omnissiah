/**
 * What each autonomy level lets a scope's SME do, in one line each.
 */

import type { AutonomyLevel } from '../../api/contract';

/** A one-line description of each autonomy level, for the autonomy select. */
export const AUTONOMY_DESCRIPTIONS: Readonly<Record<AutonomyLevel, string>> = {
  shadow: 'Shadow: attempts work, but records every write in the audit log instead.',
  observe: 'Observe: reads code and the tracker and comments; never pushes.',
  propose: 'Propose: also pushes branches and opens pull requests; never merges.',
  act: 'Act: also merges its own pull requests once every required check passes.',
};

/** The level that asks for confirmation before it is set, because it lets the SME merge. */
export const CONFIRMED_LEVEL: AutonomyLevel = 'act';

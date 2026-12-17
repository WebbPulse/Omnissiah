/**
 * Choosing a scope's autonomy from any control: every level applies at once
 * except the one that lets the SME merge, which waits for a confirmation.
 */

import { useCallback, useState, type ReactElement } from 'react';

import type { AutonomyLevel } from '../../api/contract';
import type { ScopeRow } from '../../api/scopes';
import { ConfirmDialog } from '../../vendor/webbpulse-ui/src';
import { AUTONOMY_DESCRIPTIONS, CONFIRMED_LEVEL } from './autonomy';

/** What {@link useAutonomyChoice} hands back. */
export interface AutonomyChoice {
  /** Sets a scope's level, or clears its override with null; asks first for act. */
  choose: (scope: ScopeRow, level: AutonomyLevel | null) => void;
  /** The confirmation dialog, to render once on the page. */
  dialog: ReactElement;
}

/**
 * Wraps an autonomy write so the level that merges asks for confirmation.
 *
 * @param setAutonomy - Writes the level; resolves true once the server accepts it.
 * @returns The chooser and the dialog it opens.
 */
export function useAutonomyChoice(
  setAutonomy: (scopeId: string, level: AutonomyLevel | null) => Promise<boolean>,
): AutonomyChoice {
  const [confirming, setConfirming] = useState<string | null>(null);

  const choose = useCallback(
    (scope: ScopeRow, level: AutonomyLevel | null): void => {
      if (level === CONFIRMED_LEVEL && scope.autonomy !== CONFIRMED_LEVEL) {
        setConfirming(scope.scope_id);
        return;
      }
      void setAutonomy(scope.scope_id, level);
    },
    [setAutonomy],
  );

  const dialog = (
    <ConfirmDialog
      open={confirming !== null}
      onOpenChange={(open) => {
        if (!open) {
          setConfirming(null);
        }
      }}
      title={`Allow ${confirming ?? ''} to merge?`}
      confirmLabel="Allow merging"
      onConfirm={() => {
        if (confirming !== null) {
          void setAutonomy(confirming, CONFIRMED_LEVEL);
        }
      }}
    >
      {AUTONOMY_DESCRIPTIONS[CONFIRMED_LEVEL]}
    </ConfirmDialog>
  );

  return { choose, dialog };
}

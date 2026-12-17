/**
 * The palette commands that change scopes: opting in or out, pausing or
 * resuming, and setting or resetting autonomy.
 */

import { useMemo } from 'react';
import { FiPause, FiPlay, FiRotateCcw, FiSliders, FiToggleLeft } from 'react-icons/fi';

import { AUTONOMY_LEVELS, type AutonomyLevel } from '../../api/contract';
import type { ScopeRow } from '../../api/scopes';
import { useRegisterCommands, type PaletteCommand } from '../../shell/commands';
import { pauseBlocker } from './useScopes';

/**
 * Registers the commands for the given scopes while the caller is mounted.
 *
 * @param scopes - The scopes to offer commands for.
 * @param setEnabled - Opts a scope in or out.
 * @param setPaused - Pauses or resumes a scope's SME.
 * @param choose - Sets a scope's autonomy, or resets it with null.
 */
export function useScopeCommands(
  scopes: readonly ScopeRow[],
  setEnabled: (scopeId: string, enabled: boolean) => Promise<boolean>,
  setPaused: (scopeId: string, paused: boolean) => Promise<boolean>,
  choose: (scope: ScopeRow, level: AutonomyLevel | null) => void,
): void {
  const commands = useMemo((): readonly PaletteCommand[] => {
    const list: PaletteCommand[] = [];
    for (const scope of scopes) {
      const id = scope.scope_id;
      list.push({
        id: `scope-enabled-${id}`,
        label: scope.enabled ? `Opt ${id} out` : `Opt ${id} in`,
        section: 'Actions',
        keywords: ['scope', 'enable', 'disable'],
        icon: FiToggleLeft,
        run: () => {
          void setEnabled(id, !scope.enabled);
        },
      });
      if (pauseBlocker(scope) === null) {
        list.push({
          id: `scope-paused-${id}`,
          label: scope.paused ? `Resume ${id}` : `Pause ${id}`,
          section: 'Actions',
          keywords: ['scope', 'sme'],
          icon: scope.paused ? FiPlay : FiPause,
          run: () => {
            void setPaused(id, !scope.paused);
          },
        });
      }
      for (const level of AUTONOMY_LEVELS) {
        if (level === scope.autonomy) {
          continue;
        }
        list.push({
          id: `scope-autonomy-${id}-${level}`,
          label: `Set ${id} autonomy to ${level}`,
          section: 'Actions',
          keywords: ['scope', 'autonomy'],
          icon: FiSliders,
          run: () => {
            choose(scope, level);
          },
        });
      }
      if (scope.source === 'override') {
        list.push({
          id: `scope-autonomy-reset-${id}`,
          label: `Reset ${id} autonomy to the manifest`,
          section: 'Actions',
          keywords: ['scope', 'autonomy', 'manifest'],
          icon: FiRotateCcw,
          run: () => {
            choose(scope, null);
          },
        });
      }
    }
    return list;
  }, [scopes, setEnabled, setPaused, choose]);
  useRegisterCommands(commands);
}

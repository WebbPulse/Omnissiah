/**
 * The palette commands that change constraints: recording a new one and
 * lifting each active one.
 */

import { useMemo } from 'react';
import { FiPlus, FiUnlock } from 'react-icons/fi';

import type { ConstraintsView } from '../../api/constraints';
import { useRegisterCommands, type PaletteCommand } from '../../shell/commands';

/**
 * Registers the constraint commands while the caller is mounted. Nothing
 * registers for a person who may not change constraints.
 *
 * @param view - The constraints, or null until they load.
 * @param create - Opens the new constraint dialog.
 * @param lift - Asks to lift a constraint.
 */
export function useConstraintCommands(
  view: ConstraintsView | null,
  create: () => void,
  lift: (constraintId: string) => void,
): void {
  const commands = useMemo((): readonly PaletteCommand[] => {
    if (view === null || !view.may_write) {
      return [];
    }
    const list: PaletteCommand[] = [
      {
        id: 'constraint-new',
        label: 'New constraint',
        section: 'Actions',
        keywords: ['freeze', 'release', 'merge gate'],
        icon: FiPlus,
        run: create,
      },
    ];
    for (const item of view.constraints) {
      if (!item.active) {
        continue;
      }
      const id = item.id;
      list.push({
        id: `constraint-lift-${id}`,
        label: `Lift ${id}`,
        section: 'Actions',
        keywords: ['constraint', 'unfreeze', item.reason],
        icon: FiUnlock,
        run: () => {
          lift(id);
        },
      });
    }
    return list;
  }, [view, create, lift]);
  useRegisterCommands(commands);
}

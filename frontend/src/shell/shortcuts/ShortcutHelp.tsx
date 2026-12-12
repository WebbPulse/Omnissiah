/**
 * The keyboard shortcut reference: a list of every registered shortcut
 * grouped by heading, and the dialog `?` opens it in.
 */

import type { ReactElement } from 'react';

import { Shortcut } from '../../ui/Kbd';
import { Dialog } from '../../vendor/webbpulse-ui/src';
import { useShortcutContext, useShortcutList } from './context';
import type { ShortcutBinding } from './registry';

/**
 * Groups shortcuts by heading, keeping first-seen order and dropping repeated keys.
 *
 * @param bindings - The shortcuts.
 * @returns Each heading with its shortcuts.
 */
function groupByScope(
  bindings: readonly ShortcutBinding[],
): readonly [string, readonly ShortcutBinding[]][] {
  const groups = new Map<string, ShortcutBinding[]>();
  const seen = new Set<string>();
  for (const binding of bindings) {
    const signature = `${binding.scope}\u0000${binding.keys}`;
    if (seen.has(signature)) {
      continue;
    }
    seen.add(signature);
    const group = groups.get(binding.scope) ?? [];
    group.push(binding);
    groups.set(binding.scope, group);
  }
  return [...groups.entries()];
}

/**
 * Lists every registered shortcut under its heading.
 *
 * @returns The list.
 */
export function ShortcutList(): ReactElement {
  const groups = groupByScope(useShortcutList());
  return (
    <div className="grid gap-5 sm:grid-cols-2">
      {groups.map(([scope, bindings]) => (
        <section key={scope} aria-label={scope}>
          <h3 className="mb-2 text-xs font-medium tracking-wide text-text-muted uppercase">
            {scope}
          </h3>
          <dl className="flex flex-col gap-1.5">
            {bindings.map((binding) => (
              <div key={binding.id} className="flex items-center justify-between gap-3">
                <dt className="text-sm text-text">{binding.label}</dt>
                <dd>
                  <Shortcut keys={binding.keys} />
                </dd>
              </div>
            ))}
          </dl>
        </section>
      ))}
    </div>
  );
}

/**
 * The dialog the `?` shortcut opens.
 *
 * @returns The dialog.
 */
export function ShortcutHelp(): ReactElement {
  const { helpOpen, setHelpOpen } = useShortcutContext();
  return (
    <Dialog open={helpOpen} onOpenChange={setHelpOpen} title="Keyboard shortcuts" size="lg">
      <ShortcutList />
    </Dialog>
  );
}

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

/** Props for {@link ShortcutList}. */
export interface ShortcutListProps {
  /**
   * `columns` lays the headings out side by side, for the dialog; `rows`
   * stacks them as full-width rows with 16px gutters, for a panel.
   */
  layout?: 'columns' | 'rows';
}

/**
 * Lists every registered shortcut under its heading.
 *
 * @param props - The layout.
 * @returns The list.
 */
export function ShortcutList({ layout = 'columns' }: ShortcutListProps): ReactElement {
  const groups = groupByScope(useShortcutList());
  if (layout === 'rows') {
    return (
      <div>
        {groups.map(([scope, bindings]) => (
          <section
            key={scope}
            aria-label={scope}
            className="border-b border-line py-1.5 last:border-b-0"
          >
            <h3 className="flex h-7 items-center px-4 text-xs font-medium text-text-faint">
              {scope}
            </h3>
            <dl>
              {bindings.map((binding) => (
                <div key={binding.id} className="flex h-8 items-center justify-between gap-3 px-4">
                  <dt className="truncate text-sm text-text" title={binding.label}>
                    {binding.label}
                  </dt>
                  <dd className="shrink-0">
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
  return (
    <div className="grid items-start gap-x-8 gap-y-5 sm:grid-cols-2">
      {groups.map(([scope, bindings]) => (
        <section key={scope} aria-label={scope}>
          <h3 className="mb-1 text-xs font-medium tracking-wide text-text-muted uppercase">
            {scope}
          </h3>
          <dl>
            {bindings.map((binding) => (
              <div key={binding.id} className="flex h-8 items-center justify-between gap-3">
                <dt className="truncate text-sm text-text" title={binding.label}>
                  {binding.label}
                </dt>
                <dd className="shrink-0">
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

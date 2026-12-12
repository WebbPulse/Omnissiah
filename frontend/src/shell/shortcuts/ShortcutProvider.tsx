/**
 * The shortcut provider: one document key listener that matches presses
 * against every registered shortcut, newest registration first.
 */

import { useEffect, useMemo, useState, type ReactElement, type ReactNode } from 'react';

import { ShortcutContext, type ShortcutContextValue } from './context';
import {
  createKeyMatcher,
  createShortcutRegistry,
  hasModifier,
  isModifierKey,
  isTypingTarget,
  type ShortcutRegistry,
} from './registry';

/** Props for {@link ShortcutProvider}. */
export interface ShortcutProviderProps {
  /** The registry to use; a fresh one by default. Tests pass their own. */
  registry?: ShortcutRegistry;
  /** The tree that registers shortcuts. */
  children: ReactNode;
}

/**
 * Provides the shortcut registry and listens for key presses on the document.
 *
 * @param props - The registry and children.
 * @returns The provider.
 */
export function ShortcutProvider({ registry, children }: ShortcutProviderProps): ReactElement {
  const [ownRegistry] = useState(createShortcutRegistry);
  const active = registry ?? ownRegistry;
  const [helpOpen, setHelpOpen] = useState(false);

  useEffect(() => {
    const matcher = createKeyMatcher();
    const onKeyDown = (event: KeyboardEvent): void => {
      if (event.defaultPrevented || event.isComposing || isModifierKey(event.key)) {
        return;
      }
      const typing = isTypingTarget(event.target);
      const candidates = [...active.list()]
        .reverse()
        .filter((binding) => !typing || binding.allowInInput || hasModifier(binding.steps));
      const result = matcher.feed(event, candidates);
      if (result.kind === 'none') {
        return;
      }
      event.preventDefault();
      if (result.kind === 'match') {
        result.binding.run(event);
      }
    };
    document.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [active]);

  const value = useMemo<ShortcutContextValue>(
    () => ({ registry: active, helpOpen, setHelpOpen }),
    [active, helpOpen],
  );

  return <ShortcutContext value={value}>{children}</ShortcutContext>;
}

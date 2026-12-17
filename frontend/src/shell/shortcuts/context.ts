/**
 * The shortcut context and the hooks features use to register keyboard
 * shortcuts and read the live list. The provider owns the single document
 * listener; a hook only adds and removes bindings.
 */

import { createContext, useContext, useEffect, useId, useRef, useSyncExternalStore } from 'react';

import {
  createShortcutRegistry,
  parseKeys,
  type ShortcutBinding,
  type ShortcutOptions,
  type ShortcutRegistry,
} from './registry';

/** What the shortcut provider shares. */
export interface ShortcutContextValue {
  /** The live registry. */
  registry: ShortcutRegistry;
  /** Whether the shortcut reference is open. */
  helpOpen: boolean;
  /** Opens or closes the shortcut reference. */
  setHelpOpen: (open: boolean) => void;
}

/** The shortcut context; null outside a provider. */
export const ShortcutContext = createContext<ShortcutContextValue | null>(null);

const fallbackRegistry = createShortcutRegistry();

const FALLBACK: ShortcutContextValue = {
  registry: fallbackRegistry,
  helpOpen: false,
  setHelpOpen: () => undefined,
};

/**
 * Reads the shortcut context, falling back to an inert registry outside a provider.
 *
 * @returns The context value.
 */
export function useShortcutContext(): ShortcutContextValue {
  return useContext(ShortcutContext) ?? FALLBACK;
}

/**
 * Registers a keyboard shortcut while the calling component is mounted.
 *
 * @param keys - The key spec, such as `mod+k`, `g c` or `?`.
 * @param handler - Runs when the shortcut fires.
 * @param options - Its label, reference heading and when it is active.
 */
export function useShortcut(
  keys: string,
  handler: (event: KeyboardEvent) => void,
  options: ShortcutOptions,
): void {
  const { registry } = useShortcutContext();
  const id = useId();
  const handlerRef = useRef(handler);
  const { label, scope = 'General', allowInInput = false, enabled = true } = options;

  useEffect(() => {
    handlerRef.current = handler;
  });

  useEffect(() => {
    if (!enabled) {
      return undefined;
    }
    const binding: ShortcutBinding = {
      id,
      keys,
      steps: parseKeys(keys),
      label,
      scope,
      allowInInput,
      run: (event) => {
        handlerRef.current(event);
      },
    };
    return registry.add(binding);
  }, [registry, id, keys, label, scope, allowInInput, enabled]);
}

/**
 * Reads the registered shortcuts, re-rendering when they change.
 *
 * @returns The shortcuts, newest last.
 */
export function useShortcutList(): readonly ShortcutBinding[] {
  const { registry } = useShortcutContext();
  return useSyncExternalStore(registry.subscribe, registry.list, registry.list);
}

/**
 * The person's display preferences beside the theme: row density and whether
 * the sidebar is collapsed to its icon rail. Each is a small store over
 * `localStorage`, read through `useSyncExternalStore`, so every control and
 * the shell stay in step and a reload keeps the choice.
 */

import { useCallback, useSyncExternalStore } from 'react';

import { themeStore } from '../theme';

export { themeStore };

/** Row density: comfortable rows or compact ones. */
export type Density = 'comfortable' | 'compact';

/** The densities, in the order a control lists them. */
export const DENSITIES: readonly Density[] = ['comfortable', 'compact'];

/** A preference held in `localStorage`. */
export interface PreferenceStore<T> {
  /** Reads the current value. */
  get: () => T;
  /** Stores a new value and tells every subscriber. */
  set: (value: T) => void;
  /** Subscribes to changes; returns the unsubscribe function. */
  subscribe: (listener: () => void) => () => void;
}

/**
 * Reads a key from `localStorage`, tolerating a storage that throws.
 *
 * @param key - The key.
 * @returns The stored string, or null.
 */
function readStorage(key: string): string | null {
  try {
    return globalThis.localStorage.getItem(key);
  } catch {
    return null;
  }
}

/**
 * Writes a key to `localStorage`, tolerating a storage that throws.
 *
 * @param key - The key.
 * @param value - The value.
 */
function writeStorage(key: string, value: string): void {
  try {
    globalThis.localStorage.setItem(key, value);
  } catch {
    return;
  }
}

/**
 * Builds a preference store over one `localStorage` key.
 *
 * @param key - The storage key.
 * @param parse - Turns the stored string into a value, or null when it is not one.
 * @param fallback - The value when nothing valid is stored.
 * @param onChange - Called with every value set.
 * @returns The store.
 */
export function createPreferenceStore<T extends string | boolean>(
  key: string,
  parse: (raw: string) => T | null,
  fallback: T,
  onChange?: (value: T) => void,
): PreferenceStore<T> {
  const listeners = new Set<() => void>();
  let cached: { raw: string | null; value: T } | null = null;
  const get = (): T => {
    const raw = readStorage(key);
    if (cached?.raw === raw) {
      return cached.value;
    }
    const value = raw === null ? fallback : (parse(raw) ?? fallback);
    cached = { raw, value };
    return value;
  };
  return {
    get,
    set(value: T): void {
      writeStorage(key, String(value));
      cached = { raw: String(value), value };
      onChange?.(value);
      for (const listener of [...listeners]) {
        listener();
      }
    },
    subscribe(listener: () => void): () => void {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
  };
}

/**
 * Writes the density onto `<html>`, where the tokens read it.
 *
 * @param density - The density.
 */
export function applyDensity(density: Density): void {
  if (typeof document === 'undefined') {
    return;
  }
  document.documentElement.dataset['density'] = density;
}

/** The stored row density. */
export const densityStore = createPreferenceStore<Density>(
  'omnissiah-density',
  (raw) => (raw === 'compact' || raw === 'comfortable' ? raw : null),
  'comfortable',
  applyDensity,
);

/** Whether the sidebar is collapsed to its icon rail. */
export const sidebarCollapsedStore = createPreferenceStore<boolean>(
  'omnissiah-sidebar-collapsed',
  (raw) => (raw === 'true' ? true : raw === 'false' ? false : null),
  false,
);

/**
 * Reads a preference and re-renders when it changes.
 *
 * @param store - The preference.
 * @returns The value and a setter.
 */
export function usePreference<T extends string | boolean>(
  store: PreferenceStore<T>,
): [T, (value: T) => void] {
  const value = useSyncExternalStore(store.subscribe, store.get, store.get);
  const set = useCallback(
    (next: T) => {
      store.set(next);
    },
    [store],
  );
  return [value, set];
}

/**
 * Applies every stored preference to the document before the first paint.
 */
export function applyStoredPreferences(): void {
  themeStore.apply();
  applyDensity(densityStore.get());
}

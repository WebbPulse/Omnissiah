/**
 * One persisted light, dark or system theme preference per application,
 * painted as an attribute on `<html>` and read through
 * `useSyncExternalStore`.
 *
 * The store writes the resolved theme, never `system`, to the attribute, so a
 * stylesheet needs only `[data-theme='light']` and `[data-theme='dark']`
 * rules. A `system` preference follows `prefers-color-scheme` as it changes,
 * and other tabs follow a change through the `storage` event. Tokens and
 * colours stay with each application.
 *
 * @packageDocumentation
 */

import { useSyncExternalStore } from 'react';

/** What a person can choose. */
export type ThemePreference = 'system' | 'light' | 'dark';

/** What the page is painted in once `system` is resolved. */
export type ResolvedTheme = 'light' | 'dark';

/** The preference and what it resolves to right now. */
export interface ThemeSnapshot {
  /** The stored choice, or the default when nothing is stored. */
  preference: ThemePreference;
  /** The theme the page is painted in. */
  resolved: ResolvedTheme;
}

/** The browser chrome colour for each resolved theme. */
export interface ThemeColors {
  light: string;
  dark: string;
}

/** How a theme store is persisted and painted. */
export interface ThemeStoreOptions {
  /** The localStorage key. Keep each product's existing key. */
  storageKey: string;
  /** The preference a browser with nothing stored gets. */
  defaultPreference: ThemePreference;
  /**
   * The `<meta name="theme-color">` content for each resolved theme. Left
   * untouched when omitted.
   */
  themeColor?: ThemeColors;
  /**
   * The preferences `toggle` steps through, in order. Defaults to
   * `['light', 'dark']`. From a preference not in the list, `toggle` moves to
   * the opposite of what is showing.
   */
  modes?: readonly ThemePreference[];
  /** The attribute written on `<html>`. Defaults to `data-theme`. */
  attribute?: string;
  /**
   * What a `system` preference resolves to where there is no `window`, such
   * as a prerender. Defaults to `light`.
   */
  serverResolved?: ResolvedTheme;
}

/** A theme preference store, shared by every control that shows or sets it. */
export interface ThemeStore {
  /**
   * Registers a listener for any change: a choice made here, one made in
   * another tab, or the operating system switching while the preference is
   * `system`.
   */
  subscribe: (listener: () => void) => () => void;
  /** The current snapshot, the same object until something changes. */
  getSnapshot: () => ThemeSnapshot;
  /** The snapshot a server and a hydrating render draw with. */
  getServerSnapshot: () => ThemeSnapshot;
  /** Stores, paints and announces a preference. */
  setPreference: (preference: ThemePreference) => void;
  /** Moves to the next preference in `modes`. */
  toggle: () => void;
  /** Paints the current snapshot onto the document. */
  apply: () => void;
}

/** What {@link useTheme} returns. */
export interface ThemeState extends ThemeSnapshot {
  /** Stores, paints and announces a preference. */
  setPreference: (preference: ThemePreference) => void;
  /** Moves to the next preference in the store's `modes`. */
  toggle: () => void;
}

const DARK_QUERY = '(prefers-color-scheme: dark)';

const DEFAULT_ATTRIBUTE = 'data-theme';

const DEFAULT_MODES: readonly ThemePreference[] = ['light', 'dark'];

/**
 * Narrows a stored string to a preference.
 *
 * @param value - The stored value.
 * @returns The preference, or null when the value is not one.
 */
function parsePreference(value: string | null): ThemePreference | null {
  return value === 'system' || value === 'light' || value === 'dark'
    ? value
    : null;
}

/**
 * Reads a stored preference, treating blocked storage as nothing stored.
 *
 * @param key - The localStorage key.
 * @returns The stored preference, or null.
 */
function readStored(key: string): ThemePreference | null {
  try {
    if (typeof localStorage === 'undefined') return null;
    return parsePreference(localStorage.getItem(key));
  } catch {
    return null;
  }
}

/**
 * Stores a preference.
 *
 * @param key - The localStorage key.
 * @param preference - The preference to store.
 * @returns Whether storage accepted the write.
 */
function writeStored(key: string, preference: ThemePreference): boolean {
  try {
    if (typeof localStorage === 'undefined') return false;
    localStorage.setItem(key, preference);
    return true;
  } catch {
    return false;
  }
}

/**
 * The operating system's colour scheme media query, where there is one.
 *
 * @returns The media query list, or null.
 */
function darkQuery(): MediaQueryList | null {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function')
    return null;
  return window.matchMedia(DARK_QUERY);
}

/**
 * Resolves a preference against the operating system.
 *
 * @param preference - The preference.
 * @param fallback - What `system` resolves to when the OS cannot be asked.
 * @returns The theme to paint.
 */
function resolve(
  preference: ThemePreference,
  fallback: ResolvedTheme
): ResolvedTheme {
  if (preference !== 'system') return preference;
  const query = darkQuery();
  if (query === null) return fallback;
  return query.matches ? 'dark' : 'light';
}

/**
 * Creates a theme store. Safe to call where there is no `window`; nothing is
 * read or painted until a snapshot is asked for or a preference is set.
 *
 * @param options - Storage key, default, theme colours and toggle modes.
 * @returns The store.
 */
export function createThemeStore(options: ThemeStoreOptions): ThemeStore {
  const {
    storageKey,
    defaultPreference,
    themeColor,
    modes = DEFAULT_MODES,
    attribute = DEFAULT_ATTRIBUTE,
    serverResolved = 'light',
  } = options;

  const listeners = new Set<() => void>();
  let unstoredPreference: ThemePreference | null = null;
  let current: ThemeSnapshot | null = null;

  const serverSnapshot: ThemeSnapshot = {
    preference: defaultPreference,
    resolved:
      defaultPreference === 'system' ? serverResolved : defaultPreference,
  };

  /**
   * Reads the stored preference and resolves it, keeping the previous snapshot object when neither changed.
   *
   * @returns The current snapshot.
   */
  const read = (): ThemeSnapshot => {
    const preference =
      readStored(storageKey) ?? unstoredPreference ?? defaultPreference;
    const resolved = resolve(preference, serverResolved);
    if (current?.preference === preference && current.resolved === resolved) {
      return current;
    }
    current = { preference, resolved };
    return current;
  };

  /**
   * Writes the resolved theme onto `<html>` and the theme-color meta.
   *
   * @param snapshot - The snapshot to paint.
   */
  const paint = (snapshot: ThemeSnapshot): void => {
    if (typeof document === 'undefined') return;
    document.documentElement.setAttribute(attribute, snapshot.resolved);
    if (themeColor === undefined) return;
    document
      .querySelector('meta[name="theme-color"]')
      ?.setAttribute('content', themeColor[snapshot.resolved]);
  };

  /**
   * Repaints from storage and tells every listener.
   */
  const refresh = (): void => {
    paint(read());
    for (const listener of [...listeners]) listener();
  };

  /**
   * Follows a change another tab made to this key, or a cleared storage.
   *
   * @param event - The storage event.
   */
  const onStorage = (event: StorageEvent): void => {
    if (event.key !== null && event.key !== storageKey) return;
    refresh();
  };

  /**
   * Follows the operating system while the preference is `system`.
   */
  const onSystemChange = (): void => {
    if (read().preference === 'system') refresh();
  };

  let query: MediaQueryList | null = null;

  /**
   * Starts listening to other tabs and the operating system.
   */
  const start = (): void => {
    window.addEventListener('storage', onStorage);
    query = darkQuery();
    query?.addEventListener('change', onSystemChange);
  };

  /**
   * Stops listening to other tabs and the operating system.
   */
  const stop = (): void => {
    window.removeEventListener('storage', onStorage);
    query?.removeEventListener('change', onSystemChange);
    query = null;
  };

  /**
   * Registers a change listener, listening to the page while any is registered.
   *
   * @param listener - Called after every change.
   * @returns A function that removes the listener.
   */
  const subscribe = (listener: () => void): (() => void) => {
    if (typeof window === 'undefined') return () => undefined;
    if (listeners.size === 0) start();
    listeners.add(listener);
    return () => {
      if (!listeners.delete(listener)) return;
      if (listeners.size === 0) stop();
    };
  };

  /**
   * Stores, paints and announces a preference, holding it in memory when storage refuses the write.
   *
   * @param preference - The chosen preference.
   */
  const setPreference = (preference: ThemePreference): void => {
    unstoredPreference = writeStored(storageKey, preference)
      ? null
      : preference;
    refresh();
  };

  /**
   * Moves to the next preference in `modes`, or to the opposite of what is showing.
   */
  const toggle = (): void => {
    const { preference, resolved } = read();
    const index = modes.indexOf(preference);
    if (index !== -1 && modes.length > 0) {
      const next = modes[(index + 1) % modes.length];
      if (next !== undefined) setPreference(next);
      return;
    }
    const opposite: ResolvedTheme = resolved === 'dark' ? 'light' : 'dark';
    setPreference(modes.includes(opposite) ? opposite : (modes[0] ?? opposite));
  };

  return {
    subscribe,
    getSnapshot: read,
    getServerSnapshot: () => serverSnapshot,
    setPreference,
    toggle,
    apply: () => {
      paint(read());
    },
  };
}

/**
 * Reads a theme store and re-renders whenever it changes. A server and a
 * hydrating render see the store's server snapshot, so markup that depends on
 * the theme matches the prerendered HTML.
 *
 * @param store - The application's theme store.
 * @returns The preference, the resolved theme and the store's setters.
 */
export function useTheme(store: ThemeStore): ThemeState {
  const snapshot = useSyncExternalStore(
    store.subscribe,
    store.getSnapshot,
    store.getServerSnapshot
  );
  return {
    preference: snapshot.preference,
    resolved: snapshot.resolved,
    setPreference: store.setPreference,
    toggle: store.toggle,
  };
}

/**
 * Serialises a value as a JavaScript literal that is safe inside an inline
 * `<script>`.
 *
 * @param value - The value.
 * @returns The literal.
 */
function scriptLiteral(value: unknown): string {
  return JSON.stringify(value)
    .replace(/</g, '\\u003c')
    .replace(/\u2028/g, '\\u2028')
    .replace(/\u2029/g, '\\u2029');
}

/**
 * Builds an inline script for `<head>` that paints the stored theme before the
 * bundle loads, so the first frame is not in the wrong theme. It applies the
 * same rules as the store built from the same options, and does nothing when
 * storage is blocked beyond falling back to the default.
 *
 * @param options - The options the application's store is created with.
 * @returns The script body, without the `<script>` tags.
 */
export function themeBootScript(
  options: Pick<
    ThemeStoreOptions,
    | 'storageKey'
    | 'defaultPreference'
    | 'themeColor'
    | 'attribute'
    | 'serverResolved'
  >
): string {
  const config = {
    k: options.storageKey,
    d: options.defaultPreference,
    a: options.attribute ?? DEFAULT_ATTRIBUTE,
    f: options.serverResolved ?? 'light',
    c: options.themeColor ?? null,
  };
  return [
    '(function(){',
    `var o=${scriptLiteral(config)};`,
    'var p=null;',
    'try{p=localStorage.getItem(o.k);}catch(e){}',
    "if(p!=='system'&&p!=='light'&&p!=='dark'){p=o.d;}",
    'var r=p;',
    "if(p==='system'){r=o.f;",
    "try{if(window.matchMedia){r=window.matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light';}}catch(e){}}",
    'document.documentElement.setAttribute(o.a,r);',
    "if(o.c){var m=document.querySelector('meta[name=\"theme-color\"]');if(m){m.setAttribute('content',o.c[r]);}}",
    '})();',
  ].join('');
}

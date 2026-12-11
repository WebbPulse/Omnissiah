import { runInThisContext } from 'node:vm';

import { act, renderHook } from '@testing-library/react';
import { renderToString } from 'react-dom/server';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  createThemeStore,
  themeBootScript,
  useTheme,
  type ThemeStore,
  type ThemeStoreOptions,
} from './theme';

const KEY = 'test-theme';
const COLORS = { light: '#ffffff', dark: '#141518' };

/** A controllable stand-in for the dark colour scheme media query. */
interface FakeMediaQuery {
  matches: boolean;
  media: string;
  addEventListener: (type: string, listener: () => void) => void;
  removeEventListener: (type: string, listener: () => void) => void;
  listenerCount: () => number;
  switchTo: (dark: boolean) => void;
}

/**
 * Installs a fake `window.matchMedia` answering the dark scheme query.
 *
 * @param dark - Whether the operating system starts dark.
 * @returns The fake media query.
 */
function fakeColorScheme(dark: boolean): FakeMediaQuery {
  const listeners = new Set<() => void>();
  const query: FakeMediaQuery = {
    matches: dark,
    media: '(prefers-color-scheme: dark)',
    addEventListener: (_type, listener) => {
      listeners.add(listener);
    },
    removeEventListener: (_type, listener) => {
      listeners.delete(listener);
    },
    listenerCount: () => listeners.size,
    switchTo: (next) => {
      query.matches = next;
      for (const listener of [...listeners]) listener();
    },
  };
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    writable: true,
    value: () => query,
  });
  return query;
}

/**
 * Creates a store with test defaults.
 *
 * @param overrides - Options to change.
 * @returns The store.
 */
function store(overrides: Partial<ThemeStoreOptions> = {}): ThemeStore {
  return createThemeStore({
    storageKey: KEY,
    defaultPreference: 'system',
    themeColor: COLORS,
    ...overrides,
  });
}

/**
 * The theme-color meta content.
 *
 * @returns The content attribute, or null.
 */
function metaColor(): string | null {
  return (
    document
      .querySelector('meta[name="theme-color"]')
      ?.getAttribute('content') ?? null
  );
}

/**
 * Sends the storage event another tab's write would produce.
 *
 * @param key - The key that changed, or null for a cleared storage.
 */
function otherTabWrote(key: string | null): void {
  window.dispatchEvent(new StorageEvent('storage', { key }));
}

/**
 * Builds an in-memory localStorage, so the suite does not depend on which
 * runtime supplies one.
 *
 * @returns The storage methods the store uses.
 */
function memoryStorage() {
  const entries = new Map<string, string>();
  return {
    getItem: (key: string) => entries.get(key) ?? null,
    setItem: (key: string, value: string) => {
      entries.set(key, value);
    },
    removeItem: (key: string) => {
      entries.delete(key);
    },
    clear: () => {
      entries.clear();
    },
  };
}

beforeEach(() => {
  vi.stubGlobal('localStorage', memoryStorage());
  document.documentElement.removeAttribute('data-theme');
  document.documentElement.removeAttribute('data-mode');
  document.head.innerHTML = '<meta name="theme-color" content="initial" />';
  fakeColorScheme(false);
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  Reflect.deleteProperty(window, 'matchMedia');
});

describe('createThemeStore', () => {
  it('starts at the default preference when nothing is stored', () => {
    const theme = store({ defaultPreference: 'dark' });
    expect(theme.getSnapshot()).toEqual({
      preference: 'dark',
      resolved: 'dark',
    });
  });

  it('reads a stored preference and ignores an invalid one', () => {
    localStorage.setItem(KEY, 'light');
    expect(store({ defaultPreference: 'dark' }).getSnapshot().preference).toBe(
      'light'
    );
    localStorage.setItem(KEY, 'sepia');
    expect(store({ defaultPreference: 'dark' }).getSnapshot().preference).toBe(
      'dark'
    );
  });

  it('returns the same snapshot object until something changes', () => {
    const theme = store();
    const first = theme.getSnapshot();
    expect(theme.getSnapshot()).toBe(first);
    theme.setPreference('dark');
    expect(theme.getSnapshot()).not.toBe(first);
  });

  it('stores, paints and announces a chosen preference', () => {
    const theme = store();
    const listener = vi.fn();
    theme.subscribe(listener);
    theme.setPreference('dark');
    expect(localStorage.getItem(KEY)).toBe('dark');
    expect(document.documentElement.getAttribute('data-theme')).toBe('dark');
    expect(metaColor()).toBe(COLORS.dark);
    expect(listener).toHaveBeenCalledOnce();
  });

  it('leaves the theme-color meta alone without theme colours', () => {
    const theme = createThemeStore({
      storageKey: KEY,
      defaultPreference: 'light',
    });
    theme.setPreference('dark');
    expect(metaColor()).toBe('initial');
  });

  it('writes a custom attribute', () => {
    const theme = store({ attribute: 'data-mode' });
    theme.setPreference('light');
    expect(document.documentElement.getAttribute('data-mode')).toBe('light');
    expect(document.documentElement.hasAttribute('data-theme')).toBe(false);
  });

  it('keeps a choice in memory when storage refuses the write', () => {
    vi.spyOn(localStorage, 'setItem').mockImplementation(() => {
      throw new Error('QuotaExceededError');
    });
    const theme = store();
    theme.setPreference('dark');
    expect(theme.getSnapshot().preference).toBe('dark');
    expect(document.documentElement.getAttribute('data-theme')).toBe('dark');
  });

  it('paints the current snapshot on apply', () => {
    localStorage.setItem(KEY, 'dark');
    store().apply();
    expect(document.documentElement.getAttribute('data-theme')).toBe('dark');
    expect(metaColor()).toBe(COLORS.dark);
  });
});

describe('system resolution', () => {
  it('resolves system against prefers-color-scheme', () => {
    fakeColorScheme(true);
    expect(store().getSnapshot()).toEqual({
      preference: 'system',
      resolved: 'dark',
    });
  });

  it('resolves system to the server fallback without matchMedia', () => {
    Reflect.deleteProperty(window, 'matchMedia');
    expect(store({ serverResolved: 'dark' }).getSnapshot().resolved).toBe(
      'dark'
    );
  });

  it('follows the operating system while the preference is system', () => {
    const query = fakeColorScheme(false);
    const theme = store();
    const listener = vi.fn();
    theme.subscribe(listener);
    query.switchTo(true);
    expect(listener).toHaveBeenCalledOnce();
    expect(theme.getSnapshot().resolved).toBe('dark');
    expect(document.documentElement.getAttribute('data-theme')).toBe('dark');
    expect(metaColor()).toBe(COLORS.dark);
  });

  it('ignores the operating system once a theme is chosen', () => {
    const query = fakeColorScheme(false);
    const theme = store();
    theme.setPreference('light');
    const listener = vi.fn();
    theme.subscribe(listener);
    query.switchTo(true);
    expect(listener).not.toHaveBeenCalled();
    expect(theme.getSnapshot().resolved).toBe('light');
  });
});

describe('cross-tab sync', () => {
  it('follows a change another tab made', () => {
    const theme = store();
    const listener = vi.fn();
    theme.subscribe(listener);
    localStorage.setItem(KEY, 'dark');
    otherTabWrote(KEY);
    expect(listener).toHaveBeenCalledOnce();
    expect(theme.getSnapshot().preference).toBe('dark');
    expect(document.documentElement.getAttribute('data-theme')).toBe('dark');
  });

  it('follows another tab clearing storage', () => {
    localStorage.setItem(KEY, 'dark');
    const theme = store({ defaultPreference: 'light' });
    const listener = vi.fn();
    theme.subscribe(listener);
    localStorage.clear();
    otherTabWrote(null);
    expect(listener).toHaveBeenCalledOnce();
    expect(theme.getSnapshot().preference).toBe('light');
  });

  it('ignores other keys', () => {
    const theme = store();
    const listener = vi.fn();
    theme.subscribe(listener);
    otherTabWrote('something-else');
    expect(listener).not.toHaveBeenCalled();
  });

  it('stops listening once the last listener leaves', () => {
    const query = fakeColorScheme(false);
    const theme = store();
    const listener = vi.fn();
    const unsubscribe = theme.subscribe(listener);
    expect(query.listenerCount()).toBe(1);
    unsubscribe();
    unsubscribe();
    expect(query.listenerCount()).toBe(0);
    otherTabWrote(KEY);
    expect(listener).not.toHaveBeenCalled();
  });
});

describe('toggle', () => {
  it('flips between light and dark by default', () => {
    const theme = store({ defaultPreference: 'light' });
    theme.toggle();
    expect(theme.getSnapshot().preference).toBe('dark');
    theme.toggle();
    expect(theme.getSnapshot().preference).toBe('light');
  });

  it('moves from system to the opposite of what is showing', () => {
    fakeColorScheme(true);
    const theme = store();
    theme.toggle();
    expect(theme.getSnapshot().preference).toBe('light');
  });

  it('cycles through custom modes in order', () => {
    const theme = store({
      defaultPreference: 'dark',
      modes: ['dark', 'light', 'system'],
    });
    theme.toggle();
    expect(theme.getSnapshot().preference).toBe('light');
    theme.toggle();
    expect(theme.getSnapshot().preference).toBe('system');
    theme.toggle();
    expect(theme.getSnapshot().preference).toBe('dark');
  });
});

describe('useTheme', () => {
  it('re-renders with the store and exposes its setters', () => {
    const theme = store({ defaultPreference: 'light' });
    const { result } = renderHook(() => useTheme(theme));
    expect(result.current.preference).toBe('light');
    expect(result.current.resolved).toBe('light');

    act(() => {
      result.current.toggle();
    });
    expect(result.current.preference).toBe('dark');

    act(() => {
      result.current.setPreference('system');
    });
    expect(result.current.preference).toBe('system');
    expect(result.current.resolved).toBe('light');
  });

  it('follows another tab', () => {
    const theme = store({ defaultPreference: 'light' });
    const { result } = renderHook(() => useTheme(theme));
    act(() => {
      localStorage.setItem(KEY, 'dark');
      otherTabWrote(KEY);
    });
    expect(result.current.resolved).toBe('dark');
  });

  it('renders the server snapshot on a server', () => {
    localStorage.setItem(KEY, 'dark');
    const theme = store({ serverResolved: 'light' });
    /**
     * Renders the resolved theme.
     *
     * @returns The resolved theme as text.
     */
    function Probe() {
      const { preference, resolved } = useTheme(theme);
      return `${preference}:${resolved}`;
    }
    expect(renderToString(<Probe />)).toBe('system:light');
  });
});

describe('themeBootScript', () => {
  /**
   * Runs a boot script the way an inline `<script>` would, as a classic script
   * against the page's global scope.
   *
   * @param script - The script body.
   */
  function run(script: string): void {
    runInThisContext(script);
  }

  const options = {
    storageKey: KEY,
    defaultPreference: 'dark',
    themeColor: COLORS,
  } as const;

  it('paints the default when nothing is stored', () => {
    run(themeBootScript(options));
    expect(document.documentElement.getAttribute('data-theme')).toBe('dark');
    expect(metaColor()).toBe(COLORS.dark);
  });

  it('paints a stored preference', () => {
    localStorage.setItem(KEY, 'light');
    run(themeBootScript(options));
    expect(document.documentElement.getAttribute('data-theme')).toBe('light');
    expect(metaColor()).toBe(COLORS.light);
  });

  it('resolves a stored system preference', () => {
    fakeColorScheme(true);
    localStorage.setItem(KEY, 'system');
    run(themeBootScript({ ...options, attribute: 'data-mode' }));
    expect(document.documentElement.getAttribute('data-mode')).toBe('dark');
  });

  it('matches the store built from the same options', () => {
    localStorage.setItem(KEY, 'light');
    run(themeBootScript(options));
    expect(document.documentElement.getAttribute('data-theme')).toBe(
      createThemeStore(options).getSnapshot().resolved
    );
  });

  it('cannot close the script element it is inlined into', () => {
    const script = themeBootScript({
      ...options,
      storageKey: '</script><script>alert(1)</script>',
    });
    expect(script).not.toContain('</script>');
    run(script);
  });
});

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { createThemeStore } from './theme';

beforeEach(() => {
  vi.stubGlobal('localStorage', undefined);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('createThemeStore without a window', () => {
  it('resolves to the server fallback and never touches the page', () => {
    const theme = createThemeStore({
      storageKey: 'test-theme',
      defaultPreference: 'system',
      themeColor: { light: '#fff', dark: '#000' },
      serverResolved: 'dark',
    });
    expect(theme.getSnapshot()).toEqual({
      preference: 'system',
      resolved: 'dark',
    });
    expect(theme.getServerSnapshot()).toEqual({
      preference: 'system',
      resolved: 'dark',
    });
    const unsubscribe = theme.subscribe(() => undefined);
    expect(() => {
      unsubscribe();
      theme.setPreference('light');
      theme.toggle();
      theme.apply();
    }).not.toThrow();
  });

  it('resolves an explicit default without consulting anything', () => {
    const theme = createThemeStore({
      storageKey: 'test-theme',
      defaultPreference: 'light',
    });
    expect(theme.getServerSnapshot()).toEqual({
      preference: 'light',
      resolved: 'light',
    });
  });
});

import { act, cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it } from 'vitest';

import {
  ThemeToggle,
  type ThemeToggleMode,
  type ThemeToggleSnapshot,
  type ThemeToggleStore,
} from './index';

afterEach(cleanup);

/** A test store that also lets a test change the theme from outside. */
interface FakeStore extends ThemeToggleStore {
  /** Sets the preference as another control would. */
  set: (preference: ThemeToggleMode) => void;
}

/**
 * Builds a theme store cycling through `modes`, resolving `system` to dark.
 *
 * @param modes - The cycle `toggle` steps through.
 * @returns The store.
 */
function fakeStore(
  modes: readonly ThemeToggleMode[] = ['light', 'dark', 'system']
): FakeStore {
  const listeners = new Set<() => void>();
  let snapshot: ThemeToggleSnapshot = {
    preference: modes[0] ?? 'light',
    resolved: 'light',
  };
  const set = (preference: ThemeToggleMode): void => {
    snapshot = {
      preference,
      resolved: preference === 'light' ? 'light' : 'dark',
    };
    for (const listener of listeners) {
      listener();
    }
  };
  return {
    subscribe: (listener) => {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    getSnapshot: () => snapshot,
    getServerSnapshot: () => snapshot,
    toggle: () => {
      const index = modes.indexOf(snapshot.preference);
      set(modes[(index + 1) % modes.length] ?? 'light');
    },
    set,
  };
}

describe('ThemeToggle', () => {
  it('cycles through the store modes, naming each theme', async () => {
    const user = userEvent.setup();
    render(<ThemeToggle store={fakeStore()} />);
    const button = screen.getByRole('button', { name: 'Light theme' });
    await user.click(button);
    expect(button.getAttribute('aria-label')).toBe('Dark theme');
    await user.click(button);
    expect(button.getAttribute('aria-label')).toBe('System theme (dark)');
    expect(button.getAttribute('data-theme-preference')).toBe('system');
    await user.click(button);
    expect(button.getAttribute('aria-label')).toBe('Light theme');
  });

  it('shows a change made elsewhere in the store', () => {
    const store = fakeStore();
    render(<ThemeToggle store={store} />);
    act(() => {
      store.set('dark');
    });
    expect(screen.getByRole('button', { name: 'Dark theme' })).toBeTruthy();
  });

  it('takes a custom label and draws a decorative glyph', () => {
    render(
      <ThemeToggle
        store={fakeStore(['dark', 'light'])}
        getLabel={({ preference }) => `Theme: ${preference}`}
      />
    );
    const button = screen.getByRole('button', { name: 'Theme: dark' });
    expect(button.getAttribute('title')).toBe('Theme: dark');
    expect(button.querySelector('svg')?.getAttribute('aria-hidden')).toBe(
      'true'
    );
    expect(button.className).toBe(
      'wp-button wp-button--ghost wp-button--icon wp-theme-toggle'
    );
  });
});

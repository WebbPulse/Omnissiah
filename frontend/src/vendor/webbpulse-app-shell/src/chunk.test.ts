import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type * as ChunkModule from './chunk';

/**
 * Builds an in-memory stand-in for sessionStorage.
 *
 * @param initial - Entries to start with.
 * @returns The store and its backing map.
 */
function memoryStorage(initial: Record<string, string> = {}) {
  const entries = new Map(Object.entries(initial));
  return {
    entries,
    storage: {
      getItem: (key: string) => entries.get(key) ?? null,
      setItem: (key: string, value: string) => {
        entries.set(key, value);
      },
      removeItem: (key: string) => {
        entries.delete(key);
      },
    },
  };
}

let chunk: typeof ChunkModule;

beforeEach(async () => {
  vi.resetModules();
  chunk = await import('./chunk');
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('isChunkLoadError', () => {
  it.each([
    'Failed to fetch dynamically imported module: https://x/assets/a.js',
    'error loading dynamically imported module: https://x/assets/a.js',
    'Importing a module script failed.',
    'Unable to preload CSS for /assets/a.css',
    "'text/html' is not a valid JavaScript MIME type.",
    'Loading chunk 123 failed.',
    'Loading CSS chunk page-a failed.',
  ])('recognises %s', (message) => {
    expect(chunk.isChunkLoadError(new Error(message))).toBe(true);
  });

  it('recognises an error named ChunkLoadError', () => {
    const error = new Error('anything');
    error.name = 'ChunkLoadError';
    expect(chunk.isChunkLoadError(error)).toBe(true);
  });

  it('rejects other errors and non errors', () => {
    expect(chunk.isChunkLoadError(new Error('boom'))).toBe(false);
    expect(chunk.isChunkLoadError('Loading chunk 1 failed.')).toBe(false);
    expect(chunk.isChunkLoadError(undefined)).toBe(false);
  });
});

describe('reloadOnceForChunkError', () => {
  it('reloads and records the time', () => {
    const { entries, storage } = memoryStorage();
    vi.stubGlobal('sessionStorage', storage);
    const reload = vi.fn();
    expect(chunk.reloadOnceForChunkError({ reload, now: () => 1_000 })).toBe(
      true
    );
    expect(reload).toHaveBeenCalledOnce();
    expect(entries.get(chunk.DEFAULT_CHUNK_RELOAD_STORAGE_KEY)).toBe('1000');
  });

  it('refuses a second reload inside the window', () => {
    const { storage } = memoryStorage({
      [chunk.DEFAULT_CHUNK_RELOAD_STORAGE_KEY]: '1000',
    });
    vi.stubGlobal('sessionStorage', storage);
    const reload = vi.fn();
    const now = () => 1_000 + chunk.DEFAULT_CHUNK_RELOAD_WINDOW_MS - 1;
    expect(chunk.reloadOnceForChunkError({ reload, now })).toBe(false);
    expect(reload).not.toHaveBeenCalled();
  });

  it('reloads again once the window has passed', () => {
    const { storage } = memoryStorage({
      [chunk.DEFAULT_CHUNK_RELOAD_STORAGE_KEY]: '1000',
    });
    vi.stubGlobal('sessionStorage', storage);
    const reload = vi.fn();
    const now = () => 1_000 + chunk.DEFAULT_CHUNK_RELOAD_WINDOW_MS;
    expect(chunk.reloadOnceForChunkError({ reload, now })).toBe(true);
    expect(reload).toHaveBeenCalledOnce();
  });

  it('honours a custom key and window', () => {
    const { entries, storage } = memoryStorage({ other: '1000' });
    vi.stubGlobal('sessionStorage', storage);
    const reload = vi.fn();
    const options = { storageKey: 'other', windowMs: 10, reload };
    expect(
      chunk.reloadOnceForChunkError({ ...options, now: () => 1_005 })
    ).toBe(false);
    expect(
      chunk.reloadOnceForChunkError({ ...options, now: () => 1_010 })
    ).toBe(true);
    expect(entries.get('other')).toBe('1010');
  });

  it('ignores a stored value that is not a number', () => {
    const { storage } = memoryStorage({
      [chunk.DEFAULT_CHUNK_RELOAD_STORAGE_KEY]: 'garbage',
    });
    vi.stubGlobal('sessionStorage', storage);
    expect(chunk.reloadOnceForChunkError({ reload: vi.fn() })).toBe(true);
  });

  it('never reloads when the reload cannot be recorded', () => {
    vi.stubGlobal('sessionStorage', {
      getItem: () => null,
      setItem: () => {
        throw new Error('QuotaExceededError');
      },
    });
    const reload = vi.fn();
    expect(chunk.reloadOnceForChunkError({ reload })).toBe(false);
    expect(reload).not.toHaveBeenCalled();
  });

  it('does nothing where there is no sessionStorage', () => {
    vi.stubGlobal('sessionStorage', undefined);
    const reload = vi.fn();
    expect(chunk.reloadOnceForChunkError({ reload })).toBe(false);
    expect(reload).not.toHaveBeenCalled();
  });

  it('reloads the page by default', () => {
    vi.stubGlobal('sessionStorage', memoryStorage().storage);
    const reload = vi.fn();
    vi.stubGlobal('location', { reload });
    expect(chunk.reloadOnceForChunkError()).toBe(true);
    expect(reload).toHaveBeenCalledOnce();
  });
});

describe('joinChunkReload', () => {
  it('joins a reload this page already started', () => {
    vi.stubGlobal('sessionStorage', memoryStorage().storage);
    const reload = vi.fn();
    expect(chunk.joinChunkReload({ reload, now: () => 1_000 })).toBe(true);
    expect(chunk.joinChunkReload({ reload, now: () => 1_001 })).toBe(true);
    expect(reload).toHaveBeenCalledOnce();
  });

  it('reports no reload when none started and the window refuses one', () => {
    vi.stubGlobal(
      'sessionStorage',
      memoryStorage({ [chunk.DEFAULT_CHUNK_RELOAD_STORAGE_KEY]: '1000' })
        .storage
    );
    const reload = vi.fn();
    expect(chunk.joinChunkReload({ reload, now: () => 1_001 })).toBe(false);
    expect(reload).not.toHaveBeenCalled();
  });
});

describe('installChunkRecovery', () => {
  it('is a no-op where there is no window', () => {
    const uninstall = chunk.installChunkRecovery({ reload: vi.fn() });
    expect(() => {
      uninstall();
    }).not.toThrow();
  });

  it('reloads once on vite:preloadError until uninstalled', () => {
    const target = new EventTarget();
    vi.stubGlobal('window', target);
    vi.stubGlobal('sessionStorage', memoryStorage().storage);
    const reload = vi.fn();
    let now = 1_000;
    const uninstall = chunk.installChunkRecovery({
      reload,
      windowMs: 10,
      now: () => now,
    });

    target.dispatchEvent(new Event('vite:preloadError'));
    target.dispatchEvent(new Event('vite:preloadError'));
    expect(reload).toHaveBeenCalledOnce();

    uninstall();
    now = 2_000;
    target.dispatchEvent(new Event('vite:preloadError'));
    expect(reload).toHaveBeenCalledOnce();
  });

  it('leaves the event uncancelled', () => {
    const target = new EventTarget();
    vi.stubGlobal('window', target);
    vi.stubGlobal('sessionStorage', memoryStorage().storage);
    chunk.installChunkRecovery({ reload: vi.fn() });
    const event = new Event('vite:preloadError', { cancelable: true });
    target.dispatchEvent(event);
    expect(event.defaultPrevented).toBe(false);
  });
});

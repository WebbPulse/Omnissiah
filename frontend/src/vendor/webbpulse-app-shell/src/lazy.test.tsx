import { act, cleanup, render, screen } from '@testing-library/react';
import { Suspense, type ReactNode } from 'react';
import { renderToString } from 'react-dom/server';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type * as ChunkModule from './chunk';
import type * as BoundaryModule from './ErrorBoundary';
import type * as LazyModule from './lazy';

let lazyWithRecovery: typeof LazyModule.lazyWithRecovery;
let ErrorBoundary: typeof BoundaryModule.ErrorBoundary;
let chunk: typeof ChunkModule;

/**
 * Renders a greeting.
 *
 * @param props - Who to greet.
 * @returns The greeting.
 */
function Greeting(props: { name: string }): ReactNode {
  return `hello ${props.name}`;
}

/**
 * Wraps a tree in a boundary and a Suspense fallback.
 *
 * @param props - The tree.
 * @returns The wrapped tree.
 */
function Shell(props: { children: ReactNode }) {
  return (
    <ErrorBoundary
      recoverChunk={() => false}
      fallback={({ retry }) => (
        <button type="button" onClick={retry}>
          failed
        </button>
      )}
    >
      <Suspense fallback="loading">{props.children}</Suspense>
    </ErrorBoundary>
  );
}

const chunkError = () =>
  new Error('Failed to fetch dynamically imported module: /assets/a.js');

beforeEach(async () => {
  vi.resetModules();
  chunk = await import('./chunk');
  ({ lazyWithRecovery } = await import('./lazy'));
  ({ ErrorBoundary } = await import('./ErrorBoundary'));
  sessionStorage.clear();
  vi.spyOn(console, 'error').mockImplementation(() => undefined);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('lazyWithRecovery', () => {
  it('suspends, then renders the loaded component with its props', async () => {
    const Lazy = lazyWithRecovery(() => Promise.resolve({ default: Greeting }));
    render(
      <Shell>
        <Lazy name="ada" />
      </Shell>
    );
    expect(screen.getByText('loading')).toBeTruthy();
    expect(await screen.findByText('hello ada')).toBeTruthy();
  });

  it('renders synchronously once preloaded', async () => {
    const load = vi.fn(() => Promise.resolve({ default: Greeting }));
    const Lazy = lazyWithRecovery(load);
    await Lazy.preload();
    await Lazy.preload();
    expect(renderToString(<Lazy name="ada" />)).toBe('hello ada');
    expect(load).toHaveBeenCalledOnce();
  });

  it('rejects preload without reloading, and lets the next call retry', async () => {
    const reload = vi.fn();
    const load = vi
      .fn<() => Promise<{ default: typeof Greeting }>>()
      .mockRejectedValueOnce(chunkError())
      .mockResolvedValueOnce({ default: Greeting });
    const Lazy = lazyWithRecovery(load, { reload });
    await expect(Lazy.preload()).rejects.toThrow(/dynamically imported/);
    expect(reload).not.toHaveBeenCalled();
    await Lazy.preload();
    expect(load).toHaveBeenCalledTimes(2);
  });

  it('reloads for a chunk error and keeps suspending', async () => {
    const reload = vi.fn();
    const Lazy = lazyWithRecovery<{ name: string }>(
      () => Promise.reject(chunkError()),
      {
        reload,
      }
    );
    render(
      <Shell>
        <Lazy name="ada" />
      </Shell>
    );
    await vi.waitFor(() => {
      expect(reload).toHaveBeenCalledOnce();
    });
    expect(screen.getByText('loading')).toBeTruthy();
    expect(screen.queryByText('failed')).toBeNull();
  });

  it('throws a chunk error inside the reload window to the boundary', async () => {
    sessionStorage.setItem(
      chunk.DEFAULT_CHUNK_RELOAD_STORAGE_KEY,
      String(Date.now())
    );
    const reload = vi.fn();
    const Lazy = lazyWithRecovery<{ name: string }>(
      () => Promise.reject(chunkError()),
      {
        reload,
      }
    );
    render(
      <Shell>
        <Lazy name="ada" />
      </Shell>
    );
    expect(await screen.findByText('failed')).toBeTruthy();
    expect(reload).not.toHaveBeenCalled();
  });

  it('makes a fresh attempt when the boundary retries', async () => {
    let broken = true;
    const load = vi.fn(() =>
      broken
        ? Promise.reject(new Error('boom'))
        : Promise.resolve({ default: Greeting })
    );
    const Lazy = lazyWithRecovery(load);
    render(
      <Shell>
        <Lazy name="ada" />
      </Shell>
    );
    const retry = await screen.findByText('failed');
    broken = false;
    act(() => {
      retry.click();
    });
    expect(await screen.findByText('hello ada')).toBeTruthy();
  });
});

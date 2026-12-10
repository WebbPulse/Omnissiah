import { act, cleanup, render, screen } from '@testing-library/react';
import type { ErrorInfo } from 'react';
import { renderToString } from 'react-dom/server';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ErrorBoundary, type ErrorFallbackProps } from './ErrorBoundary';

/**
 * Throws the given error while `throwing.current` is true.
 *
 * @param props - The error and the switch.
 * @returns The child text once the switch is off.
 */
function Thrower(props: {
  error: unknown;
  throwing: { current: boolean };
}): string {
  if (props.throwing.current) throw props.error;
  return 'child';
}

/**
 * Draws a fallback that exposes what it was handed.
 *
 * @param props - The fallback props.
 * @returns The fallback markup.
 */
function Fallback(props: ErrorFallbackProps) {
  return (
    <div>
      <p>
        fallback chunk={String(props.isChunkError)} reloading=
        {String(props.reloading)}
      </p>
      <button type="button" onClick={props.retry}>
        retry
      </button>
    </div>
  );
}

const fallback = (props: ErrorFallbackProps) => <Fallback {...props} />;

beforeEach(() => {
  vi.spyOn(console, 'error').mockImplementation(() => undefined);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('ErrorBoundary', () => {
  it('renders its children while nothing throws', () => {
    render(<ErrorBoundary fallback={fallback}>child</ErrorBoundary>);
    expect(screen.getByText('child')).toBeTruthy();
  });

  it('renders the fallback and recovers on retry', () => {
    const throwing = { current: true };
    render(
      <ErrorBoundary fallback={fallback}>
        <Thrower error={new Error('boom')} throwing={throwing} />
      </ErrorBoundary>
    );
    expect(
      screen.getByText('fallback chunk=false reloading=false')
    ).toBeTruthy();

    throwing.current = false;
    act(() => {
      screen.getByText('retry').click();
    });
    expect(screen.getByText('child')).toBeTruthy();
  });

  it('reports every caught error to onError', () => {
    const onError = vi.fn<(error: unknown, info: ErrorInfo) => void>();
    const error = new Error('boom');
    render(
      <ErrorBoundary fallback={fallback} onError={onError}>
        <Thrower error={error} throwing={{ current: true }} />
      </ErrorBoundary>
    );
    expect(onError).toHaveBeenCalledTimes(1);
    const [reported, info] = onError.mock.calls[0] ?? [];
    expect(reported).toBe(error);
    expect(typeof info?.componentStack).toBe('string');
  });

  it('clears the error when resetKey changes', () => {
    const throwing = { current: true };
    const tree = (resetKey: string) => (
      <ErrorBoundary fallback={fallback} resetKey={resetKey}>
        <Thrower error={new Error('boom')} throwing={throwing} />
      </ErrorBoundary>
    );
    const { rerender } = render(tree('/a'));
    expect(screen.getByText(/^fallback/)).toBeTruthy();

    throwing.current = false;
    rerender(tree('/a'));
    expect(screen.getByText(/^fallback/)).toBeTruthy();

    rerender(tree('/b'));
    expect(screen.getByText('child')).toBeTruthy();
  });

  it('hands a chunk error to recovery and reports the reload', () => {
    const recoverChunk = vi.fn(() => true);
    render(
      <ErrorBoundary fallback={fallback} recoverChunk={recoverChunk}>
        <Thrower
          error={new Error('Failed to fetch dynamically imported module: x')}
          throwing={{ current: true }}
        />
      </ErrorBoundary>
    );
    expect(recoverChunk).toHaveBeenCalledOnce();
    expect(screen.getByText('fallback chunk=true reloading=true')).toBeTruthy();
  });

  it('shows the chunk error when recovery declines to reload', () => {
    const recoverChunk = vi.fn(() => false);
    render(
      <ErrorBoundary fallback={fallback} recoverChunk={recoverChunk}>
        <Thrower
          error={new Error('Importing a module script failed.')}
          throwing={{ current: true }}
        />
      </ErrorBoundary>
    );
    expect(recoverChunk).toHaveBeenCalledOnce();
    expect(
      screen.getByText('fallback chunk=true reloading=false')
    ).toBeTruthy();
  });

  it('does not hand other errors to recovery', () => {
    const recoverChunk = vi.fn(() => true);
    render(
      <ErrorBoundary fallback={fallback} recoverChunk={recoverChunk}>
        <Thrower error={new Error('boom')} throwing={{ current: true }} />
      </ErrorBoundary>
    );
    expect(recoverChunk).not.toHaveBeenCalled();
  });

  it('renders its children on a server', () => {
    expect(
      renderToString(<ErrorBoundary fallback={fallback}>child</ErrorBoundary>)
    ).toBe('child');
  });
});

/**
 * A headless error boundary: it catches, recovers from stale chunks and
 * resets, and each application draws its own fallback.
 *
 * @packageDocumentation
 */

import { Component, type ErrorInfo, type ReactNode } from 'react';

import { isChunkLoadError, joinChunkReload } from './chunk';

/** What a fallback is handed: the error and how to recover from it. */
export interface ErrorFallbackProps {
  /** The value that was thrown. */
  error: unknown;
  /** Renders the children again, or reloads the page for a chunk error. */
  retry: () => void;
  /** Whether the error is a code chunk that failed to load. */
  isChunkError: boolean;
  /**
   * Whether a page reload for this chunk error is already on its way, so the
   * fallback can draw a loading screen rather than an error.
   */
  reloading: boolean;
}

/** Props for {@link ErrorBoundary}. */
export interface ErrorBoundaryProps {
  /** What to render while nothing has thrown. */
  children?: ReactNode;
  /** Draws what shows in place of the children after they throw. */
  fallback: (props: ErrorFallbackProps) => ReactNode;
  /**
   * Clears a caught error when it changes. Pass the route's pathname so
   * navigating away from a broken page recovers.
   */
  resetKey?: string;
  /** Told about every caught error, chunk errors included. */
  onError?: (error: unknown, info: ErrorInfo) => void;
  /**
   * Started for a chunk error, returning whether a reload is on its way.
   * Defaults to {@link joinChunkReload} with its default options.
   */
  recoverChunk?: () => boolean;
}

/** What the boundary holds between renders. */
interface ErrorBoundaryState {
  caught: boolean;
  error: unknown;
  reloading: boolean;
  resetKey: string | undefined;
}

/**
 * Catches what its children throw and renders `fallback` in their place.
 *
 * A chunk that fails to load is almost always a tab holding a build that a
 * deploy has since pruned, so the boundary hands it to `recoverChunk` and
 * tells the fallback whether a reload is on its way. Changing `resetKey`
 * clears the error. Safe to render on a server, where it renders its children.
 */
export class ErrorBoundary extends Component<
  ErrorBoundaryProps,
  ErrorBoundaryState
> {
  /**
   * Starts with nothing caught.
   *
   * @param props - The boundary's props.
   */
  constructor(props: ErrorBoundaryProps) {
    super(props);
    this.state = {
      caught: false,
      error: undefined,
      reloading: false,
      resetKey: props.resetKey,
    };
  }

  /**
   * Holds the error so the next render draws the fallback.
   *
   * @param error - The value that was thrown.
   * @returns The state update.
   */
  static getDerivedStateFromError(error: unknown): Partial<ErrorBoundaryState> {
    return { caught: true, error };
  }

  /**
   * Clears a caught error once the reset key moves on.
   *
   * @param props - The incoming props.
   * @param state - The current state.
   * @returns The state update, or null when the key is unchanged.
   */
  static getDerivedStateFromProps(
    props: ErrorBoundaryProps,
    state: ErrorBoundaryState
  ): Partial<ErrorBoundaryState> | null {
    if (props.resetKey === state.resetKey) return null;
    return {
      caught: false,
      error: undefined,
      reloading: false,
      resetKey: props.resetKey,
    };
  }

  /**
   * Reports the error and starts recovery for a chunk that failed to load.
   *
   * @param error - The value that was thrown.
   * @param info - React's component stack for the throw.
   */
  override componentDidCatch(error: unknown, info: ErrorInfo): void {
    this.props.onError?.(error, info);
    if (!isChunkLoadError(error)) return;
    const recover = this.props.recoverChunk ?? (() => joinChunkReload());
    if (recover()) this.setState({ reloading: true });
  }

  /**
   * Renders the children again, or reloads the page when a chunk is what
   * failed, since rendering again would fetch the same missing file.
   */
  retry = (): void => {
    if (isChunkLoadError(this.state.error) && typeof location !== 'undefined') {
      location.reload();
      return;
    }
    this.setState({ caught: false, error: undefined, reloading: false });
  };

  /**
   * Renders the children, or the fallback after they threw.
   *
   * @returns The children or the fallback.
   */
  override render(): ReactNode {
    const { caught, error, reloading } = this.state;
    if (!caught) return this.props.children;
    return this.props.fallback({
      error,
      retry: this.retry,
      isChunkError: isChunkLoadError(error),
      reloading,
    });
  }
}

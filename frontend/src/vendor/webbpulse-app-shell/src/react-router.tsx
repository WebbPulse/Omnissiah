/**
 * Route error handling for applications on `react-router-dom` 7: a boundary
 * that wraps rendered routes and resets on navigation, and an `errorElement`
 * for data routers that tells a missing page from a failed one. Both start
 * stale-chunk recovery and never show the thrown error's own text: every word
 * the user reads comes from {@link RouteErrorCopy}.
 *
 * @packageDocumentation
 */

import {
  useEffect,
  useRef,
  useState,
  type ErrorInfo,
  type ReactNode,
} from 'react';
import {
  isRouteErrorResponse,
  useLocation,
  useRevalidator,
  useRouteError,
} from 'react-router-dom';

import { isChunkLoadError, joinChunkReload } from './chunk';
import { ErrorBoundary } from './ErrorBoundary';

/**
 * What went wrong: `not-found` for a 404 response, `response` for any other
 * thrown response, `chunk` for a code chunk that failed to load, and `error`
 * for anything else.
 */
export type RouteErrorKind = 'not-found' | 'response' | 'chunk' | 'error';

/** A thrown value reduced to what a fallback may safely show. */
export interface RouteErrorSummary {
  /** What went wrong. */
  kind: RouteErrorKind;
  /** The HTTP status of a thrown response, otherwise undefined. */
  status: number | undefined;
}

/** What a route fallback is handed: what went wrong and how to recover. */
export interface RouteErrorFallbackProps extends RouteErrorSummary {
  /**
   * Whether a page reload for a chunk error is already on its way, so the
   * fallback can draw a loading screen rather than an error.
   */
  reloading: boolean;
  /** Renders the route again, or reloads the page for a chunk error. */
  retry: () => void;
}

/** The words shown for one kind of route error. */
export interface RouteErrorMessage {
  /** The heading. */
  title: string;
  /** The sentence under the heading. */
  body: string;
  /** The retry button's label. */
  action: string;
}

/** Every word {@link RouteErrorFallback} can show. */
export interface RouteErrorCopy {
  /** Shown for a 404 response. */
  notFound: RouteErrorMessage;
  /** Shown for any other thrown response. */
  response: RouteErrorMessage;
  /** Shown for a chunk that failed to load and is not reloading. */
  chunk: RouteErrorMessage;
  /** Shown for any other error. */
  error: RouteErrorMessage;
  /** Shown while a chunk reload is on its way. */
  reloading: string;
}

/** The copy {@link RouteErrorFallback} shows for anything a product leaves out. */
export const DEFAULT_ROUTE_ERROR_COPY: RouteErrorCopy = {
  notFound: {
    title: 'Page not found',
    body: 'This page does not exist or has moved.',
    action: 'Try again',
  },
  response: {
    title: 'This page could not be loaded',
    body: 'The server could not answer just now. Try again in a moment.',
    action: 'Try again',
  },
  chunk: {
    title: 'A new version is available',
    body: 'Reload to pick up the latest version of the page.',
    action: 'Reload',
  },
  error: {
    title: 'Something went wrong',
    body: 'This page failed to load. Try again, or go to another page.',
    action: 'Try again',
  },
  reloading: 'Loading the latest version.',
};

/** Class names for each part of {@link RouteErrorFallback}, all optional. */
export interface RouteErrorFallbackClassNames {
  /** The element around the whole fallback. */
  root?: string;
  /** The `<h1>`. */
  title?: string;
  /** The paragraph under the heading, and the reloading line. */
  body?: string;
  /** The retry `<button>`. */
  action?: string;
}

/** Props shared by {@link RouteErrorBoundary} and {@link RouteErrorElement}. */
export interface RouteErrorHandlingProps {
  /**
   * Draws what shows in place of the route. Defaults to
   * {@link RouteErrorFallback} with `copy` and `classNames`.
   */
  fallback?: (props: RouteErrorFallbackProps) => ReactNode;
  /** Words for the default fallback, merged over {@link DEFAULT_ROUTE_ERROR_COPY}. */
  copy?: Partial<RouteErrorCopy>;
  /** Class names for the default fallback. */
  classNames?: RouteErrorFallbackClassNames;
  /**
   * Started for a chunk error, returning whether a reload is on its way.
   * Defaults to {@link joinChunkReload} with its default options.
   */
  recoverChunk?: () => boolean;
}

/** Props for {@link RouteErrorBoundary}. */
export interface RouteErrorBoundaryProps extends RouteErrorHandlingProps {
  /** The routes to guard. */
  children?: ReactNode;
  /** Told about every caught error, with React's component stack. */
  onError?: (error: unknown, info: ErrorInfo) => void;
}

/** Props for {@link RouteErrorElement}. */
export interface RouteErrorElementProps extends RouteErrorHandlingProps {
  /** Told once about each error the router hands the element. */
  onError?: (error: unknown) => void;
}

/** Props for {@link RouteErrorFallback}. */
export interface RouteErrorFallbackComponentProps extends RouteErrorFallbackProps {
  /** Words merged over {@link DEFAULT_ROUTE_ERROR_COPY}. */
  copy?: Partial<RouteErrorCopy>;
  /** Class names for each part. */
  classNames?: RouteErrorFallbackClassNames;
}

/**
 * Reduces a thrown value to its kind and status, dropping its message so no
 * caller is tempted to show it.
 *
 * @param error - The value a route threw or the router caught.
 * @returns What went wrong, and the status of a thrown response.
 */
export function summarizeRouteError(error: unknown): RouteErrorSummary {
  if (isRouteErrorResponse(error)) {
    return {
      kind: error.status === 404 ? 'not-found' : 'response',
      status: error.status,
    };
  }
  return {
    kind: isChunkLoadError(error) ? 'chunk' : 'error',
    status: undefined,
  };
}

/**
 * Picks the message for a kind of error from the copy.
 *
 * @param copy - The full copy.
 * @param kind - What went wrong.
 * @returns The heading, sentence and action label to show.
 */
function messageFor(
  copy: RouteErrorCopy,
  kind: RouteErrorKind
): RouteErrorMessage {
  if (kind === 'not-found') return copy.notFound;
  if (kind === 'response') return copy.response;
  if (kind === 'chunk') return copy.chunk;
  return copy.error;
}

/**
 * Draws a route error from the product's copy: a status line while a chunk
 * reload is on its way, otherwise a heading, a sentence and a retry button.
 *
 * @param props - What went wrong, how to recover, and the copy and classes.
 * @returns The fallback.
 */
export function RouteErrorFallback(
  props: RouteErrorFallbackComponentProps
): ReactNode {
  const copy = { ...DEFAULT_ROUTE_ERROR_COPY, ...props.copy };
  const classNames = props.classNames ?? {};
  if (props.reloading) {
    return (
      <div role="status" className={classNames.root}>
        <p className={classNames.body}>{copy.reloading}</p>
      </div>
    );
  }
  const message = messageFor(copy, props.kind);
  return (
    <div role="alert" className={classNames.root}>
      <h1 className={classNames.title}>{message.title}</h1>
      <p className={classNames.body}>{message.body}</p>
      <button type="button" className={classNames.action} onClick={props.retry}>
        {message.action}
      </button>
    </div>
  );
}

/**
 * Chooses the product's fallback, or the default one drawn from its copy.
 *
 * @param props - The handling props.
 * @returns A function drawing the fallback.
 */
function fallbackOf(
  props: RouteErrorHandlingProps
): (fallbackProps: RouteErrorFallbackProps) => ReactNode {
  if (props.fallback !== undefined) return props.fallback;
  return (fallbackProps) => (
    <RouteErrorFallback
      {...fallbackProps}
      {...(props.copy === undefined ? {} : { copy: props.copy })}
      {...(props.classNames === undefined
        ? {}
        : { classNames: props.classNames })}
    />
  );
}

/**
 * Catches what a rendered route throws and draws a fallback in its place,
 * keyed to the pathname so moving to another page recovers. A chunk that a
 * deploy pruned starts one page reload, and the fallback is told it is on its
 * way. Must render inside a router.
 *
 * @param props - The routes, fallback or copy, and error reporting.
 * @returns The routes, or the fallback after they threw.
 */
export function RouteErrorBoundary(props: RouteErrorBoundaryProps): ReactNode {
  const { pathname } = useLocation();
  const draw = fallbackOf(props);
  return (
    <ErrorBoundary
      resetKey={pathname}
      {...(props.onError === undefined ? {} : { onError: props.onError })}
      {...(props.recoverChunk === undefined
        ? {}
        : { recoverChunk: props.recoverChunk })}
      fallback={({ error, retry, reloading }) =>
        draw({ ...summarizeRouteError(error), reloading, retry })
      }
    >
      {props.children}
    </ErrorBoundary>
  );
}

/**
 * The route `errorElement` for a data router. It reads the error the router
 * caught, tells a 404 from other responses and failures, and starts one page
 * reload for a chunk that failed to load. Retrying reloads the page for a
 * chunk error and revalidates the route otherwise.
 *
 * @param props - The fallback or copy, chunk recovery and error reporting.
 * @returns The fallback.
 */
export function RouteErrorElement(props: RouteErrorElementProps): ReactNode {
  const error = useRouteError();
  const revalidator = useRevalidator();
  const [reloadingFor, setReloadingFor] = useState<unknown>(undefined);
  const handled = useRef<{ error: unknown } | null>(null);
  const summary = summarizeRouteError(error);
  const { onError, recoverChunk } = props;
  const chunk = summary.kind === 'chunk';

  useEffect(() => {
    if (handled.current !== null && handled.current.error === error) return;
    handled.current = { error };
    onError?.(error);
    if (!chunk) return;
    const recover = recoverChunk ?? (() => joinChunkReload());
    if (recover()) setReloadingFor(error);
  }, [error, chunk, onError, recoverChunk]);

  /**
   * Reloads the page for a chunk error, since rendering again would fetch the
   * same missing file, and revalidates the route otherwise.
   */
  const retry = (): void => {
    if (chunk && typeof location !== 'undefined') {
      location.reload();
      return;
    }
    void revalidator.revalidate();
  };

  return fallbackOf(props)({
    ...summary,
    reloading: chunk && reloadingFor === error,
    retry,
  });
}

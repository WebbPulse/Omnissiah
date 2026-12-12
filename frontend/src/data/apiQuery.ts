/**
 * A typed polled query over one API client method, on the vendored
 * `usePolledQuery`. The client methods already validate their bodies, so the
 * value passes through a box the parser unwraps instead of being parsed twice.
 */

import {
  usePolledQuery,
  type PolledQueryResult,
} from '../vendor/webbpulse-api-client/src/react';

/** The result of a shared query: the vendored polled query result. */
export type ApiQueryResult<T> = PolledQueryResult<T>;

/** Options for {@link useApiQuery}. */
export interface ApiQueryOptions {
  /** The cache key, from `queryKeys`, which shares one poll between views. */
  key: readonly string[];
  /** Milliseconds between polls. */
  intervalMs: number;
  /** Whether the query runs; true by default. */
  enabled?: boolean;
}

/** A value a client method returned, boxed so the parser can tell it apart. */
class Loaded<T> {
  readonly value: T;

  /**
   * Boxes a value.
   *
   * @param value - The value.
   */
  constructor(value: T) {
    this.value = value;
  }
}

/**
 * Whether a value is a loaded box.
 *
 * @param value - The value the fetcher returned.
 * @returns True for a box.
 */
function isLoaded<T>(value: unknown): value is Loaded<T> {
  return value instanceof Loaded;
}

/**
 * Polls one client method and shares the result under a cache key.
 *
 * @param load - Reads the value; its identity may change between renders.
 * @param options - The cache key, interval and whether the query runs.
 * @returns The polled result.
 */
export function useApiQuery<T>(
  load: () => Promise<T>,
  options: ApiQueryOptions,
): ApiQueryResult<T> {
  return usePolledQuery<T>(async () => new Loaded(await load()), {
    parse: (value: unknown): T => {
      if (isLoaded<T>(value)) {
        return value.value;
      }
      throw new TypeError('The query returned an unexpected value.');
    },
    queryKey: options.key,
    intervalMs: options.intervalMs,
    enabled: options.enabled ?? true,
  });
}

/**
 * Turns a query or mutation error into one sentence for the page.
 *
 * @param error - The error, of any type.
 * @param fallback - The sentence when the error carries no message.
 * @returns The sentence.
 */
export function describeError(error: unknown, fallback = 'The request failed.'): string {
  if (error instanceof Error && error.message !== '') {
    return error.message;
  }
  return fallback;
}

/**
 * Opt in `{ data, error }` envelope over the throwing client, for migrating an
 * application whose call sites read `response.error`. Nothing here changes the
 * client: both wrappers sit on top of the throwing methods.
 */

import type {
  ApiClient,
  ApiResponse,
  ParsedRequestOptions,
  RequestOptions,
} from './client.js';
import type { ResponseParser } from './parse.js';
import { ApiError, formatApiErrorMessage } from './errors.js';

/**
 * Result of an enveloped call. Exactly one of `data` and `error` is meaningful:
 * `error` is `undefined` on success and `data` is `null` on failure, which is
 * typed as `T | null` so the compiler enforces the check.
 */
export interface ApiEnvelope<T> {
  /** Parsed response body on success, `null` on failure. */
  data: T | null;
  /** Human readable message on failure, `undefined` on success. */
  error?: string;
  /** Status code, present whenever a response was received. */
  status?: number;
  /** Request id the API echoed back, for joining up logs and traces. */
  requestId?: string | undefined;
  /** The thrown value, for a caller that needs more than the message. */
  cause?: unknown;
}

/** Options for `toEnvelope` and `createEnvelopeClient`. */
export interface EnvelopeOptions {
  /**
   * Message used when the thrown value carries nothing readable. Defaults to
   * the message on the error itself, and to a generic line for a non `Error`.
   */
  fallbackMessage?: string;
  /**
   * Called with every failure before it is converted. This package logs
   * nothing itself; pass `console.error` or a real reporter.
   */
  onError?: (error: unknown) => void;
}

const DEFAULT_FALLBACK = 'An unexpected error occurred.';

/**
 * Converts a thrown value into the envelope's error fields.
 *
 * @param error - The thrown value.
 * @param options - The envelope options, used to report the error.
 * @returns An envelope with `data` null and the error fields filled.
 */
function toErrorEnvelope<T>(
  error: unknown,
  options: EnvelopeOptions
): ApiEnvelope<T> {
  options.onError?.(error);

  if (error instanceof ApiError) {
    return {
      data: null,
      error: formatApiErrorMessage(error.body, error.message),
      status: error.status,
      requestId: error.requestId,
      cause: error,
    };
  }

  if (error instanceof Error) {
    return {
      data: null,
      error:
        error.message === ''
          ? (options.fallbackMessage ?? DEFAULT_FALLBACK)
          : error.message,
      cause: error,
    };
  }

  return {
    data: null,
    error: options.fallbackMessage ?? DEFAULT_FALLBACK,
    cause: error,
  };
}

/**
 * Runs one call and returns `{ data, error }` instead of rejecting. The
 * argument is a thunk rather than a promise so the call is made inside the
 * `try` and a synchronous throw is caught too.
 *
 * @param call - A thunk that makes the call.
 * @param options - The envelope options.
 * @returns The envelope holding either the data or the error.
 */
export async function toEnvelope<T>(
  call: () => Promise<ApiResponse<T>>,
  options: EnvelopeOptions = {}
): Promise<ApiEnvelope<T>> {
  try {
    const response = await call();
    return {
      data: response.data,
      status: response.status,
      requestId: response.requestId,
    };
  } catch (error) {
    return toErrorEnvelope<T>(error, options);
  }
}

/** Per request options with an optional parser, as the implementations read them. */
type MaybeParsed<T> = RequestOptions & { parse?: ResponseParser<T> };

/**
 * An `ApiClient` shaped surface whose methods resolve to an envelope. The
 * signatures mirror `ApiClient`, so only the result reading changes: a `parse`
 * option types `data`, and without one it is `unknown`.
 */
export interface EnvelopeClient {
  /** The client this wraps, for a call that wants the throwing contract. */
  readonly client: ApiClient;
  request<T>(
    method: string,
    path: string,
    options: ParsedRequestOptions<T>
  ): Promise<ApiEnvelope<T>>;
  request(
    method: string,
    path: string,
    options?: RequestOptions
  ): Promise<ApiEnvelope<unknown>>;
  get<T>(
    path: string,
    options: Omit<ParsedRequestOptions<T>, 'body'>
  ): Promise<ApiEnvelope<T>>;
  get(
    path: string,
    options?: Omit<RequestOptions, 'body'>
  ): Promise<ApiEnvelope<unknown>>;
  post<T>(
    path: string,
    body: unknown,
    options: ParsedRequestOptions<T>
  ): Promise<ApiEnvelope<T>>;
  post(
    path: string,
    body?: unknown,
    options?: RequestOptions
  ): Promise<ApiEnvelope<unknown>>;
  put<T>(
    path: string,
    body: unknown,
    options: ParsedRequestOptions<T>
  ): Promise<ApiEnvelope<T>>;
  put(
    path: string,
    body?: unknown,
    options?: RequestOptions
  ): Promise<ApiEnvelope<unknown>>;
  patch<T>(
    path: string,
    body: unknown,
    options: ParsedRequestOptions<T>
  ): Promise<ApiEnvelope<T>>;
  patch(
    path: string,
    body?: unknown,
    options?: RequestOptions
  ): Promise<ApiEnvelope<unknown>>;
  delete<T>(
    path: string,
    options: ParsedRequestOptions<T>
  ): Promise<ApiEnvelope<T>>;
  delete(path: string, options?: RequestOptions): Promise<ApiEnvelope<unknown>>;
  /** Envelope client bound to a path prefix, matching `createDomainClient`. */
  createDomainClient(prefix: string): EnvelopeClient;
}

/** The {@link EnvelopeClient} implementation over one throwing client. */
class EnvelopeClientImpl implements EnvelopeClient {
  readonly client: ApiClient;
  private readonly options: EnvelopeOptions;

  /**
   * Wraps a client.
   *
   * @param client - The throwing client to wrap.
   * @param options - The envelope options.
   */
  constructor(client: ApiClient, options: EnvelopeOptions) {
    this.client = client;
    this.options = options;
  }

  /**
   * Sends a request and resolves to an envelope.
   *
   * @param method - The HTTP method.
   * @param path - The path relative to the base URL.
   * @param options - Per-request options, and the parser that types the body.
   * @returns The envelope holding either the data or the error.
   */
  request<T>(
    method: string,
    path: string,
    options: ParsedRequestOptions<T>
  ): Promise<ApiEnvelope<T>>;
  request(
    method: string,
    path: string,
    options?: RequestOptions
  ): Promise<ApiEnvelope<unknown>>;
  request<T>(
    method: string,
    path: string,
    options: MaybeParsed<T> = {}
  ): Promise<ApiEnvelope<unknown>> {
    return toEnvelope(
      () => this.client.request(method, path, options),
      this.options
    );
  }

  /**
   * Sends a GET request and resolves to an envelope.
   *
   * @param path - The path relative to the base URL.
   * @param options - Per-request options, and the parser that types the body.
   * @returns The envelope holding either the data or the error.
   */
  get<T>(
    path: string,
    options: Omit<ParsedRequestOptions<T>, 'body'>
  ): Promise<ApiEnvelope<T>>;
  get(
    path: string,
    options?: Omit<RequestOptions, 'body'>
  ): Promise<ApiEnvelope<unknown>>;
  get<T>(
    path: string,
    options: Omit<MaybeParsed<T>, 'body'> = {}
  ): Promise<ApiEnvelope<unknown>> {
    return toEnvelope(() => this.client.get(path, options), this.options);
  }

  /**
   * Sends a POST request and resolves to an envelope.
   *
   * @param path - The path relative to the base URL.
   * @param body - The request body.
   * @param options - Per-request options, and the parser that types the body.
   * @returns The envelope holding either the data or the error.
   */
  post<T>(
    path: string,
    body: unknown,
    options: ParsedRequestOptions<T>
  ): Promise<ApiEnvelope<T>>;
  post(
    path: string,
    body?: unknown,
    options?: RequestOptions
  ): Promise<ApiEnvelope<unknown>>;
  post<T>(
    path: string,
    body?: unknown,
    options: MaybeParsed<T> = {}
  ): Promise<ApiEnvelope<unknown>> {
    return toEnvelope(
      () => this.client.post(path, body, options),
      this.options
    );
  }

  /**
   * Sends a PUT request and resolves to an envelope.
   *
   * @param path - The path relative to the base URL.
   * @param body - The request body.
   * @param options - Per-request options, and the parser that types the body.
   * @returns The envelope holding either the data or the error.
   */
  put<T>(
    path: string,
    body: unknown,
    options: ParsedRequestOptions<T>
  ): Promise<ApiEnvelope<T>>;
  put(
    path: string,
    body?: unknown,
    options?: RequestOptions
  ): Promise<ApiEnvelope<unknown>>;
  put<T>(
    path: string,
    body?: unknown,
    options: MaybeParsed<T> = {}
  ): Promise<ApiEnvelope<unknown>> {
    return toEnvelope(() => this.client.put(path, body, options), this.options);
  }

  /**
   * Sends a PATCH request and resolves to an envelope.
   *
   * @param path - The path relative to the base URL.
   * @param body - The request body.
   * @param options - Per-request options, and the parser that types the body.
   * @returns The envelope holding either the data or the error.
   */
  patch<T>(
    path: string,
    body: unknown,
    options: ParsedRequestOptions<T>
  ): Promise<ApiEnvelope<T>>;
  patch(
    path: string,
    body?: unknown,
    options?: RequestOptions
  ): Promise<ApiEnvelope<unknown>>;
  patch<T>(
    path: string,
    body?: unknown,
    options: MaybeParsed<T> = {}
  ): Promise<ApiEnvelope<unknown>> {
    return toEnvelope(
      () => this.client.patch(path, body, options),
      this.options
    );
  }

  /**
   * Sends a DELETE request and resolves to an envelope.
   *
   * @param path - The path relative to the base URL.
   * @param options - Per-request options, and the parser that types the body.
   * @returns The envelope holding either the data or the error.
   */
  delete<T>(
    path: string,
    options: ParsedRequestOptions<T>
  ): Promise<ApiEnvelope<T>>;
  delete(path: string, options?: RequestOptions): Promise<ApiEnvelope<unknown>>;
  delete<T>(
    path: string,
    options: MaybeParsed<T> = {}
  ): Promise<ApiEnvelope<unknown>> {
    return toEnvelope(() => this.client.delete(path, options), this.options);
  }

  /**
   * Builds an envelope client bound to a path prefix.
   *
   * @param prefix - The path prefix every call is sent under.
   * @returns The envelope client over the domain client.
   */
  createDomainClient(prefix: string): EnvelopeClient {
    return new EnvelopeClientImpl(
      this.client.createDomainClient(prefix),
      this.options
    );
  }
}

/**
 * Wraps a client so every method resolves to `{ data, error }`. The underlying
 * client is unchanged and reachable as `.client`, so a module can hold both.
 *
 * @param client - The client to wrap.
 * @param options - The envelope options.
 * @returns The envelope client.
 */
export function createEnvelopeClient(
  client: ApiClient,
  options: EnvelopeOptions = {}
): EnvelopeClient {
  return new EnvelopeClientImpl(client, options);
}

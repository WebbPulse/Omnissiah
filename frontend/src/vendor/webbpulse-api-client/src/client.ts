import {
  ApiError,
  ApiNetworkError,
  ApiTimeoutError,
  GatewayDenialError,
  StepUpRequiredError,
  apiErrorFromResponse,
  bodyErrorCode,
  isGatewayDenialBody,
  retryAfterFromHeaders,
} from './errors.js';
import {
  DEFAULT_PASS_THROUGH_CODES,
  fetchShared,
  forgetSharedReads,
  policyGeneration,
  rateLimitWaitMs,
  sharedReadKey,
  type RateLimitOptions,
  type SharedReadsOptions,
} from './fetch-policies.js';
import {
  reportNetworkFailure,
  reportNetworkSuccess,
  type ReachabilityProbe,
} from './online.js';
import { parseResponse, type ResponseParser } from './parse.js';
import {
  joinUrl,
  serializeQuery,
  trimTrailingSlashes,
  type QueryParams,
} from './query.js';

/** Header the API returns carrying the per request uuid7 correlation id. */
export const REQUEST_ID_HEADER = 'x-request-id';

/** HTTP methods that are safe to retry, per RFC 9110 idempotency. */
const IDEMPOTENT_METHODS = new Set(['GET', 'HEAD', 'OPTIONS']);

/** Statuses worth a second attempt. 5xx and 429, never a 4xx the caller owns. */
const RETRYABLE_STATUSES = new Set([408, 425, 429, 500, 502, 503, 504]);

/**
 * The part of an auth client this package needs, declared here rather than
 * imported so the dependency edge stays one way. `getAccessToken` is
 * synchronous because it is read on every request; `refresh` is not.
 */
export interface AuthTokenProvider {
  /** The access token held in memory, or null when there is no session. */
  getAccessToken(): string | null;
  /**
   * Refreshes the access token, resolving to the new one or to null when the
   * session is gone. Implementations must share one in-flight request between
   * concurrent callers, or the server reads the burst as token reuse.
   */
  refresh(): Promise<string | null>;
  /**
   * Resolves the token to send once the first refresh of the page load has
   * settled, so a request made during boot carries the restored session instead
   * of going out anonymous. Resolves to null as soon as that refresh finds no
   * session, and never starts one of its own. Optional: a provider without it
   * falls back to the synchronous read.
   */
  waitForToken?(): Promise<string | null>;
}

/** Per request options. */
export interface RequestOptions {
  /** Query parameters. Arrays repeat the key. */
  query?: QueryParams;
  /** Extra headers, merged over the client defaults. */
  headers?: Record<string, string>;
  /**
   * Request body. A plain object is JSON encoded; `URLSearchParams`, `FormData`
   * and `Blob` pass through so the browser sets its own content type.
   */
  body?: unknown;
  /** Abort signal from the caller. Composed with the timeout signal. */
  signal?: AbortSignal;
  /** Overrides the client timeout for this call. 0 disables it. */
  timeoutMs?: number;
  /** Overrides the retry count for this call. Ignored for unsafe methods. */
  retries?: number;
  /** Correlation id sent on the request. Generated when omitted. */
  requestId?: string;
  /** Skips JSON parsing and resolves the raw Response. */
  raw?: boolean;
  /**
   * Turns off the refresh-and-replay on 401 for this call. The identity routes
   * set it: neither refresh nor login can be repaired by a refresh.
   */
  skipAuthRetry?: boolean;
  /**
   * Reads a 401 on this call as a refusal of what was sent rather than a lost
   * session: no refresh, no replay and no `onUnauthorized`. For a route that
   * checks a credential inside a live session, such as a step-up, where a
   * wrong password must not sign the person out.
   */
  skipUnauthorizedHandling?: boolean;
}

/**
 * Per request options carrying the parser that types the response body. The
 * parser runs on every 2xx body except a conditional 304, whose `data` stays
 * undefined as documented on {@link ApiResponse}; a body it rejects fails the
 * call with an `ApiResponseValidationError`.
 */
export interface ParsedRequestOptions<T> extends RequestOptions {
  /** Parses the response body, or the `Response` itself when `raw` is set. */
  parse: ResponseParser<T>;
}

/** Per request options with an optional parser, as the implementations read them. */
type MaybeParsedRequestOptions<T> = RequestOptions & {
  parse?: ResponseParser<T>;
};

/**
 * A response, plus the metadata a caller needs for logging and auth. A request
 * sent with `If-None-Match` or `If-Modified-Since` resolves a 304 rather than
 * throwing, with `status` 304 and `data` undefined.
 */
export interface ApiResponse<T> {
  data: T;
  status: number;
  headers: Headers;
  /** The request id the API echoed back, when it sent one. */
  requestId: string | undefined;
}

/** Client construction options. */
export interface ApiClientOptions {
  /**
   * Base URL every path is resolved against. One origin for the whole API: the
   * backend routes by path prefix, so the browser sees exactly one host.
   */
  baseUrl: string;
  /** Default headers merged into every request. */
  headers?: Record<string, string>;
  /**
   * Sends cookies on cross origin requests. Defaults to `'include'`, which the
   * staging access gate's signed cookies require.
   */
  credentials?: RequestCredentials;
  /** Request timeout in milliseconds. Defaults to 30000. 0 disables it. */
  timeoutMs?: number;
  /** Retry attempts after the first, for idempotent methods. Defaults to 2. */
  retries?: number;
  /** Base backoff delay in milliseconds. Defaults to 250. */
  retryBaseDelayMs?: number;
  /**
   * Ceiling in milliseconds on a wait taken from a `Retry-After` header.
   * Defaults to 5000. A longer `Retry-After` is not waited out at all: the
   * `ApiError` is thrown so the caller can surface it instead of stalling.
   * Ignored when `rateLimit` is set, whose `maxWaitMs` caps every wait.
   *
   * @deprecated Set `rateLimit` instead. Removed in the next major version.
   */
  retryAfterMaxMs?: number;
  /**
   * Shares identical GETs: a read already in flight hands its answer to every
   * caller asking for the same request, and a successful answer is reused for
   * `freshMs`. Any write, from any client, empties the reuse window. Off when
   * undefined or false. {@link clearSharedReads} forgets every shared read.
   */
  shareReads?: SharedReadsOptions | false;
  /**
   * Waits out a 429 inside the retry loop, reading the wait from
   * `Retry-After`, `RateLimit-Reset`, `X-RateLimit-Reset` or the `RateLimit`
   * field's `t=`, and passing a lockout such as `TOO_MANY_ATTEMPTS` straight
   * through. Unset, a 429 is retried like any other transient status: for
   * idempotent methods only, waiting on `Retry-After` up to `retryAfterMaxMs`.
   */
  rateLimit?: RateLimitOptions;
  /**
   * Reads an API Gateway authorizer's bare `{"message":"Forbidden"}` 403 on a
   * bearer request as a 401, throwing a {@link GatewayDenialError}, so the
   * refresh and replay run. For an API behind an HTTP API JWT or Lambda
   * authorizer. Defaults to false.
   */
  treatGatewayDenialAsUnauthorized?: boolean;
  /**
   * Returns an auth token to send as a bearer header. Synchronous by design:
   * a promise here would stringify into a `Bearer [object Promise]` header,
   * so resolve the token before constructing the client.
   */
  getAuthToken?: () => string | null | undefined;
  /**
   * The auth client this client asks for a token, and for a refresh on a 401.
   * Supplying it turns on one refresh and one replay, never recursing. Takes
   * precedence over `getAuthToken`, which holds the older token source.
   */
  auth?: AuthTokenProvider;
  /** Called with a token the API rotated in via a response header. */
  onTokenRefresh?: (token: string) => void;
  /**
   * Called at most once per request, with the unauthorized error the request
   * finally throws, so the auth layer can clear a session that is gone. A 401
   * or {@link GatewayDenialError} that a refresh and replay recover from is
   * not reported. A {@link StepUpRequiredError} is not reported either: the
   * token is good.
   */
  onUnauthorized?: (error: ApiError) => void;
  /** Generates a request id. Defaults to `crypto.randomUUID`. */
  generateRequestId?: () => string;
  /** Injected for tests. Defaults to `globalThis.fetch`. */
  fetch?: typeof globalThis.fetch;
  /**
   * Path, resolved against `baseUrl`, or absolute URL that the shared
   * reachability signal probes after this client hits a network failure. Any
   * HTTP answer proves the network, so it need not exist. In a browser the
   * probe is a credential-free `no-cors` GET, so CORS and auth never get in the
   * way. Defaults to `'/'`. Null makes this client supply no probe.
   */
  probePath?: string | null;
}

/** Ceiling on how long one reachability probe waits for an answer. */
const PROBE_TIMEOUT_MS = 10_000;

/** Request headers that make a 304 an answer rather than a failure. */
const CONDITIONAL_HEADERS = ['if-none-match', 'if-modified-since'];

/**
 * Header the API sets when it issues a replacement token mid session, for
 * example after a username change.
 */
const NEW_TOKEN_HEADER = 'x-new-access-token';

/** Header carrying the retry count, sent from the second attempt on. */
const RETRY_ATTEMPT_HEADER = 'x-retry-attempt';

/** Headers that differ per request without changing the answer. */
const UNSHARED_HEADERS: ReadonlySet<string> = new Set([
  REQUEST_ID_HEADER,
  RETRY_ATTEMPT_HEADER,
]);

/** Default first fallback wait for a 429 that names no reset. */
const RATE_LIMIT_BASE_WAIT_MS = 1000;

/**
 * The wait each 429 named, read off its headers when `rateLimit` is set. Kept
 * beside the error rather than on it, since `ApiError` does not hold headers.
 */
const rateLimitHints = new WeakMap<ApiError, number | null>();

/**
 * Pause state shared by a client and the domain clients made from it. A pause
 * stamped with an older {@link policyGeneration} has been lifted.
 */
interface ClientState {
  pausedUntil: number;
  generation: number;
}

/**
 * A fresh request id: a random UUID where Web Crypto offers one, otherwise a
 * time and random based fallback.
 *
 * @returns The request id to send in the request id header.
 */
function defaultRequestId(): string {
  if (
    typeof globalThis.crypto !== 'undefined' &&
    typeof globalThis.crypto.randomUUID === 'function'
  ) {
    return globalThis.crypto.randomUUID();
  }
  return `req-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

/**
 * The wait a failure's `Retry-After` asks for in milliseconds, or undefined
 * when the server sent no usable header.
 *
 * @param error - The thrown value from a failed attempt.
 * @returns The delay in milliseconds, or undefined without a usable hint.
 */
function retryAfterDelayMs(error: unknown): number | undefined {
  if (!(error instanceof ApiError)) {
    return undefined;
  }
  const seconds = error.retryAfterSeconds;
  if (seconds === undefined || !Number.isFinite(seconds) || seconds < 0) {
    return undefined;
  }
  return seconds * 1000;
}

/**
 * Waits `ms` milliseconds, cutting the wait short when `signal` aborts.
 *
 * @param ms - How long to wait, in milliseconds.
 * @param signal - Aborts the wait early when it fires.
 * @returns A promise that resolves after the wait and rejects with an abort
 *   error when `signal` fires.
 */
function sleep(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted === true) {
      reject(new Error('Aborted'));
      return;
    }
    const timer = setTimeout(() => {
      signal?.removeEventListener('abort', onAbort);
      resolve();
    }, ms);
    /**
     * Cancels the pending wait and rejects it once the signal aborts.
     */
    function onAbort(): void {
      clearTimeout(timer);
      reject(new Error('Aborted'));
    }
    signal?.addEventListener('abort', onAbort, { once: true });
  });
}

/**
 * Encodes the body and returns the content type it implies. `undefined` means
 * let the runtime decide, which `FormData` needs for its boundary.
 *
 * @param body - The request body as the caller passed it.
 * @returns The encoded body and the content type it implies.
 */
function encodeBody(body: unknown): {
  body: BodyInit | undefined;
  contentType: string | undefined;
} {
  if (body === undefined || body === null) {
    return { body: undefined, contentType: undefined };
  }
  if (typeof body === 'string') {
    return { body, contentType: 'application/json' };
  }
  if (
    body instanceof URLSearchParams ||
    body instanceof FormData ||
    body instanceof Blob ||
    body instanceof ArrayBuffer
  ) {
    return { body, contentType: undefined };
  }
  return { body: JSON.stringify(body), contentType: 'application/json' };
}

/**
 * Parses a response body as JSON when it looks like JSON, text otherwise.
 *
 * @param response - The response whose body to read.
 * @returns The parsed JSON value, or the body text.
 */
async function parseBody(response: Response): Promise<unknown> {
  if (response.status === 204 || response.status === 205) {
    return undefined;
  }
  const contentType = response.headers.get('content-type') ?? '';
  const text = await response.text();
  if (text === '') {
    return undefined;
  }
  if (contentType.includes('json')) {
    try {
      return JSON.parse(text);
    } catch {
      return text;
    }
  }
  return text;
}

/**
 * Typed fetch client. Framework free: no React, no axios, no DOM beyond
 * `fetch`, `AbortController` and the standard `Headers` type, so it runs
 * unchanged in a browser, in Node 22 and in a test runner.
 */
export class ApiClient {
  readonly baseUrl: string;
  private readonly options: ApiClientOptions;
  private readonly fetchImpl: typeof globalThis.fetch;
  private readonly probe: ReachabilityProbe | undefined;
  private state: ClientState = { pausedUntil: 0, generation: 0 };

  constructor(options: ApiClientOptions) {
    this.options = options;
    this.baseUrl = trimTrailingSlashes(options.baseUrl);
    const impl = options.fetch ?? globalThis.fetch;
    this.fetchImpl = impl.bind(globalThis);
    const probePath = options.probePath === undefined ? '/' : options.probePath;
    this.probe =
      probePath === null ? undefined : () => this.sendProbe(probePath);
  }

  /**
   * One reachability probe: a GET that resolves on any HTTP answer and rejects
   * on a network failure or after {@link PROBE_TIMEOUT_MS}.
   *
   * @param probePath - The path to probe, relative to the base URL.
   * @returns A promise that settles once the probe has an answer.
   */
  private async sendProbe(probePath: string): Promise<void> {
    const url = /^https?:\/\//i.test(probePath)
      ? probePath
      : joinUrl(this.baseUrl, probePath);
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), PROBE_TIMEOUT_MS);
    const init: RequestInit = {
      method: 'GET',
      credentials: 'omit',
      signal: controller.signal,
    };
    if (typeof window !== 'undefined') {
      init.mode = 'no-cors';
      init.cache = 'no-store';
    }
    try {
      await this.fetchImpl(url, init);
    } finally {
      clearTimeout(timer);
    }
  }

  /**
   * Returns a client bound to a path prefix on the same base URL, so a domain
   * gets its own client without a second token source or retry policy.
   *
   * @param prefix - The path prefix every call on the new client is sent under.
   * @returns A client sharing this client's options under the prefix.
   */
  createDomainClient(prefix: string): ApiClient {
    const normalisedPrefix = prefix === '' ? '' : joinUrl('', prefix);
    const domain = new ApiClient({
      ...this.options,
      baseUrl: `${this.baseUrl}${normalisedPrefix}`,
    });
    domain.state = this.state;
    return domain;
  }

  /**
   * Sends a request, refreshing and replaying once on a 401, and reports the
   * final unauthorized outcome, if any, to `onUnauthorized` exactly once. With
   * a `parse` option the body is run through it and the result is typed by it;
   * without one the body is `unknown`.
   *
   * @param method - The HTTP method.
   * @param path - The path, resolved against the base URL.
   * @param options - Per-call options, and the parser that types the body.
   * @returns The response.
   * @throws {@link ApiError} for a failed response, after any refresh and
   * replay; a network or timeout error when the transport gives up; an
   * `ApiResponseValidationError` when the parser rejects the body.
   */
  request<T>(
    method: string,
    path: string,
    options: ParsedRequestOptions<T>
  ): Promise<ApiResponse<T>>;
  request(
    method: string,
    path: string,
    options?: RequestOptions
  ): Promise<ApiResponse<unknown>>;
  async request<T>(
    method: string,
    path: string,
    options: MaybeParsedRequestOptions<T> = {}
  ): Promise<ApiResponse<unknown>> {
    let response: ApiResponse<unknown>;
    try {
      response = await this.requestWithAuthRetry(method, path, options);
    } catch (error) {
      if (
        error instanceof ApiError &&
        error.isUnauthorized &&
        options.skipUnauthorizedHandling !== true
      ) {
        this.options.onUnauthorized?.(error);
      }
      throw error;
    }
    if (options.parse === undefined || response.status === 304) {
      return response;
    }
    const data = parseResponse(options.parse, response.data, {
      url: joinUrl(this.baseUrl, path),
      method: method.toUpperCase(),
      status: response.status,
      requestId: response.requestId,
    });
    return { ...response, data };
  }

  /**
   * Sends a request, refreshing and replaying once on a 401. This wrapper has
   * no loop of its own and calls `requestOnce` at most twice, so exactly once
   * is a property of the control flow rather than a counter. A
   * {@link StepUpRequiredError} is thrown straight through: a refresh keeps
   * `auth_time`, so a replay would only earn the same answer.
   *
   * @param method - The HTTP method.
   * @param path - The path, resolved against the base URL.
   * @param options - Per-call options.
   * @returns The response of the first attempt or of the replay.
   * @throws {@link ApiError} from the replay, or the original error when no
   * refresh and replay is possible.
   */
  private async requestWithAuthRetry(
    method: string,
    path: string,
    options: RequestOptions
  ): Promise<ApiResponse<unknown>> {
    const auth = this.options.auth;
    if (
      auth === undefined ||
      options.skipAuthRetry === true ||
      options.skipUnauthorizedHandling === true
    ) {
      return this.requestOnce(method, path, options);
    }

    try {
      return await this.requestOnce(method, path, options);
    } catch (error) {
      if (
        !(error instanceof ApiError) ||
        error instanceof StepUpRequiredError ||
        !error.isUnauthorized
      ) {
        throw error;
      }
      if (options.signal?.aborted === true) {
        throw error;
      }
      const token = await auth.refresh();
      if (token === null) {
        throw error;
      }
      return this.requestOnce(method, path, {
        ...options,
        skipAuthRetry: true,
      });
    }
  }

  /**
   * One logical request, including every retry: network errors, timeouts and
   * 5xx on idempotent methods, and 429s under the `rateLimit` policy when it
   * is set. A 401 is never retried here, since the same expired token gets the
   * same answer. The two budgets are counted separately within this one loop,
   * so no request is retried by two policies in series.
   *
   * @param method - The HTTP method.
   * @param path - The path relative to the base URL.
   * @param options - Per-request options such as body, headers and signal.
   * @returns The response of the attempt that succeeded.
   */
  private async requestOnce(
    method: string,
    path: string,
    options: RequestOptions = {}
  ): Promise<ApiResponse<unknown>> {
    const upperMethod = method.toUpperCase();
    const queryString = serializeQuery(options.query);
    const url = `${joinUrl(this.baseUrl, path)}${queryString === '' ? '' : `?${queryString}`}`;

    const maxRetries = IDEMPOTENT_METHODS.has(upperMethod)
      ? (options.retries ?? this.options.retries ?? 2)
      : 0;
    const baseDelay = this.options.retryBaseDelayMs ?? 250;
    const rateLimit = this.options.rateLimit;
    const retryAfterMaxMs =
      rateLimit === undefined
        ? (this.options.retryAfterMaxMs ?? 5000)
        : rateLimit.maxWaitMs;
    const requestId = options.requestId ?? this.requestIdFactory()();

    let transportRetries = 0;
    let rateLimitRetries = 0;
    for (let attempt = 0; ; attempt += 1) {
      const pause = this.pauseRemaining();
      if (pause > 0) {
        await sleep(pause, options.signal);
      }
      try {
        return await this.attempt(
          upperMethod,
          url,
          options,
          requestId,
          attempt
        );
      } catch (error) {
        if (
          rateLimit !== undefined &&
          error instanceof ApiError &&
          error.status === 429
        ) {
          const wait = this.rateLimitWait(
            error,
            rateLimit,
            upperMethod,
            rateLimitRetries,
            options.signal
          );
          if (wait === undefined) {
            throw error;
          }
          rateLimitRetries += 1;
          if (rateLimit.pauseAll === true) {
            this.pauseFor(wait);
          } else {
            await sleep(wait, options.signal);
          }
          continue;
        }
        if (
          transportRetries >= maxRetries ||
          !this.isRetriable(error, options.signal)
        ) {
          throw error;
        }
        const retryAfterMs = retryAfterDelayMs(error);
        const ceiling = baseDelay * 2 ** transportRetries;
        transportRetries += 1;
        if (retryAfterMs !== undefined) {
          if (retryAfterMs > retryAfterMaxMs) {
            throw error;
          }
          await sleep(retryAfterMs, options.signal);
          continue;
        }
        await sleep(Math.random() * ceiling, options.signal);
      }
    }
  }

  /**
   * How long to wait out a 429 before replaying it, or undefined when it goes
   * to the caller: a lockout code, a write the policy does not replay, a spent
   * budget, an aborted caller, or a named reset beyond `maxWaitMs`.
   *
   * @param error - The 429.
   * @param policy - The client's rate limit policy.
   * @param method - The upper cased request method.
   * @param retried - How many 429s this request has already waited out.
   * @param signal - The caller's signal.
   * @returns The wait in milliseconds, or undefined.
   */
  private rateLimitWait(
    error: ApiError,
    policy: RateLimitOptions,
    method: string,
    retried: number,
    signal: AbortSignal | undefined
  ): number | undefined {
    const passThrough = policy.passThroughCodes ?? DEFAULT_PASS_THROUGH_CODES;
    const code = bodyErrorCode(error.body);
    if (
      signal?.aborted === true ||
      retried >= policy.retries ||
      (code !== undefined && passThrough.includes(code)) ||
      (!IDEMPOTENT_METHODS.has(method) && policy.replayUnsafe !== true)
    ) {
      return undefined;
    }
    const named = rateLimitHints.get(error) ?? null;
    if (named !== null) {
      return named > policy.maxWaitMs ? undefined : named;
    }
    const base = policy.baseWaitMs ?? RATE_LIMIT_BASE_WAIT_MS;
    const backoff = base * 2 ** retried * (0.5 + Math.random() / 2);
    return Math.min(policy.maxWaitMs, backoff);
  }

  /**
   * Holds every request from this client and its domain clients until `ms`
   * from now, keeping any longer pause already in force.
   *
   * @param ms - The pause in milliseconds.
   */
  private pauseFor(ms: number): void {
    const until = Date.now() + ms;
    const generation = policyGeneration();
    const current =
      this.state.generation === generation ? this.state.pausedUntil : 0;
    this.state.pausedUntil = Math.max(current, until);
    this.state.generation = generation;
  }

  /**
   * How long any rate limit pause on this client has left to run. Read
   * synchronously so an unpaused request reaches the transport in the same
   * tick it was made.
   *
   * @returns The remaining pause in milliseconds, 0 or less when none.
   */
  private pauseRemaining(): number {
    if (this.state.generation !== policyGeneration()) {
      return 0;
    }
    return this.state.pausedUntil - Date.now();
  }

  /**
   * Sends one request through the transport, sharing it when it is a GET and
   * `shareReads` is on, and emptying the shared reads around any write.
   *
   * @param url - The absolute request URL.
   * @param init - The request, carrying its own abort signal.
   * @returns The response.
   */
  private send(
    url: string,
    init: RequestInit & {
      method: string;
      headers: Headers;
      credentials: RequestCredentials;
      signal: AbortSignal;
    }
  ): Promise<Response> {
    if (!IDEMPOTENT_METHODS.has(init.method)) {
      forgetSharedReads();
      const sent = this.fetchImpl(url, init);
      sent.then(forgetSharedReads, forgetSharedReads);
      return sent;
    }
    const share = this.options.shareReads;
    if (share === undefined || share === false || init.method !== 'GET') {
      return this.fetchImpl(url, init);
    }
    const key = sharedReadKey(
      url,
      init.credentials,
      init.headers,
      UNSHARED_HEADERS
    );
    return fetchShared(
      key,
      share.freshMs,
      (signal) => this.fetchImpl(url, { ...init, signal }),
      init.signal
    );
  }

  /**
   * The request id generator: the one the caller configured, or the default.
   *
   * @returns A function that returns a fresh request id per call.
   */
  private requestIdFactory(): () => string {
    return this.options.generateRequestId ?? defaultRequestId;
  }

  /**
   * A failure is retriable when it is transient and the caller did not abort.
   *
   * @param error - The thrown value from a failed attempt.
   * @param callerSignal - The caller's own abort signal, if any.
   * @returns True when another attempt may succeed.
   */
  private isRetriable(error: unknown, callerSignal?: AbortSignal): boolean {
    if (callerSignal?.aborted === true) {
      return false;
    }
    if (error instanceof ApiNetworkError) {
      return true;
    }
    if (error instanceof ApiTimeoutError) {
      return true;
    }
    if (error instanceof ApiError) {
      return RETRYABLE_STATUSES.has(error.status);
    }
    return false;
  }

  /**
   * Sends one attempt of a request, with its own timeout and abort wiring, and
   * turns a non 2xx answer into an error.
   *
   * @param method - The HTTP method.
   * @param url - The absolute URL to send to.
   * @param options - Per-request options such as body, headers and signal.
   * @param requestId - The id sent in the request id header, shared by every
   *   attempt.
   * @param attempt - The zero based attempt number.
   * @returns The parsed response.
   */
  private async attempt(
    method: string,
    url: string,
    options: RequestOptions,
    requestId: string,
    attempt: number
  ): Promise<ApiResponse<unknown>> {
    const timeoutMs = options.timeoutMs ?? this.options.timeoutMs ?? 30_000;
    const controller = new AbortController();
    const abortHandlers: (() => void)[] = [];

    let timedOut = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    if (timeoutMs > 0) {
      timer = setTimeout(() => {
        timedOut = true;
        controller.abort();
      }, timeoutMs);
    }

    if (options.signal !== undefined) {
      const callerSignal = options.signal;
      if (callerSignal.aborted) {
        controller.abort();
      } else {
        const onAbort = (): void => {
          controller.abort();
        };
        callerSignal.addEventListener('abort', onAbort, { once: true });
        abortHandlers.push(() =>
          callerSignal.removeEventListener('abort', onAbort)
        );
      }
    }

    const headers = new Headers();
    for (const [key, value] of Object.entries(this.options.headers ?? {})) {
      headers.set(key, value);
    }
    const encoded = encodeBody(options.body);
    if (encoded.contentType !== undefined) {
      headers.set('content-type', encoded.contentType);
    }
    headers.set(REQUEST_ID_HEADER, requestId);
    if (attempt > 0) {
      headers.set(RETRY_ATTEMPT_HEADER, String(attempt));
    }
    const auth = this.options.auth;
    const token =
      auth === undefined
        ? this.options.getAuthToken?.()
        : auth.waitForToken === undefined
          ? auth.getAccessToken()
          : await auth.waitForToken();
    if (typeof token === 'string' && token !== '') {
      headers.set('authorization', `Bearer ${token}`);
    } else if (token !== null && token !== undefined) {
      throw new TypeError(
        'getAuthToken must return a string synchronously. It returned ' +
          `${typeof token}, which cannot be sent as a bearer token.`
      );
    }
    for (const [key, value] of Object.entries(options.headers ?? {})) {
      headers.set(key, value);
    }

    let response: Response;
    try {
      response = await this.send(url, {
        method,
        headers,
        credentials: this.options.credentials ?? 'include',
        signal: controller.signal,
        ...(encoded.body === undefined ? {} : { body: encoded.body }),
      });
    } catch (error) {
      if (controller.signal.aborted) {
        throw new ApiTimeoutError({
          url,
          method,
          ...(timedOut ? { timeoutMs } : {}),
        });
      }
      reportNetworkFailure(this.probe);
      throw new ApiNetworkError({ url, method, cause: error });
    } finally {
      if (timer !== undefined) {
        clearTimeout(timer);
      }
      for (const remove of abortHandlers) {
        remove();
      }
    }

    reportNetworkSuccess();
    const responseRequestId =
      response.headers.get(REQUEST_ID_HEADER) ?? undefined;

    const rotatedToken = response.headers.get(NEW_TOKEN_HEADER);
    if (rotatedToken !== null && rotatedToken !== '') {
      this.options.onTokenRefresh?.(rotatedToken);
    }

    if (
      response.status === 304 &&
      CONDITIONAL_HEADERS.some((name) => headers.has(name))
    ) {
      return {
        data: undefined,
        status: response.status,
        headers: response.headers,
        requestId: responseRequestId,
      };
    }

    if (!response.ok) {
      const body = await parseBody(response);
      const retryAfterSeconds = retryAfterFromHeaders(
        response.status,
        response.headers
      );
      const apiError =
        this.options.treatGatewayDenialAsUnauthorized === true &&
        response.status === 403 &&
        /^bearer\s/i.test(headers.get('authorization') ?? '') &&
        isGatewayDenialBody(body)
          ? new GatewayDenialError({
              gatewayStatus: response.status,
              body,
              url,
              method,
              requestId: responseRequestId,
            })
          : apiErrorFromResponse(
              {
                status: response.status,
                statusText: response.statusText,
                body,
                url,
                method,
                requestId: responseRequestId,
                retryAfterSeconds,
              },
              response.headers
            );
      if (response.status === 429 && this.options.rateLimit !== undefined) {
        rateLimitHints.set(apiError, rateLimitWaitMs(response.headers));
      }
      throw apiError;
    }

    if (options.raw === true) {
      return {
        data: response,
        status: response.status,
        headers: response.headers,
        requestId: responseRequestId,
      };
    }

    const data = await parseBody(response);
    return {
      data,
      status: response.status,
      headers: response.headers,
      requestId: responseRequestId,
    };
  }

  /**
   * Sends a GET request. With a `parse` option the body is typed by it;
   * without one it is `unknown`.
   *
   * @param path - The path relative to the base URL.
   * @param options - Per-request options, and the parser that types the body.
   * @returns The parsed response.
   */
  get<T>(
    path: string,
    options: Omit<ParsedRequestOptions<T>, 'body'>
  ): Promise<ApiResponse<T>>;
  get(
    path: string,
    options?: Omit<RequestOptions, 'body'>
  ): Promise<ApiResponse<unknown>>;
  get<T>(
    path: string,
    options: Omit<MaybeParsedRequestOptions<T>, 'body'> = {}
  ): Promise<ApiResponse<unknown>> {
    return this.request('GET', path, options);
  }

  /**
   * Sends a POST request. With a `parse` option the body is typed by it;
   * without one it is `unknown`.
   *
   * @param path - The path relative to the base URL.
   * @param body - The request body.
   * @param options - Per-request options, and the parser that types the body.
   * @returns The parsed response.
   */
  post<T>(
    path: string,
    body: unknown,
    options: ParsedRequestOptions<T>
  ): Promise<ApiResponse<T>>;
  post(
    path: string,
    body?: unknown,
    options?: RequestOptions
  ): Promise<ApiResponse<unknown>>;
  post<T>(
    path: string,
    body?: unknown,
    options: MaybeParsedRequestOptions<T> = {}
  ): Promise<ApiResponse<unknown>> {
    return this.request('POST', path, { ...options, body });
  }

  /**
   * Sends a PUT request. With a `parse` option the body is typed by it;
   * without one it is `unknown`.
   *
   * @param path - The path relative to the base URL.
   * @param body - The request body.
   * @param options - Per-request options, and the parser that types the body.
   * @returns The parsed response.
   */
  put<T>(
    path: string,
    body: unknown,
    options: ParsedRequestOptions<T>
  ): Promise<ApiResponse<T>>;
  put(
    path: string,
    body?: unknown,
    options?: RequestOptions
  ): Promise<ApiResponse<unknown>>;
  put<T>(
    path: string,
    body?: unknown,
    options: MaybeParsedRequestOptions<T> = {}
  ): Promise<ApiResponse<unknown>> {
    return this.request('PUT', path, { ...options, body });
  }

  /**
   * Sends a PATCH request. With a `parse` option the body is typed by it;
   * without one it is `unknown`.
   *
   * @param path - The path relative to the base URL.
   * @param body - The request body.
   * @param options - Per-request options, and the parser that types the body.
   * @returns The parsed response.
   */
  patch<T>(
    path: string,
    body: unknown,
    options: ParsedRequestOptions<T>
  ): Promise<ApiResponse<T>>;
  patch(
    path: string,
    body?: unknown,
    options?: RequestOptions
  ): Promise<ApiResponse<unknown>>;
  patch<T>(
    path: string,
    body?: unknown,
    options: MaybeParsedRequestOptions<T> = {}
  ): Promise<ApiResponse<unknown>> {
    return this.request('PATCH', path, { ...options, body });
  }

  /**
   * Sends a DELETE request. With a `parse` option the body is typed by it;
   * without one it is `unknown`.
   *
   * @param path - The path relative to the base URL.
   * @param options - Per-request options, and the parser that types the body.
   * @returns The parsed response.
   */
  delete<T>(
    path: string,
    options: ParsedRequestOptions<T>
  ): Promise<ApiResponse<T>>;
  delete(path: string, options?: RequestOptions): Promise<ApiResponse<unknown>>;
  delete<T>(
    path: string,
    options: MaybeParsedRequestOptions<T> = {}
  ): Promise<ApiResponse<unknown>> {
    return this.request('DELETE', path, options);
  }
}

/**
 * Constructs a client. Equivalent to `new ApiClient(options)`.
 *
 * @param options - The client configuration.
 * @returns The new client.
 */
export function createApiClient(options: ApiClientOptions): ApiClient {
  return new ApiClient(options);
}

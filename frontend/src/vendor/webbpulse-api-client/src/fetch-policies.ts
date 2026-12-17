/**
 * The fetch policies `ApiClient` applies inside its one retry loop: sharing
 * identical reads, and reading how long a 429 asks the caller to wait.
 *
 * Shared reads live at module scope, so every client on the page shares one
 * cache and any write from any client empties it. A read is shared only with a
 * request that would have been byte for byte the same: same URL, method,
 * credentials mode and headers, bar the per request correlation headers.
 */

/** Options for sharing identical GETs, set as `shareReads` on the client. */
export interface SharedReadsOptions {
  /**
   * How long a successful GET answer is reused after it lands, in
   * milliseconds. 0 shares only reads that are still in flight.
   */
  freshMs: number;
}

/** Options for waiting out a 429, set as `rateLimit` on the client. */
export interface RateLimitOptions {
  /**
   * The longest single wait a 429 earns, in milliseconds. A reset the server
   * names beyond it is not waited out: the `ApiError` is thrown at once, so a
   * spent daily quota surfaces instead of stalling the caller. It also caps the
   * fallback backoff, and every `Retry-After` wait on the other retryable
   * statuses.
   */
  maxWaitMs: number;
  /** How many times a 429 is waited out before it reaches the caller. */
  retries: number;
  /**
   * Pauses every request from this client, and the domain clients made from
   * it, until the wait is over, since the rest would only spend the same
   * exhausted allowance. Defaults to false: only the refused request waits.
   */
  pauseAll?: boolean;
  /**
   * Replays a refused POST, PUT, PATCH or DELETE as well as a read. Safe only
   * when every limiter in front of the API refuses before the handler runs.
   * Defaults to false.
   */
  replayUnsafe?: boolean;
  /**
   * Envelope `error_code` values whose 429 is a lockout rather than a rate
   * limit. Such a 429 goes straight to the caller and pauses nothing. Defaults
   * to {@link DEFAULT_PASS_THROUGH_CODES}.
   */
  passThroughCodes?: readonly string[];
  /**
   * The first fallback wait when a 429 names no reset, in milliseconds,
   * doubled on each refusal with jitter between half and all of it. Defaults
   * to 1000.
   */
  baseWaitMs?: number;
}

/** The `error_code` a second factor or password lockout answers 429 with. */
export const DEFAULT_PASS_THROUGH_CODES: readonly string[] = [
  'TOO_MANY_ATTEMPTS',
];

/** One read, shared by every caller that asks for it while it is live. */
interface SharedRead {
  response: Promise<Response>;
  controller: AbortController;
  subscribers: number;
  settledAt: number | null;
  freshMs: number;
  pendingAbort: ReturnType<typeof setTimeout> | null;
}

const reads = new Map<string, SharedRead>();

let generation = 0;

/**
 * Forgets every shared read and lifts every client's rate limit pause. Call it
 * from a test setup file, and on sign out.
 */
export function clearSharedReads(): void {
  reads.clear();
  generation += 1;
}

/**
 * The count of {@link clearSharedReads} calls so far, which a client stamps on
 * a pause so a clear lifts it.
 *
 * @returns The current generation.
 */
export function policyGeneration(): number {
  return generation;
}

/** Empties the reuse window, because a write may have changed any answer. */
export function forgetSharedReads(): void {
  reads.clear();
}

/**
 * The error a subscriber rejects with when its own signal aborts.
 *
 * @param signal - The aborted signal.
 * @returns The abort error.
 */
function abortError(signal: AbortSignal): Error {
  return signal.reason instanceof Error
    ? signal.reason
    : new DOMException('The operation was aborted.', 'AbortError');
}

/**
 * Any rejection as an Error, which is all `fetch` ever rejects with.
 *
 * @param error - The thrown value.
 * @returns The value itself when it is an Error, or an Error wrapping it.
 */
function asError(error: unknown): Error {
  return error instanceof Error ? error : new Error(String(error));
}

/**
 * Whether a shared read may still hand out its answer.
 *
 * @param read - The shared read.
 * @param now - The current time in epoch milliseconds.
 * @returns True while it is in flight or inside its reuse window.
 */
function isLive(read: SharedRead, now: number): boolean {
  return read.settledAt === null || now - read.settledAt < read.freshMs;
}

/**
 * Drops the settled reads whose reuse window has closed.
 *
 * @param now - The current time in epoch milliseconds.
 */
function prune(now: number): void {
  for (const [key, read] of reads) {
    if (!isLive(read, now)) {
      reads.delete(key);
    }
  }
}

/**
 * Starts the one request a shared read waits on. A successful answer stays for
 * the reuse window; any other answer, or a failure, is forgotten on arrival.
 *
 * @param key - The read's cache key.
 * @param freshMs - The reuse window for a successful answer.
 * @param send - Sends the request under the given signal.
 * @returns The registered shared read.
 */
function startRead(
  key: string,
  freshMs: number,
  send: (signal: AbortSignal) => Promise<Response>
): SharedRead {
  const controller = new AbortController();
  const read: SharedRead = {
    controller,
    subscribers: 0,
    settledAt: null,
    freshMs,
    pendingAbort: null,
    response: Promise.resolve(new Response(null)),
  };
  read.response = send(controller.signal).then(
    (response) => {
      if (reads.get(key) === read) {
        if (response.ok && freshMs > 0) {
          read.settledAt = Date.now();
        } else {
          reads.delete(key);
        }
      }
      return response;
    },
    (error: unknown) => {
      if (reads.get(key) === read) {
        reads.delete(key);
      }
      throw asError(error);
    }
  );
  read.response.catch(() => undefined);
  reads.set(key, read);
  return read;
}

/**
 * Joins a caller to a shared read. The caller gets its own copy of the answer,
 * and its abort leaves the others waiting; the request itself is aborted only
 * once nobody is left waiting on it, a tick later, so a React StrictMode
 * remount can rejoin it first.
 *
 * @param key - The read's cache key.
 * @param read - The shared read to join.
 * @param signal - The caller's own signal.
 * @returns A copy of the shared answer.
 */
function joinRead(
  key: string,
  read: SharedRead,
  signal: AbortSignal
): Promise<Response> {
  if (read.pendingAbort !== null) {
    clearTimeout(read.pendingAbort);
    read.pendingAbort = null;
  }
  read.subscribers += 1;
  return new Promise<Response>((resolve, reject) => {
    let done = false;
    const leave = (): void => {
      done = true;
      read.subscribers -= 1;
      signal.removeEventListener('abort', onAbort);
    };
    /**
     * Leaves the shared read and rejects this subscriber when its signal
     * aborts.
     */
    function onAbort(): void {
      if (done) {
        return;
      }
      leave();
      reject(abortError(signal));
      if (read.subscribers === 0 && read.settledAt === null) {
        read.pendingAbort = setTimeout(() => {
          read.pendingAbort = null;
          if (read.subscribers > 0 || read.settledAt !== null) {
            return;
          }
          if (reads.get(key) === read) {
            reads.delete(key);
          }
          read.controller.abort();
        }, 0);
      }
    }
    if (signal.aborted) {
      onAbort();
      return;
    }
    signal.addEventListener('abort', onAbort, { once: true });
    read.response.then(
      (response) => {
        if (done) {
          return;
        }
        leave();
        resolve(response.clone());
      },
      (error: unknown) => {
        if (done) {
          return;
        }
        leave();
        reject(asError(error));
      }
    );
  });
}

/**
 * Sends a GET through the shared read cache: joins the live read under `key`,
 * or starts one with `send`.
 *
 * @param key - Names the request; see {@link sharedReadKey}.
 * @param freshMs - How long a successful answer is reused.
 * @param send - Sends the request under the shared read's own signal.
 * @param signal - The caller's signal, which detaches only this caller.
 * @returns A copy of the answer, for this caller alone.
 */
export function fetchShared(
  key: string,
  freshMs: number,
  send: (signal: AbortSignal) => Promise<Response>,
  signal: AbortSignal
): Promise<Response> {
  prune(Date.now());
  const read = reads.get(key) ?? startRead(key, freshMs, send);
  return joinRead(key, read, signal);
}

/**
 * Names a read by everything the API answers on: URL, credentials mode and
 * headers, minus the ones that differ per request without changing the
 * answer. An `Authorization` or `If-None-Match` header keeps one caller's
 * answer from reaching a caller without it.
 *
 * @param url - The absolute request URL.
 * @param credentials - The request's credentials mode.
 * @param headers - The request headers.
 * @param ignored - Lower case header names left out of the key.
 * @returns The cache key.
 */
export function sharedReadKey(
  url: string,
  credentials: RequestCredentials,
  headers: Headers,
  ignored: ReadonlySet<string>
): string {
  const parts: string[] = [];
  headers.forEach((value, name) => {
    if (!ignored.has(name)) {
      parts.push(`${name}:${value}`);
    }
  });
  parts.sort();
  return JSON.stringify([url, credentials, parts]);
}

/**
 * Reads a seconds count, an epoch seconds count or an HTTP date into
 * milliseconds from now. A count too large to be a delay is read as an epoch.
 *
 * @param value - The raw header value.
 * @param now - The current time in epoch milliseconds.
 * @returns The wait in milliseconds, or null when the value is unreadable.
 */
function secondsOrDate(
  value: string | null | undefined,
  now: number
): number | null {
  if (value === null || value === undefined) {
    return null;
  }
  const trimmed = value.trim();
  if (/^\d+(\.\d+)?$/.test(trimmed)) {
    const seconds = Number(trimmed);
    return seconds > 1e9 ? seconds * 1000 - now : seconds * 1000;
  }
  if (!/[a-zA-Z]/.test(trimmed)) {
    return null;
  }
  const at = Date.parse(trimmed);
  return Number.isNaN(at) ? null : at - now;
}

/**
 * How long a 429 asks the caller to wait, in milliseconds, or null when it
 * names no reset. Reads `Retry-After`, then `RateLimit-Reset`, then
 * `X-RateLimit-Reset`, then the `t=` parameter of the structured `RateLimit`
 * field, taking the first that parses. Each may be delta seconds, epoch
 * seconds or an HTTP date. A reset already past reads as 0.
 *
 * @param headers - The response headers.
 * @param now - The current time in epoch milliseconds.
 * @returns The wait in milliseconds, or null.
 */
export function rateLimitWaitMs(
  headers: { get(name: string): string | null },
  now: number = Date.now()
): number | null {
  const structured = /(?:^|[;,])\s*t=(\d+)/.exec(
    headers.get('ratelimit') ?? ''
  );
  const candidates = [
    headers.get('retry-after'),
    headers.get('ratelimit-reset'),
    headers.get('x-ratelimit-reset'),
    structured?.[1],
  ];
  for (const candidate of candidates) {
    const ms = secondsOrDate(candidate, now);
    if (ms !== null) {
      return Math.max(0, ms);
    }
  }
  return null;
}

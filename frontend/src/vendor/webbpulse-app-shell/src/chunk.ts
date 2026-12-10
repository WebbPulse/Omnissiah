/**
 * Recovery from a code chunk that no longer exists.
 *
 * Every deploy prunes the previous build's hashed files, and the CDN answers a
 * missing one with the SPA shell, so a tab opened before a deploy fails the
 * first lazy import it makes. Reloading picks up the new build. The reload
 * happens at most once per window, so a chunk that keeps failing shows an
 * error instead of looping.
 *
 * Everything here is safe to import and call where there is no `window`, such
 * as a prerender: without a page to reload, nothing reloads.
 *
 * @packageDocumentation
 */

/** The sessionStorage key used when a caller does not name one. */
export const DEFAULT_CHUNK_RELOAD_STORAGE_KEY = 'webbpulse.chunkReloadAt';

/** How long after one chunk reload another is refused, in milliseconds. */
export const DEFAULT_CHUNK_RELOAD_WINDOW_MS = 60_000;

/** How a chunk reload is remembered and started. */
export interface ChunkReloadOptions {
  /** The sessionStorage key holding when this tab last reloaded for a chunk. */
  storageKey?: string;
  /** How long after one chunk reload another is refused, in milliseconds. */
  windowMs?: number;
  /** Starts the reload. Defaults to `location.reload()`. */
  reload?: () => void;
  /** The current time in milliseconds. Defaults to `Date.now`. */
  now?: () => number;
}

/** What browsers and Vite say when a dynamic import or its preload fails. */
const CHUNK_ERROR_PATTERNS: readonly RegExp[] = [
  /failed to fetch dynamically imported module/i,
  /error loading dynamically imported module/i,
  /importing a module script failed/i,
  /unable to preload css/i,
  /is not a valid javascript mime type/i,
  /loading (css )?chunk [\w-]+ failed/i,
];

/**
 * Whether a thrown value is a code chunk that failed to load.
 *
 * @param error - Anything thrown or rejected.
 * @returns True for a `ChunkLoadError`, or an `Error` whose message matches
 *   what a browser or Vite reports for a failed dynamic import or preload.
 */
export function isChunkLoadError(error: unknown): boolean {
  if (!(error instanceof Error)) return false;
  if (error.name === 'ChunkLoadError') return true;
  return CHUNK_ERROR_PATTERNS.some((pattern) => pattern.test(error.message));
}

let reloadStarted = false;

/**
 * Returns this tab's sessionStorage, or null where there is none or it is
 * blocked.
 *
 * @returns The storage, or null.
 */
function sessionStore(): Storage | null {
  try {
    return typeof sessionStorage === 'undefined' ? null : sessionStorage;
  } catch {
    return null;
  }
}

/**
 * Reads when this tab last reloaded for a chunk.
 *
 * @param storage - The tab's sessionStorage.
 * @param key - The key the time is kept under.
 * @returns The time in milliseconds, or null when none is recorded.
 */
function lastReloadAt(storage: Storage, key: string): number | null {
  try {
    const raw = storage.getItem(key);
    const value = raw === null ? Number.NaN : Number(raw);
    return Number.isFinite(value) ? value : null;
  } catch {
    return null;
  }
}

/**
 * Records a chunk reload.
 *
 * @param storage - The tab's sessionStorage.
 * @param key - The key the time is kept under.
 * @param now - The time to record.
 * @returns Whether the time could be recorded.
 */
function recordReload(storage: Storage, key: string, now: number): boolean {
  try {
    storage.setItem(key, String(now));
    return true;
  } catch {
    return false;
  }
}

/**
 * Reloads the current page, where there is one.
 */
function reloadPage(): void {
  if (typeof location === 'undefined') return;
  location.reload();
}

/**
 * Reloads the page to pick up the current build, unless this tab already did
 * so within the window or cannot remember that it did.
 *
 * A tab that cannot record the reload, because sessionStorage is missing or
 * blocked, never reloads: it would have no way to stop a loop.
 *
 * @param options - Storage key, window, reload and clock overrides.
 * @returns Whether a reload was started.
 */
export function reloadOnceForChunkError(
  options: ChunkReloadOptions = {}
): boolean {
  const storage = sessionStore();
  if (storage === null) return false;
  const key = options.storageKey ?? DEFAULT_CHUNK_RELOAD_STORAGE_KEY;
  const windowMs = options.windowMs ?? DEFAULT_CHUNK_RELOAD_WINDOW_MS;
  const now = (options.now ?? Date.now)();
  const last = lastReloadAt(storage, key);
  if (last !== null && now - last < windowMs) return false;
  if (!recordReload(storage, key, now)) return false;
  reloadStarted = true;
  (options.reload ?? reloadPage)();
  return true;
}

/**
 * Starts a chunk reload, or joins the one this page already started, which on
 * a weak connection can take seconds to replace the page.
 *
 * @param options - Passed to {@link reloadOnceForChunkError} when no reload
 *   has started yet.
 * @returns Whether a reload is on its way.
 */
export function joinChunkReload(options: ChunkReloadOptions = {}): boolean {
  return reloadStarted || reloadOnceForChunkError(options);
}

/**
 * Reloads once when Vite reports a chunk or stylesheet preload that failed.
 *
 * The `vite:preloadError` event is left uncancelled: cancelling it makes the
 * import resolve to undefined, which a lazy component then throws as an
 * unrelated TypeError instead of the chunk failure it is. Where there is no
 * `window`, nothing is installed.
 *
 * @param options - Passed to {@link reloadOnceForChunkError}.
 * @returns A function that removes the listener.
 */
export function installChunkRecovery(
  options: ChunkReloadOptions = {}
): () => void {
  if (typeof window === 'undefined') return () => undefined;
  /**
   * Starts one reload for the failed preload.
   */
  const onPreloadError = (): void => {
    reloadOnceForChunkError(options);
  };
  window.addEventListener('vite:preloadError', onPreloadError);
  return () => {
    window.removeEventListener('vite:preloadError', onPreloadError);
  };
}

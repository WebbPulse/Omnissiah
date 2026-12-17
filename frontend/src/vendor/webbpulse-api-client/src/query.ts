/**
 * Query string serialisation. Array values repeat the key (`ids=1&ids=2`)
 * rather than bracket encoding it, which is what the backends read.
 */

/** A value that can appear in a query string. */
export type QueryValue =
  string | number | boolean | null | undefined | (string | number | boolean)[];

/** The query parameter bag accepted by every request method. */
export type QueryParams = Record<string, QueryValue> | URLSearchParams;

/**
 * Serialises a parameter bag, dropping null and undefined entries. Returns an
 * empty string when nothing survives, so a caller can append it conditionally.
 *
 * @param params - The parameter bag.
 * @returns The encoded query string without a `?`, or an empty string.
 */
export function serializeQuery(params: QueryParams | undefined): string {
  if (params === undefined) {
    return '';
  }
  if (params instanceof URLSearchParams) {
    return params.toString();
  }
  const parts: string[] = [];
  for (const [key, value] of Object.entries(params)) {
    if (value === null || value === undefined) {
      continue;
    }
    const encodedKey = encodeURIComponent(key);
    if (Array.isArray(value)) {
      for (const item of value) {
        if (item === null || item === undefined) {
          continue;
        }
        parts.push(`${encodedKey}=${encodeURIComponent(String(item))}`);
      }
      continue;
    }
    parts.push(`${encodedKey}=${encodeURIComponent(String(value))}`);
  }
  return parts.join('&');
}

/**
 * Joins a base URL and a path without doubling or dropping the separator. A
 * trailing slash on the path is preserved: the backends route on it.
 *
 * @param base - The base URL.
 * @param path - The path to append.
 * @returns The joined URL.
 */
export function joinUrl(base: string, path: string): string {
  if (path === '') {
    return base;
  }
  const trimmedBase = trimTrailingSlashes(base);
  const normalisedPath = path.startsWith('/') ? path : `/${path}`;
  return `${trimmedBase}${normalisedPath}`;
}

/**
 * Removes every trailing slash. It walks back from the end instead of using a
 * regular expression, so it runs in linear time on any input.
 *
 * @param value - The string to trim.
 * @returns The string without trailing slashes, empty when it was all slashes.
 */
export function trimTrailingSlashes(value: string): string {
  let end = value.length;
  while (end > 0 && value[end - 1] === '/') {
    end -= 1;
  }
  return value.slice(0, end);
}

/**
 * A typed client for the local Omnissiah API. Every response is validated
 * against the contract before the UI sees it.
 */

import { parseHealth, parseScopes, type Health, type ScopeSummary } from './contract';

/** The subset of `fetch` the client calls, so tests can pass a fake. */
export type FetchLike = (input: string, init: RequestInit) => Promise<Response>;

/** Options for {@link createApiClient}. */
export interface ApiClientOptions {
  /** The API root, such as `/api`. */
  baseUrl: string;
  /** The fetch to call. Defaults to the browser's. */
  fetch?: FetchLike;
}

/** Raised when the API answers with a non-success status. */
export class ApiError extends Error {
  /** The HTTP status the API answered with. */
  readonly status: number;

  /**
   * Builds the error.
   *
   * @param path - The path that was requested.
   * @param status - The HTTP status the API answered with.
   */
  constructor(path: string, status: number) {
    super(`GET ${path} failed with HTTP ${status}`);
    this.name = 'ApiError';
    this.status = status;
  }
}

/** The local API, one method per endpoint. */
export interface OmnissiahApi {
  /** Reads `GET /health`. */
  getHealth: () => Promise<Health>;
  /** Reads `GET /scopes`. */
  listScopes: () => Promise<readonly ScopeSummary[]>;
}

/**
 * Joins the API root and an endpoint path with exactly one slash between them.
 *
 * @param baseUrl - The API root.
 * @param path - The endpoint path, starting with a slash.
 * @returns The joined URL.
 */
function joinUrl(baseUrl: string, path: string): string {
  return `${baseUrl.replace(/\/+$/, '')}${path}`;
}

/**
 * Builds a client for the local API. Requests carry same-origin credentials,
 * which is how the session cookie `omnissiah ui` issues reaches the server.
 *
 * @param options - The API root and the fetch to call.
 * @returns The client.
 */
export function createApiClient(options: ApiClientOptions): OmnissiahApi {
  const send: FetchLike = options.fetch ?? ((input, init) => globalThis.fetch(input, init));

  /**
   * Requests a path and decodes its JSON body.
   *
   * @param path - The endpoint path.
   * @returns The decoded body, not yet validated.
   * @throws {@link ApiError} When the API answers with a non-success status.
   */
  async function getJson(path: string): Promise<unknown> {
    const response = await send(joinUrl(options.baseUrl, path), {
      method: 'GET',
      credentials: 'same-origin',
      headers: { Accept: 'application/json' },
    });
    if (!response.ok) {
      throw new ApiError(path, response.status);
    }
    const body: unknown = await response.json();
    return body;
  }

  return {
    getHealth: async () => parseHealth(await getJson('/health')),
    listScopes: async () => parseScopes(await getJson('/scopes')),
  };
}

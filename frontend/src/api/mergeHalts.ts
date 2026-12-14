/**
 * The merge halts' slice of the local API: every repository where merging
 * stopped, and the write that clears one. Responses are validated at the
 * boundary; a refused clear surfaces the server's `Problem`.
 */

import type { FetchLike } from './client';
import { ApiContractError } from './contract';
import type { components } from './schema';

/** Every schema the API's OpenAPI document declares. */
type Schemas = components['schemas'];

/** One repository where merging stopped. */
export type MergeHaltView = Schemas['MergeHaltView'];

/** Every repository where merging stopped. */
export type MergeHaltsView = Schemas['MergeHaltsView'];

/** Every kind a merge halt can have. */
const KINDS = ['bypass', 'unverified'] as const satisfies readonly MergeHaltView['kind'][];

/** Raised when the API refuses a request; carries the server's explanation. */
export class MergeHaltRequestError extends Error {
  /** The HTTP status the API answered with. */
  readonly status: number;

  /**
   * Builds the error.
   *
   * @param detail - The server's one-line explanation.
   * @param status - The HTTP status the API answered with.
   */
  constructor(detail: string, status: number) {
    super(detail);
    this.name = 'MergeHaltRequestError';
    this.status = status;
  }
}

/** The merge halt operations the Constraints screen calls. */
export interface MergeHaltsApi {
  /** Reads `GET /merge-halts`. */
  listMergeHalts: () => Promise<MergeHaltsView>;
  /** Calls `POST /merge-halts/{owner}/{name}/clear` for an `owner/name` repository. */
  clearMergeHalt: (repository: string) => Promise<MergeHaltView>;
}

/** Options for {@link createMergeHaltsApi}. */
export interface MergeHaltsApiOptions {
  /** The API root, such as `/api`. */
  baseUrl: string;
  /** The fetch to call. Defaults to the browser's. */
  fetch?: FetchLike;
}

/**
 * Whether a value is a plain JSON object.
 *
 * @param value - The value to check.
 * @returns True for a non-null, non-array object.
 */
function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/**
 * Reads a JSON object member that must be a string.
 *
 * @param record - The object.
 * @param key - The member.
 * @param where - Where the object sits, for the error message.
 * @returns The string.
 * @throws {@link ApiContractError} When it is not a string.
 */
function stringAt(record: Record<string, unknown>, key: string, where: string): string {
  const value = record[key];
  if (typeof value !== 'string') {
    throw new ApiContractError(`${where}.${key}: expected a string`);
  }
  return value;
}

/**
 * Validates one merge halt.
 *
 * @param entry - The decoded halt.
 * @param where - Where it sits, for the error message.
 * @returns The halt.
 * @throws {@link ApiContractError} When it does not match.
 */
export function parseMergeHalt(entry: unknown, where = 'merge_halt'): MergeHaltView {
  if (!isRecord(entry)) {
    throw new ApiContractError(`${where}: expected an object`);
  }
  const kind = KINDS.find((choice) => choice === entry['kind']);
  if (kind === undefined) {
    throw new ApiContractError(`${where}.kind: expected one of ${KINDS.join(', ')}`);
  }
  const pullRequest = entry['pull_request'];
  if (typeof pullRequest !== 'number' || !Number.isInteger(pullRequest)) {
    throw new ApiContractError(`${where}.pull_request: expected an integer`);
  }
  const clearable = entry['clearable'];
  if (typeof clearable !== 'boolean') {
    throw new ApiContractError(`${where}.clearable: expected a boolean`);
  }
  const absent = entry['merge_sha'] === undefined || entry['merge_sha'] === null;
  return {
    repository: stringAt(entry, 'repository', where),
    kind,
    reason: stringAt(entry, 'reason', where),
    base_ref: stringAt(entry, 'base_ref', where),
    pull_request: pullRequest,
    issue: stringAt(entry, 'issue', where),
    merge_sha: absent ? null : stringAt(entry, 'merge_sha', where),
    clearable,
  };
}

/**
 * Validates a `GET /merge-halts` body.
 *
 * @param body - The decoded JSON body.
 * @returns The halts.
 * @throws {@link ApiContractError} When the body does not match.
 */
export function parseMergeHalts(body: unknown): MergeHaltsView {
  const where = 'merge_halts';
  if (!isRecord(body)) {
    throw new ApiContractError(`${where}: expected an object`);
  }
  const listed = body['halts'];
  if (!Array.isArray(listed)) {
    throw new ApiContractError(`${where}.halts: expected an array`);
  }
  const entries: readonly unknown[] = listed;
  return {
    halts: entries.map((entry, index) => parseMergeHalt(entry, `${where}.halts[${index}]`)),
  };
}

/**
 * Reads the server's explanation out of a refused response.
 *
 * @param response - The non-success response.
 * @param fallback - What to say when the body carries no `detail`.
 * @returns The error to raise.
 */
async function refusal(response: Response, fallback: string): Promise<MergeHaltRequestError> {
  const body: unknown = await response.json().catch(() => null);
  if (isRecord(body) && typeof body['detail'] === 'string') {
    return new MergeHaltRequestError(body['detail'], response.status);
  }
  return new MergeHaltRequestError(fallback, response.status);
}

/**
 * Builds the path that clears one repository's halt.
 *
 * @param repository - The repository as `owner/name`.
 * @returns The endpoint path.
 * @throws {@link MergeHaltRequestError} When the repository is not `owner/name`.
 */
function clearPath(repository: string): string {
  const parts = repository.split('/');
  const [owner = '', name = ''] = parts;
  if (parts.length !== 2 || owner === '' || name === '') {
    throw new MergeHaltRequestError(`${repository} is not an owner/name repository`, 400);
  }
  return `/merge-halts/${encodeURIComponent(owner)}/${encodeURIComponent(name)}/clear`;
}

/**
 * Builds the merge halts' API client. Requests carry same-origin credentials,
 * which is how the `omnissiah ui` session cookie reaches the server.
 *
 * @param options - The API root and the fetch to call.
 * @returns The client.
 */
export function createMergeHaltsApi(options: MergeHaltsApiOptions): MergeHaltsApi {
  const send: FetchLike = options.fetch ?? ((input, init) => globalThis.fetch(input, init));
  const root = options.baseUrl.replace(/\/+$/, '');

  /**
   * Sends one request and decodes its JSON body.
   *
   * @param method - The HTTP method.
   * @param path - The endpoint path, starting with a slash.
   * @returns The decoded body, not yet validated.
   * @throws {@link MergeHaltRequestError} When the API answers with a non-success status.
   */
  async function request(method: string, path: string): Promise<unknown> {
    const response = await send(`${root}${path}`, {
      method,
      credentials: 'same-origin',
      headers: { Accept: 'application/json' },
    });
    if (!response.ok) {
      throw await refusal(response, `${method} ${path} failed with HTTP ${response.status}`);
    }
    const decoded: unknown = await response.json();
    return decoded;
  }

  return {
    listMergeHalts: async () => parseMergeHalts(await request('GET', '/merge-halts')),
    clearMergeHalt: async (repository) =>
      parseMergeHalt(await request('POST', clearPath(repository))),
  };
}

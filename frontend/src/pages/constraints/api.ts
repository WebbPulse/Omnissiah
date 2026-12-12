/**
 * The Constraints screen's slice of the local API: the hub's recorded
 * constraints, and the writes that add and lift one. Responses are validated
 * at the boundary; a refused write surfaces the server's `Problem`.
 */

import type { FetchLike } from '../../api/client';
import { ApiContractError } from '../../api/contract';
import type { components } from '../../api/schema';

/** Every schema the API's OpenAPI document declares. */
type Schemas = components['schemas'];

/** One recorded constraint. */
export type ConstraintView = Schemas['ConstraintView'];

/** Every recorded constraint and whether the person asking may change them. */
export type ConstraintsView = Schemas['ConstraintsView'];

/** A constraint to record. */
export type NewConstraint = Schemas['NewConstraint'];

/** Every kind a recorded constraint can have. */
const KINDS = [
  'release_freeze',
  'same_release',
  'unreadable',
] as const satisfies readonly ConstraintView['kind'][];

/** Raised when the API refuses a request; carries the server's explanation. */
export class ConstraintRequestError extends Error {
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
    this.name = 'ConstraintRequestError';
    this.status = status;
  }
}

/** The constraint operations the Constraints screen calls. */
export interface ConstraintsApi {
  /** Reads `GET /constraints`. */
  getConstraints: () => Promise<ConstraintsView>;
  /** Calls `POST /constraints`. */
  addConstraint: (constraint: NewConstraint) => Promise<void>;
  /** Calls `POST /constraints/{id}/lift`. */
  liftConstraint: (constraintId: string) => Promise<void>;
}

/** Options for {@link createConstraintsApi}. */
export interface ConstraintsApiOptions {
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
 * Reads an optional JSON object member that must be a string or null.
 *
 * @param record - The object.
 * @param key - The member.
 * @param where - Where the object sits, for the error message.
 * @returns The string, or null when absent or null.
 * @throws {@link ApiContractError} When it is neither.
 */
function optionalStringAt(
  record: Record<string, unknown>,
  key: string,
  where: string,
): string | null {
  const value = record[key];
  return value === undefined || value === null ? null : stringAt(record, key, where);
}

/**
 * Reads a JSON object member that must be a boolean.
 *
 * @param record - The object.
 * @param key - The member.
 * @param where - Where the object sits, for the error message.
 * @returns The boolean.
 * @throws {@link ApiContractError} When it is not a boolean.
 */
function booleanAt(record: Record<string, unknown>, key: string, where: string): boolean {
  const value = record[key];
  if (typeof value !== 'boolean') {
    throw new ApiContractError(`${where}.${key}: expected a boolean`);
  }
  return value;
}

/**
 * Reads a JSON object member that must be an array of strings.
 *
 * @param record - The object.
 * @param key - The member.
 * @param where - Where the object sits, for the error message.
 * @returns The strings.
 * @throws {@link ApiContractError} When it is not an array of strings.
 */
function stringsAt(record: Record<string, unknown>, key: string, where: string): string[] {
  const value = record[key];
  if (!Array.isArray(value)) {
    throw new ApiContractError(`${where}.${key}: expected an array`);
  }
  const entries: readonly unknown[] = value;
  return entries.map((entry, index) => {
    if (typeof entry !== 'string') {
      throw new ApiContractError(`${where}.${key}[${index}]: expected a string`);
    }
    return entry;
  });
}

/**
 * Validates one constraint.
 *
 * @param entry - One element of the constraints array.
 * @param index - Its position, for the error message.
 * @returns The constraint.
 * @throws {@link ApiContractError} When it does not match.
 */
function parseConstraint(entry: unknown, index: number): ConstraintView {
  const where = `constraints.constraints[${index}]`;
  if (!isRecord(entry)) {
    throw new ApiContractError(`${where}: expected an object`);
  }
  const kind = KINDS.find((choice) => choice === entry['kind']);
  if (kind === undefined) {
    throw new ApiContractError(`${where}.kind: expected one of ${KINDS.join(', ')}`);
  }
  return {
    id: stringAt(entry, 'id', where),
    kind,
    repo: optionalStringAt(entry, 'repo', where),
    branch: optionalStringAt(entry, 'branch', where),
    until: optionalStringAt(entry, 'until', where),
    members: entry['members'] === undefined ? [] : stringsAt(entry, 'members', where),
    detail: optionalStringAt(entry, 'detail', where),
    reason: stringAt(entry, 'reason', where),
    created_by: stringAt(entry, 'created_by', where),
    created_at: stringAt(entry, 'created_at', where),
    lifted_by: optionalStringAt(entry, 'lifted_by', where),
    lifted_at: optionalStringAt(entry, 'lifted_at', where),
    active: booleanAt(entry, 'active', where),
  };
}

/**
 * Validates a `GET /constraints` body.
 *
 * @param body - The decoded JSON body.
 * @returns The constraints.
 * @throws {@link ApiContractError} When the body does not match.
 */
export function parseConstraints(body: unknown): ConstraintsView {
  const where = 'constraints';
  if (!isRecord(body)) {
    throw new ApiContractError(`${where}: expected an object`);
  }
  const listed = body['constraints'];
  if (!Array.isArray(listed)) {
    throw new ApiContractError(`${where}.constraints: expected an array`);
  }
  const entries: readonly unknown[] = listed;
  return {
    constraints: entries.map(parseConstraint),
    principal: stringAt(body, 'principal', where),
    may_write: booleanAt(body, 'may_write', where),
  };
}

/**
 * Reads the server's explanation out of a refused response.
 *
 * @param response - The non-success response.
 * @param fallback - What to say when the body carries no `detail`.
 * @returns The error to raise.
 */
async function refusal(response: Response, fallback: string): Promise<ConstraintRequestError> {
  const body: unknown = await response.json().catch(() => null);
  if (isRecord(body) && typeof body['detail'] === 'string') {
    const listed = body['problems'];
    const problems = Array.isArray(listed)
      ? listed.filter((line): line is string => typeof line === 'string')
      : [];
    const detail =
      problems.length === 0 ? body['detail'] : `${body['detail']}: ${problems.join('; ')}`;
    return new ConstraintRequestError(detail, response.status);
  }
  return new ConstraintRequestError(fallback, response.status);
}

/**
 * Builds the Constraints screen's API client. Requests carry same-origin
 * credentials, which is how the `omnissiah ui` session cookie reaches the server.
 *
 * @param options - The API root and the fetch to call.
 * @returns The client.
 */
export function createConstraintsApi(options: ConstraintsApiOptions): ConstraintsApi {
  const send: FetchLike = options.fetch ?? ((input, init) => globalThis.fetch(input, init));
  const root = options.baseUrl.replace(/\/+$/, '');

  /**
   * Sends one request and decodes its JSON body.
   *
   * @param method - The HTTP method.
   * @param path - The endpoint path, starting with a slash.
   * @param body - The JSON body to send, if any.
   * @returns The decoded body, not yet validated.
   * @throws {@link ConstraintRequestError} When the API answers with a non-success status.
   */
  async function request(method: string, path: string, body?: object): Promise<unknown> {
    const headers: Record<string, string> = { Accept: 'application/json' };
    const init: RequestInit = { method, credentials: 'same-origin', headers };
    if (body !== undefined) {
      headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(body);
    }
    const response = await send(`${root}${path}`, init);
    if (!response.ok) {
      throw await refusal(response, `${method} ${path} failed with HTTP ${response.status}`);
    }
    const decoded: unknown = await response.json();
    return decoded;
  }

  return {
    getConstraints: async () => parseConstraints(await request('GET', '/constraints')),
    addConstraint: async (constraint) => {
      await request('POST', '/constraints', constraint);
    },
    liftConstraint: async (constraintId) => {
      await request('POST', `/constraints/${encodeURIComponent(constraintId)}/lift`);
    },
  };
}

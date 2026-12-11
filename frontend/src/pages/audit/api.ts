/**
 * The audit section's slice of the local API: every agent's recorded actions,
 * filtered and paged, and each agent's latest action. Every response is
 * validated against the generated schema's shapes before the screen sees it.
 */

import type { components } from '../../api/schema';

/** Every schema the API's OpenAPI document declares. */
type Schemas = components['schemas'];

/** One recorded action. */
export type AuditEntry = Schemas['AuditEntry'];

/** Whether an action ran, was refused, failed or was shadowed. */
export type AuditOutcome = Schemas['AuditOutcome'];

/** The answer to `GET /audit`. */
export type AuditPage = Schemas['AuditPage'];

/** The answer to `GET /audit/latest`. */
export type AuditLatest = Schemas['AuditLatest'];

/** The subset of `fetch` the client calls, so tests can pass a fake. */
export type FetchLike = (input: string, init: RequestInit) => Promise<Response>;

/** Which actions a read keeps; an empty or missing filter keeps every action. */
export interface AuditFilters {
  /** Only this SME's actions. */
  agent: string;
  /** Only actions naming this issue. */
  issue: string;
  /** Only this turn's actions. */
  turn: string;
}

/** One page request: the filters plus the paging cursor. */
export interface AuditQuery extends AuditFilters {
  /** Only actions older than this sequence number, or null for the newest. */
  before: number | null;
  /** The most actions to return. */
  limit: number;
}

/** Every outcome the API reports. */
export const OUTCOMES = [
  'done',
  'denied',
  'failed',
  'shadowed',
] as const satisfies readonly AuditOutcome[];

/** Raised when the API answers with a non-success status or an unexpected body. */
export class AuditApiError extends Error {
  /** The HTTP status, or undefined when the body did not match the contract. */
  readonly status: number | undefined;

  /**
   * Builds the error.
   *
   * @param message - What went wrong, as the operator should read it.
   * @param status - The HTTP status, if the API answered with a failure.
   */
  constructor(message: string, status?: number) {
    super(message);
    this.name = 'AuditApiError';
    this.status = status;
  }
}

/** The audit section's endpoints. */
export interface AuditApi {
  /** Reads `GET /audit`. */
  listAudit: (query: AuditQuery) => Promise<AuditPage>;
  /** Reads `GET /audit/latest`. */
  latestAudit: () => Promise<AuditLatest>;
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
 * Reads an object.
 *
 * @param value - The value to check.
 * @param where - The field, for the error message.
 * @returns The object.
 * @throws {@link AuditApiError} When it is not an object.
 */
function record(value: unknown, where: string): Record<string, unknown> {
  if (!isRecord(value)) {
    throw new AuditApiError(`${where}: expected an object`);
  }
  return value;
}

/**
 * Reads a string field.
 *
 * @param value - The value to check.
 * @param where - The field, for the error message.
 * @returns The string.
 * @throws {@link AuditApiError} When it is not a string.
 */
function text(value: unknown, where: string): string {
  if (typeof value !== 'string') {
    throw new AuditApiError(`${where}: expected a string`);
  }
  return value;
}

/**
 * Reads a whole-number field.
 *
 * @param value - The value to check.
 * @param where - The field, for the error message.
 * @returns The number.
 * @throws {@link AuditApiError} When it is not an integer.
 */
function integer(value: unknown, where: string): number {
  if (typeof value !== 'number' || !Number.isInteger(value)) {
    throw new AuditApiError(`${where}: expected an integer`);
  }
  return value;
}

/**
 * Reads a boolean field.
 *
 * @param value - The value to check.
 * @param where - The field, for the error message.
 * @returns The boolean.
 * @throws {@link AuditApiError} When it is not a boolean.
 */
function flag(value: unknown, where: string): boolean {
  if (typeof value !== 'boolean') {
    throw new AuditApiError(`${where}: expected a boolean`);
  }
  return value;
}

/**
 * Reads an array, validating each element.
 *
 * @param value - The value to check.
 * @param where - The field, for the error message.
 * @param parse - Validates one element.
 * @returns The elements.
 * @throws {@link AuditApiError} When it is not an array or an element does not match.
 */
function list<T>(value: unknown, where: string, parse: (item: unknown, where: string) => T): T[] {
  if (!Array.isArray(value)) {
    throw new AuditApiError(`${where}: expected an array`);
  }
  const items: readonly unknown[] = value;
  return items.map((item, index) => parse(item, `${where}[${index}]`));
}

/**
 * Reads an outcome.
 *
 * @param value - The value to check.
 * @param where - The field, for the error message.
 * @returns The outcome.
 * @throws {@link AuditApiError} When it is not a known outcome.
 */
function outcome(value: unknown, where: string): AuditOutcome {
  const found = OUTCOMES.find((choice) => choice === value);
  if (found === undefined) {
    throw new AuditApiError(`${where}: expected one of ${OUTCOMES.join(', ')}`);
  }
  return found;
}

/**
 * Validates one recorded action.
 *
 * @param value - One element of an entries array.
 * @param where - Its position, for the error message.
 * @returns The action.
 * @throws {@link AuditApiError} When the entry does not match.
 */
export function parseAuditEntry(value: unknown, where: string): AuditEntry {
  const entry = record(value, where);
  const issue = entry['issue'];
  return {
    seq: integer(entry['seq'], `${where}.seq`),
    at: text(entry['at'], `${where}.at`),
    agent_id: text(entry['agent_id'], `${where}.agent_id`),
    tool: text(entry['tool'], `${where}.tool`),
    outcome: outcome(entry['outcome'], `${where}.outcome`),
    target: text(entry['target'], `${where}.target`),
    detail: text(entry['detail'], `${where}.detail`),
    writes: flag(entry['writes'], `${where}.writes`),
    shadow: flag(entry['shadow'], `${where}.shadow`),
    issue: issue === null ? null : text(issue, `${where}.issue`),
    cause: list(entry['cause'], `${where}.cause`, text),
    turn: text(entry['turn'], `${where}.turn`),
  };
}

/**
 * Validates a `GET /audit` body.
 *
 * @param body - The decoded JSON body.
 * @returns The page.
 * @throws {@link AuditApiError} When the body does not match.
 */
export function parseAuditPage(body: unknown): AuditPage {
  const value = record(body, 'audit');
  const next = value['next_before'];
  return {
    entries: list(value['entries'], 'entries', parseAuditEntry),
    next_before: next === null ? null : integer(next, 'next_before'),
  };
}

/**
 * Validates a `GET /audit/latest` body.
 *
 * @param body - The decoded JSON body.
 * @returns Each agent's latest action.
 * @throws {@link AuditApiError} When the body does not match.
 */
export function parseAuditLatest(body: unknown): AuditLatest {
  const value = record(body, 'latest');
  return { entries: list(value['entries'], 'entries', parseAuditEntry) };
}

/**
 * Reads the one-line detail of a failure body, if it has one.
 *
 * @param body - The decoded failure body.
 * @returns The detail, or undefined.
 */
function detailOf(body: unknown): string | undefined {
  if (isRecord(body) && typeof body['detail'] === 'string') {
    return body['detail'];
  }
  return undefined;
}

/**
 * Builds the query string of a page request, leaving out empty filters.
 *
 * @param query - The request.
 * @returns The search string, starting with `?`.
 */
export function searchOf(query: AuditQuery): string {
  const params = new URLSearchParams();
  for (const key of ['agent', 'issue', 'turn'] as const) {
    const value = query[key].trim();
    if (value !== '') {
      params.set(key, value);
    }
  }
  if (query.before !== null) {
    params.set('before', String(query.before));
  }
  params.set('limit', String(query.limit));
  return `?${params.toString()}`;
}

/** Options for {@link createAuditApi}. */
export interface AuditApiOptions {
  /** The API root, such as `/api`. */
  baseUrl: string;
  /** The fetch to call. Defaults to the browser's. */
  fetch?: FetchLike;
}

/**
 * Builds a client for the audit section's endpoints. Requests carry
 * same-origin credentials, which is how the session cookie reaches the server.
 *
 * @param options - The API root and the fetch to call.
 * @returns The client.
 */
export function createAuditApi(options: AuditApiOptions): AuditApi {
  const send: FetchLike = options.fetch ?? ((input, init) => globalThis.fetch(input, init));
  const root = options.baseUrl.replace(/\/+$/, '');

  /**
   * Sends a GET and decodes its JSON body.
   *
   * @param path - The endpoint path with its query string.
   * @returns The decoded body, not yet validated.
   * @throws {@link AuditApiError} When the API answers with a failure status.
   */
  async function get(path: string): Promise<unknown> {
    const response = await send(`${root}${path}`, {
      method: 'GET',
      credentials: 'same-origin',
      headers: { Accept: 'application/json' },
    });
    const body: unknown = await response.json().catch(() => undefined);
    if (!response.ok) {
      throw new AuditApiError(
        detailOf(body) ?? `GET ${path} failed with HTTP ${response.status}`,
        response.status,
      );
    }
    return body;
  }

  return {
    listAudit: async (query) => parseAuditPage(await get(`/audit${searchOf(query)}`)),
    latestAudit: async () => parseAuditLatest(await get('/audit/latest')),
  };
}

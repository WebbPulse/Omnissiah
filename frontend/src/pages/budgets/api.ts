/**
 * The Budgets screen's slice of the local API: today's budgets and spend, and
 * the writes for the global ceiling and each scope's budget. Responses are
 * validated at the boundary; a refused write surfaces the server's `Problem`.
 */

import type { FetchLike } from '../../api/client';
import { ApiContractError } from '../../api/contract';
import type { components } from '../../api/schema';

/** Every schema the API's OpenAPI document declares. */
type Schemas = components['schemas'];

/** Where the global ceiling is set. */
export type CapSource = Schemas['CapSource'];

/** The global daily ceiling and where it is set. */
export type GlobalCap = Schemas['GlobalCap'];

/** One scope's daily budget and today's use of it. */
export type ScopeBudget = Schemas['ScopeBudget'];

/** Every daily budget and today's use of it. */
export type BudgetsView = Schemas['BudgetsView'];

/** Every place the ceiling can be set. */
const CAP_SOURCES = ['file', 'environment', 'unset'] as const satisfies readonly CapSource[];

/** Raised when the API refuses a request; carries the server's explanation. */
export class BudgetRequestError extends Error {
  /** The HTTP status the API answered with. */
  readonly status: number;
  /** Every specific problem the server listed, one line each. */
  readonly problems: readonly string[];

  /**
   * Builds the error.
   *
   * @param detail - The server's one-line explanation.
   * @param status - The HTTP status the API answered with.
   * @param problems - The specific problems the server listed.
   */
  constructor(detail: string, status: number, problems: readonly string[]) {
    super(problems.length === 0 ? detail : `${detail}: ${problems.join('; ')}`);
    this.name = 'BudgetRequestError';
    this.status = status;
    this.problems = problems;
  }
}

/** The budget operations the Budgets screen calls. */
export interface BudgetsApi {
  /** Reads `GET /budgets`. */
  getBudgets: () => Promise<BudgetsView>;
  /** Calls `PUT /budgets/scopes/{id}`; null turns the scope's budget off. */
  setScopeBudget: (scopeId: string, usd: number | null) => Promise<void>;
  /** Calls `PUT /global-cap`; null removes the ceiling. */
  setGlobalCap: (usd: number | null) => Promise<void>;
}

/** Options for {@link createBudgetsApi}. */
export interface BudgetsApiOptions {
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
 * Reads a JSON object member that must be a finite number.
 *
 * @param record - The object.
 * @param key - The member.
 * @param where - Where the object sits, for the error message.
 * @returns The number.
 * @throws {@link ApiContractError} When it is not a finite number.
 */
function numberAt(record: Record<string, unknown>, key: string, where: string): number {
  const value = record[key];
  if (typeof value !== 'number' || !Number.isFinite(value)) {
    throw new ApiContractError(`${where}.${key}: expected a number`);
  }
  return value;
}

/**
 * Reads a JSON object member that must be a finite number or null.
 *
 * @param record - The object.
 * @param key - The member.
 * @param where - Where the object sits, for the error message.
 * @returns The number, or null.
 * @throws {@link ApiContractError} When it is neither.
 */
function nullableNumberAt(
  record: Record<string, unknown>,
  key: string,
  where: string,
): number | null {
  return record[key] === null ? null : numberAt(record, key, where);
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
 * Reads a JSON object member that must be an array.
 *
 * @param record - The object.
 * @param key - The member.
 * @param where - Where the object sits, for the error message.
 * @returns The array's entries.
 * @throws {@link ApiContractError} When it is not an array.
 */
function arrayAt(record: Record<string, unknown>, key: string, where: string): readonly unknown[] {
  const value = record[key];
  if (!Array.isArray(value)) {
    throw new ApiContractError(`${where}.${key}: expected an array`);
  }
  const entries: readonly unknown[] = value;
  return entries;
}

/**
 * Validates the global ceiling.
 *
 * @param value - The `ceiling` member of the body.
 * @returns The ceiling.
 * @throws {@link ApiContractError} When it does not match.
 */
function parseCeiling(value: unknown): GlobalCap {
  if (!isRecord(value)) {
    throw new ApiContractError('budgets.ceiling: expected an object');
  }
  const source = CAP_SOURCES.find((choice) => choice === value['source']);
  if (source === undefined) {
    throw new ApiContractError(`budgets.ceiling.source: expected one of ${CAP_SOURCES.join(', ')}`);
  }
  return {
    daily_budget_usd: nullableNumberAt(value, 'daily_budget_usd', 'budgets.ceiling'),
    source,
  };
}

/**
 * Validates one scope's budget.
 *
 * @param entry - One element of the scopes array.
 * @param index - Its position, for the error message.
 * @returns The scope's budget.
 * @throws {@link ApiContractError} When it does not match.
 */
function parseScopeBudget(entry: unknown, index: number): ScopeBudget {
  const where = `budgets.scopes[${index}]`;
  if (!isRecord(entry)) {
    throw new ApiContractError(`${where}: expected an object`);
  }
  return {
    scope_id: stringAt(entry, 'scope_id', where),
    enabled: booleanAt(entry, 'enabled', where),
    daily_budget_usd: nullableNumberAt(entry, 'daily_budget_usd', where),
    spent_usd: numberAt(entry, 'spent_usd', where),
    committed_usd: numberAt(entry, 'committed_usd', where),
    remaining_usd: nullableNumberAt(entry, 'remaining_usd', where),
    at_cap: booleanAt(entry, 'at_cap', where),
  };
}

/**
 * Validates a `GET /budgets` body.
 *
 * @param body - The decoded JSON body.
 * @returns The budgets.
 * @throws {@link ApiContractError} When the body does not match.
 */
export function parseBudgets(body: unknown): BudgetsView {
  const where = 'budgets';
  if (!isRecord(body)) {
    throw new ApiContractError(`${where}: expected an object`);
  }
  const resetsAt = stringAt(body, 'resets_at', where);
  if (Number.isNaN(Date.parse(resetsAt))) {
    throw new ApiContractError(`${where}.resets_at: expected a date-time`);
  }
  return {
    day: stringAt(body, 'day', where),
    resets_at: resetsAt,
    ceiling: parseCeiling(body['ceiling']),
    spent_usd: numberAt(body, 'spent_usd', where),
    committed_usd: numberAt(body, 'committed_usd', where),
    remaining_usd: nullableNumberAt(body, 'remaining_usd', where),
    at_cap: booleanAt(body, 'at_cap', where),
    strict_scope_budgets: booleanAt(body, 'strict_scope_budgets', where),
    scopes: arrayAt(body, 'scopes', where).map(parseScopeBudget),
    warnings: arrayAt(body, 'warnings', where).map((line, index) => {
      if (typeof line !== 'string') {
        throw new ApiContractError(`${where}.warnings[${index}]: expected a string`);
      }
      return line;
    }),
  };
}

/**
 * Reads the server's explanation out of a refused response.
 *
 * @param response - The non-success response.
 * @param fallback - What to say when the body carries no `detail`.
 * @returns The error to raise.
 */
async function refusal(response: Response, fallback: string): Promise<BudgetRequestError> {
  const body: unknown = await response.json().catch(() => null);
  if (isRecord(body) && typeof body['detail'] === 'string') {
    const listed = body['problems'];
    const problems = Array.isArray(listed)
      ? listed.filter((line): line is string => typeof line === 'string')
      : [];
    return new BudgetRequestError(body['detail'], response.status, problems);
  }
  return new BudgetRequestError(fallback, response.status, []);
}

/**
 * Builds the Budgets screen's API client. Requests carry same-origin
 * credentials, which is how the `omnissiah ui` session cookie reaches the server.
 *
 * @param options - The API root and the fetch to call.
 * @returns The client.
 */
export function createBudgetsApi(options: BudgetsApiOptions): BudgetsApi {
  const send: FetchLike = options.fetch ?? ((input, init) => globalThis.fetch(input, init));
  const root = options.baseUrl.replace(/\/+$/, '');

  /**
   * Sends one request and decodes its JSON body.
   *
   * @param method - The HTTP method.
   * @param path - The endpoint path, starting with a slash.
   * @param body - The JSON body to send, if any.
   * @returns The decoded body, not yet validated.
   * @throws {@link BudgetRequestError} When the API answers with a non-success status.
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
    getBudgets: async () => parseBudgets(await request('GET', '/budgets')),
    setScopeBudget: async (scopeId, usd) => {
      await request('PUT', `/budgets/scopes/${encodeURIComponent(scopeId)}`, {
        daily_budget_usd: usd,
      });
    },
    setGlobalCap: async (usd) => {
      await request('PUT', '/global-cap', { daily_budget_usd: usd });
    },
  };
}

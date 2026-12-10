/**
 * The Scopes screen's slice of the local API: the scope list with its details
 * and the ad-hoc SME, and every write the screen makes. Responses are
 * validated at the boundary; a refused write surfaces the server's `Problem`.
 */

import type { FetchLike } from '../../api/client';
import {
  ApiContractError,
  AUTONOMY_LEVELS,
  parseScopes,
  type AutonomyLevel,
  type ScopeSummary,
} from '../../api/contract';
import type { components } from '../../api/schema';

/** Every schema the API's OpenAPI document declares. */
type Schemas = components['schemas'];

/** The manifest details of one scope. */
export type ScopeDetail = Schemas['ScopeDetail'];

/** The standing directive a scope's SME follows, and what its tracker holds. */
export type ScopeDirective = Schemas['DirectiveView'];

/** Where the followed directive comes from. */
export type DirectiveSource = Schemas['DirectiveSource'];

/** The tracker a scope reports to. */
export type TrackerKind = Schemas['TrackerKind'];

/** Every directive source, in the order the server declares them. */
const DIRECTIVE_SOURCES: readonly DirectiveSource[] = ['tracker', 'manifest', 'none'];

/** Every tracker kind. */
const TRACKER_KINDS: readonly TrackerKind[] = ['linear', 'standupless'];

/** The ad-hoc SME as the scope list reports it. */
export type AdhocSummary = Schemas['AdhocView'];

/** One scope row: its controls and its manifest details together. */
export interface ScopeRow extends ScopeSummary {
  /** The manifest's description of the scope; empty when it has none. */
  description: string;
  /** The repositories its SME may touch. */
  repos: readonly string[];
}

/** The answer to `GET /scopes`, joined into rows. */
export interface ScopeListing {
  /** Every manifest scope, in manifest order. */
  scopes: readonly ScopeRow[];
  /** The ad-hoc SME. */
  adhoc: AdhocSummary;
}

/** Raised when the API refuses a request; carries the server's explanation. */
export class ScopeRequestError extends Error {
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
    super(detail);
    this.name = 'ScopeRequestError';
    this.status = status;
    this.problems = problems;
  }
}

/** The scope operations the Scopes screen calls. */
export interface ScopesApi {
  /** Reads `GET /scopes`. */
  listScopes: () => Promise<ScopeListing>;
  /** Calls `PUT /scopes/{id}/enabled` to opt a scope in or out. */
  setEnabled: (scopeId: string, enabled: boolean) => Promise<void>;
  /** Calls `PUT /scopes/{id}/autonomy` to override a scope's autonomy. */
  setAutonomy: (scopeId: string, autonomy: AutonomyLevel) => Promise<void>;
  /** Calls `DELETE /scopes/{id}/autonomy` to go back to the manifest's level. */
  clearAutonomy: (scopeId: string) => Promise<void>;
  /** Calls `POST /scopes/{id}/pause` or `/resume`. */
  setPaused: (scopeId: string, paused: boolean) => Promise<void>;
  /** Reads `GET /scopes/{id}/directive`. */
  getDirective: (scopeId: string) => Promise<ScopeDirective>;
}

/** Options for {@link createScopesApi}. */
export interface ScopesApiOptions {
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
 * Validates an array of strings.
 *
 * @param value - The value to check.
 * @param where - Where it sits, for the error message.
 * @returns The strings.
 * @throws {@link ApiContractError} When it is not an array of strings.
 */
function parseStrings(value: unknown, where: string): readonly string[] {
  if (!Array.isArray(value)) {
    throw new ApiContractError(`${where}: expected an array of strings`);
  }
  const entries: readonly unknown[] = value;
  return entries.map((entry, index) => {
    if (typeof entry !== 'string') {
      throw new ApiContractError(`${where}[${index}]: expected a string`);
    }
    return entry;
  });
}

/**
 * Validates one scope detail.
 *
 * @param entry - One element of the details array.
 * @param index - Its position, for the error message.
 * @returns The detail.
 * @throws {@link ApiContractError} When the entry does not match.
 */
function parseDetail(entry: unknown, index: number): ScopeDetail {
  const where = `details[${index}]`;
  if (!isRecord(entry)) {
    throw new ApiContractError(`${where}: expected an object`);
  }
  const { scope_id, description } = entry;
  if (typeof scope_id !== 'string' || typeof description !== 'string') {
    throw new ApiContractError(`${where}: expected a scope_id and a description`);
  }
  return { scope_id, description, repos: [...parseStrings(entry['repos'], `${where}.repos`)] };
}

/**
 * Validates the ad-hoc SME entry.
 *
 * @param value - The `adhoc` member of the body.
 * @returns The ad-hoc SME.
 * @throws {@link ApiContractError} When it does not match.
 */
function parseAdhoc(value: unknown): AdhocSummary {
  const autonomy = isRecord(value)
    ? AUTONOMY_LEVELS.find((level) => level === value['autonomy'])
    : undefined;
  if (autonomy === undefined) {
    throw new ApiContractError(`adhoc.autonomy: expected one of ${AUTONOMY_LEVELS.join(', ')}`);
  }
  return { autonomy };
}

/**
 * Validates a `GET /scopes` body and joins each scope with its details.
 *
 * @param body - The decoded JSON body.
 * @returns The listing.
 * @throws {@link ApiContractError} When the body does not match.
 */
export function parseScopeListing(body: unknown): ScopeListing {
  const scopes = parseScopes(body);
  if (!isRecord(body) || !Array.isArray(body['details'])) {
    throw new ApiContractError('scopes: expected a details array');
  }
  const entries: readonly unknown[] = body['details'];
  const details = new Map(entries.map(parseDetail).map((detail) => [detail.scope_id, detail]));
  return {
    scopes: scopes.map((scope) => {
      const detail = details.get(scope.scope_id);
      return { ...scope, description: detail?.description ?? '', repos: detail?.repos ?? [] };
    }),
    adhoc: parseAdhoc(body['adhoc']),
  };
}

/**
 * Reads a string member of an object.
 *
 * @param record - The object.
 * @param key - The member.
 * @returns The string.
 * @throws {@link ApiContractError} When the member is not a string.
 */
function stringOf(record: Record<string, unknown>, key: string): string {
  const value = record[key];
  if (typeof value !== 'string') {
    throw new ApiContractError(`directive.${key}: expected a string`);
  }
  return value;
}

/**
 * Reads a member of an object that is a string or null.
 *
 * @param record - The object.
 * @param key - The member.
 * @returns The string, or null.
 * @throws {@link ApiContractError} When the member is neither.
 */
function nullableStringOf(record: Record<string, unknown>, key: string): string | null {
  const value = record[key];
  if (value === null) {
    return null;
  }
  return stringOf(record, key);
}

/**
 * Validates a `GET /scopes/{id}/directive` body.
 *
 * @param body - The decoded JSON body.
 * @returns The directive.
 * @throws {@link ApiContractError} When the body does not match.
 */
export function parseDirective(body: unknown): ScopeDirective {
  if (!isRecord(body)) {
    throw new ApiContractError('directive: expected an object');
  }
  const source = DIRECTIVE_SOURCES.find((known) => known === body['source']);
  if (source === undefined) {
    throw new ApiContractError(`directive.source: expected one of ${DIRECTIVE_SOURCES.join(', ')}`);
  }
  const trackerKind = TRACKER_KINDS.find((known) => known === body['tracker_kind']);
  if (trackerKind === undefined) {
    throw new ApiContractError(
      `directive.tracker_kind: expected one of ${TRACKER_KINDS.join(', ')}`,
    );
  }
  if (typeof body['trusted'] !== 'boolean') {
    throw new ApiContractError('directive.trusted: expected a boolean');
  }
  return {
    scope_id: stringOf(body, 'scope_id'),
    tracker_kind: trackerKind,
    tracker_scope: stringOf(body, 'tracker_scope'),
    source,
    text: stringOf(body, 'text'),
    version: stringOf(body, 'version'),
    trusted: body['trusted'],
    rejected: stringOf(body, 'rejected'),
    tracker_text: nullableStringOf(body, 'tracker_text'),
    tracker_version: nullableStringOf(body, 'tracker_version'),
    updated_at: nullableStringOf(body, 'updated_at'),
    author_ids: [...parseStrings(body['author_ids'], 'directive.author_ids')],
    edit_url: stringOf(body, 'edit_url'),
    error: stringOf(body, 'error'),
  };
}

/**
 * Reads the server's explanation out of a refused response.
 *
 * @param response - The non-success response.
 * @param fallback - What to say when the body carries no `detail`.
 * @returns The error to raise.
 */
async function refusal(response: Response, fallback: string): Promise<ScopeRequestError> {
  const body: unknown = await response.json().catch(() => null);
  if (isRecord(body) && typeof body['detail'] === 'string') {
    const listed = body['problems'];
    const problems = Array.isArray(listed)
      ? listed.filter((line): line is string => typeof line === 'string')
      : [];
    return new ScopeRequestError(body['detail'], response.status, problems);
  }
  return new ScopeRequestError(fallback, response.status, []);
}

/**
 * Builds the Scopes screen's API client. Requests carry same-origin
 * credentials, which is how the `omnissiah ui` session cookie reaches the server.
 *
 * @param options - The API root and the fetch to call.
 * @returns The client.
 */
export function createScopesApi(options: ScopesApiOptions): ScopesApi {
  const send: FetchLike = options.fetch ?? ((input, init) => globalThis.fetch(input, init));
  const root = options.baseUrl.replace(/\/+$/, '');

  /**
   * Sends one request and decodes its JSON body.
   *
   * @param method - The HTTP method.
   * @param path - The endpoint path, starting with a slash.
   * @param body - The JSON body to send, if any.
   * @returns The decoded body, not yet validated.
   * @throws {@link ScopeRequestError} When the API answers with a non-success status.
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

  /**
   * Builds the path of one scope's sub-resource.
   *
   * @param scopeId - The manifest scope.
   * @param leaf - The sub-resource.
   * @returns The path.
   */
  function scopePath(scopeId: string, leaf: string): string {
    return `/scopes/${encodeURIComponent(scopeId)}/${leaf}`;
  }

  return {
    listScopes: async () => parseScopeListing(await request('GET', '/scopes')),
    setEnabled: async (scopeId, enabled) => {
      await request('PUT', scopePath(scopeId, 'enabled'), { enabled });
    },
    setAutonomy: async (scopeId, autonomy) => {
      await request('PUT', scopePath(scopeId, 'autonomy'), { autonomy });
    },
    clearAutonomy: async (scopeId) => {
      await request('DELETE', scopePath(scopeId, 'autonomy'));
    },
    setPaused: async (scopeId, paused) => {
      await request('POST', scopePath(scopeId, paused ? 'pause' : 'resume'));
    },
    getDirective: async (scopeId) =>
      parseDirective(await request('GET', scopePath(scopeId, 'directive'))),
  };
}

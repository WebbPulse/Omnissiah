/**
 * The local API contract the UI reads, with parsers that validate each
 * response at the boundary. The types come from `schema.ts`, which is
 * generated from the server's OpenAPI document (`pnpm run generate:api`).
 */

import type { components } from './schema';

/** Every schema the API's OpenAPI document declares. */
type Schemas = components['schemas'];

/** One of the autonomy levels a scope can run at. */
export type AutonomyLevel = Schemas['Autonomy'];

/** Where a scope's effective autonomy comes from. */
export type AutonomySource = Schemas['AutonomySource'];

/** What a scope's SME is doing. */
export type SmeStatus = Schemas['SmeStatus'];

/** The answer to `GET /health`. */
export type Health = Schemas['Health'];

/** One scope as `GET /scopes` lists it. */
export type ScopeSummary = Schemas['ScopeView'];

/** The autonomy levels a scope can run at, least to most autonomous. */
export const AUTONOMY_LEVELS = [
  'shadow',
  'observe',
  'propose',
  'act',
] as const satisfies readonly AutonomyLevel[];

/** The sources a scope's autonomy can come from. */
const AUTONOMY_SOURCES = ['manifest', 'override'] as const satisfies readonly AutonomySource[];

/** The statuses an SME can be in. */
const SME_STATUSES = [
  'dormant',
  'running',
  'paused',
  'retired',
] as const satisfies readonly SmeStatus[];

/** Raised when a response does not match the contract. */
export class ApiContractError extends Error {
  /**
   * Builds the error.
   *
   * @param message - What did not match.
   */
  constructor(message: string) {
    super(message);
    this.name = 'ApiContractError';
  }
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
 * Narrows a value to one of a fixed set of string literals.
 *
 * @param choices - The literals allowed.
 * @param value - The value to check.
 * @returns The matching literal, or undefined when none matches.
 */
function oneOf<T extends string>(choices: readonly T[], value: unknown): T | undefined {
  return choices.find((choice) => choice === value);
}

/**
 * Validates a `GET /health` body.
 *
 * @param body - The decoded JSON body.
 * @returns The health answer.
 * @throws {@link ApiContractError} When the body does not match.
 */
export function parseHealth(body: unknown): Health {
  if (!isRecord(body) || body['status'] !== 'ok') {
    throw new ApiContractError('health: expected {"status": "ok"}');
  }
  return { status: 'ok' };
}

/**
 * Validates one scope entry.
 *
 * @param entry - One element of the scopes array.
 * @param index - Its position, for the error message.
 * @returns The scope.
 * @throws {@link ApiContractError} When the entry does not match.
 */
function parseScope(entry: unknown, index: number): ScopeSummary {
  const where = `scopes[${index}]`;
  if (!isRecord(entry)) {
    throw new ApiContractError(`${where}: expected an object`);
  }
  const { scope_id, tracker, enabled, agent_id, paused } = entry;
  if (typeof scope_id !== 'string' || scope_id === '') {
    throw new ApiContractError(`${where}.scope_id: expected a non-empty string`);
  }
  if (typeof tracker !== 'string') {
    throw new ApiContractError(`${where}.tracker: expected a string`);
  }
  if (typeof enabled !== 'boolean') {
    throw new ApiContractError(`${where}.enabled: expected a boolean`);
  }
  const autonomy = oneOf(AUTONOMY_LEVELS, entry['autonomy']);
  const manifestAutonomy = oneOf(AUTONOMY_LEVELS, entry['manifest_autonomy']);
  if (autonomy === undefined || manifestAutonomy === undefined) {
    throw new ApiContractError(`${where}.autonomy: expected one of ${AUTONOMY_LEVELS.join(', ')}`);
  }
  const source = oneOf(AUTONOMY_SOURCES, entry['source']);
  if (source === undefined) {
    throw new ApiContractError(`${where}.source: expected one of ${AUTONOMY_SOURCES.join(', ')}`);
  }
  if (agent_id !== null && typeof agent_id !== 'string') {
    throw new ApiContractError(`${where}.agent_id: expected a string or null`);
  }
  const smeStatus = entry['sme_status'] === null ? null : oneOf(SME_STATUSES, entry['sme_status']);
  if (smeStatus === undefined) {
    throw new ApiContractError(`${where}.sme_status: expected one of ${SME_STATUSES.join(', ')}`);
  }
  if (typeof paused !== 'boolean') {
    throw new ApiContractError(`${where}.paused: expected a boolean`);
  }
  return {
    scope_id,
    tracker,
    enabled,
    manifest_autonomy: manifestAutonomy,
    autonomy,
    source,
    agent_id,
    sme_status: smeStatus,
    paused,
  };
}

/**
 * Validates a `GET /scopes` body.
 *
 * @param body - The decoded JSON body.
 * @returns The scopes, in the order the server listed them.
 * @throws {@link ApiContractError} When the body does not match.
 */
export function parseScopes(body: unknown): readonly ScopeSummary[] {
  if (!isRecord(body) || !Array.isArray(body['scopes'])) {
    throw new ApiContractError('scopes: expected {"scopes": [...]}');
  }
  const entries: readonly unknown[] = body['scopes'];
  return entries.map(parseScope);
}

/**
 * The local API contract the UI reads, with parsers that validate each
 * response at the boundary. A hand-written stand-in for the types OMNI-254
 * will generate from `/api/openapi.json`.
 */

/** The autonomy levels a scope can run at, least to most autonomous. */
export const AUTONOMY_LEVELS = ['shadow', 'observe', 'propose', 'act'] as const;

/** One of {@link AUTONOMY_LEVELS}. */
export type AutonomyLevel = (typeof AUTONOMY_LEVELS)[number];

/** The answer to `GET /health`. */
export interface Health {
  /** Always `ok` when the server answers. */
  status: 'ok';
}

/** One scope as `GET /scopes` lists it. */
export interface ScopeSummary {
  /** The scope's name in the manifest. */
  name: string;
  /** The autonomy level the scope runs at. */
  autonomy: AutonomyLevel;
  /** Whether the scope's agent is paused. */
  paused: boolean;
}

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
 * Whether a value is one of the autonomy levels.
 *
 * @param value - The value to check.
 * @returns True for a known autonomy level.
 */
function isAutonomyLevel(value: unknown): value is AutonomyLevel {
  return AUTONOMY_LEVELS.some((level) => level === value);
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
  if (!isRecord(entry)) {
    throw new ApiContractError(`scopes[${index}]: expected an object`);
  }
  const { name, autonomy, paused } = entry;
  if (typeof name !== 'string' || name === '') {
    throw new ApiContractError(`scopes[${index}].name: expected a non-empty string`);
  }
  if (!isAutonomyLevel(autonomy)) {
    throw new ApiContractError(
      `scopes[${index}].autonomy: expected one of ${AUTONOMY_LEVELS.join(', ')}`,
    );
  }
  if (typeof paused !== 'boolean') {
    throw new ApiContractError(`scopes[${index}].paused: expected a boolean`);
  }
  return { name, autonomy, paused };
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

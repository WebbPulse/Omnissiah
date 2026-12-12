/**
 * Caller supplied parsers that turn an untyped response body into a typed
 * value at the boundary, so no `T` is ever taken on trust.
 */

import { ApiResponseValidationError } from './errors.js';

/** A function that returns the parsed value, throwing when it does not fit. */
export type ResponseParseFunction<T> = (value: unknown) => T;

/**
 * Anything with a `parse` method of the same contract, which is the shape of a
 * zod schema, so one fits without this package depending on a schema library.
 */
export interface ResponseSchema<T> {
  readonly parse: (value: unknown) => T;
}

/** A parse function or a schema object exposing one. */
export type ResponseParser<T> = ResponseParseFunction<T> | ResponseSchema<T>;

/** What is known about the response a parse runs on, for the error. */
export interface ResponseParseContext {
  url?: string | undefined;
  method?: string | undefined;
  status?: number | undefined;
  requestId?: string | undefined;
}

/**
 * Runs a parser over an untyped value, turning any failure into an
 * {@link ApiResponseValidationError} that carries no body content.
 *
 * @param parser - The parse function or schema.
 * @param value - The untyped value, typically a parsed response body.
 * @param context - The request the value came from, for the error.
 * @returns The parsed value.
 * @throws {@link ApiResponseValidationError} when the parser throws.
 */
export function parseResponse<T>(
  parser: ResponseParser<T>,
  value: unknown,
  context: ResponseParseContext = {}
): T {
  try {
    return typeof parser === 'function' ? parser(value) : parser.parse(value);
  } catch (error) {
    if (error instanceof ApiResponseValidationError) {
      throw error;
    }
    throw new ApiResponseValidationError({ ...context, cause: error });
  }
}

/**
 * Wraps a parser so `null` and `undefined` pass through as `null`, for a route
 * whose body may be empty.
 *
 * @param parser - The parser for a present value.
 * @returns A parse function accepting an absent value.
 */
export function nullableParser<T>(
  parser: ResponseParser<T>
): ResponseParseFunction<T | null> {
  return (value) =>
    value === null || value === undefined ? null : parseResponse(parser, value);
}

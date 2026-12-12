/**
 * Error types raised by the client, which rejects on a non 2xx rather than
 * returning a result an unforced call site can forget to check.
 */

/** Shape FastAPI uses for a single request validation failure. */
export interface ValidationErrorItem {
  loc: (string | number)[];
  msg: string;
  type: string;
}

/** The body FastAPI returns for a 4xx or 5xx, as far as it is predictable. */
export interface ApiErrorBody {
  detail?: string | ValidationErrorItem[];
  message?: string;
  [key: string]: unknown;
}

/**
 * The error envelope every WebbPulse backend renders on a non 2xx. `success`,
 * `status`, `message` and `request_id` are always present; the other two are
 * absent unless the service opted into them, never explicitly null.
 */
export interface WebbPulseErrorBody {
  /** Always `false`. It is what distinguishes the envelope from a success body. */
  success: false;
  /** HTTP status, duplicated from the status line. */
  status: number;
  /** Human readable message. Safe to render: the backend writes it for a caller. */
  message: string;
  /** Request id, the same value echoed in the `X-Request-ID` response header. */
  request_id: string;
  /**
   * Stable machine readable code, when the service enabled `error_codes`.
   * Branch on this rather than on the message text.
   */
  error_code?: string;
  /**
   * Structured detail, when the service enabled `validation_details`: a list
   * with one entry per offending field, or a mapping for anything else.
   */
  details?: unknown[] | Record<string, unknown>;
  /**
   * Seconds within which the caller must have authenticated, sent alongside
   * `error_code: 'STEP_UP_REQUIRED'` by a route that demands a recent sign-in.
   */
  max_age?: number;
}

/**
 * Narrows an unknown value to the WebbPulse error envelope. The check is
 * `success === false` plus a string `message`: deliberately permissive, so a
 * proxy that dropped a key does not cost the caller the message.
 *
 * @param value - The parsed response body.
 * @returns True when the body is a WebbPulse error envelope.
 */
export function isWebbPulseErrorBody(
  value: unknown
): value is WebbPulseErrorBody {
  if (typeof value !== 'object' || value === null) {
    return false;
  }
  return (
    'success' in value &&
    value.success === false &&
    'message' in value &&
    typeof value.message === 'string'
  );
}

/**
 * The fields an application reads off a failed request, in one flat object.
 * `message` is always usable; the rest are `undefined` when unsent.
 */
export interface WebbPulseErrorInfo {
  /** The envelope's message, or the best line the other shapes yield. */
  message: string;
  /** `error_code` when the service enabled it. */
  errorCode: string | undefined;
  /** `details` when the service enabled it. */
  details: unknown[] | Record<string, unknown> | undefined;
  /**
   * The request id, read from the envelope's `request_id` first and the
   * response header second, so a forwarded body still carries it.
   */
  requestId: string | undefined;
  /** HTTP status, from the response rather than the body. */
  status: number;
}

/**
 * Whether a value is the FastAPI validation error list, each item carrying a
 * string `msg`.
 *
 * @param value - The `detail` field of a response body.
 * @returns True for a validation error list.
 */
function isValidationErrorItems(
  value: unknown
): value is ValidationErrorItem[] {
  return (
    Array.isArray(value) &&
    value.every(
      (item: unknown) =>
        typeof item === 'object' &&
        item !== null &&
        'msg' in item &&
        typeof item.msg === 'string'
    )
  );
}

/**
 * Turns a parsed error body into one human readable line, unpacking the
 * WebbPulse envelope and the FastAPI `detail` shapes.
 *
 * @param body - The parsed error body.
 * @param fallback - The line to use when the body carries no message.
 * @returns The message line.
 */
export function formatApiErrorMessage(
  body: unknown,
  fallback = 'An unexpected error occurred.'
): string {
  if (typeof body === 'string' && body.trim()) {
    return body;
  }
  if (typeof body !== 'object' || body === null) {
    return fallback;
  }
  if (isWebbPulseErrorBody(body) && body.message.trim()) {
    return body.message;
  }
  const detail = 'detail' in body ? body.detail : undefined;
  if (typeof detail === 'string' && detail.trim()) {
    return detail;
  }
  if (isValidationErrorItems(detail) && detail.length > 0) {
    return detail.map((item) => item.msg).join('. ');
  }
  const message = 'message' in body ? body.message : undefined;
  if (typeof message === 'string' && message.trim()) {
    return message;
  }
  return fallback;
}

/**
 * Statuses on which a `Retry-After` header is read: the same set `client.ts`
 * retries on, since the hint is only useful where a caller might try again.
 */
const RETRY_AFTER_STATUSES: ReadonlySet<number> = new Set([
  408, 425, 429, 500, 502, 503, 504,
]);

/**
 * Parses a `Retry-After` header into whole seconds, accepting both RFC 9110
 * forms: a bare non-negative integer, or an HTTP-date measured against `now`,
 * rounded up and floored at zero. Unparseable values return `undefined`.
 *
 * @param value - The raw header value.
 * @param now - The current time in epoch milliseconds, for the HTTP-date form.
 * @returns Whole seconds to wait, or undefined for a missing or unusable value.
 */
export function parseRetryAfter(
  value: string | null | undefined,
  now: number = Date.now()
): number | undefined {
  if (typeof value !== 'string') {
    return undefined;
  }
  const trimmed = value.trim();
  if (trimmed === '') {
    return undefined;
  }
  if (/^\d+$/.test(trimmed)) {
    const seconds = Number(trimmed);
    return Number.isFinite(seconds) ? seconds : undefined;
  }
  if (!/[a-zA-Z]/.test(trimmed)) {
    return undefined;
  }
  const at = Date.parse(trimmed);
  if (Number.isNaN(at)) {
    return undefined;
  }
  return Math.max(0, Math.ceil((at - now) / 1000));
}

/**
 * Reads the retry hint off a response, on the statuses where one is meaningful.
 *
 * @param status - The response status.
 * @param headers - The response headers.
 * @returns Seconds to wait, or undefined when the status has no retry hint.
 */
export function retryAfterFromHeaders(
  status: number,
  headers: { get(name: string): string | null }
): number | undefined {
  if (!RETRY_AFTER_STATUSES.has(status)) {
    return undefined;
  }
  return parseRetryAfter(headers.get('retry-after'));
}

/** Thrown for any non 2xx response. Carries the status and the parsed body. */
export class ApiError extends Error {
  /** HTTP status code. */
  readonly status: number;
  /** HTTP status text, when the runtime supplies one. */
  readonly statusText: string;
  /** Parsed response body: JSON when parseable, the raw text otherwise. */
  readonly body: unknown;
  /** Absolute URL that produced the failure. */
  readonly url: string;
  /** HTTP method used, upper cased. */
  readonly method: string;
  /**
   * Value of the request id response header, which joins a browser side error
   * report up to the logs and the trace for the same request.
   */
  readonly requestId: string | undefined;
  /**
   * Seconds to wait before retrying, read off `Retry-After` on the retryable
   * statuses and `undefined` everywhere else. A hint and not a promise: treat
   * it as a floor and keep whatever backoff the call site already has.
   */
  readonly retryAfterSeconds: number | undefined;

  constructor(init: {
    status: number;
    statusText: string;
    body: unknown;
    url: string;
    method: string;
    requestId?: string | undefined;
    retryAfterSeconds?: number | undefined;
  }) {
    super(
      formatApiErrorMessage(
        init.body,
        `Request failed with status ${String(init.status)}.`
      )
    );
    this.name = 'ApiError';
    this.status = init.status;
    this.statusText = init.statusText;
    this.body = init.body;
    this.url = init.url;
    this.method = init.method;
    this.requestId = init.requestId;
    this.retryAfterSeconds = init.retryAfterSeconds;
    Object.setPrototypeOf(this, ApiError.prototype);
  }

  /**
   * True for 401, the status the auth layer treats as "session is gone".
   *
   * @returns True for a 401.
   */
  get isUnauthorized(): boolean {
    return this.status === 401;
  }

  /**
   * True for 4xx.
   *
   * @returns True for a 4xx status.
   */
  get isClientError(): boolean {
    return this.status >= 400 && this.status < 500;
  }

  /**
   * True for 5xx.
   *
   * @returns True for a 5xx status.
   */
  get isServerError(): boolean {
    return this.status >= 500;
  }
}

/**
 * Reads the WebbPulse error envelope off an `ApiError` as one flat camel case
 * object. Always returns a value: `message` is never empty and `errorCode` is
 * `undefined` rather than absent, so a `switch` on it can be exhaustive.
 *
 * @param error - The error to read.
 * @returns The flattened error envelope.
 */
export function getWebbPulseError(error: ApiError): WebbPulseErrorInfo {
  const body = error.body;
  if (isWebbPulseErrorBody(body)) {
    return {
      message: body.message.trim()
        ? body.message
        : formatApiErrorMessage(
            body,
            `Request failed with status ${String(error.status)}.`
          ),
      errorCode: body.error_code,
      details: body.details,
      requestId: body.request_id || error.requestId,
      status: error.status,
    };
  }
  return {
    message: error.message,
    errorCode: undefined,
    details: undefined,
    requestId: error.requestId,
    status: error.status,
  };
}

/**
 * The envelope `error_code` a thrown value carried, for branching on one
 * failure. `undefined` for anything that is not an `ApiError` or whose body
 * carried no code, so it takes the `unknown` a `catch` binds directly.
 *
 * @param error - The thrown value.
 * @returns The error code, or undefined.
 */
export function getErrorCode(error: unknown): string | undefined {
  return error instanceof ApiError
    ? getWebbPulseError(error).errorCode
    : undefined;
}

/**
 * Renders the copy for one `error_code`, given the failed response's parsed
 * body, so the wording can read fields such as `details` off it.
 */
export type ErrorMessageOverride = (body: unknown) => string;

/** Options for {@link errorMessage}. */
export interface ErrorMessageOptions {
  /**
   * The application's own wording, keyed by envelope `error_code`. A matching
   * override replaces the server's message outright; one that would rather keep
   * the server's sentence when it sent one can return
   * `formatApiErrorMessage(body, itsOwnWording)`.
   */
  overrides?: Readonly<Partial<Record<string, ErrorMessageOverride>>>;
}

/**
 * Turns anything a request rejected with into the sentence a page shows.
 *
 * An {@link ApiError} with a structured body yields the server's wording:
 * the WebbPulse envelope's `message`, a FastAPI `detail` string, or a 422's
 * validation messages joined. An `error_code` named in `options.overrides`
 * yields that override's text instead. Everything else yields `fallback`: a
 * network failure, a timeout, a plain `Error`, a thrown non error, and an
 * `ApiError` whose body is raw text such as a proxy's HTML page, so runtime
 * text like "Failed to fetch" never reaches the page.
 *
 * @param error - Anything a `catch` bound.
 * @param fallback - The caller's wording, used when the failure carried none.
 * @param options - Per `error_code` overrides of the server's wording.
 * @returns A sentence that is safe to render.
 */
export function errorMessage(
  error: unknown,
  fallback: string,
  options: ErrorMessageOptions = {}
): string {
  if (!(error instanceof ApiError)) {
    return fallback;
  }
  const code = getErrorCode(error);
  const overrides = options.overrides;
  if (
    code !== undefined &&
    overrides !== undefined &&
    Object.hasOwn(overrides, code)
  ) {
    const override = overrides[code];
    if (override !== undefined) {
      return override(error.body);
    }
  }
  if (typeof error.body !== 'object' || error.body === null) {
    return fallback;
  }
  return formatApiErrorMessage(error.body, fallback);
}

/** The envelope `error_code` a route answers with when it needs a recent sign-in. */
export const STEP_UP_REQUIRED_ERROR_CODE = 'STEP_UP_REQUIRED';

/** The RFC 9470 bearer `error` a step-up challenge carries in `WWW-Authenticate`. */
const INSUFFICIENT_USER_AUTHENTICATION =
  /error\s*=\s*"?insufficient_user_authentication"?/i;

const MAX_AGE_PARAM = /max_age\s*=\s*"?(\d+)"?/i;

/**
 * Thrown for a 401 that asks the caller to re-authenticate rather than saying
 * the session is gone: the envelope carries `error_code: 'STEP_UP_REQUIRED'`,
 * or `WWW-Authenticate` carries `error="insufficient_user_authentication"`.
 * The token is still valid, so the client neither refreshes nor reports it to
 * `onUnauthorized`, and `isUnauthorized` reads false.
 */
export class StepUpRequiredError extends ApiError {
  /**
   * Seconds within which the caller must have authenticated, from the body's
   * `max_age` or else the header's `max_age` parameter. `undefined` when
   * neither carried one.
   */
  readonly maxAge: number | undefined;

  constructor(
    init: ConstructorParameters<typeof ApiError>[0] & {
      maxAge?: number | undefined;
    }
  ) {
    super(init);
    this.name = 'StepUpRequiredError';
    this.maxAge = init.maxAge;
    Object.setPrototypeOf(this, StepUpRequiredError.prototype);
  }

  /**
   * Always false: a step-up challenge is not an ended session.
   *
   * @returns False.
   */
  override get isUnauthorized(): boolean {
    return false;
  }
}

/**
 * Narrows a thrown value to a {@link StepUpRequiredError}.
 *
 * @param error - The thrown value.
 * @returns True when the error is a step-up challenge.
 */
export function isStepUpRequired(error: unknown): error is StepUpRequiredError {
  return error instanceof StepUpRequiredError;
}

/**
 * The messages an API Gateway authorizer denial answers with: the HTTP API's
 * `Forbidden`, and the REST API's forms.
 */
const GATEWAY_DENIAL_MESSAGES: ReadonlySet<string> = new Set([
  'Forbidden',
  'Unauthorized',
  'User is not authorized to access this resource',
  'User is not authorized to access this resource with an explicit deny',
]);

/**
 * Whether a response body is an API Gateway authorizer denial and nothing
 * else: a JSON object whose only key is a denial `message`. The WebbPulse
 * error envelope always carries `success`, `status` and `request_id`, so a
 * backend 403 never matches.
 *
 * @param body - The parsed body, or the raw text when it was not parsed.
 * @returns True for the gateway's bare denial.
 */
export function isGatewayDenialBody(body: unknown): boolean {
  let parsed: unknown = body;
  if (typeof body === 'string') {
    try {
      parsed = JSON.parse(body);
    } catch {
      return false;
    }
  }
  if (parsed === null || typeof parsed !== 'object' || Array.isArray(parsed)) {
    return false;
  }
  if (Object.keys(parsed).length !== 1 || !('message' in parsed)) {
    return false;
  }
  const { message } = parsed;
  return typeof message === 'string' && GATEWAY_DENIAL_MESSAGES.has(message);
}

/**
 * Thrown in place of a 403 that is an API Gateway authorizer's bare denial of
 * a bearer request, when the client sets `treatGatewayDenialAsUnauthorized`.
 * The authorizer denies only a missing, invalid or expired token, so the
 * denial means what a 401 means: `status` reads 401, and the client refreshes
 * and replays once. A denial that survives the replay is one a refresh cannot
 * fix, such as an access gate's own cookies expiring; `onUnauthorized` can
 * tell it apart with {@link isGatewayDenial} and send the page to the gate's
 * sign-in rather than ending the session.
 */
export class GatewayDenialError extends ApiError {
  /** The status the gateway actually answered with, always 403. */
  readonly gatewayStatus: number;

  constructor(
    init: Omit<
      ConstructorParameters<typeof ApiError>[0],
      'status' | 'statusText'
    > & {
      gatewayStatus: number;
    }
  ) {
    super({ ...init, status: 401, statusText: 'Unauthorized' });
    this.name = 'GatewayDenialError';
    this.gatewayStatus = init.gatewayStatus;
    Object.setPrototypeOf(this, GatewayDenialError.prototype);
  }
}

/**
 * Narrows a thrown value to a {@link GatewayDenialError}.
 *
 * @param error - Anything a request rejected with.
 * @returns True for a gateway authorizer denial read as a 401.
 */
export function isGatewayDenial(error: unknown): error is GatewayDenialError {
  return error instanceof GatewayDenialError;
}

/**
 * The top level `error_code` a body carries, read without requiring the rest
 * of the envelope, so a lockout answered in any shape is recognised.
 *
 * @param body - The parsed response body.
 * @returns The code, or undefined when there is none.
 */
export function bodyErrorCode(body: unknown): string | undefined {
  if (body === null || typeof body !== 'object' || !('error_code' in body)) {
    return undefined;
  }
  const { error_code: code } = body;
  return typeof code === 'string' ? code : undefined;
}

/**
 * Reads a non-negative integer from a number or a numeric string.
 *
 * @param value - The raw value.
 * @returns The integer, or undefined for anything else.
 */
function nonNegativeInteger(value: unknown): number | undefined {
  const parsed = typeof value === 'string' ? Number(value) : value;
  return typeof parsed === 'number' && Number.isInteger(parsed) && parsed >= 0
    ? parsed
    : undefined;
}

/**
 * Builds the error for a non 2xx response: a {@link StepUpRequiredError} for a
 * 401 step-up challenge and a plain {@link ApiError} for everything else.
 *
 * @param init - The fields for the error.
 * @param headers - The response headers.
 * @returns The error to throw.
 */
export function apiErrorFromResponse(
  init: ConstructorParameters<typeof ApiError>[0],
  headers: { get(name: string): string | null }
): ApiError {
  if (init.status !== 401) {
    return new ApiError(init);
  }
  const body = isWebbPulseErrorBody(init.body) ? init.body : undefined;
  const challenge = headers.get('www-authenticate') ?? '';
  const byCode = body?.error_code === STEP_UP_REQUIRED_ERROR_CODE;
  const byHeader = INSUFFICIENT_USER_AUTHENTICATION.test(challenge);
  if (!byCode && !byHeader) {
    return new ApiError(init);
  }
  const maxAge =
    nonNegativeInteger(body?.max_age) ??
    nonNegativeInteger(MAX_AGE_PARAM.exec(challenge)?.[1]);
  return new StepUpRequiredError({ ...init, maxAge });
}

/** Thrown when the request aborts, whether by timeout or by caller signal. */
export class ApiTimeoutError extends Error {
  readonly url: string;
  readonly method: string;
  readonly timeoutMs: number | undefined;

  constructor(init: {
    url: string;
    method: string;
    timeoutMs?: number | undefined;
  }) {
    super(
      init.timeoutMs === undefined
        ? `Request to ${init.url} was aborted.`
        : `Request to ${init.url} timed out after ${String(init.timeoutMs)}ms.`
    );
    this.name = 'ApiTimeoutError';
    this.url = init.url;
    this.method = init.method;
    this.timeoutMs = init.timeoutMs;
    Object.setPrototypeOf(this, ApiTimeoutError.prototype);
  }
}

/** Thrown when fetch itself fails, which in a browser means the network. */
export class ApiNetworkError extends Error {
  readonly url: string;
  readonly method: string;

  constructor(init: { url: string; method: string; cause?: unknown }) {
    super(`Network request to ${init.url} failed.`, { cause: init.cause });
    this.name = 'ApiNetworkError';
    this.url = init.url;
    this.method = init.method;
    Object.setPrototypeOf(this, ApiNetworkError.prototype);
  }
}

/**
 * Thrown when a 2xx response body fails the parser the caller supplied. The
 * message names the request but never carries the body, so it is safe to log
 * or render; the parser's own error is kept as `cause` for debugging.
 */
export class ApiResponseValidationError extends Error {
  /** Absolute URL that produced the response, when the parse ran on one. */
  readonly url: string | undefined;
  /** HTTP method used, upper cased, when the parse ran on a response. */
  readonly method: string | undefined;
  /** HTTP status of the response that failed the parser. */
  readonly status: number | undefined;
  /** Value of the request id response header, when the API sent one. */
  readonly requestId: string | undefined;

  /**
   * Builds the error from what is known about the response.
   *
   * @param init - The request the body came from and the parser's failure.
   */
  constructor(
    init: {
      url?: string | undefined;
      method?: string | undefined;
      status?: number | undefined;
      requestId?: string | undefined;
      cause?: unknown;
    } = {}
  ) {
    super(
      init.url === undefined
        ? 'The response did not match the expected shape.'
        : `Response from ${init.method ?? 'GET'} ${init.url} did not match the expected shape.`,
      { cause: init.cause }
    );
    this.name = 'ApiResponseValidationError';
    this.url = init.url;
    this.method = init.method;
    this.status = init.status;
    this.requestId = init.requestId;
    Object.setPrototypeOf(this, ApiResponseValidationError.prototype);
  }
}

/**
 * Narrows a thrown value to {@link ApiResponseValidationError}.
 *
 * @param error - The thrown value.
 * @returns True when the value is a response validation failure.
 */
export function isResponseValidationError(
  error: unknown
): error is ApiResponseValidationError {
  return error instanceof ApiResponseValidationError;
}

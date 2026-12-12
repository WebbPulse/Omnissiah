import { describe, expect, it } from 'vitest';
import {
  ApiError,
  ApiNetworkError,
  ApiTimeoutError,
  StepUpRequiredError,
  errorMessage,
  formatApiErrorMessage,
  type WebbPulseErrorBody,
} from './index.js';

const FALLBACK = 'Could not save the build list.';

/** The envelope a WebbPulse backend renders, with any field replaced. */
const envelope = (
  overrides: Partial<WebbPulseErrorBody> = {}
): WebbPulseErrorBody => ({
  success: false,
  status: 403,
  message: 'You cannot edit this build list.',
  request_id: 'req-1',
  ...overrides,
});

/** An `ApiError` carrying `body`, as the client throws it. */
const apiError = (body: unknown, status = 403): ApiError =>
  new ApiError({
    status,
    statusText: 'Error',
    body,
    url: 'https://api.test/build-lists/1',
    method: 'PATCH',
  });

/** Reads `required_plan` off an envelope's `details`, for override tests. */
const requiredPlan = (body: unknown): string | undefined => {
  if (typeof body !== 'object' || body === null || !('details' in body)) {
    return undefined;
  }
  const { details } = body;
  if (
    typeof details !== 'object' ||
    details === null ||
    !('required_plan' in details)
  ) {
    return undefined;
  }
  const { required_plan: plan } = details;
  return typeof plan === 'string' ? plan : undefined;
};

describe('errorMessage', () => {
  it('uses the envelope message', () => {
    expect(errorMessage(apiError(envelope()), FALLBACK)).toBe(
      'You cannot edit this build list.'
    );
  });

  it('falls back when the envelope message is blank', () => {
    expect(errorMessage(apiError(envelope({ message: '  ' })), FALLBACK)).toBe(
      FALLBACK
    );
  });

  it('uses a FastAPI detail string', () => {
    expect(errorMessage(apiError({ detail: 'Not found' }, 404), FALLBACK)).toBe(
      'Not found'
    );
  });

  it('joins a 422 validation list', () => {
    const body = {
      detail: [
        { loc: ['body', 'name'], msg: 'Field required', type: 'missing' },
        { loc: ['body', 'year'], msg: 'Must be positive', type: 'value' },
      ],
    };
    expect(errorMessage(apiError(body, 422), FALLBACK)).toBe(
      'Field required. Must be positive'
    );
  });

  it('falls back for a body with nothing to say', () => {
    expect(errorMessage(apiError({}, 500), FALLBACK)).toBe(FALLBACK);
    expect(errorMessage(apiError(null, 500), FALLBACK)).toBe(FALLBACK);
  });

  it('falls back for a raw text body rather than rendering it', () => {
    expect(
      errorMessage(apiError('<html>502 Bad Gateway</html>', 502), FALLBACK)
    ).toBe(FALLBACK);
  });

  it('falls back for a plain Error instead of leaking its message', () => {
    expect(errorMessage(new TypeError('Failed to fetch'), FALLBACK)).toBe(
      FALLBACK
    );
  });

  it('falls back for network failures and timeouts', () => {
    const request = { url: 'https://api.test/x', method: 'GET' };
    expect(errorMessage(new ApiNetworkError(request), FALLBACK)).toBe(FALLBACK);
    expect(
      errorMessage(new ApiTimeoutError({ ...request, timeoutMs: 10 }), FALLBACK)
    ).toBe(FALLBACK);
  });

  it('falls back for a thrown value that is not an error', () => {
    expect(errorMessage('boom', FALLBACK)).toBe(FALLBACK);
    expect(errorMessage(undefined, FALLBACK)).toBe(FALLBACK);
  });

  it('reads an ApiError subclass like its base', () => {
    const error = new StepUpRequiredError({
      status: 401,
      statusText: 'Unauthorized',
      body: envelope({
        status: 401,
        message: 'Confirm it is you.',
        error_code: 'STEP_UP_REQUIRED',
      }),
      url: 'https://api.test/x',
      method: 'POST',
    });
    expect(errorMessage(error, FALLBACK)).toBe('Confirm it is you.');
  });

  it('lets an override for the error code replace the server message', () => {
    const body = envelope({
      error_code: 'PLAN_FEATURE_UNAVAILABLE',
      details: { required_plan: 'business' },
    });
    expect(
      errorMessage(apiError(body), FALLBACK, {
        overrides: {
          PLAN_FEATURE_UNAVAILABLE: (received) =>
            `Needs the ${requiredPlan(received) ?? 'next'} plan.`,
        },
      })
    ).toBe('Needs the business plan.');
  });

  it('lets an override keep the server message when one was sent', () => {
    const keepServer = (body: unknown): string =>
      formatApiErrorMessage(body, 'The plan is full.');
    const options = { overrides: { PLAN_LIMIT_REACHED: keepServer } };
    expect(
      errorMessage(
        apiError(
          envelope({
            error_code: 'PLAN_LIMIT_REACHED',
            message: '5 of 5 used.',
          })
        ),
        FALLBACK,
        options
      )
    ).toBe('5 of 5 used.');
    expect(
      errorMessage(
        apiError(envelope({ error_code: 'PLAN_LIMIT_REACHED', message: '' })),
        FALLBACK,
        options
      )
    ).toBe('The plan is full.');
  });

  it('ignores overrides for other codes', () => {
    expect(
      errorMessage(apiError(envelope({ error_code: 'FORBIDDEN' })), FALLBACK, {
        overrides: { CONFLICT: () => 'Conflict.' },
      })
    ).toBe('You cannot edit this build list.');
  });

  it('does not treat inherited object keys as overrides', () => {
    expect(
      errorMessage(apiError(envelope({ error_code: 'toString' })), FALLBACK, {
        overrides: {},
      })
    ).toBe('You cannot edit this build list.');
  });

  it('applies no override to a failure that is not an ApiError', () => {
    expect(
      errorMessage(new Error('x'), FALLBACK, {
        overrides: { CONFLICT: () => 'Conflict.' },
      })
    ).toBe(FALLBACK);
  });
});

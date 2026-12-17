import fc from 'fast-check';
import { describe, expect, it } from 'vitest';

import { parseRetryAfter } from './errors.js';

const whitespace = fc.stringMatching(/^[ \t]{0,3}$/);

const httpDate = fc.date({
  min: new Date('1990-01-01T00:00:00Z'),
  max: new Date('2100-01-01T00:00:00Z'),
  noInvalidDate: true,
});

describe('parseRetryAfter @property', () => {
  it('round-trips any delay in seconds, padded or not', () => {
    fc.assert(
      fc.property(
        fc.nat(),
        whitespace,
        whitespace,
        (seconds, before, after) => {
          expect(parseRetryAfter(`${before}${String(seconds)}${after}`)).toBe(
            seconds
          );
        }
      )
    );
  });

  it('reads any HTTP-date as the whole seconds until it, floored at zero', () => {
    fc.assert(
      fc.property(httpDate, httpDate, (at, now) => {
        const header = at.toUTCString();
        const whole = Math.floor(at.getTime() / 1000) * 1000;
        expect(parseRetryAfter(header, now.getTime())).toBe(
          Math.max(0, Math.ceil((whole - now.getTime()) / 1000))
        );
      })
    );
  });

  it('returns undefined or a non-negative whole number for any header', () => {
    fc.assert(
      fc.property(fc.string({ unit: 'binary' }), fc.nat(), (value, now) => {
        const parsed = parseRetryAfter(value, now);
        if (parsed !== undefined) {
          expect(Number.isInteger(parsed)).toBe(true);
          expect(parsed).toBeGreaterThanOrEqual(0);
        }
      })
    );
  });
});

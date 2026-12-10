import fc from 'fast-check';
import { describe, expect, it } from 'vitest';

import { cn, type ClassValue } from './index';

describe('cn', () => {
  it('joins class names with single spaces', () => {
    expect(cn('a', 'b', 'c')).toBe('a b c');
  });

  it('drops falsy values and empty strings', () => {
    expect(cn('a', false, null, undefined, 0, 0n, '', 'b')).toBe('a b');
  });

  it('returns an empty string when nothing is given', () => {
    expect(cn()).toBe('');
  });

  it('keeps conflicting classes in order rather than merging them', () => {
    expect(cn('wp-button--sm', 'wp-button--lg')).toBe(
      'wp-button--sm wp-button--lg'
    );
  });

  it('keeps exactly the non-empty strings, in order', () => {
    const value: fc.Arbitrary<ClassValue> = fc.oneof(
      fc.string(),
      fc.constant(false),
      fc.constant(null),
      fc.constant(undefined),
      fc.constant(0),
      fc.constant(0n)
    );
    fc.assert(
      fc.property(fc.array(value), (values) => {
        const kept = values.filter(
          (item): item is string => typeof item === 'string' && item !== ''
        );
        expect(cn(...values)).toBe(kept.join(' '));
      })
    );
  });
});

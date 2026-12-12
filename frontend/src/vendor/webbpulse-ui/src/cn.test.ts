import fc from 'fast-check';
import { describe, expect, it, vi } from 'vitest';

import { cn, createCn, type ClassValue } from './index';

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

  it('keeps dictionary keys whose values are truthy', () => {
    expect(cn({ active: true, hidden: false, count: 1, empty: '' })).toBe(
      'active count'
    );
  });

  it('flattens nested arrays in order', () => {
    expect(cn('a', ['b', ['c', { d: true }], false], 'e')).toBe('a b c d e');
  });

  it('keeps truthy numbers and drops booleans', () => {
    expect(cn(1, true, 2n, 'a')).toBe('1 2 a');
  });

  it('builds a joiner that passes the joined classes through a merger', () => {
    const merge = vi.fn((classes: string) => classes.split(' ').at(-1) ?? '');
    const merged = createCn(merge);
    expect(merged('p-2', { 'p-4': true })).toBe('p-4');
    expect(merge).toHaveBeenCalledWith('p-2 p-4');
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

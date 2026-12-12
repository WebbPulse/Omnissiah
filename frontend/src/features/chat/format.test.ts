import { describe, expect, it } from 'vitest';

import {
  formatCost,
  formatDuration,
  formatRelative,
  formatTokens,
  titleFrom,
  usageParts,
} from './format';

describe('format', () => {
  it('formats cost with more precision below a dollar', () => {
    expect(formatCost(0.0123)).toBe('$0.0123');
    expect(formatCost(1.254)).toBe('$1.25');
  });

  it('formats token counts compactly', () => {
    expect(formatTokens(950)).toBe('950');
    expect(formatTokens(1234)).toBe('1.2k');
    expect(formatTokens(12_400)).toBe('12k');
    expect(formatTokens(3_400_000)).toBe('3.4M');
  });

  it('formats durations', () => {
    expect(formatDuration(850)).toBe('850ms');
    expect(formatDuration(4200)).toBe('4.2s');
    expect(formatDuration(125_000)).toBe('2m 05s');
  });

  it('lists the usage parts that are known', () => {
    expect(
      usageParts(
        {
          input_tokens: 1200,
          output_tokens: 300,
          cache_read_input_tokens: 800,
          cache_creation_input_tokens: 200,
        },
        0.05,
        4200,
      ),
    ).toEqual(['$0.0500', '1.2k in', '300 out', '1.0k cached', '4.2s']);
    expect(usageParts(null, null, null)).toEqual([]);
  });

  it('formats relative times', () => {
    const now = Date.parse('2026-12-01T12:00:00Z');
    expect(formatRelative('2026-12-01T11:59:40Z', now)).toBe('just now');
    expect(formatRelative('2026-12-01T11:50:00Z', now)).toBe('10m');
    expect(formatRelative('2026-12-01T09:00:00Z', now)).toBe('3h');
    expect(formatRelative('2026-11-29T12:00:00Z', now)).toBe('2d');
    expect(formatRelative('not a date', now)).toBe('');
  });

  it('builds a thread title from the first line', () => {
    expect(titleFrom('  Fix the build\nwith details')).toBe('Fix the build');
    expect(titleFrom('   ')).toBe('New thread');
    const title = titleFrom('x'.repeat(80));
    expect(title).toHaveLength(60);
    expect(title.endsWith('…')).toBe(true);
  });
});

import { describe, expect, it } from 'vitest';

import { formatRelative, formatUsd, statusLabel } from './format';

describe('formatUsd', () => {
  it('rounds to the cent', () => {
    expect(formatUsd(1.505)).toBe('$1.51');
    expect(formatUsd(0)).toBe('$0.00');
  });
});

describe('formatRelative', () => {
  const now = '2026-12-10T12:00:00Z';

  it.each([
    ['2026-12-10T11:57:00Z', '3 minutes ago'],
    ['2026-12-10T12:00:00Z', 'now'],
    ['2026-12-10T14:00:00Z', 'in 2 hours'],
    ['2026-12-08T12:00:00Z', '2 days ago'],
  ])('describes %s as %s', (at, expected) => {
    expect(formatRelative(at, now)).toBe(expected);
  });

  it('shows a dash for a missing or unreadable time', () => {
    expect(formatRelative(null, now)).toBe('—');
    expect(formatRelative('not a time', now)).toBe('—');
  });
});

describe('statusLabel', () => {
  it('capitalises a status', () => {
    expect(statusLabel('running')).toBe('Running');
  });
});

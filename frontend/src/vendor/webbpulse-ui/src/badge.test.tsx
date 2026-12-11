import { cleanup, render, screen } from '@testing-library/react';
import { createRef } from 'react';
import { afterEach, describe, expect, it } from 'vitest';

import { Badge, badgeVariants } from './index';

afterEach(cleanup);

describe('Badge', () => {
  it('renders a neutral badge with its content by default', () => {
    render(<Badge>3</Badge>);
    const badge = screen.getByText('3');
    expect(badge.tagName).toBe('SPAN');
    expect(badge.className).toBe('wp-badge wp-badge--neutral');
  });

  it.each([
    'neutral',
    'primary',
    'success',
    'warning',
    'destructive',
    'info',
    'outline',
  ] as const)('applies the %s variant class', (variant) => {
    render(<Badge variant={variant}>State</Badge>);
    expect(screen.getByText('State').className).toBe(
      `wp-badge wp-badge--${variant}`
    );
    expect(badgeVariants({ variant })).toBe(`wp-badge wp-badge--${variant}`);
  });

  it('merges a consumer class and forwards attributes and the ref', () => {
    const ref = createRef<HTMLSpanElement>();
    render(
      <Badge ref={ref} className="extra" title="Open issues">
        5
      </Badge>
    );
    const badge = screen.getByTitle('Open issues');
    expect(badge.className).toBe('wp-badge wp-badge--neutral extra');
    expect(ref.current).toBe(badge);
  });
});

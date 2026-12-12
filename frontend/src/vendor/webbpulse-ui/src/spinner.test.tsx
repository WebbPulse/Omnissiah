import { cleanup, render, screen } from '@testing-library/react';
import { createRef } from 'react';
import { afterEach, describe, expect, it } from 'vitest';

import { Spinner, spinnerVariants } from './index';

afterEach(cleanup);

describe('Spinner', () => {
  it('is a polite status named Loading by default', () => {
    render(<Spinner />);
    const status = screen.getByRole('status', { name: 'Loading' });
    expect(status.getAttribute('aria-live')).toBe('polite');
    expect(status.textContent).toBe('Loading');
  });

  it('announces a custom label', () => {
    render(<Spinner label="Loading issues" />);
    expect(screen.getByRole('status', { name: 'Loading issues' })).toBeTruthy();
  });

  it('hides the label visually unless asked to show it', () => {
    const { rerender } = render(<Spinner label="Saving" />);
    expect(screen.getByText('Saving').className).toBe('wp-sr-only');
    rerender(<Spinner label="Saving" showLabel />);
    expect(screen.getByText('Saving').className).toBe('wp-spinner-label');
  });

  it('hides the ring from assistive technology', () => {
    render(<Spinner />);
    const ring = screen.getByRole('status').querySelector('.wp-spinner');
    expect(ring?.getAttribute('aria-hidden')).toBe('true');
  });

  it.each([
    [undefined, 'wp-spinner wp-spinner--md'],
    ['sm', 'wp-spinner wp-spinner--sm'],
    ['md', 'wp-spinner wp-spinner--md'],
    ['lg', 'wp-spinner wp-spinner--lg'],
  ] as const)('sizes the ring for size %s', (size, expected) => {
    render(<Spinner size={size} />);
    const ring = screen.getByRole('status').querySelector('[aria-hidden]');
    expect(ring?.className).toBe(expected);
    expect(spinnerVariants({ size })).toBe(expected);
  });

  it('merges a consumer class and forwards span attributes and the ref', () => {
    const ref = createRef<HTMLSpanElement>();
    render(<Spinner ref={ref} className="extra" data-testid="spin" />);
    const status = screen.getByTestId('spin');
    expect(status.className).toBe('wp-spinner-status extra');
    expect(ref.current).toBe(status);
  });
  it('renders the ring alone, hidden and without a status, when decorative', () => {
    const { container } = render(
      <Spinner decorative size="xs" className="extra" data-testid="ring" />
    );
    expect(screen.queryByRole('status')).toBeNull();
    const ring = screen.getByTestId('ring');
    expect(ring.getAttribute('aria-hidden')).toBe('true');
    expect(ring.className).toBe('wp-spinner wp-spinner--xs extra');
    expect(container.textContent).toBe('');
  });

  it('comes in xs and xl sizes', () => {
    expect(spinnerVariants({ size: 'xs' })).toBe('wp-spinner wp-spinner--xs');
    expect(spinnerVariants({ size: 'xl' })).toBe('wp-spinner wp-spinner--xl');
  });
});

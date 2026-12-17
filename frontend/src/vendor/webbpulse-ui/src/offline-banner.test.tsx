import { act, cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';

import { OfflineBanner } from './index';

/**
 * Sets what the browser reports and fires the matching window event.
 *
 * @param online - Whether the browser is online.
 */
function goOnline(online: boolean): void {
  Object.defineProperty(navigator, 'onLine', {
    configurable: true,
    value: online,
  });
  act(() => {
    window.dispatchEvent(new Event(online ? 'online' : 'offline'));
  });
}

afterEach(() => {
  cleanup();
  goOnline(true);
});

describe('OfflineBanner', () => {
  it('follows the online prop', () => {
    const { rerender } = render(<OfflineBanner online />);
    expect(screen.queryByRole('status')).toBeNull();
    rerender(<OfflineBanner online={false} />);
    const banner = screen.getByRole('status');
    expect(banner.getAttribute('aria-live')).toBe('polite');
    expect(banner.textContent).toBe(
      'OfflineChanges will not save until you reconnect.'
    );
    rerender(<OfflineBanner online />);
    expect(screen.queryByRole('status')).toBeNull();
  });

  it('follows the browser when no prop is given', () => {
    render(<OfflineBanner message="Showing saved data." />);
    expect(screen.queryByRole('status')).toBeNull();
    goOnline(false);
    expect(screen.getByRole('status').textContent).toBe(
      'OfflineShowing saved data.'
    );
    goOnline(true);
    expect(screen.queryByRole('status')).toBeNull();
  });

  it('lets the prop override the browser', () => {
    goOnline(false);
    render(<OfflineBanner online />);
    expect(screen.queryByRole('status')).toBeNull();
  });
});

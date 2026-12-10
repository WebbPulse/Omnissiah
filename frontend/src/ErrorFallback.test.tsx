import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { ErrorFallback } from './ErrorFallback';

afterEach(() => {
  cleanup();
});

describe('ErrorFallback', () => {
  it('offers a retry for an ordinary error', () => {
    const retry = vi.fn();
    render(
      <ErrorFallback
        error={new Error('boom')}
        retry={retry}
        isChunkError={false}
        reloading={false}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));

    expect(retry).toHaveBeenCalledOnce();
  });

  it('shows a loading line while a stale-chunk reload runs', () => {
    render(<ErrorFallback error={new Error('chunk')} retry={vi.fn()} isChunkError reloading />);

    expect(screen.getByRole('status').textContent).toBe('Loading the latest version…');
    expect(screen.queryByRole('alert')).toBeNull();
  });
});

import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';

import { Button, ToastProvider, useToast, type ToastApi } from './index';

beforeAll(() => {
  Element.prototype.hasPointerCapture = () => false;
  Element.prototype.releasePointerCapture = () => undefined;
});

afterEach(cleanup);

/**
 * Renders a ToastProvider and hands back the toast functions from inside it.
 *
 * @param props - Provider overrides.
 * @returns The toast functions.
 */
function setup(props: { duration?: number; limit?: number } = {}): ToastApi {
  let captured: ToastApi | null = null;

  /**
   * Captures the toast functions.
   *
   * @returns Nothing visible.
   */
  function Capture(): null {
    captured = useToast();
    return null;
  }

  render(
    <ToastProvider {...props}>
      <Capture />
    </ToastProvider>
  );
  if (captured === null) {
    throw new Error('useToast did not render');
  }
  return captured;
}

/**
 * Lists the titles of the toasts on screen.
 *
 * @returns Each toast's message.
 */
function titles(): string[] {
  return Array.from(
    document.querySelectorAll('.wp-toast-title'),
    (element) => element.textContent
  );
}

describe('ToastProvider and useToast', () => {
  it('shows a toast in a labelled region and announces it politely through a live region', async () => {
    const toast = setup();
    act(() => {
      toast.show('Issue created', { description: 'PLAT-1 is in the backlog.' });
    });
    expect(titles()).toEqual(['Issue created']);
    expect(screen.getByRole('region', { name: /Notifications/ })).toBeDefined();
    await waitFor(() => {
      expect(
        screen
          .getAllByRole('status')
          .some(
            (element) =>
              element.getAttribute('aria-live') === 'polite' &&
              (element.textContent ?? '').includes('Issue created')
          )
      ).toBe(true);
    });
    expect(screen.getByText('PLAT-1 is in the backlog.').className).toBe(
      'wp-toast-description'
    );
  });

  it('announces an error toast assertively and styles it as an error', async () => {
    const toast = setup();
    act(() => {
      toast.error('Save failed');
    });
    await waitFor(() => {
      expect(
        screen
          .getAllByRole('status')
          .some(
            (element) =>
              element.getAttribute('aria-live') === 'assertive' &&
              (element.textContent ?? '').includes('Save failed')
          )
      ).toBe(true);
    });
    expect(document.querySelector('.wp-toast--error')).not.toBeNull();
  });

  it('closes from its Dismiss button', async () => {
    const user = userEvent.setup();
    const toast = setup();
    act(() => {
      toast.show('Saved');
    });
    await user.click(screen.getByRole('button', { name: 'Dismiss' }));
    await waitFor(() => {
      expect(titles()).toEqual([]);
    });
  });

  it('runs its action and closes', async () => {
    const user = userEvent.setup();
    const undo = vi.fn();
    const toast = setup();
    act(() => {
      toast.show('Archived', { action: { label: 'Undo', onClick: undo } });
    });
    await user.click(screen.getByRole('button', { name: 'Undo' }));
    expect(undo).toHaveBeenCalledTimes(1);
    await waitFor(() => {
      expect(titles()).toEqual([]);
    });
  });

  it('closes itself after its duration', async () => {
    const toast = setup({ duration: 10_000 });
    act(() => {
      toast.show('Quick', { duration: 20 });
    });
    expect(titles()).toEqual(['Quick']);
    await waitFor(() => {
      expect(titles()).toEqual([]);
    });
  });

  it('keeps only the newest toasts up to the limit', () => {
    const toast = setup({ limit: 2 });
    act(() => {
      toast.show('One');
      toast.show('Two');
      toast.show('Three');
    });
    expect(titles()).toEqual(['Two', 'Three']);
  });

  it('dismisses one toast by id and then every toast', () => {
    const toast = setup();
    let first = 0;
    act(() => {
      first = toast.show('One');
      toast.show('Two');
      toast.show('Three');
    });
    act(() => {
      toast.dismiss(first);
    });
    expect(titles()).toEqual(['Two', 'Three']);
    act(() => {
      toast.dismissAll();
    });
    expect(titles()).toEqual([]);
  });

  it('raises toasts from a component through the hook', async () => {
    const user = userEvent.setup();

    /**
     * A button that raises a toast.
     *
     * @returns The button.
     */
    function Save(): React.JSX.Element {
      const toast = useToast();
      return (
        <Button
          onClick={() => {
            toast.show('Saved');
          }}
        >
          Save
        </Button>
      );
    }

    render(
      <ToastProvider label="Alerts">
        <Save />
      </ToastProvider>
    );
    await user.click(screen.getByRole('button', { name: 'Save' }));
    expect(titles()).toEqual(['Saved']);
    expect(screen.getByRole('region', { name: /Alerts/ })).toBeDefined();
  });

  it('throws when useToast is called outside a provider', () => {
    /**
     * Calls the hook with no provider.
     *
     * @returns Nothing.
     */
    function Orphan(): null {
      useToast();
      return null;
    }

    const error = vi
      .spyOn(console, 'error')
      .mockImplementation(() => undefined);
    expect(() => render(<Orphan />)).toThrow(
      'useToast must be called inside a ToastProvider'
    );
    error.mockRestore();
  });
});

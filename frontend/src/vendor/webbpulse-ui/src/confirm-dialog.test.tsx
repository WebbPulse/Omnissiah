import { act, cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { Button, ConfirmDialog } from './index';

afterEach(cleanup);

/**
 * A promise and the functions that settle it, so a test decides when a
 * pending confirm finishes.
 *
 * @returns The promise with its resolve and reject.
 */
function deferred(): {
  promise: Promise<void>;
  resolve: () => void;
  reject: (reason: Error) => void;
} {
  let resolve: () => void = () => undefined;
  let reject: (reason: Error) => void = () => undefined;
  const promise = new Promise<void>((done, fail) => {
    resolve = done;
    reject = fail;
  });
  return { promise, resolve, reject };
}

describe('ConfirmDialog', () => {
  it('opens from its trigger with the title, body and two labelled buttons', async () => {
    const user = userEvent.setup();
    render(
      <ConfirmDialog
        trigger={<Button>Archive</Button>}
        title="Archive project?"
        confirmLabel="Archive"
        cancelLabel="Keep"
        onConfirm={vi.fn()}
      >
        It moves to the archive.
      </ConfirmDialog>
    );
    await user.click(screen.getByRole('button', { name: 'Archive' }));
    const dialog = screen.getByRole('dialog', { name: 'Archive project?' });
    expect(dialog.textContent).toContain('It moves to the archive.');
    expect(screen.getByRole('button', { name: 'Keep' })).toBeDefined();
    const confirm = screen.getAllByRole('button', { name: 'Archive' }).at(-1);
    expect(confirm?.className).toContain('wp-button--primary');
  });

  it('calls onConfirm and closes when confirmed', async () => {
    const user = userEvent.setup();
    const onConfirm = vi.fn();
    const onOpenChange = vi.fn();
    render(
      <ConfirmDialog
        defaultOpen
        title="Leave?"
        onConfirm={onConfirm}
        onOpenChange={onOpenChange}
      />
    );
    await user.click(screen.getByRole('button', { name: 'Confirm' }));
    expect(onConfirm).toHaveBeenCalledTimes(1);
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('calls onCancel and not onConfirm from the Cancel button', async () => {
    const user = userEvent.setup();
    const onConfirm = vi.fn();
    const onCancel = vi.fn();
    render(
      <ConfirmDialog
        defaultOpen
        title="Leave?"
        onConfirm={onConfirm}
        onCancel={onCancel}
      />
    );
    await user.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(onConfirm).not.toHaveBeenCalled();
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('cancels on Escape and returns focus to the trigger', async () => {
    const user = userEvent.setup();
    const onCancel = vi.fn();
    render(
      <ConfirmDialog
        trigger={<Button>Remove</Button>}
        title="Remove?"
        onConfirm={vi.fn()}
        onCancel={onCancel}
      />
    );
    const trigger = screen.getByRole('button', { name: 'Remove' });
    await user.click(trigger);
    await user.keyboard('{Escape}');
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(document.activeElement).toBe(trigger);
  });

  it('keeps focus inside the dialog while tabbing', async () => {
    const user = userEvent.setup();
    render(
      <ConfirmDialog
        defaultOpen
        title="Delete?"
        variant="destructive"
        onConfirm={vi.fn()}
      />
    );
    const dialog = screen.getByRole('dialog');
    for (let step = 0; step < 4; step += 1) {
      await user.tab();
      expect(dialog.contains(document.activeElement)).toBe(true);
    }
  });

  it('uses the destructive button for the destructive variant', () => {
    render(
      <ConfirmDialog
        defaultOpen
        title="Delete?"
        variant="destructive"
        confirmLabel="Delete"
        onConfirm={vi.fn()}
      />
    );
    expect(screen.getByRole('button', { name: 'Delete' }).className).toContain(
      'wp-button--destructive'
    );
  });

  it('keeps confirm disabled until the typed phrase matches, then confirms on Enter', async () => {
    const user = userEvent.setup();
    const onConfirm = vi.fn();
    render(
      <ConfirmDialog
        defaultOpen
        title="Delete workspace?"
        variant="destructive"
        confirmLabel="Delete"
        confirmation={{ expected: 'acme', label: 'Type acme to confirm' }}
        onConfirm={onConfirm}
      />
    );
    const confirm = screen.getByRole('button', { name: 'Delete' });
    const input = screen.getByLabelText('Type acme to confirm');
    expect(confirm.hasAttribute('disabled')).toBe(true);
    await user.type(input, 'ACME');
    expect(confirm.hasAttribute('disabled')).toBe(true);
    await user.keyboard('{Enter}');
    expect(onConfirm).not.toHaveBeenCalled();
    await user.clear(input);
    await user.type(input, ' acme ');
    expect(confirm.hasAttribute('disabled')).toBe(false);
    await user.keyboard('{Enter}');
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it('matches regardless of case when ignoreCase is set', async () => {
    const user = userEvent.setup();
    render(
      <ConfirmDialog
        defaultOpen
        title="Delete account?"
        confirmation={{
          expected: 'me@example.com',
          label: 'Your email',
          ignoreCase: true,
        }}
        onConfirm={vi.fn()}
      />
    );
    await user.type(screen.getByLabelText('Your email'), 'ME@Example.com');
    expect(
      screen.getByRole('button', { name: 'Confirm' }).hasAttribute('disabled')
    ).toBe(false);
  });

  it('clears the typed phrase when it closes', async () => {
    const user = userEvent.setup();
    render(
      <ConfirmDialog
        trigger={<Button>Delete</Button>}
        title="Delete?"
        confirmation={{ expected: 'acme', label: 'Name' }}
        onConfirm={vi.fn()}
      />
    );
    await user.click(screen.getByRole('button', { name: 'Delete' }));
    await user.type(screen.getByLabelText('Name'), 'acme');
    await user.keyboard('{Escape}');
    await user.click(screen.getByRole('button', { name: 'Delete' }));
    expect(screen.getByLabelText<HTMLInputElement>('Name').value).toBe('');
  });

  it('disables both buttons while an async confirm is pending, then closes when it resolves', async () => {
    const user = userEvent.setup();
    const pending = deferred();
    const onCancel = vi.fn();
    render(
      <ConfirmDialog
        defaultOpen
        title="Publish?"
        onConfirm={() => pending.promise}
        onCancel={onCancel}
      />
    );
    const confirm = screen.getByRole('button', { name: 'Confirm' });
    await user.click(confirm);
    expect(confirm.hasAttribute('disabled')).toBe(true);
    expect(confirm.getAttribute('aria-busy')).toBe('true');
    expect(
      screen.getByRole('button', { name: 'Cancel' }).hasAttribute('disabled')
    ).toBe(true);
    await user.keyboard('{Escape}');
    expect(onCancel).not.toHaveBeenCalled();
    expect(screen.getByRole('dialog')).toBeDefined();
    await act(async () => {
      pending.resolve();
      await pending.promise;
    });
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('stays open and re-enables when an async confirm rejects', async () => {
    const user = userEvent.setup();
    const pending = deferred();
    render(
      <ConfirmDialog
        defaultOpen
        title="Publish?"
        onConfirm={() => pending.promise}
      />
    );
    await user.click(screen.getByRole('button', { name: 'Confirm' }));
    await act(async () => {
      pending.reject(new Error('refused'));
      await pending.promise.catch(() => undefined);
    });
    expect(screen.getByRole('dialog')).toBeDefined();
    expect(
      screen.getByRole('button', { name: 'Confirm' }).hasAttribute('disabled')
    ).toBe(false);
  });

  it('follows a controlled open prop and resets the phrase when the parent closes it', async () => {
    const user = userEvent.setup();

    /**
     * Holds the open state for the dialog under test.
     *
     * @returns A toggle button and the controlled dialog.
     */
    function Harness(): React.JSX.Element {
      const [open, setOpen] = useState(true);
      return (
        <>
          <Button
            onClick={() => {
              setOpen((value) => !value);
            }}
          >
            Toggle
          </Button>
          <ConfirmDialog
            open={open}
            onOpenChange={setOpen}
            title="Delete?"
            confirmation={{ expected: 'acme', label: 'Name' }}
            onConfirm={vi.fn()}
          />
        </>
      );
    }

    render(<Harness />);
    await user.type(screen.getByLabelText('Name'), 'acme');
    await user.keyboard('{Escape}');
    expect(screen.queryByRole('dialog')).toBeNull();
    act(() => {
      screen.getByRole('button', { name: 'Toggle' }).click();
    });
    expect(screen.getByLabelText<HTMLInputElement>('Name').value).toBe('');
  });
  it('holds busy under an external loading prop, showing loadingLabel and refusing to close', async () => {
    const user = userEvent.setup();
    const onConfirm = vi.fn();
    const onOpenChange = vi.fn();
    const { rerender } = render(
      <ConfirmDialog
        open
        onOpenChange={onOpenChange}
        title="Delete car?"
        confirmLabel="Delete"
        loadingLabel="Deleting…"
        loading
        onConfirm={onConfirm}
      />
    );
    const busy = screen.getByRole('button', { name: /Deleting…/ });
    expect(busy.hasAttribute('disabled')).toBe(true);
    expect(busy.getAttribute('aria-busy')).toBe('true');
    expect(
      screen.getByRole('button', { name: 'Cancel' }).hasAttribute('disabled')
    ).toBe(true);
    await user.keyboard('{Escape}');
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(onConfirm).not.toHaveBeenCalled();
    rerender(
      <ConfirmDialog
        open
        onOpenChange={onOpenChange}
        title="Delete car?"
        confirmLabel="Delete"
        loadingLabel="Deleting…"
        loading={false}
        onConfirm={onConfirm}
      />
    );
    const ready = screen.getByRole('button', { name: 'Delete' });
    expect(ready.hasAttribute('disabled')).toBe(false);
    await user.click(ready);
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it('shows loadingLabel while its own confirm promise is pending', async () => {
    const user = userEvent.setup();
    const pending = deferred();
    render(
      <ConfirmDialog
        defaultOpen
        title="Save?"
        confirmLabel="Save"
        loadingLabel="Saving…"
        onConfirm={() => pending.promise}
      />
    );
    await user.click(screen.getByRole('button', { name: 'Save' }));
    expect(screen.getByRole('button', { name: /Saving…/ })).toBeDefined();
    await act(async () => {
      pending.resolve();
      await pending.promise;
    });
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('shows an error as an alert and passes data-testid to the panel', () => {
    const { rerender } = render(
      <ConfirmDialog
        defaultOpen
        title="Delete car?"
        data-testid="delete-car"
        onConfirm={vi.fn()}
      />
    );
    expect(screen.getByTestId('delete-car').getAttribute('role')).toBe(
      'dialog'
    );
    expect(screen.queryByRole('alert')).toBeNull();
    rerender(
      <ConfirmDialog
        defaultOpen
        title="Delete car?"
        data-testid="delete-car"
        error="The car is still in a build."
        onConfirm={vi.fn()}
      />
    );
    const alert = screen.getByRole('alert');
    expect(alert.textContent).toBe('The car is still in a build.');
    expect(alert.className).toBe('wp-confirm-dialog-error');
  });
});

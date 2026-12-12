import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useState } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { Button, Dialog, DialogClose, dialogVariants } from './index';

afterEach(cleanup);

/**
 * A dialog whose open state lives in the test, with a field and two buttons.
 *
 * @param props - The handler to observe open changes with.
 * @returns An opener button and the controlled dialog.
 */
function Controlled({
  onOpenChange,
}: {
  onOpenChange: (open: boolean) => void;
}): React.JSX.Element {
  const [open, setOpen] = useState(false);
  return (
    <>
      <Button
        onClick={() => {
          setOpen(true);
        }}
      >
        Open
      </Button>
      <Dialog
        open={open}
        onOpenChange={(next) => {
          onOpenChange(next);
          setOpen(next);
        }}
        title="Rename"
        description="Pick a new name."
        footer={<Button>Save</Button>}
      >
        <input aria-label="Name" />
      </Dialog>
    </>
  );
}

describe('Dialog', () => {
  it('renders nothing but the trigger while closed', () => {
    render(<Dialog trigger={<Button>Open</Button>} title="Settings" />);
    expect(screen.getByRole('button', { name: 'Open' })).toBeDefined();
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('opens from its trigger as a modal named by its title and described by its description', async () => {
    const user = userEvent.setup();
    render(
      <Dialog
        trigger={<Button>Open</Button>}
        title="Settings"
        description="Change how the workspace behaves."
      >
        <p>Body</p>
      </Dialog>
    );
    const trigger = screen.getByRole('button', { name: 'Open' });
    expect(trigger.getAttribute('aria-haspopup')).toBe('dialog');
    await user.click(trigger);
    const dialog = screen.getByRole('dialog', { name: 'Settings' });
    expect(trigger.getAttribute('aria-expanded')).toBe('true');
    const describedBy = dialog.getAttribute('aria-describedby') ?? '';
    expect(document.getElementById(describedBy)?.textContent).toBe(
      'Change how the workspace behaves.'
    );
    expect(screen.getByText('Body')).toBeDefined();
  });

  it('starts open with defaultOpen and leaves aria-describedby off without a description', () => {
    render(<Dialog defaultOpen title="Settings" />);
    const dialog = screen.getByRole('dialog', { name: 'Settings' });
    expect(dialog.hasAttribute('aria-describedby')).toBe(false);
  });

  it('closes on Escape and returns focus to the trigger', async () => {
    const user = userEvent.setup();
    render(<Dialog trigger={<Button>Open</Button>} title="Settings" />);
    const trigger = screen.getByRole('button', { name: 'Open' });
    await user.click(trigger);
    expect(screen.getByRole('dialog')).toBeDefined();
    await user.keyboard('{Escape}');
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(document.activeElement).toBe(trigger);
  });

  it('closes from the corner button, named by closeLabel', async () => {
    const user = userEvent.setup();
    render(
      <Dialog defaultOpen title="Settings" closeLabel="Dismiss settings" />
    );
    await user.click(screen.getByRole('button', { name: 'Dismiss settings' }));
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('closes from a DialogClose child', async () => {
    const user = userEvent.setup();
    render(
      <Dialog
        defaultOpen
        title="Settings"
        hideClose
        footer={
          <DialogClose>
            <Button>Cancel</Button>
          </DialogClose>
        }
      />
    );
    expect(screen.queryByRole('button', { name: 'Close' })).toBeNull();
    await user.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('moves focus inside on open and traps Tab and Shift+Tab within the panel', async () => {
    const user = userEvent.setup();
    const onOpenChange = vi.fn();
    render(<Controlled onOpenChange={onOpenChange} />);
    const opener = screen.getByRole('button', { name: 'Open' });
    await user.click(opener);
    const dialog = screen.getByRole('dialog', { name: 'Rename' });
    expect(dialog.contains(document.activeElement)).toBe(true);
    for (let step = 0; step < 6; step += 1) {
      await user.tab();
      expect(dialog.contains(document.activeElement)).toBe(true);
    }
    for (let step = 0; step < 6; step += 1) {
      await user.tab({ shift: true });
      expect(dialog.contains(document.activeElement)).toBe(true);
    }
  });

  it('reports open changes when controlled and restores focus to the opener', async () => {
    const user = userEvent.setup();
    const onOpenChange = vi.fn();
    render(<Controlled onOpenChange={onOpenChange} />);
    const opener = screen.getByRole('button', { name: 'Open' });
    await user.click(opener);
    expect(onOpenChange).not.toHaveBeenCalled();
    await user.keyboard('{Escape}');
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(document.activeElement).toBe(opener);
  });

  it('stays open when controlled and the parent ignores a close request', async () => {
    const user = userEvent.setup();
    const onOpenChange = vi.fn();
    render(<Dialog open onOpenChange={onOpenChange} title="Pinned" />);
    await user.keyboard('{Escape}');
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(screen.getByRole('dialog', { name: 'Pinned' })).toBeDefined();
  });

  it('hides the title visually but keeps it as the accessible name', () => {
    render(<Dialog defaultOpen hideTitle title="Command menu" />);
    const dialog = screen.getByRole('dialog', { name: 'Command menu' });
    const title = screen.getByText('Command menu');
    expect(title.parentElement?.className).toBe('wp-sr-only');
    expect(dialog).toBeDefined();
  });

  it('applies the size class and a consumer class, and renders the footer', () => {
    render(
      <Dialog
        defaultOpen
        size="lg"
        className="extra"
        title="Wide"
        footer={<Button>Done</Button>}
      />
    );
    const dialog = screen.getByRole('dialog');
    expect(dialog.className).toBe('wp-dialog wp-dialog--lg extra');
    expect(
      screen.getByRole('button', { name: 'Done' }).parentElement?.className
    ).toBe('wp-dialog-footer');
  });

  it('defaults to the medium size through dialogVariants', () => {
    expect(dialogVariants({})).toBe('wp-dialog wp-dialog--md');
    expect(dialogVariants({ size: 'sm' })).toBe('wp-dialog wp-dialog--sm');
  });
  it('passes data-testid and other DOM attributes through to the panel', () => {
    render(
      <Dialog
        defaultOpen
        title="Details"
        data-testid="details-dialog"
        id="details"
        aria-describedby="outside"
      />
    );
    const dialog = screen.getByTestId('details-dialog');
    expect(dialog.getAttribute('role')).toBe('dialog');
    expect(dialog.id).toBe('details');
    expect(dialog.getAttribute('aria-describedby')).toBe('outside');
  });

  it('draws no overlay and leaves the page interactive when not modal', async () => {
    const user = userEvent.setup();
    const outside = vi.fn();
    const { baseElement } = render(
      <>
        <Button onClick={outside}>Outside</Button>
        <Dialog defaultOpen modal={false} title="Filters" />
      </>
    );
    expect(screen.getByRole('dialog', { name: 'Filters' })).toBeDefined();
    expect(baseElement.querySelector('.wp-dialog-overlay')).toBeNull();
    expect(
      screen.getByRole('button', { name: 'Outside' }).closest('[aria-hidden]')
    ).toBeNull();
    await user.click(screen.getByRole('button', { name: 'Outside' }));
    expect(outside).toHaveBeenCalledOnce();
  });

  it('draws an overlay when modal, the default', () => {
    const { baseElement } = render(<Dialog defaultOpen title="Modal" />);
    expect(baseElement.querySelector('.wp-dialog-overlay')).not.toBeNull();
  });
});

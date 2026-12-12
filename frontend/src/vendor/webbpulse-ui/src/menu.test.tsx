import { cleanup, render, screen } from '@testing-library/react';
import { useState } from 'react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';

import {
  Button,
  Menu,
  MenuCheckboxItem,
  MenuItem,
  MenuLabel,
  MenuSeparator,
  MenuSub,
} from './index';

beforeAll(() => {
  Element.prototype.hasPointerCapture = () => false;
  Element.prototype.releasePointerCapture = () => undefined;
});

afterEach(cleanup);

/**
 * Renders a menu with a label, three items (one disabled, one destructive) and a separator.
 *
 * @param handlers - The handlers for the Rename and Delete items and for open changes.
 * @returns Nothing; the menu is rendered into the document.
 */
function renderMenu(handlers: {
  rename?: () => void;
  remove?: () => void;
  onOpenChange?: (open: boolean) => void;
}): void {
  render(
    <Menu
      label="Issue actions"
      align="end"
      className="extra"
      trigger={<Button>Actions</Button>}
      {...(handlers.onOpenChange === undefined
        ? {}
        : { onOpenChange: handlers.onOpenChange })}
    >
      <MenuLabel>Issue</MenuLabel>
      <MenuItem
        {...(handlers.rename === undefined
          ? {}
          : { onSelect: handlers.rename })}
      >
        Rename
      </MenuItem>
      <MenuItem disabled>Move</MenuItem>
      <MenuSeparator />
      <MenuItem
        destructive
        textValue="Delete"
        {...(handlers.remove === undefined
          ? {}
          : { onSelect: handlers.remove })}
      >
        <span>Delete</span>
      </MenuItem>
    </Menu>
  );
}

describe('Menu', () => {
  it('opens from the trigger on click as a named menu with items, a label and a separator', async () => {
    const user = userEvent.setup();
    const onOpenChange = vi.fn();
    renderMenu({ onOpenChange });
    const trigger = screen.getByRole('button', { name: 'Actions' });
    expect(trigger.getAttribute('aria-haspopup')).toBe('menu');
    await user.click(trigger);
    const menu = screen.getByRole('menu', { name: 'Issue actions' });
    expect(menu.className).toBe('wp-menu extra');
    expect(onOpenChange).toHaveBeenCalledWith(true);
    expect(
      screen.getAllByRole('menuitem').map((item) => item.textContent)
    ).toEqual(['Rename', 'Move', 'Delete']);
    expect(screen.getByRole('separator')).toBeDefined();
    expect(screen.getByText('Issue').className).toBe('wp-menu-label');
    expect(screen.getByRole('menuitem', { name: 'Delete' }).className).toBe(
      'wp-menu-item wp-menu-item--destructive'
    );
  });

  it('opens with Enter, moves with the arrow keys past a disabled item and selects with Enter', async () => {
    const user = userEvent.setup();
    const rename = vi.fn();
    const remove = vi.fn();
    renderMenu({ rename, remove });
    await user.tab();
    await user.keyboard('{Enter}');
    const items = screen.getAllByRole('menuitem');
    expect(document.activeElement).toBe(items[0]);
    expect(items[1]?.getAttribute('aria-disabled')).toBe('true');
    await user.keyboard('{ArrowDown}');
    expect(document.activeElement).toBe(items[2]);
    await user.keyboard('{Enter}');
    expect(remove).toHaveBeenCalledTimes(1);
    expect(rename).not.toHaveBeenCalled();
    expect(screen.queryByRole('menu')).toBeNull();
  });

  it('closes on Escape and returns focus to the trigger', async () => {
    const user = userEvent.setup();
    renderMenu({});
    const trigger = screen.getByRole('button', { name: 'Actions' });
    trigger.focus();
    await user.keyboard('{ArrowDown}');
    expect(screen.getByRole('menu')).toBeDefined();
    await user.keyboard('{Escape}');
    expect(screen.queryByRole('menu')).toBeNull();
    expect(document.activeElement).toBe(trigger);
  });

  it('selects an item with a click and with typeahead and Enter', async () => {
    const user = userEvent.setup();
    const rename = vi.fn();
    renderMenu({ rename });
    await user.click(screen.getByRole('button', { name: 'Actions' }));
    await user.click(screen.getByRole('menuitem', { name: 'Rename' }));
    expect(rename).toHaveBeenCalledTimes(1);
    await user.click(screen.getByRole('button', { name: 'Actions' }));
    await user.keyboard('r');
    expect(document.activeElement).toBe(
      screen.getByRole('menuitem', { name: 'Rename' })
    );
    await user.keyboard('{Enter}');
    expect(rename).toHaveBeenCalledTimes(2);
  });

  it('starts open with defaultOpen and ignores selecting an item with no handler', async () => {
    const user = userEvent.setup();
    render(
      <Menu label="More" defaultOpen trigger={<Button>More</Button>}>
        <MenuItem className="extra">Nothing</MenuItem>
      </Menu>
    );
    const item = screen.getByRole('menuitem', { name: 'Nothing' });
    expect(item.className).toBe('wp-menu-item extra');
    await user.click(item);
    expect(screen.queryByRole('menu')).toBeNull();
  });
  it('toggles a checkbox item, closing the menu unless keepOpen', async () => {
    const user = userEvent.setup();
    const onArchived = vi.fn();
    const onDone = vi.fn();
    render(
      <Menu label="Show" trigger={<Button>Show</Button>}>
        <MenuCheckboxItem checked={false} onCheckedChange={onArchived}>
          Archived
        </MenuCheckboxItem>
        <MenuCheckboxItem
          checked
          keepOpen
          className="extra"
          onCheckedChange={onDone}
        >
          Done
        </MenuCheckboxItem>
      </Menu>
    );
    await user.click(screen.getByRole('button', { name: 'Show' }));
    const done = screen.getByRole('menuitemcheckbox', { name: 'Done' });
    const archived = screen.getByRole('menuitemcheckbox', { name: 'Archived' });
    expect(done.getAttribute('aria-checked')).toBe('true');
    expect(done.className).toBe('wp-menu-item extra');
    expect(done.textContent).toBe('✓Done');
    expect(archived.getAttribute('aria-checked')).toBe('false');
    expect(archived.textContent).toBe('Archived');
    await user.click(done);
    expect(onDone).toHaveBeenCalledWith(false);
    expect(screen.getByRole('menu')).toBeDefined();
    await user.click(archived);
    expect(onArchived).toHaveBeenCalledWith(true);
    expect(screen.queryByRole('menu')).toBeNull();
  });

  it('keeps a controlled checkbox item in step with its state', async () => {
    const user = userEvent.setup();

    /**
     * A menu whose one checkbox item is controlled by local state.
     *
     * @returns The menu.
     */
    function Controlled(): React.JSX.Element {
      const [checked, setChecked] = useState(false);
      return (
        <Menu label="View" trigger={<Button>View</Button>}>
          <MenuCheckboxItem
            checked={checked}
            onCheckedChange={setChecked}
            keepOpen
          >
            Compact
          </MenuCheckboxItem>
        </Menu>
      );
    }

    render(<Controlled />);
    await user.click(screen.getByRole('button', { name: 'View' }));
    const item = screen.getByRole('menuitemcheckbox', { name: 'Compact' });
    await user.click(item);
    expect(item.getAttribute('aria-checked')).toBe('true');
    await user.keyboard('{Enter}');
    expect(item.getAttribute('aria-checked')).toBe('false');
  });

  it('opens a submenu with the right arrow, selects in it and closes it with the left arrow', async () => {
    const user = userEvent.setup();
    const high = vi.fn();
    render(
      <Menu label="Issue actions" trigger={<Button>Actions</Button>}>
        <MenuItem>Rename</MenuItem>
        <MenuSub label="Priority" className="extra">
          <MenuItem onSelect={high}>High</MenuItem>
          <MenuItem>Low</MenuItem>
        </MenuSub>
        <MenuSub label="Locked" disabled>
          <MenuItem>Never</MenuItem>
        </MenuSub>
      </Menu>
    );
    await user.click(screen.getByRole('button', { name: 'Actions' }));
    const sub = screen.getByRole('menuitem', { name: 'Priority' });
    expect(sub.getAttribute('aria-haspopup')).toBe('menu');
    expect(sub.className).toBe('wp-menu-item wp-menu-sub-trigger');
    expect(
      screen
        .getByRole('menuitem', { name: 'Locked' })
        .getAttribute('aria-disabled')
    ).toBe('true');
    sub.focus();
    await user.keyboard('{ArrowRight}');
    const submenu = screen.getByRole('menu', { name: 'Priority' });
    expect(submenu.className).toBe('wp-menu extra');
    expect(sub.getAttribute('aria-expanded')).toBe('true');
    expect(document.activeElement).toBe(
      screen.getByRole('menuitem', { name: 'High' })
    );
    await user.keyboard('{ArrowLeft}');
    expect(screen.queryByRole('menu', { name: 'Priority' })).toBeNull();
    expect(document.activeElement).toBe(sub);
    await user.keyboard('{ArrowRight}');
    await user.keyboard('{Enter}');
    expect(high).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole('menu')).toBeNull();
  });

  it('names a submenu by aria-label when its label is not plain text', async () => {
    const user = userEvent.setup();
    render(
      <Menu label="More" defaultOpen trigger={<Button>More</Button>}>
        <MenuSub label={<span>⚑</span>} aria-label="Flags" textValue="Flags">
          <MenuItem>Red</MenuItem>
        </MenuSub>
      </Menu>
    );
    const sub = screen.getByRole('menuitem', { name: '⚑' });
    sub.focus();
    await user.keyboard('{ArrowRight}');
    expect(screen.getByRole('menu', { name: 'Flags' })).toBeDefined();
  });
});

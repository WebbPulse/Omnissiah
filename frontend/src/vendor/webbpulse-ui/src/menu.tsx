import type * as React from 'react';
import * as MenuPrimitive from '@radix-ui/react-dropdown-menu';

import { cn } from './cn';

/** Props for Menu: the trigger, the list's name and alignment, and its items. */
export interface MenuProps {
  /** The element that opens the menu, such as a Button. */
  trigger: React.ReactElement;
  /** The menu's accessible name. */
  label: string;
  /** Which edge of the trigger the list lines up with. Defaults to `start`. */
  align?: 'start' | 'end';
  /** Whether the menu is open. Pass it with `onOpenChange` to control it. */
  open?: boolean;
  /** Whether an uncontrolled menu starts open. */
  defaultOpen?: boolean;
  /** Called with the next open state, for a page whose own keys must stand down meanwhile. */
  onOpenChange?: (open: boolean) => void;
  /** Extra classes for the list, appended after its own. */
  className?: string;
  /** The MenuItem, MenuCheckboxItem, MenuSub, MenuLabel and MenuSeparator elements. */
  children: React.ReactNode;
}

/**
 * A dropdown menu on Radix DropdownMenu. The trigger opens it with a click,
 * Enter, Space or the down arrow; the arrow keys, Home, End and typeahead move
 * through the items; Enter or Space selects; Escape closes and returns focus to
 * the trigger.
 *
 * @param props - The trigger, label, alignment, open state and items.
 * @returns The trigger, and the menu in a portal while open.
 */
export function Menu({
  trigger,
  label,
  align = 'start',
  className,
  children,
  ...state
}: MenuProps): React.JSX.Element {
  return (
    <MenuPrimitive.Root {...state}>
      <MenuPrimitive.Trigger asChild>{trigger}</MenuPrimitive.Trigger>
      <MenuPrimitive.Portal>
        <MenuPrimitive.Content
          className={cn('wp-menu', className)}
          aria-label={label}
          aria-labelledby={undefined}
          align={align}
          sideOffset={4}
        >
          {children}
        </MenuPrimitive.Content>
      </MenuPrimitive.Portal>
    </MenuPrimitive.Root>
  );
}

/** Props for MenuItem: what it does and how it looks. */
export interface MenuItemProps {
  /** Runs when the item is chosen; the menu then closes. */
  onSelect?: () => void;
  /** Shown but not choosable. */
  disabled?: boolean;
  /** Draws the item in the destructive colour. */
  destructive?: boolean;
  /** The text typeahead matches, when the visible content is not plain text. */
  textValue?: string;
  /** Extra classes, appended after the item's own. */
  className?: string;
  /** The item's content. */
  children: React.ReactNode;
}

/**
 * One action in a Menu, a `role="menuitem"`.
 *
 * @param props - The handler, state and content.
 * @returns The menu item.
 */
export function MenuItem({
  onSelect,
  disabled = false,
  destructive = false,
  textValue,
  className,
  children,
}: MenuItemProps): React.JSX.Element {
  return (
    <MenuPrimitive.Item
      className={cn(
        'wp-menu-item',
        destructive && 'wp-menu-item--destructive',
        className
      )}
      disabled={disabled}
      {...(textValue === undefined ? {} : { textValue })}
      onSelect={() => {
        onSelect?.();
      }}
    >
      {children}
    </MenuPrimitive.Item>
  );
}

/** Props for MenuCheckboxItem: its checked state, how it looks and its content. */
export interface MenuCheckboxItemProps {
  /** Whether the item is checked. Pass it with `onCheckedChange` to control it. */
  checked: boolean;
  /** Called with the next checked state when the item is chosen. */
  onCheckedChange?: (checked: boolean) => void;
  /** Shown but not choosable. */
  disabled?: boolean;
  /** Keep the menu open after the item is toggled, to toggle several in a row. */
  keepOpen?: boolean;
  /** The text typeahead matches, when the visible content is not plain text. */
  textValue?: string;
  /** Extra classes, appended after the item's own. */
  className?: string;
  /** The item's content. */
  children: React.ReactNode;
}

/**
 * A toggle in a Menu, a `role="menuitemcheckbox"` with `aria-checked` and a
 * check mark while checked. The menu closes after a toggle unless `keepOpen`.
 *
 * @param props - The checked state, its handler, the item's state and content.
 * @returns The checkbox item.
 */
export function MenuCheckboxItem({
  checked,
  onCheckedChange,
  disabled = false,
  keepOpen = false,
  textValue,
  className,
  children,
}: MenuCheckboxItemProps): React.JSX.Element {
  return (
    <MenuPrimitive.CheckboxItem
      className={cn('wp-menu-item', className)}
      checked={checked}
      disabled={disabled}
      {...(textValue === undefined ? {} : { textValue })}
      onCheckedChange={(next) => {
        onCheckedChange?.(next === true);
      }}
      onSelect={(event) => {
        if (keepOpen) {
          event.preventDefault();
        }
      }}
    >
      <span className="wp-menu-item-indicator-slot" aria-hidden="true">
        <MenuPrimitive.ItemIndicator>✓</MenuPrimitive.ItemIndicator>
      </span>
      {children}
    </MenuPrimitive.CheckboxItem>
  );
}

/** Props for MenuSub: the item that opens the submenu, and the submenu's items. */
export interface MenuSubProps {
  /** The content of the item that opens the submenu. */
  label: React.ReactNode;
  /** The submenu's accessible name, when `label` is not plain text. */
  'aria-label'?: string;
  /** Shown but not openable. */
  disabled?: boolean;
  /** The text typeahead matches, when `label` is not plain text. */
  textValue?: string;
  /** Extra classes for the submenu list, appended after its own. */
  className?: string;
  /** The submenu's MenuItem, MenuCheckboxItem, MenuSub, MenuLabel and MenuSeparator elements. */
  children: React.ReactNode;
}

/**
 * A nested menu: an item with `aria-haspopup="menu"` that opens its own list
 * beside it on hover, a click, Enter, Space or the right arrow, and that the
 * left arrow or Escape closes again, returning focus to the item.
 *
 * @param props - The opening item's label and state, and the submenu's items.
 * @returns The opening item, and the submenu in a portal while open.
 */
export function MenuSub({
  label,
  'aria-label': ariaLabel,
  disabled = false,
  textValue,
  className,
  children,
}: MenuSubProps): React.JSX.Element {
  return (
    <MenuPrimitive.Sub>
      <MenuPrimitive.SubTrigger
        className="wp-menu-item wp-menu-sub-trigger"
        disabled={disabled}
        {...(textValue === undefined ? {} : { textValue })}
      >
        {label}
        <span className="wp-menu-sub-chevron" aria-hidden="true">
          ▸
        </span>
      </MenuPrimitive.SubTrigger>
      <MenuPrimitive.Portal>
        <MenuPrimitive.SubContent
          className={cn('wp-menu', className)}
          {...(ariaLabel === undefined
            ? {}
            : { 'aria-label': ariaLabel, 'aria-labelledby': undefined })}
          sideOffset={4}
        >
          {children}
        </MenuPrimitive.SubContent>
      </MenuPrimitive.Portal>
    </MenuPrimitive.Sub>
  );
}

/** Props for MenuLabel: the heading text. */
export interface MenuLabelProps {
  /** The heading's content. */
  children: React.ReactNode;
}

/**
 * A heading over a group of items. It is not focusable or choosable.
 *
 * @param props - The heading's content.
 * @returns The label.
 */
export function MenuLabel({ children }: MenuLabelProps): React.JSX.Element {
  return (
    <MenuPrimitive.Label className="wp-menu-label">
      {children}
    </MenuPrimitive.Label>
  );
}

/**
 * A rule between groups of items, a `role="separator"`.
 *
 * @returns The separator.
 */
export function MenuSeparator(): React.JSX.Element {
  return <MenuPrimitive.Separator className="wp-menu-separator" />;
}

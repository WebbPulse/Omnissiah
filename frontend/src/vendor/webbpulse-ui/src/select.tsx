import type * as React from 'react';
import * as SelectPrimitive from '@radix-ui/react-select';

import { cn } from './cn';

/** One choice in a Select. */
export interface SelectOption {
  /** The value reported when it is chosen. Must not be empty. */
  value: string;
  /** What the choice shows. */
  label: React.ReactNode;
  /** Shown but not choosable. */
  disabled?: boolean;
}

/** Props for Select: the options, the value, and the trigger's attributes. */
export interface SelectProps {
  /** The choices, in order. */
  options: readonly SelectOption[];
  /** The chosen value. Pass it with `onValueChange` to control the select. */
  value?: string;
  /** The value an uncontrolled select starts with. */
  defaultValue?: string;
  /** Called with the chosen value. */
  onValueChange?: (value: string) => void;
  /** Whether the listbox is open. Pass it with `onOpenChange` to control it. */
  open?: boolean;
  /** Whether an uncontrolled listbox starts open. Defaults to false. */
  defaultOpen?: boolean;
  /** Called with the next open state when the listbox opens or closes. */
  onOpenChange?: (open: boolean) => void;
  /** Shown in the trigger while nothing is chosen. */
  placeholder?: React.ReactNode;
  /** Disable the whole select. */
  disabled?: boolean;
  /** Require a choice in a form. */
  required?: boolean;
  /** The form field name, which renders a hidden native select for form submission. */
  name?: string;
  /** The trigger's id, which a Field's label points at. */
  id?: string;
  /** The trigger's accessible name, when no label points at it. */
  'aria-label'?: string;
  /** The ids that describe the trigger, such as a Field's hint and error. */
  'aria-describedby'?: string | undefined;
  /** Marks the trigger invalid. */
  'aria-invalid'?: boolean;
  /** Marks the trigger required, as Field does for a required field. */
  'aria-required'?: boolean | undefined;
  /** Extra classes for the trigger, appended after its own. */
  className?: string;
}

/**
 * A dropdown on Radix Select: a combobox trigger that opens a listbox with
 * Enter, Space or the arrow keys, moves through the options with the arrow keys
 * and typeahead, chooses with Enter and closes with Escape. Works controlled,
 * through `value` and `onValueChange`, or uncontrolled, through `defaultValue`;
 * the listbox's open state is likewise `open` with `onOpenChange`, or `defaultOpen`.
 *
 * @param props - The options, value, placeholder and trigger attributes.
 * @returns The trigger, and the listbox in a portal while open.
 */
export function Select({
  options,
  placeholder,
  id,
  className,
  'aria-label': ariaLabel,
  'aria-describedby': ariaDescribedBy,
  'aria-invalid': ariaInvalid,
  'aria-required': ariaRequired,
  ...root
}: SelectProps): React.JSX.Element {
  return (
    <SelectPrimitive.Root {...root}>
      <SelectPrimitive.Trigger
        className={cn('wp-select-trigger', className)}
        id={id}
        aria-label={ariaLabel}
        aria-describedby={ariaDescribedBy}
        aria-invalid={ariaInvalid}
        aria-required={ariaRequired}
      >
        <SelectPrimitive.Value placeholder={placeholder} />
        <SelectPrimitive.Icon className="wp-select-icon" aria-hidden="true">
          ▾
        </SelectPrimitive.Icon>
      </SelectPrimitive.Trigger>
      <SelectPrimitive.Portal>
        <SelectPrimitive.Content
          className="wp-select-content"
          position="popper"
          sideOffset={4}
        >
          <SelectPrimitive.Viewport className="wp-select-viewport">
            {options.map((option) => (
              <SelectPrimitive.Item
                key={option.value}
                value={option.value}
                className="wp-select-item"
                disabled={option.disabled === true}
              >
                <SelectPrimitive.ItemText>
                  {option.label}
                </SelectPrimitive.ItemText>
                <SelectPrimitive.ItemIndicator className="wp-select-item-indicator">
                  ✓
                </SelectPrimitive.ItemIndicator>
              </SelectPrimitive.Item>
            ))}
          </SelectPrimitive.Viewport>
        </SelectPrimitive.Content>
      </SelectPrimitive.Portal>
    </SelectPrimitive.Root>
  );
}

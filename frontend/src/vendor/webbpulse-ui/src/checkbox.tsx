import type * as React from 'react';
import * as CheckboxPrimitive from '@radix-ui/react-checkbox';

import { cn } from './cn';

/**
 * Props for Checkbox: Radix Checkbox's props, including `checked` (true, false
 * or `indeterminate`), `defaultChecked`, `onCheckedChange`, `disabled`, `name`
 * and `id`, without `asChild` or children.
 */
export type CheckboxProps = Omit<
  React.ComponentProps<typeof CheckboxPrimitive.Root>,
  'asChild' | 'children'
>;

/**
 * A checkbox on Radix Checkbox: a button with `role="checkbox"` and
 * `aria-checked` (`mixed` when indeterminate) that toggles on click and Space.
 * Name it with a Field, a `<label htmlFor>` or `aria-label`. Works controlled,
 * through `checked` and `onCheckedChange`, or uncontrolled, through `defaultChecked`.
 *
 * @param props - The checkbox's state, handlers and attributes.
 * @returns The checkbox.
 */
export function Checkbox({
  className,
  ...props
}: CheckboxProps): React.JSX.Element {
  return (
    <CheckboxPrimitive.Root className={cn('wp-checkbox', className)} {...props}>
      <CheckboxPrimitive.Indicator className="wp-checkbox-indicator">
        <span aria-hidden="true" className="wp-checkbox-check">
          ✓
        </span>
        <span aria-hidden="true" className="wp-checkbox-dash">
          –
        </span>
      </CheckboxPrimitive.Indicator>
    </CheckboxPrimitive.Root>
  );
}

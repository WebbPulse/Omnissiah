import type * as React from 'react';
import * as SwitchPrimitive from '@radix-ui/react-switch';

import { cn } from './cn';

/**
 * Props for Switch: Radix Switch's props, including `checked`, `defaultChecked`,
 * `onCheckedChange`, `disabled`, `name` and `id`, without `asChild` or children.
 */
export type SwitchProps = Omit<
  React.ComponentProps<typeof SwitchPrimitive.Root>,
  'asChild' | 'children'
>;

/**
 * An on-off switch on Radix Switch: a button with `role="switch"` and
 * `aria-checked` that toggles on click, Space and Enter. Name it with a Field,
 * a `<label htmlFor>` or `aria-label`. Works controlled, through `checked` and
 * `onCheckedChange`, or uncontrolled, through `defaultChecked`.
 *
 * @param props - The switch's state, handlers and attributes.
 * @returns The switch.
 */
export function Switch({
  className,
  ...props
}: SwitchProps): React.JSX.Element {
  return (
    <SwitchPrimitive.Root className={cn('wp-switch', className)} {...props}>
      <SwitchPrimitive.Thumb className="wp-switch-thumb" />
    </SwitchPrimitive.Root>
  );
}

import type * as React from 'react';
import { cva, type VariantProps } from 'class-variance-authority';

import { cn } from './cn';

/**
 * The class names for a badge, by variant. Tailwind consumers can apply them to
 * their own markup; `styles.css` styles each one.
 */
export const badgeVariants = cva('wp-badge', {
  variants: {
    variant: {
      neutral: 'wp-badge--neutral',
      primary: 'wp-badge--primary',
      success: 'wp-badge--success',
      warning: 'wp-badge--warning',
      destructive: 'wp-badge--destructive',
      info: 'wp-badge--info',
      outline: 'wp-badge--outline',
    },
  },
  defaultVariants: {
    variant: 'neutral',
  },
});

/** The tints a Badge can take. */
export type BadgeVariant = NonNullable<
  VariantProps<typeof badgeVariants>['variant']
>;

/** Props for Badge: span attributes plus a variant. */
export interface BadgeProps extends React.HTMLAttributes<HTMLSpanElement> {
  /** The badge's tint. Defaults to `neutral`. */
  variant?: BadgeVariant | undefined;
  /** A ref to the badge element. */
  ref?: React.Ref<HTMLSpanElement>;
}

/**
 * A small tinted pill for a count, a state or a label.
 *
 * @param props - The badge's variant, content and span attributes.
 * @returns The badge element.
 */
export function Badge({
  variant,
  className,
  ref,
  ...props
}: BadgeProps): React.JSX.Element {
  return (
    <span
      ref={ref}
      className={cn(badgeVariants({ variant }), className)}
      {...props}
    />
  );
}

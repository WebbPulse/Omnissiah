import type * as React from 'react';
import { Slot } from '@radix-ui/react-slot';
import { cva, type VariantProps } from 'class-variance-authority';

import { cn } from './cn';
import { Spinner } from './spinner';

/**
 * The class names for a button, by variant and size. Tailwind consumers can
 * apply them to their own markup; `styles.css` styles each one.
 */
export const buttonVariants = cva('wp-button', {
  variants: {
    variant: {
      primary: 'wp-button--primary',
      secondary: 'wp-button--secondary',
      outline: 'wp-button--outline',
      ghost: 'wp-button--ghost',
      destructive: 'wp-button--destructive',
      'destructive-outline': 'wp-button--destructive-outline',
      inverse: 'wp-button--inverse',
      link: 'wp-button--link',
    },
    size: {
      sm: 'wp-button--sm',
      md: 'wp-button--md',
      lg: 'wp-button--lg',
      icon: 'wp-button--icon',
    },
  },
  defaultVariants: {
    variant: 'primary',
    size: 'md',
  },
});

/** The looks a Button can take. */
export type ButtonVariant = NonNullable<
  VariantProps<typeof buttonVariants>['variant']
>;

/** The sizes a Button comes in. */
export type ButtonSize = NonNullable<
  VariantProps<typeof buttonVariants>['size']
>;

/** Props for Button: native button attributes plus variant, size, asChild, loading and busyLabel. */
export interface ButtonProps extends React.ButtonHTMLAttributes<HTMLButtonElement> {
  /** The button's look. Defaults to `primary`. */
  variant?: ButtonVariant | undefined;
  /** The button's size. `icon` is square. Defaults to `md`. */
  size?: ButtonSize | undefined;
  /**
   * Render the single child element, such as a router link, with the button's
   * classes and props merged onto it instead of a `<button>`.
   */
  asChild?: boolean;
  /**
   * Disable the button, mark it busy and show a spinner before its content.
   * Ignored with `asChild`, whose child owns its own content.
   */
  loading?: boolean;
  /**
   * While `loading`, announce the spinner as a polite status with this label
   * instead of drawing it silently. The label joins the button's accessible
   * name while it shows.
   */
  busyLabel?: string | undefined;
  /** A ref to the button element. */
  ref?: React.Ref<HTMLButtonElement>;
}

/**
 * A button styled by variant and size, typed `button` unless told otherwise so
 * it never submits a form by accident.
 *
 * @param props - The button's variant, size, asChild, loading, busyLabel and attributes.
 * @returns The button, or the slotted child when `asChild` is set.
 */
export function Button({
  variant,
  size,
  asChild = false,
  loading = false,
  busyLabel,
  className,
  disabled,
  type = 'button',
  children,
  ref,
  ...props
}: ButtonProps): React.JSX.Element {
  const classes = cn(buttonVariants({ variant, size }), className);
  if (asChild) {
    return (
      <Slot ref={ref} className={classes} {...props}>
        {children}
      </Slot>
    );
  }
  return (
    <button
      ref={ref}
      type={type}
      className={classes}
      disabled={disabled === true || loading}
      aria-busy={loading || undefined}
      {...props}
    >
      {loading &&
        (busyLabel === undefined ? (
          <span aria-hidden="true" className="wp-spinner wp-spinner--sm" />
        ) : (
          <>
            <Spinner size="sm" label={busyLabel} />{' '}
          </>
        ))}
      {children}
    </button>
  );
}

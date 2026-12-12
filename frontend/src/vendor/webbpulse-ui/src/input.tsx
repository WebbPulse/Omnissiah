import type * as React from 'react';
import { cva } from 'class-variance-authority';

import { cn } from './cn';

/**
 * The class names for a text control, shared by Input and Textarea so the two
 * match. `multiline` adds the textarea's height and vertical padding.
 * `styles.css` styles each one.
 */
export const inputVariants = cva('wp-input', {
  variants: {
    multiline: {
      true: 'wp-input--multiline',
      false: '',
    },
  },
  defaultVariants: {
    multiline: false,
  },
});

/** Props for Input: the native input attributes and a ref. */
export interface InputProps extends React.InputHTMLAttributes<HTMLInputElement> {
  /** A ref to the input element. */
  ref?: React.Ref<HTMLInputElement>;
}

/**
 * A native text input with the shared border, focus ring, disabled look and,
 * under `aria-invalid`, error border. Put it in a Field to label it.
 *
 * @param props - The input's attributes.
 * @returns The input.
 */
export function Input({ className, ...props }: InputProps): React.JSX.Element {
  return <input className={cn(inputVariants(), className)} {...props} />;
}

/** Props for Textarea: the native textarea attributes and a ref. */
export interface TextareaProps extends React.TextareaHTMLAttributes<HTMLTextAreaElement> {
  /** A ref to the textarea element. */
  ref?: React.Ref<HTMLTextAreaElement>;
}

/**
 * A native multi-line text input with the same border, focus ring, disabled
 * look and `aria-invalid` error border as Input, resizable vertically. Put it
 * in a Field to label it.
 *
 * @param props - The textarea's attributes.
 * @returns The textarea.
 */
export function Textarea({
  className,
  ...props
}: TextareaProps): React.JSX.Element {
  return (
    <textarea
      className={cn(inputVariants({ multiline: true }), className)}
      {...props}
    />
  );
}
